"""execution 子命令运行体（rc.4：r4 全流程）。由 litviz_host.py 经受控 venv `python -I -B` 调用。

流程：init → add-source → （模型写事实表）→ check → review → （律师核定）→ confirm → freeze
      → （模型写选图、排版意图、几何）→ check → build → verify → package；续版：revise → … → diff。
只读写调用方给出的工作区（package 另写到调用方指定的空目录）。核对问题逐条打印给模型修改。
退出码：0 成功；2 用法；3 HOLD（核对不过或前提不满足，已有文件不变）；4 依赖或插件完整性问题。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL_DIR = HERE.parent.parent
for _p in (HERE / "engine", HERE):          # -I 模式不含脚本目录，显式加入
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import extra as X                             # noqa: E402
import textract as TX                         # noqa: E402
from wsutil import rmtree_quiet  # noqa: E402  rc.6：Windows 上能删掉只读快照/冻结件的 rmtree
from wsutil import (META, WS_SCHEMA, Stop, abspath, dumps, ensure_subdir, fresh_dir, locked,  # noqa: E402
                    now, put, read_json, read_nofollow, require, safe_name, sha_bytes, sha_file, today,
                    workspace, xwrite)

VERSION = "1.0.0-rc.6"
PLUGIN = "litigation-visualization-native"
STYLE_MAP = "judge=court,client=business,board=editorial"
AUDS = ("judge", "client", "board")
AUD_CN = {"judge": "法官版", "client": "客户版", "board": "律师作战板"}
KINDS = ("判决书", "裁定书", "决定书", "通知书", "函", "申请书", "笔录", "流水", "合同", "对账函", "证明", "分析表", "卷宗", "其他")
TEXT_EXT = (".docx", ".txt", ".md")
MAX_ORIGINAL = 64 * 1024 * 1024
MAX_TEXT = 16 * 1024 * 1024
MAX_SOURCES = 100                             # D001–D100；D101 起留给 document 记录
TEXT_HEADER = "<!-- 文字稿由插件生成；页码按材料自身分页计，不是原卷页码 -->"
INITIAL_VOCAB = {
    "relation_verbs": ["签订", "借款", "担保", "代偿", "追偿", "支付", "收款", "转账", "交付", "回收", "抵债", "申请执行",
                       "委托代理", "持股", "控制", "任职", "配偶", "共同被执行", "移送", "控告", "涉及标的物"],
    "event_actions": ["签订", "起诉", "受理", "保全", "判决", "裁定", "送达", "立案执行", "发出执行通知", "报告财产", "查询",
                      "查封", "冻结", "扣押", "扣划", "评估", "拍卖", "变卖", "抵债", "约谈", "罚款", "拘留", "限制消费",
                      "纳入失信", "终结本次执行", "恢复执行", "申请追加", "裁定追加", "驳回", "执行异议", "复议",
                      "提起异议之诉", "移送公安", "控告", "立案侦查", "刑事拘留", "取保候审", "讯问", "供述",
                      "移送审查起诉", "和解", "履行", "谅解", "提起公诉", "开庭", "宣判", "缓刑", "结案", "申请", "函告",
                      "对账", "代偿"],
}


def emit(msg: str = "") -> None:
    print(msg, flush=True)


def warn(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# --- 插件完整性 -----------------------------------------------------------------

def verify_pins() -> None:
    """核对随包的执行模块、引擎、参考数据没被改动（EXEC-PINS.json 由打包工具生成）。"""
    pins = HERE / "EXEC-PINS.json"
    require(pins.is_file() and not pins.is_symlink(), "插件缺少 EXEC-PINS.json，执行模块不完整。", 4)
    try:
        data = json.loads(pins.read_text(encoding="utf-8"))
        files = data["files"]
    except (OSError, ValueError, KeyError, TypeError):
        raise Stop("EXEC-PINS.json 读不了。", 4) from None
    bad = []
    for rel, want in sorted(files.items()):
        p = SKILL_DIR / rel
        if p.is_symlink() or not p.is_file():
            bad.append(f"缺少 {rel}")
        elif sha_file(p) != want:
            bad.append(f"被改动 {rel}")
    if bad:
        raise Stop("插件的执行模块文件与打包时不一致，停止运行（请重新安装插件）。", 4, bad[:20])


# --- 引擎调用 -------------------------------------------------------------------

def engine(argv: list[str], *, quiet: bool = False) -> tuple[int, str, str]:
    from lv4 import cli as LC
    out, err = io.StringIO(), io.StringIO()
    try:
        if quiet:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = LC.main(argv)
        else:
            rc = LC.main(argv)
    except SystemExit as exc:
        raise Stop(f"引擎参数错误（插件内部问题）：{exc}", 4) from None
    return rc, out.getvalue(), err.getvalue()


_PENDING_KEY = (("privacy_minimized", "隐私代称须绑定来源确认"), ("short_form", "short_label 与简称确认内容不一致"))


def engine_fact_problems(ws: Path, facts: dict) -> tuple[list[str], list[str]]:
    """引擎核对：schema、记录规则、显示文字对引文、引文对文字稿、原件摘要。返回（问题，待核定）。

    隐私代称、简称的机读确认键要等律师核定后由 confirm 写入；核定前它们报的“找不到/须重新确认”
    算“待核定”而不是错误，其余照常报错。显示文字的问题不再挡住文字稿核对，两层一次报全。"""
    from lv4.errors import LV4Error
    from lv4.model import load_facts, verify_sources
    try:
        loaded = load_facts(ws / "facts.json", strict=False)
    except LV4Error as exc:
        return [f"（{exc.message}）"] + list(exc.problems), []
    recs = {r.get("id"): r for r in facts.get("records") or () if isinstance(r, dict)}
    last = X.latest(X.load_ledger(ws))
    errors: list[str] = []
    pending: list[str] = []
    for p in loaded.problems:
        r = recs.get(p.split("：", 1)[0])
        flags = set((r or {}).get("flags") or ())
        if r and X.review_state(r, last) != "已核定" and any(f in flags and key in p for f, key in _PENDING_KEY):
            pending.append(p)
        else:
            errors.append(p)
    errors += verify_sources(loaded, ws)
    return errors, pending


def plugin_wording(line: str) -> str:
    """把引擎报错里指向引擎命令行的说法换成本插件的做法。"""
    line = line.replace("python -m lv4 freeze", "execution freeze").replace("python -m lv4 build", "execution build")
    if "print_min_px" in line or "--print-min-px" in line:
        return "      · 本插件不缩印：放不下就拆成几张图，或改用文字表"
    if "要完整复核，请再给 --selection" in line:
        return (line.split("要完整复核，请再给 --selection")[0]
                + "这一版出图时的选图、排版意图、几何没有存档（出图输入/ 里没有这一版），只能核到这一步")
    return line


def registry_state(ws: Path) -> tuple[str, list[str]]:
    from lv4 import registry as LR
    return LR.check(ws / "facts.json")


# --- 参数 -----------------------------------------------------------------------

SPEC = {
    "init": (1, {"--case-id": "v", "--matter-label": "v"}, ("--case-id", "--matter-label")),
    "add-source": (2, {"--kind": "v", "--title": "v", "--case-no": "v", "--court": "v", "--date": "v",
                       "--court-obtained": "f", "--text": "v", "--note": "v"}, ("--kind",)),
    "status": (1, {}, ()),
    "check": (1, {}, ()),
    "review": (1, {}, ()),
    "confirm": (1, {"--ids": "v", "--all": "f", "--except": "v", "--reject": "v", "--drop": "v", "--unreject": "v",
                    "--by": "v", "--note": "v"}, ()),
    "freeze": (1, {"--label": "v", "--as-of": "v", "--change": "m"}, ("--label",)),
    "revise": (1, {}, ()),
    "build": (1, {"--audience": "m", "--pdf": "f", "--png": "f", "--chrome": "v"}, ()),
    "verify": (1, {"--label": "v"}, ()),
    "package": (1, {"--audience": "v", "--to": "v", "--label": "v"}, ("--audience", "--to")),
    "diff": (1, {"--from": "v", "--to": "v"}, ("--from", "--to")),
    "demo": (1, {}, ()),
}
USAGE = """用法：execution <子命令> …
  init <新工作区> --case-id <编号> --matter-label <对外案名>
  add-source <工作区> <材料文件> --kind <种类> [--title 题名] [--case-no 案号] [--court 法院] [--date YYYY-MM-DD] [--court-obtained] [--text 文字稿] [--note 说明]
  status <工作区>
  check <工作区>
  review <工作区>
  confirm <工作区> (--ids E001,P002 | --all [--except E003] | --reject E003 | --drop E003 | --unreject E003) [--by 核定人] [--note 律师原话]
  freeze <工作区> --label v1 [--as-of YYYY-MM-DD] [--change 说明]…
  revise <工作区>
  build <工作区> [--audience judge|client|board]… [--pdf] [--png] [--chrome Chrome路径]
  verify <工作区> [--label v1]
  package <工作区> --audience judge|client|board --to <空目录> [--label v1]
  diff <工作区> --from v1 --to v1.1
  demo <新目录>
详见技能目录 references/execution/00-总览.md。"""


class Args(dict):
    pos: list[str]


def parse(argv: list[str]) -> tuple[str, Args]:
    if not argv or argv[0] not in SPEC:
        raise Stop(USAGE, 2)
    cmd, rest = argv[0], argv[1:]
    npos, opts, req = SPEC[cmd]
    a = Args()
    a.pos = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok.startswith("--"):
            kind = opts.get(tok)
            if kind is None:
                raise Stop(f"{cmd} 不认识参数 {tok}。\n{USAGE}", 2)
            if kind == "f":
                a[tok] = True
                i += 1
                continue
            if i + 1 >= len(rest) or rest[i + 1].startswith("--"):
                raise Stop(f"{tok} 后面要跟一个值。", 2)
            if kind == "m":
                a.setdefault(tok, []).append(rest[i + 1])
            else:
                if tok in a:
                    raise Stop(f"{tok} 只能写一次。", 2)
                a[tok] = rest[i + 1]
            i += 2
        else:
            a.pos.append(tok)
            i += 1
    if len(a.pos) != npos:
        raise Stop(f"{cmd} 需要 {npos} 个位置参数。\n{USAGE}", 2)
    for r in req:
        if r not in a:
            raise Stop(f"{cmd} 缺少 {r}。\n{USAGE}", 2)
    return cmd, a


# --- 核对 -----------------------------------------------------------------------

def dry_views(ws: Path, facts: dict) -> tuple[list[str], list[str]]:
    """有 selection.json 时，按当前事实表试排一遍（不落盘），返回（问题，提醒）。"""
    sel_path = ws / "selection.json"
    sel = read_json(sel_path)
    label = facts["version"]["label"]
    tmp = Path(tempfile.mkdtemp(prefix=".check-", dir=ws))
    try:
        use = sel_path
        if isinstance(sel, dict) and sel.get("fact_table_version") != label:
            sel = dict(sel)
            sel["fact_table_version"] = label       # 草稿期只为试排，正式版本由 freeze 写回
            use = tmp / "selection.json"
            use.write_text(dumps(sel), encoding="utf-8", newline="\n")
        argv = ["build", "--facts", str(ws / "facts.json"), "--selection", str(use),
                "--intents-dir", str(ws / "intents"), "--geometry-dir", str(ws / "geometry"),
                "--case-root", str(ws), "--style-map", STYLE_MAP, "--gap-mode", "auto", "--out", str(tmp / "out")]
        if not facts["version"].get("frozen"):
            argv.append("--non-strict")      # 草稿期：显示文字问题已在上面逐条报过，这里只试排图
        rc, out, err = engine(argv, quiet=True)
        notes = [plugin_wording(ln.strip()) for ln in out.splitlines()
                 if "兜底" in ln or "理由" in ln or ln.startswith("      ")]
        if rc != 0:
            return [plugin_wording(ln) for ln in err.splitlines() if ln.strip()] or ["试排未通过（引擎没有给出原因）"], notes
        return [], notes
    finally:
        rmtree_quiet(tmp)


def full_check(ws: Path, *, for_freeze: bool, views: bool) -> tuple[list[tuple[str, list[str]]], list[str]]:
    facts = read_json(ws / "facts.json")
    sections: list[tuple[str, list[str]]] = []
    eng, pending = engine_fact_problems(ws, facts)
    sections.append(("事实表（引擎核对：schema、记录规则、显示文字对引文、引文对文字稿、原件摘要）", eng))
    if eng and str(eng[0]).startswith("（") and ("schema" in str(eng[0]) or "JSON" in str(eng[0])):
        # 事实表结构不对（schema 或 JSON），插件层的核对会读错字段：先只报引擎的问题
        sections.append(("插件补充核对", ["（事实表结构不对，插件补充核对、核定账核对没有跑；先按上面的问题改）"]))
        return sections, []
    try:
        mat = X.material_problems(ws, facts)
        extra = X.extra_problems(facts)
        led = X.ledger_problems(facts, X.load_ledger(ws), for_freeze=for_freeze)
    except (TypeError, AttributeError, KeyError, ValueError) as exc:
        sections.append(("插件补充核对", [f"插件补充核对没跑完（{type(exc).__name__}：{exc}）：事实表某处的结构不对，"
                                         "先对照 03-字段速查.md 改正"]))
        return sections, []
    sections.append(("材料与文字稿完整性", mat))
    st, reg = registry_state(ws)
    if facts.get("version", {}).get("frozen") and st != "ok" and not reg:
        reg = [f"事实表标成已冻结，但版本登记里查不到这一版（状态 {st}）。冻结只能用 execution freeze；"
               "如果是手改的，把 version.frozen 改回 false、freeze_sha256 改成 null"]
    sections.append(("版本登记", reg))
    sections.append(("插件补充核对", extra))
    sections.append(("律师核定", led))
    if for_freeze and pending:
        sections.append(("待核定的确认键（律师核定后由 confirm 写入）", pending))
    notes: list[str] = []
    if pending and not for_freeze:
        notes.append(f"{len(pending)} 项隐私代称或简称要等律师核定：execution review 列出，律师确认后 execution confirm 会写入确认键")
    if not for_freeze and not facts.get("version", {}).get("frozen"):
        try:
            notes += X.notes(facts, X.load_ledger(ws))
        except (TypeError, AttributeError, KeyError, ValueError):
            pass                          # 提醒不挡核对；结构问题已在上面报
    with contextlib.suppress(Stop, OSError):
        meta = read_json(ws / META)
        if facts.get("matter_label") != meta.get("matter_label"):
            notes.append(f"对外案名改成了“{facts.get('matter_label')}”（建工作区时是“{meta.get('matter_label')}”）。"
                         "它印在每一页页眉上，改动要律师同意")
    if views and not eng and (ws / "selection.json").is_file():
        vp, more = dry_views(ws, facts)
        notes += more
        sections.append(("选图、排版意图与几何（试排）", vp))
        cov = X.board_coverage_problems(facts, read_json(ws / "selection.json"))
        sections.append(("律师作战板覆盖（团队全量用，改法见下方提醒）", cov))
        if cov:
            notes.append(X.BOARD_HOW)
    return sections, notes


def print_sections(sections) -> int:
    total = 0
    for title, probs in sections:
        if probs:
            total += len(probs)
            emit(f"【{title}】{len(probs)} 项")
            for p in probs:
                emit(f"- {plugin_wording(p)}")
    return total


# --- 子命令 ---------------------------------------------------------------------

def cmd_init(a: Args) -> None:
    case_id, label = a["--case-id"], a["--matter-label"]
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", case_id),
            "--case-id 只能用英文字母、数字和 . _ -（首位是字母或数字，不超过 64 位）。建议用无意义编号，不用当事人姓名或拼音。", 2)
    from lv4.model import _matter_label_problems
    probs = _matter_label_problems(label)
    if not 0 < len(label) <= 60:
        probs.append("对外案名要 1–60 字")
    if re.search(r"[\x00-\x1f\x7f]", label):
        probs.append("对外案名里有控制字符")
    if probs:
        raise Stop("对外案名不合格（它会印在每一页页眉上）：", 3, probs)
    ws = fresh_dir(a.pos[0])
    made: list[Path] = []
    try:
        meta = {"schema": WS_SCHEMA, "plugin": PLUGIN, "version": VERSION, "token": secrets.token_hex(8),
                "case_id": case_id, "matter_label": label, "created": now()}
        xwrite(ws / META, dumps(meta).encode("utf-8"))
        made.append(ws / META)
        for d in ("材料", "文字稿", "intents", "geometry", "版本", "差异"):
            (ws / d).mkdir(mode=0o700)
            made.append(ws / d)
        facts = {"schema": "lv4.fact-table/v0.2", "case_id": case_id, "matter_label": label,
                 "version": {"label": "draft-1", "as_of": today(), "frozen": False, "freeze_sha256": None,
                             "based_on": None},
                 "vocab": INITIAL_VOCAB, "sources": [], "records": []}
        xwrite(ws / "facts.json", dumps(facts).encode("utf-8"))
        made.append(ws / "facts.json")
    except BaseException:
        for p in reversed(made):
            with contextlib.suppress(OSError):
                p.rmdir() if p.is_dir() else p.unlink()
        raise
    emit(f"已建执行工作区：case_id={case_id}，对外案名“{label}”，草稿事实表 draft-1。")
    emit("下一步：execution add-source 逐份登记材料。")


def _text_from(data: bytes, ext: str) -> tuple[str, bool]:
    if ext == ".docx":
        return TX.render(TX.docx_pages(data), TEXT_HEADER), False
    marked, text = TX.text_pages(data)
    if marked is None:
        text = f"{TEXT_HEADER}\n<!-- page: 1 -->\n{text}"
    return (text if text.endswith("\n") else text + "\n"), False


def cmd_add_source(a: Args) -> None:
    ws, _ = workspace(a.pos[0])
    kind = a["--kind"]
    require(kind in KINDS, "--kind 只能是：" + "、".join(KINDS), 2)
    if "--date" in a:
        require(re.fullmatch(r"\d{4}-\d{2}-\d{2}", a["--date"]), "--date 写成 YYYY-MM-DD。", 2)
    src = abspath(a.pos[1])
    with locked(ws):
        fp = ws / "facts.json"
        facts = read_json(fp)
        require(not facts["version"].get("frozen"),
                f"现行事实表 {facts['version'].get('label')} 已冻结，不能再加材料。先 execution revise 另起草稿。")
        data = read_nofollow(src, MAX_ORIGINAL)
        h = sha_bytes(data)
        same = [s for s in facts["sources"] if s.get("sha256") == h]
        require(all(s.get("in_scope") is False for s in same),
                f"这份材料已经登记过（内容完全相同：{'、'.join(str(s.get('doc_id')) for s in same)}）。"
                "如果是转写有错要换文字稿：先把旧来源的 in_scope 改成 false、引用它的记录改引新来源，"
                "再用 --text 给改好的文字稿重新登记。")
        require(not same or "--text" in a, "同一原件重新登记时要用 --text 给改好的文字稿。", 2)
        mats_by_id = {e.get("doc_id"): e for e in X.load_materials(ws)["entries"] if isinstance(e, dict)}
        inherit = [str(s.get("doc_id")) for s in same
                   if s.get("court_obtained") or mats_by_id.get(s.get("doc_id"), {}).get("court_obtained")]
        if inherit and not a.get("--court-obtained"):
            a["--court-obtained"] = True        # 法院调取的标记随原件走，重新登记不能把它丢掉
            warn(f"提醒：这份原件之前（{'、'.join(inherit)}）登记为法院调取材料，新登记沿用。")
        nums = [int(s["doc_id"][1:]) for s in facts["sources"] if re.fullmatch(r"D\d{3}", str(s.get("doc_id")))]
        n = max(nums, default=0) + 1
        require(n <= MAX_SOURCES, f"一个工作区最多登记 {MAX_SOURCES} 份材料（D001–D100）。")
        did = f"D{n:03d}"
        ext = src.suffix.lower()
        try:
            if "--text" in a:
                tdata = read_nofollow(abspath(a["--text"]), MAX_TEXT)
                text, _ = _text_from(tdata, ".txt")
                ocr = True
            else:
                require(ext in TEXT_EXT, "PDF、图片、旧版 DOC 等请加 --text 提供整理好的文字稿"
                                         "（UTF-8 文本，按 <!-- page: N --> 分页，错字照原样）。", 2)
                text, ocr = _text_from(data, ext)
        except TX.TextError as exc:
            raise Stop(str(exc)) from None
        mats = {e.get("doc_id"): e for e in X.load_materials(ws)["entries"] if isinstance(e, dict)}
        same_text = [s for s in same if mats.get(s.get("doc_id"), {}).get("text_sha256") == sha_bytes(text.encode("utf-8"))]
        require(not any(s.get("kind") == kind and bool(s.get("court_obtained")) == bool(a.get("--court-obtained"))
                        for s in same_text),
                "新给的文字稿和已登记的那份一模一样，种类和法院调取标记也一样，没有改动（换文字稿要给改好的文字稿；"
                "改种类换 --kind；漏加法院调取标记加 --court-obtained）。")
        kinds_before = sorted({str(s.get("kind")) for s in same if s.get("kind") != kind})
        if kinds_before:
            warn(f"提醒：这份原件之前登记的种类是 {'、'.join(kinds_before)}，这次登记为 {kind}。引用旧编号的记录要改引新编号。")
        orig_rel = f"材料/{did}-{safe_name(src.name)}"
        text_rel = f"文字稿/{did}.txt"
        ensure_subdir(ws, "材料")
        ensure_subdir(ws, "文字稿")
        made: list[Path] = []
        try:
            xwrite(ws / orig_rel, data)
            made.append(ws / orig_rel)
            xwrite(ws / text_rel, text.encode("utf-8"))
            made.append(ws / text_rel)
            for p in made:
                os.chmod(p, 0o444)
            source = {"doc_id": did, "title": a.get("--title") or Path(safe_name(src.name)).stem, "kind": kind,
                      "path": orig_rel, "text_path": text_rel, "sha256": h, "pages": TX.count_pages(text),
                      "ocr": ocr, "in_scope": True}
            if "--case-no" in a:
                source["case_no"] = a["--case-no"]
            if "--court" in a:
                source["court"] = a["--court"]
            if "--date" in a:
                source["doc_date"] = {"value": a["--date"], "precision": "day"}
            if a.get("--court-obtained"):
                source["court_obtained"] = True
            if "--note" in a:
                source["note"] = a["--note"]
            before = (ws / "facts.json").read_text(encoding="utf-8")
            facts["sources"].append(source)
            put(fp, dumps(facts))
            try:
                X.add_material(ws, {"doc_id": did, "path": orig_rel, "sha256": h, "text_path": text_rel,
                                    "text_sha256": sha_bytes(text.encode("utf-8")), "kind": kind,
                                    "court_obtained": bool(a.get("--court-obtained")), "at": now()})
            except BaseException:
                put(fp, before)
                raise
        except BaseException:
            for p in made:
                with contextlib.suppress(OSError):
                    os.chmod(p, 0o600)
                    p.unlink()
            raise
    emit(f"已登记来源 {did}（{kind}，{source['pages']} 页，{'整理稿' if ocr else '自动抽取'}）：原件 {orig_rel}，文字稿 {text_rel}。")
    if ext == ".pdf":
        n_pdf = TX.pdf_page_count(data)
        if n_pdf == 0:
            warn("提醒：原件 PDF 是 0 页（空文件或残缺），请向律师要完整的原件。")
        elif n_pdf is None:
            warn(f"提醒：没认出原件 PDF 的页数（压缩或加密的 PDF 常见），请自己核对文字稿的 {source['pages']} 页与原件一致。")
        elif n_pdf != source["pages"]:
            warn(f"提醒：原件 PDF 约 {n_pdf} 页，文字稿是 {source['pages']} 页，请核对有没有漏页或多分页。")
    emit("题名、案号、法院、日期会印在图注和页脚上，请照文书原样核对；法院文书的题名照文首原题名写。")


def cmd_status(a: Args) -> None:
    ws, meta = workspace(a.pos[0])
    facts = read_json(ws / "facts.json")
    v = facts["version"]
    recs = [r for r in facts.get("records") or () if isinstance(r, dict)]
    by_kind: dict[str, int] = {}
    for r in recs:
        by_kind[r.get("kind", "?")] = by_kind.get(r.get("kind", "?"), 0) + 1
    led = X.load_ledger(ws)
    last, rej = X.latest(led), X.rejections(led)
    pending = [r["id"] for r in recs if X.needs_review(r, rej) and X.review_state(r, last) != "已核定"]
    st, reg = registry_state(ws)
    sel = ws / "selection.json"
    sel_ver = None
    if sel.is_file():
        with contextlib.suppress(Stop):
            sel_ver = read_json(sel).get("fact_table_version")
    built = sorted(d.name for d in (ws / "版本").iterdir() if (d / "manifest.json").is_file()) if (ws / "版本").is_dir() else []
    with contextlib.suppress(Stop):
        given = sorted({f"{e.get('label')} {AUD_CN.get(e.get('audience'), e.get('audience'))}"
                        for e in load_deliveries(ws)["entries"]})
        if given:
            emit(f"已交付：{'、'.join(given)}")
    emit(f"案件 {meta['case_id']}｜对外案名“{facts.get('matter_label')}”")
    emit(f"事实表 {v.get('label')}（{'已冻结' if v.get('frozen') else '草稿'}）｜版本登记：{st}"
         + (f"（{len(reg)} 个问题）" if reg else ""))
    emit(f"材料 {len(facts.get('sources') or ())} 份｜记录 {len(recs)} 条："
         + ("、".join(f"{k} {n}" for k, n in sorted(by_kind.items())) or "无"))
    emit(f"待律师核定 {len(pending)} 条" + (f"：{', '.join(pending[:12])}{' …' if len(pending) > 12 else ''}" if pending else ""))
    if not v.get("frozen"):
        cur = X.current_sheet(led, facts)
        emit("核定单：" + ("本草稿还没出过（execution review 出单）" if cur is None else
                          f"本草稿最新的是第 {cur.get('sheet')} 号（{cur.get('at')}，单上待核定 {len(cur.get('ids') or ())} 条）；"
                          "只能核定这张单上的记录"))
    emit(f"选图清单：{'无' if not sel.is_file() else f'有（fact_table_version={sel_ver}）'}｜已出图版本：{', '.join(built) or '无'}")
    if not facts.get("sources"):
        nxt = "execution add-source 登记材料"
    elif not recs:
        nxt = "读 文字稿/ 写 facts.json 的 records（见 references/execution/02-事实表编写.md），然后 execution check"
    elif not v.get("frozen") and pending:
        nxt = "execution check 清零 → execution review 生成核定单 → 请律师核定 → execution confirm"
    elif not v.get("frozen"):
        nxt = "execution check 通过后 execution freeze --label v1（或下一个版本号）"
    elif not sel.is_file():
        nxt = "写 selection.json、intents/、geometry/（见 04-选图.md、06-排版意图与几何.md），然后 execution check"
    elif sel_ver != v.get("label"):
        nxt = f"selection.json 的 fact_table_version 应为 {v.get('label')}"
    elif v.get("label") not in built:
        nxt = "execution build"
    elif inputs_changed(ws, v.get("label")):
        nxt = ("selection.json、intents/ 或 geometry/ 在出图后改过，改动还不在图里：重新 execution build"
               "（这一版已交付过的，要另出版本）")
    else:
        nxt = "execution verify；按受众 execution package；有新材料就 execution revise 另起草稿"
    emit(f"下一步：{nxt}")


def cmd_check(a: Args) -> None:
    ws, _ = workspace(a.pos[0])
    with locked(ws):
        sections, notes = full_check(ws, for_freeze=False, views=True)
    n = print_sections(sections)
    for note in notes:
        warn(f"提醒：{note}")
    if n:
        raise Stop(f"核对未通过：共 {n} 项，逐条改好后再跑 execution check。")
    emit("核对通过。" + ("有提醒见上。" if notes else ""))


def _quote_lines(rec: dict, srcs: dict) -> list[str]:
    out = []
    for s in rec.get("sources") or ():
        src = srcs.get(s.get("doc_id"), {})
        q = str(s.get("quote", "")).replace("\n", " ")
        q = q if len(q) <= 120 else q[:118] + "……"
        out.append(f"  - 出处：{s.get('doc_id')}《{src.get('title', '?')}》第 {s.get('page')} 页：“{q}”")
    return out


def cmd_review(a: Args) -> None:
    ws, _ = workspace(a.pos[0])
    with locked(ws):
        required, waiting = write_review(ws, record=True)
        frozen = read_json(ws / "facts.json")["version"].get("frozen")
        no = X.sheet_no(X.load_ledger(ws))
    emit(f"已生成 核定单.md{'' if frozen else f'（第 {no} 号）'}：冻结前须核定 {required} 条"
         f"（已核定 {required - waiting} 条、待核定 {waiting} 条）。")
    emit("请把核定单里的问题呈给律师；只有律师明确确认后，才运行 execution confirm"
         + ("（只能核定这张单上的记录；以前各张作废）。" if not frozen else "。"))


def _rej_line(rid: str, rej: dict) -> list[str]:
    return [f"  - 律师退回过：{e.get('at')}，{e.get('by')}" + (f"（{e['note']}）" if e.get("note") else "")
            for e in rej.get(rid, ())]


def write_review(ws: Path, *, record: bool = False) -> tuple[int, int]:
    """生成 核定单.md，返回（冻结前须核定条数，待核定条数）。record=True（execution review）时把单上待核定的
    每条记一笔“呈报”（编号＋内容摘要），confirm 只认单上、之后没改过的记录。freeze 后也重写一次（不记呈报）。"""
    facts = read_json(ws / "facts.json")
    ledger = X.load_ledger(ws)
    last = X.latest(ledger)
    rej = X.rejections(ledger)
    back_map = X.rejected_contents(ledger)
    by_id = {r.get("id"): r for r in facts.get("records") or () if isinstance(r, dict)}
    srcs = {s.get("doc_id"): s for s in facts.get("sources") or ()}
    recs = [r for r in facts.get("records") or () if isinstance(r, dict)]
    v = facts["version"]
    required = [r for r in recs if X.needs_review(r, rej)]

    def restorable(r: dict) -> bool:          # 账里核定过、内容没变，只是 facts.json 的 confirmed_by_root 丢了
        return r.get("confirmed_by_root") is not True and (last.get(r.get("id")) or {}).get("digest") == X.digest(r)
    done = [r for r in required if X.review_state(r, last) == "已核定" or restorable(r)]
    no = None
    if record and not v.get("frozen"):
        # 每次出单都记一张（没有待核定的也记）：confirm 只认本草稿最新一张单上的记录
        no = X.sheet_no(ledger) + 1
        shown_now = [r for r in required if X.review_state(r, last) != "已核定" and not restorable(r)
                     and not X.rejected_match(r, back_map)]
        X.append_ledger(ws, ledger, [X.sheet_entry(no, facts, [r["id"] for r in shown_now])]
                        + [X.entry(r, "execution review", "核定单", action=X.PRESENT, sheet=no) for r in shown_now])
    lines = [f"# 核定单{f'（第 {no} 号）' if no else ''}：{facts.get('matter_label')}",
             "",
             f"事实表 {v.get('label')}（{'已冻结' if v.get('frozen') else '草稿'}），生成于 {now()}。",
             "",
             "请承办律师逐类或逐条确认。确认的方式是在对话里告诉助手“第几类全部确认”或“某几条确认、某条改成……”；"
             "助手只在你明确确认后运行 execution confirm 记账。记录核定后若再被改动，核定自动失效，需要重新确认。",
             ""]
    if no:
        lines += [f"这是本草稿的第 {no} 号核定单，以前各张作废：助手只能核定本单上列出、出单后没改过的记录。"
                  "出单后律师又退回或收回退回的，要重新出单再确认。", ""]
    lines.append(f"冻结前须核定 {len(required)} 条，已核定 {len(done)} 条，待核定 {len(required) - len(done)} 条。")
    lines.append("")
    shown: set[str] = set()
    for flag, title in X.CATEGORY:
        group = [r for r in required if flag in (r.get("flags") or ())]
        if not group:
            continue
        lines.append(f"## {title}（{len(group)} 条）")
        lines.append("")
        for r in group:
            if r["id"] in shown:
                lines.append(f"- **{r['id']}** 见上")
                continue
            shown.add(r["id"])
            lines.extend(_review_item(r, last, rej, srcs, by_id, back_map))
        lines.append("")
    rest = [r for r in required if r["id"] not in shown]
    if rest:
        lines.append(f"## 推断，或律师退回后改写的记录（{len(rest)} 条）")
        lines.append("")
        for r in rest:
            lines.extend(_review_item(r, last, rej, srcs, by_id, back_map))
        lines.append("")
    court = [r for r in recs if "court_obtained" not in (r.get("flags") or ())
             and (r.get("verification_basis") == "法院调取、律师留档"
                  or any(srcs.get(s.get("doc_id"), {}).get("court_obtained") for s in r.get("sources") or ()))]
    xkeys = [r for r in recs if str(r.get("stage_key") or "").startswith("x-")
             or str((r.get("detail") or {}).get("stage_key") or "").startswith("x-")]
    info = [("有争议的记录", [r for r in recs if r.get("fact_status") == "disputed"]),
            ("缺口（底稿没有、需要补的）", [r for r in recs if r.get("kind") == "gap"]),
            ("因来源或依据按法院调取材料保密的记录（对外版只显示固定说明）", court),
            ("用了补充阶段键（x- 开头，正式主线没有的阶段）的记录", xkeys)]
    for title, group in info:
        if group:
            lines.append(f"## 供参考：{title}（{len(group)} 条）")
            lines.append("")
            for r in group:
                lines.append(f"- **{r['id']}** {r.get('label')}")
                if group is xkeys:
                    sk = r.get("stage_key") or (r.get("detail") or {}).get("stage_key")
                    lines.append(f"  - 阶段键 {sk}；理由：{r.get('confirm_note') or '（confirm_note 里没写理由，请补）'}")
            lines.append("")
    gone = [rid for rid in rej if rid not in by_id]
    if gone:
        lines.append(f"## 律师退回后已删除的记录（{len(gone)} 条）")
        lines.append("")
        for rid in gone:
            lines.extend(f"- **{rid}** 退回于 {e.get('at')}，{e.get('by')}" + (f"（{e['note']}）" if e.get("note") else "")
                         for e in rej[rid][-1:])
        lines.append("如果按律师意见改写成了新编号的记录，呈报时请一并说明。")
        lines.append("")
    vocab = facts.get("vocab") or {}
    for key, title in (("event_actions", "事件动作"), ("relation_verbs", "关系用词")):
        added = [w for w in dict.fromkeys(vocab.get(key) or ()) if w not in set(INITIAL_VOCAB[key])]
        if added:
            lines.append(f"## 供参考：新增的{title}（{len(added)} 个）")
            lines.append("")
            lines.append("、".join(added))
            lines.append("")
    stale = "" if not v.get("frozen") else "（本版已冻结；这份核定单是冻结后重写的存档，不能据以核定）"
    lines[2] = lines[2] + stale
    put(ws / "核定单.md", "\n".join(lines).rstrip() + "\n")
    return len(required), len(required) - len(done)


def _review_item(r: dict, last: dict, rej: dict, srcs: dict, by_id: dict, back_map: dict) -> list[str]:
    st = X.review_state(r, last)
    if r.get("confirmed_by_root") is not True and (last.get(r.get("id")) or {}).get("digest") == X.digest(r):
        st = "已核定（facts.json 里的标记丢了，confirm --ids 补回即可，不用再呈律师）"
    back = X.rejected_match(r, back_map)
    if back:
        st = f"与律师退回的 {back} 内容相同，须按律师意见改写"
    out = [f"- **{r['id']}** {r.get('label')}　〔{st}〕"]
    out.append(f"  - 标记：{'、'.join(r.get('flags') or ()) or '无'}；类型 {r.get('record_type')}，状态 {r.get('fact_status')}")
    bits = []
    if r.get("short_label"):
        bits.append(f"简称“{r['short_label']}”")
    if X.real_names(r):
        bits.append("原名" + "、".join(f"“{n}”" for n in X.real_names(r)))
    det = r.get("detail") if isinstance(r.get("detail"), dict) else {}
    if det:
        txt = json.dumps(det, ensure_ascii=False, separators=(",", ":"))
        bits.append(txt if len(txt) <= 300 else txt[:298] + "……")
    if bits:
        out.append("  - 内容：" + "；".join(bits))
    if r.get("confirm_note"):
        out.append(f"  - 说明：{r['confirm_note']}")
    prem = [x for x in r.get("context_refs") or () if isinstance(x, str)]
    if prem:
        head = "推断前提" if r.get("record_type") == "inference" else "依据记录"
        out.append(f"  - {head}：" + "；".join(f"{x} {by_id.get(x, {}).get('label', '（不存在）')}" for x in prem))
    out.extend(_rej_line(r["id"], rej))
    out.extend(_quote_lines(r, srcs))
    return out


def cmd_confirm(a: Args) -> None:
    ws, _ = workspace(a.pos[0])
    modes = [m for m in ("--ids", "--all", "--reject", "--drop", "--unreject") if a.get(m)]
    require(len(modes) == 1, "--ids、--all、--reject、--drop、--unreject 只能选一个。", 2)
    require(not (a.get("--drop") or a.get("--unreject")) or a.get("--note"),
            "--drop、--unreject 要用 --note 记下律师的原话（同意删掉、原样保留）。", 2)
    require("--except" not in a or a.get("--all"), "--except 只能和 --all 一起用（律师退回的几条不核定）。", 2)
    by = a.get("--by") or "承办律师"
    require(0 < len(by) <= 40 and not re.search(r"[\x00-\x1f]", by), "--by 写核定人称呼，40 字以内。", 2)
    note = a.get("--note")
    require(note is None or (0 < len(note) <= 400 and not re.search(r"[\x00-\x1f]", note)),
            "--note 写律师的原话或授权依据，400 字以内。", 2)
    from lv4.model import name_confirmation_key
    with locked(ws):
        fp = ws / "facts.json"
        facts = read_json(fp)
        require(not facts["version"].get("frozen"), "现行事实表已冻结，核定要在草稿上做。先 execution revise。")
        ledger = X.load_ledger(ws)
        last, rej = X.latest(ledger), X.rejections(ledger)
        back_map, pres = X.rejected_contents(ledger), X.presented(ledger, facts)
        cur = X.current_sheet(ledger, facts)
        recs = {r.get("id"): r for r in facts.get("records") or () if isinstance(r, dict)}
        if cur is None:
            off_why = "这份草稿还没出过核定单（最新的核定单是上一份草稿的，或者还没 review 过）"
        else:
            off_why = (f"不在第 {cur['sheet']} 号核定单（本草稿最新的一张）上，或出单后又改过、被退回或收回退回过"
                       "（律师在这张单上没看到现在这一版）")

        def ids_of(opt: str) -> list[str]:
            ids = [x.strip() for x in (a.get(opt) or "").split(",") if x.strip()]
            missing = [x for x in ids if x not in recs]
            require(not missing, f"{opt} 里有不存在的记录：{'、'.join(missing)}", 2)
            return list(dict.fromkeys(ids))

        def on_sheet(r: dict) -> bool:
            """律师看到的就是这一版：本草稿最新一张核定单上有它，出单后没改过、没被退回或收回退回。"""
            e = pres.get(r.get("id"))
            return bool(e) and e.get("digest") == X.digest(r)

        def restorable(r: dict) -> bool:
            """账里核定过这一版内容（之后没被退回），只是 facts.json 的 confirmed_by_root 丢了：补回，不另记账。"""
            return r.get("confirmed_by_root") is not True and (last.get(r.get("id")) or {}).get("digest") == X.digest(r)

        def reject_entries(ids: list[str], method: str) -> list[dict]:
            out = [X.entry(recs[x], by, method, note, X.REJECT) for x in ids
                   if X.rejected_match(recs[x], back_map) != x]           # 同样内容已退回过的不重复记
            for x in ids:
                recs[x].pop("confirmed_by_root", None)                  # 退回即撤销此前的核定
            return out

        if a.get("--drop") or a.get("--unreject"):
            opt = "--drop" if a.get("--drop") else "--unreject"
            ids = [x.strip() for x in a[opt].split(",") if x.strip()]
            pending = X.open_rejections(ledger)
            bad = [x for x in ids if x not in pending]
            require(ids and not bad, f"{'、'.join(bad) or '（空）'} 不是律师退回、还没处理的记录（{opt} 只用于律师退回过的编号）。", 2)
            if opt == "--drop":
                entries = [{"id": x, "at": now(), "by": by, "method": "drop", "action": X.DROP, "note": note} for x in ids]
                still = [x for x in ids if x in recs]
                X.append_ledger(ws, ledger, entries)
                emit(f"已记录 {by} 同意删除 {len(ids)} 条：{'、'.join(ids)}。"
                     + (f"{'、'.join(still)} 还在事实表里，记得删掉。" if still else ""))
            else:
                missing = [x for x in ids if x not in recs]
                require(not missing, f"{'、'.join(missing)} 不在事实表里，没法收回退回。", 2)
                entries = [X.entry(recs[x], by, "unreject", note, X.UNREJECT) for x in ids]
                X.append_ledger(ws, ledger, entries)
                emit(f"已记录 {by} 收回退回 {len(ids)} 条：{'、'.join(ids)}。这些记录仍要呈律师核定：execution review → 律师确认 → confirm。")
            return
        if a.get("--reject"):
            ids = ids_of("--reject")
            require(ids, "--reject 后面写律师退回的记录编号。", 2)
            entries = reject_entries(ids, "reject")
            put(fp, dumps(facts))
            X.append_ledger(ws, ledger, entries)
            emit(f"已记录 {by} 退回 {len(ids)} 条：{'、'.join(ids)}。按律师意见改写后，重新 execution review 呈律师确认；"
                 "内容不改不能核定。")
            return
        unchanged: list[str] = []
        stale: list[str] = []
        rejected_now: list[dict] = []
        restored: list[dict] = []
        if a.get("--all"):
            skip = ids_of("--except")
            pool = [r for r in recs.values() if X.needs_review(r, rej) and X.review_state(r, last) != "已核定"
                    and r.get("id") not in skip]
            targets = []
            for r in pool:
                if restorable(r):
                    restored.append(r)
                elif X.rejected_match(r, back_map):
                    unchanged.append(r.get("id"))
                elif not on_sheet(r):
                    stale.append(r.get("id"))
                else:
                    targets.append(r)
            rejected_now = reject_entries(skip, "all（除外即退回）")
            already = sum(1 for r in recs.values() if X.needs_review(r, rej) and X.review_state(r, last) == "已核定")
            method = "all" + (f"（除 {'、'.join(skip)}）" if skip else "") + (f"｜第 {cur['sheet']} 号核定单" if cur else "")
        else:
            ids = ids_of("--ids")
            require(ids, "--ids 后面写律师确认的记录编号。", 2)
            done = [x for x in ids if X.review_state(recs[x], last) == "已核定"]
            restored = [recs[x] for x in ids if x not in done and restorable(recs[x])]
            rest = [x for x in ids if x not in done and not restorable(recs[x])]
            back = [f"{x}（与退回的 {X.rejected_match(recs[x], back_map)} 相同）" for x in rest
                    if X.rejected_match(recs[x], back_map)]
            require(not back, f"{'、'.join(back)}：律师退回过的内容，没有实质改写，不能核定。按律师意见改写，"
                              "重新 execution review 呈律师，律师明确认可改后的写法才能 confirm。")
            off = [x for x in rest if not on_sheet(recs[x])]
            require(not off, f"{'、'.join(off)} {off_why}。先 execution review 重出核定单，呈律师确认后再 confirm。")
            targets = [recs[x] for x in rest]
            already = len(done)
            method = "ids" + (f"｜第 {cur['sheet']} 号核定单" if cur else "")
            if not targets and not restored:
                emit(f"{'、'.join(done)} 都已核定、之后没改动，不用再核定。")
                return
        if not targets and not rejected_now and not restored:
            msg = "没有可以核定的记录。"
            if stale:
                msg += f"{'、'.join(stale)} {off_why}：先 execution review 重出核定单，呈律师确认。"
            if unchanged:
                msg += f"{'、'.join(unchanged)} 是律师退回过、没有实质改写的内容。"
            raise Stop(msg)
        for r in restored:
            r["confirmed_by_root"] = True
        srcs = {s.get("doc_id"): s for s in facts.get("sources") or ()}
        entries = []
        for r in targets:
            flags = set(r.get("flags") or ())
            cnote = r.get("confirm_note") or ""
            keys = []
            if "privacy_minimized" in flags and r.get("kind") == "party":
                keys.append(name_confirmation_key(r, srcs, "label"))
            if "short_form" in flags and r.get("short_label"):
                keys.append(name_confirmation_key(r, srcs, "short_label"))
            for k in keys:
                if k not in cnote:
                    cnote = f"{cnote}；{k}" if cnote else k
            if cnote:
                r["confirm_note"] = cnote
            r["confirmed_by_root"] = True
            entries.append(X.entry(r, by, method, note))
        put(fp, dumps(facts))
        X.append_ledger(ws, ledger, rejected_now + entries)
    if entries:
        emit(f"已记录 {by} 的核定 {len(entries)} 条：{'、'.join(e['id'] for e in entries[:20])}{' …' if len(entries) > 20 else ''}。")
    if restored:
        emit(f"补回 {len(restored)} 条的核定标记（核定账里早已核定这一版内容）：{'、'.join(r['id'] for r in restored)}。")
    if rejected_now:
        emit(f"已记录律师退回 {len(rejected_now)} 条：{'、'.join(e['id'] for e in rejected_now)}（改写后要重新 review 呈律师确认）。")
    if unchanged:
        warn(f"注意：{'、'.join(unchanged)} 是律师退回过、没有实质改写的内容，这次没有核定。")
    if stale:
        warn(f"注意：{'、'.join(stale)} {off_why}，这次没有核定（先 execution review 重出核定单，呈律师确认）。"
             "没核定的记录挡着冻结。")
    if already:
        emit(f"另有 {already} 条早先已核定、之后没改动，不重复记账。")


def cmd_freeze(a: Args) -> None:
    ws, _ = workspace(a.pos[0])
    label = a["--label"]
    require(re.fullmatch(r"v\d+(\.\d+){0,2}", label), "版本号写成 v1、v1.1 这样。", 2)
    as_of = a.get("--as-of") or today()
    from lv4 import registry as LR
    from lv4.errors import LV4Error
    with locked(ws):
        fp = ws / "facts.json"
        changes = list(a.get("--change") or ())
        if LR._pending(fp).exists():
            # 上次冻结中途断了（断电、被中止）：引擎按同一版本号续做，不能先跑核对（登记处于未完成状态）
            emit(f"发现上次没做完的冻结，按版本号 {label} 续做（版本号必须和上次一样）。")
            try:
                LR.freeze(fp, label, as_of, changes=changes, case_root=ws)
            except LV4Error as exc:
                raise Stop(f"续做冻结未完成：{exc.message}", 3, list(exc.problems)) from None
        else:
            facts = read_json(fp)
            require(not facts["version"].get("frozen"),
                    f"现行事实表已是冻结版 {facts['version'].get('label')}。冻结件不可原地改；要改内容先 execution revise。")
            if (ws / "selection.json").is_file():
                read_json(ws / "selection.json")   # 坏了就在冻结前停下（冻结后还要同步它的版本号）
            sections, _ = full_check(ws, for_freeze=True, views=False)
            if print_sections(sections):
                raise Stop("冻结前核对未通过，未冻结。")
            try:
                LR.freeze(fp, label, as_of, based_on=facts["version"].get("based_on"), changes=changes, case_root=ws)
            except LV4Error as exc:
                raise Stop(f"冻结未完成：{exc.message}", 3, list(exc.problems)) from None
        sp = ws / "selection.json"
        if sp.is_file():
            sel = read_json(sp)
            if isinstance(sel, dict) and sel.get("fact_table_version") != label:
                sel["fact_table_version"] = label
                put(sp, dumps(sel))
        if (ws / "核定单.md").is_file():
            write_review(ws)                # 不留过期的核定单（冻结前的“待核定”说法）
        as_of = read_json(fp)["version"].get("as_of")
    emit(f"已冻结为 {label}：冻结件 facts.{label}.json（只读）已登记到 版本登记.json。事实截至日 {as_of}"
         "（记在事实表 version.as_of 和版本登记的 frozen_on 一栏，不会自动印在图上；图上的“截至”在排版意图里指定）。")
    if (ws / "selection.json").is_file():
        vp, _ = dry_views(ws, read_json(ws / "facts.json"))
        if vp:
            warn(f"提醒：按现在的选图试排有 {len(vp)} 项问题（不挡冻结；改选图、意图、几何即可。若问题出在事实表上，"
                 "冻结件不能改，要另出版本）：")
            for ln in vp[:20]:
                warn(f"  - {ln}")
    emit("下一步：确认 selection.json、intents/、geometry/ 都对应这一版，execution check 通过后 execution build。")


def cmd_revise(a: Args) -> None:
    ws, _ = workspace(a.pos[0])
    from lv4 import registry as LR
    with locked(ws):
        fp = ws / "facts.json"
        facts = read_json(fp)
        v = facts["version"]
        require(v.get("frozen"), "现行事实表还是草稿，直接改即可，不用 revise。")
        st, probs = LR.check(fp)
        if st != "ok":
            archive = ws / f"facts.{v.get('label')}.json"
            ast, _ = LR.check(archive) if archive.is_file() and not archive.is_symlink() else ("missing", [])
            if ast != "ok":
                raise Stop("版本登记有问题，先处理：", 3, probs or [st])
            warn(f"注意：facts.json 在冻结为 {v.get('label')} 之后被原地改过。冻结件 {archive.name} 完好；"
                 "现在把改过的内容转成新草稿，改动的记录要重新核定。")
        reg, _ = LR.load_registry(LR.registry_path(fp))
        labels = {e.get("label") for e in (reg or {}).get("entries", ())}
        n = len(labels) + 1
        while f"draft-{n}" in labels:
            n += 1
        facts["version"] = {"label": f"draft-{n}", "as_of": today(), "frozen": False, "freeze_sha256": None,
                            "based_on": f"{v.get('label')}（freeze_sha256 {v.get('freeze_sha256')}）"}
        put(fp, dumps(facts))
        sp = ws / "selection.json"
        if sp.is_file():
            sel = read_json(sp)
            if isinstance(sel, dict):
                sel["fact_table_version"] = f"draft-{n}"
                put(sp, dumps(sel))
    emit(f"已从 {v.get('label')} 另起草稿 draft-{n}（冻结件不动）。改完后照常 check → review → confirm → freeze 新版本号。")


def cmd_build(a: Args) -> None:
    ws, _ = workspace(a.pos[0])
    auds = list(dict.fromkeys(a.get("--audience") or ()))
    require(all(x in AUDS for x in auds), "--audience 只能是 judge、client、board。", 2)
    with locked(ws):
        fp = ws / "facts.json"
        facts = read_json(fp)
        v = facts["version"]
        require(v.get("frozen"), "现行事实表是草稿，先 execution freeze 再出图。")
        st, reg = registry_state(ws)
        if st != "ok":
            raise Stop("版本登记与事实表不符，不能出图：", 3, reg or [st])
        problems = (X.material_problems(ws, facts) + X.extra_problems(facts)
                    + X.ledger_problems(facts, X.load_ledger(ws), for_freeze=True))
        if problems:
            raise Stop("事实表有未处理的问题，不能出图：", 3, problems)
        sel = read_json(ws / "selection.json")
        require(isinstance(sel, dict) and sel.get("fact_table_version") == v["label"],
                f"selection.json 的 fact_table_version 应为 {v['label']}。")
        given = sorted({e.get("audience") for e in load_deliveries(ws)["entries"] if e.get("label") == v["label"]})
        require(not given, f"{v['label']} 已经打过交付包（{'、'.join(AUD_CN.get(x, str(x)) for x in given)}），不能用同一版本号"
                           "重出图，免得两份不同的图都叫这一版。要改排版或补格式就另出版本：execution revise → "
                           "execution freeze --label <新版本号> → execution build。")
        if not auds or "board" in auds:
            cov = X.board_coverage_problems(facts, sel)
            if cov:
                raise Stop("律师作战板没覆盖下列内部记录，不能出图：", 3, cov + [X.BOARD_HOW])
        out = ensure_subdir(ws, "版本") / v["label"]
        if auds and (out / "manifest.json").is_file():
            have = {it.get("audience") for it in read_json(out / "manifest.json").get("artifacts", ())
                    if isinstance(it, dict)}
            lost = sorted(have - set(auds) - {None}, key=AUDS.index)
            require(not lost, f"版本/{v['label']}/ 里已有{'、'.join(AUD_CN[x] for x in lost)}的图，这次只出 "
                              f"{'、'.join(AUD_CN[x] for x in auds)} 会把它们整个冲掉（引擎按这次的受众重写整个版本目录）。"
                              "要么不写 --audience 三版一起出，要么把已有的受众也写上。", 2)
        ensure_subdir(ws, "intents")
        ensure_subdir(ws, "geometry")
        left = settle_inputs(ws, v["label"])        # 上次出图中断留下的交接先收尾（恢复原存档或确认新存档）
        if left:
            raise Stop("上次出图的输入存档交接没有完成，已停止（原存档未删除）：", 3, left)
        snap = snapshot_inputs(ws, v["label"])      # 引擎用快照出图：存档就是出图时的输入
        try:   # 先把快照交接成 出图输入/<版本号>/（旧存档改名保留）；交接失败就原样恢复，不出图
            inp = handover_inputs(ws, v["label"], snap)
        finally:
            rmtree_quiet(snap)
        ok = False
        try:
            argv = ["build", "--facts", str(fp), "--selection", str(inp / "selection.json"),
                    "--intents-dir", str(inp / "intents"), "--geometry-dir", str(inp / "geometry"),
                    "--case-root", str(ws), "--style-map", STYLE_MAP, "--gap-mode", "auto", "--double-run", "--out", str(out)]
            for x in auds:
                argv += ["--audience", x]
            if a.get("--pdf"):
                argv.append("--pdf")
            if a.get("--png"):
                argv.append("--png")
            if "--chrome" in a:
                argv += ["--chrome", str(abspath(a["--chrome"]))]
            rc, out_txt, err_txt = engine(argv, quiet=True)
            for ln in out_txt.splitlines():
                emit(plugin_wording(ln))
            for ln in err_txt.splitlines():
                warn(plugin_wording(ln))
            require(rc == 0, "出图未通过（原因见上，未写任何产物）。")
            ok = True
        finally:   # 出图成功才确认新存档、删旧存档；失败（含引擎原子交换失败）则把原存档换回
            for msg in finish_inputs(ws, v["label"], ok):
                warn(msg)
        kinds: dict[str, dict[str, int]] = {}
        for it in read_json(out / "manifest.json").get("artifacts", ()):
            if isinstance(it, dict) and it.get("audience") in AUDS:
                k = str(it.get("kind") or Path(str(it.get("path"))).suffix.lstrip("."))
                kinds.setdefault(it["audience"], {})[k] = kinds.setdefault(it["audience"], {}).get(k, 0) + 1
        for aud in AUDS:
            if aud in kinds:
                emit(f"  {AUD_CN[aud]}：" + "、".join(f"{k}×{n}" if n > 1 else k for k, n in sorted(kinds[aud].items())))
        if a.get("--pdf") and "board" in kinds and "pdf" not in kinds["board"]:
            emit("  （律师作战板是交互 HTML，不出 PDF；--pdf 只对法官版、客户版。）")
        if auds and set(auds) != set(AUDS):
            warn(f"提醒：这次只出了{'、'.join(AUD_CN[x] for x in auds)}。打过交付包的版本不能再重出图，"
                 "要交的受众请在打包前一次出齐（不写 --audience 就是三版一起出）。")
    emit(f"已出图：版本/{v['label']}/（{'、'.join(AUD_CN[x] for x in (auds or AUDS))}）。都是审阅稿，外发前须律师审阅。"
         f"出图用的选图、意图、几何已存档到 {INPUTS}/{v['label']}/（日后可完整复核这一版）。")
    emit("交付请用 execution package 按受众出交付文件夹；不要整个工作区或整个版本目录外发。")


INPUTS = "出图输入"
INPUT_INDEX = "存档索引.json"
DELIVERIES = "交付记录.json"
DELIVERIES_SCHEMA = "litviz.deliveries/v1"


def _input_files(ws: Path) -> list[str]:
    rels = ["selection.json"]
    for d in ("intents", "geometry"):
        if (ws / d).is_dir():
            rels += [f"{d}/{p.name}" for p in sorted((ws / d).glob("*.json"))]
    return rels


def snapshot_inputs(ws: Path, label: str) -> Path:
    """出图前把 selection.json、intents/、geometry/ 原样拷进 出图输入/ 下的临时目录（只读，带 sha256 索引）。
    引擎就用这份快照出图，出图成功后发布成 出图输入/<版本号>/——存档和产物一定对得上。"""
    root = ensure_subdir(ws, INPUTS)
    tmp = Path(tempfile.mkdtemp(prefix=f".{label}-", dir=root))
    try:
        files: dict[str, str] = {}
        for d in ("intents", "geometry"):
            (tmp / d).mkdir(mode=0o700)
        for rel in _input_files(ws):
            src = ws / rel
            require(not src.is_symlink() and src.is_file(), f"{rel} 是链接或不是普通文件，不能出图。")
            data = src.read_bytes()
            xwrite(tmp / rel, data)
            os.chmod(tmp / rel, 0o444)
            files[rel] = sha_bytes(data)
        xwrite(tmp / INPUT_INDEX, dumps({"label": label, "at": now(), "files": files}).encode("utf-8"))
        os.chmod(tmp / INPUT_INDEX, 0o444)
    except BaseException:
        rmtree_quiet(tmp)
        raise
    return tmp


def _handover_marker(ws: Path, label: str) -> Path:
    return ws / INPUTS / f".{label}.handover.json"


def _manifest_sha(ws: Path, label: str) -> str | None:
    m = ws / "版本" / label / "manifest.json"
    return sha_file(m) if m.is_file() and not m.is_symlink() else None


def handover_inputs(ws: Path, label: str, snap: Path) -> Path:
    """出图前把快照交接成 出图输入/<版本号>/：先落交接记录，旧存档改名为 .<版本号>-old-* 保留（不删），
    再把快照改名过去。任一步失败都按交接记录原样恢复，不出图；恢复不了也不删旧存档，下次命令自动再恢复。"""
    root = ws / INPUTS
    final = root / label
    mk = _handover_marker(ws, label)
    st = {"label": label, "stage": "pending", "old": None, "out_before": _manifest_sha(ws, label), "at": now()}
    if final.exists() or final.is_symlink():
        require(final.is_dir() and not final.is_symlink(), f"{INPUTS}/{label} 不是普通目录。")
        st["old"] = f".{label}-old-{secrets.token_hex(4)}"
    put(mk, dumps(st))
    try:
        if st["old"]:
            os.rename(final, root / st["old"])
        os.rename(snap, final)
    except OSError as exc:
        left = settle_inputs(ws, label)
        raise Stop(f"出图输入交接失败（{type(exc).__name__}：{INPUTS}/{label} 可能被占用），没有出图，版本/{label}/ 未改动；"
                   + ("原存档已原样恢复。" if not left else "原存档没能放回原处，已保留未删："), 3, left) from None
    return final


def finish_inputs(ws: Path, label: str, ok: bool) -> list[str]:
    """出图结束后收尾：成功先记为 commit 再删旧存档；失败按交接记录恢复原存档。不抛异常，返回要提示的问题。"""
    try:
        if ok:
            st = read_json(_handover_marker(ws, label))
            st["stage"] = "commit"
            put(_handover_marker(ws, label), dumps(st))
        return settle_inputs(ws, label)
    except Exception as exc:  # noqa: BLE001  收尾出错不能盖掉出图本身的结果；交接记录还在，下次命令再收尾
        return [f"出图输入交接收尾出错（{exc}）；{INPUTS}/ 下的存档都未删除，下次 execution build/package 会自动收尾。"]


def _restore_inputs(root: Path, final: Path, old: Path | None, label: str) -> list[str]:
    """把交接前的原存档换回 出图输入/<版本号>/。只改名、不删原存档；换不回就保留原存档并说明位置。"""
    if old is None or not os.path.lexists(old):
        if old is not None:   # 旧存档没被改走（第一次改名就失败）或已换回
            return [] if final.is_dir() else [f"{INPUTS}/{label}/ 和原存档 {INPUTS}/{old.name}/ 都不在，请检查 {INPUTS}/。"]
        if os.path.lexists(final):   # 交接前没有存档：撤掉这次未完成出图的新存档
            aside = root / f".{label}-new-{secrets.token_hex(4)}"
            try:
                os.rename(final, aside)
            except OSError as exc:
                return [f"{INPUTS}/{label}/ 是这次未完成出图的输入，被占用撤不掉（{exc}）；关闭占用后重新运行 execution build/package 会自动撤掉。"]
            rmtree_quiet(aside)
        return []
    if os.path.lexists(final):   # 新存档已就位：先改名挪开，再把原存档改回
        aside = root / f".{label}-new-{secrets.token_hex(4)}"
        try:
            os.rename(final, aside)
        except OSError as exc:
            return [f"原存档保留在 {INPUTS}/{old.name}/；{INPUTS}/{label}/ 被占用换不回（{exc}）。"
                    "关闭占用后重新运行 execution build/package 会自动换回。"]
        rmtree_quiet(aside)
    try:
        os.rename(old, final)
    except OSError as exc:
        return [f"原存档保留在 {INPUTS}/{old.name}/，没能改回 {INPUTS}/{label}/（{exc}）。"
                "关闭占用后重新运行 execution build/package 会自动改回。"]
    return []


def settle_inputs(ws: Path, label: str) -> list[str]:
    """按交接记录收尾（须持工作区锁）：已确认出图（commit，或版本清单已变成新出图）就留新存档、删旧存档；
    否则把原存档换回。返回未能收尾的问题；空表示存档与 版本/<版本号>/ 对得上。"""
    root = ws / INPUTS
    final = root / label
    mk = _handover_marker(ws, label)
    if not os.path.lexists(mk):
        return []
    st = read_json(mk)
    oldn = st.get("old") if isinstance(st, dict) else None
    require(isinstance(st, dict) and st.get("label") == label
            and (oldn is None or re.fullmatch(rf"\.{re.escape(label)}-old-[0-9a-f]{{8}}", str(oldn))),
            f"{INPUTS}/{mk.name} 格式不对，已停止（{INPUTS}/ 下的存档都未动）。")
    old = root / oldn if oldn else None
    if st.get("stage") == "commit" or _manifest_sha(ws, label) != st.get("out_before"):
        if not final.is_dir() or final.is_symlink():
            return [f"版本/{label}/ 已是新出图，但 {INPUTS}/{label}/ 不在"
                    + (f"（交接前的输入保留在 {INPUTS}/{old.name}/）" if old and old.is_dir() else "")
                    + "；这一版要重新 execution build 后才能交付。"]
        if old is not None:
            rmtree_quiet(old)
            if os.path.lexists(old):
                warn(f"旧存档 {INPUTS}/{old.name}/ 已不再使用，但没删掉，可手动删除。")
    else:
        left = _restore_inputs(root, final, old, label)
        if left:
            return left
    with contextlib.suppress(OSError):
        mk.unlink()
    return [f"{INPUTS}/{mk.name} 删不掉，请关闭占用后重试。"] if os.path.lexists(mk) else []


def pending_inputs(ws: Path, label: str) -> list[str]:
    """只读检查：这一版的出图输入交接是否还没收尾（含旧版插件中断后只剩 .<版本号>-old-* 的情形）。"""
    root = ws / INPUTS
    mk = _handover_marker(ws, label)
    if os.path.lexists(mk):
        return [f"{INPUTS}/{mk.name} 还在：上次出图的输入交接没有收尾（或正有出图在进行）。"
                "execution package / build 会先自动收尾。"]
    if not os.path.lexists(root / label) and root.is_dir() \
            and any(p.is_dir() for p in root.glob(f".{label}-old-*")):
        return [f"{INPUTS}/{label}/ 不在，只剩 {INPUTS}/.{label}-old-*（早先一次出图的输入交接中断，未删）；"
                "这一版要重新 execution build 后才能交付。"]
    return []


def inputs_changed(ws: Path, label: str) -> bool:
    """现在的 selection.json、intents/、geometry/ 与这一版出图时的存档不一样（改动不在产物里）。"""
    try:
        arch = archived_inputs(ws, label)
    except Stop:
        return False
    if arch is None:
        return False
    idx = read_json(arch / INPUT_INDEX).get("files") or {}
    live = {}
    for rel in _input_files(ws):
        q = ws / rel
        if q.is_file() and not q.is_symlink():
            live[rel] = sha_file(q)
    return live != idx


def load_deliveries(ws: Path) -> dict:
    p = ws / DELIVERIES
    if not p.exists():
        return {"schema": DELIVERIES_SCHEMA, "entries": []}
    d = read_json(p)
    require(isinstance(d, dict) and d.get("schema") == DELIVERIES_SCHEMA and isinstance(d.get("entries"), list),
            f"{DELIVERIES} 格式不对。")
    return d


def archived_inputs(ws: Path, label: str) -> Path | None:
    """出图输入存档（核过 sha256）；没有存档返回 None，被改过就停。"""
    d = ws / INPUTS / label
    if not d.is_dir() or d.is_symlink():
        return None
    idx = read_json(d / INPUT_INDEX)
    files = idx.get("files") if isinstance(idx, dict) else None
    require(isinstance(files, dict) and "selection.json" in files, f"{INPUTS}/{label}/{INPUT_INDEX} 格式不对。")
    bad = []
    for rel, want in files.items():
        p = d / rel
        if p.is_symlink() or not p.is_file() or sha_file(p) != want:
            bad.append(rel)
    extra = {q.relative_to(d).as_posix() for q in d.rglob("*") if q.is_file() and q.name != ".DS_Store"} \
        - set(files) - {INPUT_INDEX}
    require(not bad and not extra, f"{INPUTS}/{label}/ 的存档被改过，不能用来复核：", details=sorted(bad) + sorted(extra))
    return d


def _label_dir(ws: Path, facts: dict, label: str | None) -> tuple[str, Path]:
    lab = label or facts["version"]["label"]
    require(re.fullmatch(r"v\d+(\.\d+){0,2}", str(lab)), f"版本号 {lab} 不对（现行事实表还是草稿时请写 --label）。", 2)
    out = ws / "版本" / lab
    require(not out.is_symlink() and (out / "manifest.json").is_file(), f"版本/{lab} 还没有出图。")
    return lab, out


def frozen_facts(ws: Path, lab: str, man: dict) -> dict:
    """这一版的冻结件 facts.<版本>.json：核过版本登记里的摘要，也核过它就是这一版出图用的事实表。"""
    from lv4 import registry as LR
    p = ws / f"facts.{lab}.json"
    require(p.is_file() and not p.is_symlink(), f"找不到冻结件 facts.{lab}.json，不能交付这一版。")
    got = sha_file(p)
    reg, _ = LR.load_registry(LR.registry_path(ws / "facts.json"))
    ent = next((e for e in (reg or {}).get("entries", ()) if isinstance(e, dict) and e.get("label") == lab), None)
    require(ent is not None and ent.get("file_sha256") == got,
            f"冻结件 facts.{lab}.json 与版本登记对不上（被改过或没登记），不能交付这一版。")
    want = ((man.get("inputs") or {}).get("facts") or {}).get("sha256")
    require(want == got, f"版本/{lab}/ 出图用的事实表与冻结件 facts.{lab}.json 不是同一份，不能交付这一版。")
    data = read_json(p)
    require(isinstance(data, dict) and (data.get("version") or {}).get("label") == lab
            and (data.get("version") or {}).get("frozen"), f"facts.{lab}.json 不是 {lab} 的冻结件，不能交付这一版。")
    return data


def cmd_verify(a: Args) -> None:
    ws, _ = workspace(a.pos[0])
    facts = read_json(ws / "facts.json")
    lab, out = _label_dir(ws, facts, a.get("--label"))
    current = bool(facts["version"].get("frozen")) and lab == facts["version"]["label"]
    frozen = ws / "facts.json" if current else ws / f"facts.{lab}.json"
    left = pending_inputs(ws, lab)
    require(not left, f"版本/{lab} 的出图输入存档交接没有完成，现在复核不可靠：", details=left)
    inp = archived_inputs(ws, lab)
    if inp is not None and frozen.is_file():
        # 用这一版出图时存档的选图、意图、几何重出图逐字节比对（之后改了 intents/ 也不影响复核这一版）
        argv = ["verify", "--out", str(out), "--facts", str(frozen), "--selection", str(inp / "selection.json"),
                "--intents-dir", str(inp / "intents"), "--geometry-dir", str(inp / "geometry"), "--case-root", str(ws)]
        full = True
    elif current:
        argv = ["verify", "--out", str(out), "--facts", str(frozen), "--selection", str(ws / "selection.json"),
                "--intents-dir", str(ws / "intents"), "--geometry-dir", str(ws / "geometry"), "--case-root", str(ws)]
        full = True
    else:
        argv = ["verify", "--out", str(out)] + (["--facts", str(frozen)] if frozen.is_file() else [])
        full = False
    rc, out_txt, err_txt = engine(argv, quiet=True)
    for ln in out_txt.splitlines():
        emit(plugin_wording(ln))
    for ln in err_txt.splitlines():
        warn(plugin_wording(ln))
    require(rc == 0, "复核未通过（原因见上）。")
    emit(f"复核通过：版本/{lab}/" + ("（完整复核：按这一版出图时的输入重出图逐字节比对）" if full
                                   else "（部分复核：核清单摘要与文字来源；这一版的出图输入没有存档）"))
    if current and inp is not None and inputs_changed(ws, lab):
        warn("注意：selection.json、intents/ 或 geometry/ 在这一版出图后改过，改动不在产物里；要进图就重新 execution build"
             "（已交付过的版本要另出版本）。")


def _inside(p: Path, root: Path) -> bool:
    try:
        p.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def cmd_package(a: Args) -> None:
    ws, _ = workspace(a.pos[0])
    aud = a["--audience"]
    require(aud in AUDS, "--audience 只能是 judge、client、board。", 2)
    facts = read_json(ws / "facts.json")
    lab, out = _label_dir(ws, facts, a.get("--label"))
    with locked(ws):   # 上次出图中断留下的交接先收尾；收不了尾就不交付、不记交付（免得锁定这一版）
        left = settle_inputs(ws, lab) or pending_inputs(ws, lab)
    require(not left, f"版本/{lab} 的出图输入存档交接没有完成，不能交付：", details=left)
    rc, _, err = engine(["verify", "--out", str(out)], quiet=True)
    require(rc == 0, "产物与清单不符，不能交付。先 execution verify 看原因。")
    man = read_json(out / "manifest.json")
    items = [it for it in man.get("artifacts", ()) if isinstance(it, dict) and it.get("audience") == aud]
    require(items, f"版本/{lab} 里没有{AUD_CN[aud]}的产物。")
    # 交付哪一版，清单上的案名、第三人名单就只取那一版的冻结件（核过版本登记和出图清单），不读现行草稿
    frozen = frozen_facts(ws, lab, man)
    refs = [frozen]
    if facts.get("version", {}).get("label") != lab:
        try:
            X.private_names(facts)
            refs.append(facts)             # 现行草稿里新认出的第三人，旧版交付也一并查
        except (TypeError, AttributeError, KeyError, ValueError):
            warn(f"注意：现行草稿 facts.json 结构不对，读不出第三人名单；只按冻结件 facts.{lab}.json 的名单查。")
    rows = []
    for it in sorted(items, key=lambda x: x["path"]):
        rel = it["path"]
        src = out / rel
        require(not src.is_symlink() and src.is_file() and sha_file(src) == it["sha256"], f"{rel} 与清单不符，停止。")
        rows.append(f"{it['sha256']}  {it['bytes']:>10}  {rel}")
    head = [f"# 交付清单：{frozen.get('matter_label')}｜{AUD_CN[aud]}｜事实表 {lab}｜生成于 {now()}",
            f"# 引擎 lv4 {man.get('engine', {}).get('version')}，插件 {VERSION}。以下文件均为审阅稿，外发前须律师审阅。",
            "# sha256                                                            字节数  文件"]
    listing = "\n".join(head + rows) + "\n"
    if aud != "board":
        leaks = X.scan_outputs([out / it["path"] for it in items
                                if str(it.get("path", "")).endswith((".html", ".svg", ".pptx"))], *refs)
        leaks += X.scan_text("文件清单.txt", listing, *refs)
        require(not leaks, f"{AUD_CN[aud]}里出现了第三人隐私记录的名称，停止交付，没有建交付目录"
                           "（请回到事实表查是哪条记录带出来的）：", details=leaks)
    dest_arg = abspath(a["--to"])
    require(not _inside(dest_arg, ws), "交付目录不要放在工作区里面（工作区含原件和内部记录，免得整包外发）。", 2)
    dest = fresh_dir(a["--to"], "交付目录")
    try:
        for it in sorted(items, key=lambda x: x["path"]):
            rel = it["path"]
            src = out / rel
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            shutil.copyfile(src, target)
            require(sha_file(target) == it["sha256"], f"{rel} 拷贝后与清单不符，停止。")
            os.chmod(target, 0o644)
        for d in [dest, *[p for p in dest.rglob('*') if p.is_dir()]]:
            os.chmod(d, 0o755)
        (dest / "文件清单.txt").write_text(listing, encoding="utf-8", newline="\n")
        os.chmod(dest / "文件清单.txt", 0o644)
        with locked(ws):
            left = pending_inputs(ws, lab)
            require(not left, f"版本/{lab} 的出图输入存档交接没有完成，不能交付：", details=left)
            dl = load_deliveries(ws)
            dl["entries"].append({"label": lab, "audience": aud, "at": now(), "files": len(rows),
                                  "manifest_sha256": sha_file(out / "manifest.json")})
            put(ws / DELIVERIES, dumps(dl))
    except BaseException:
        rmtree_quiet(dest)
        raise
    emit(f"已交付{AUD_CN[aud]} {len(rows)} 个文件到目标目录（附 文件清单.txt）。")
    if aud == "board":
        warn("注意：律师作战板只限内部使用，不得外发；board.html 里还含法官版、客户版的全部图和保密区。")


def _records(path: Path) -> dict[str, dict]:
    data = read_json(path)
    return {r.get("id"): r for r in data.get("records") or () if isinstance(r, dict)}


VER_TOKEN = "〔版本号〕"


def page_words(path: Path, label: str) -> list[str] | None:
    """读者在这个文件里能看到的文字，按空白切开，本版版本号换成占位符；读不出返回 None。
    HTML：<title>、正文、图里的字、折叠区和隐藏面板、CSS 生成的页眉页脚；PPTX：各页和备注的文字、图片说明、文档标题。"""
    import html as H
    import zipfile
    if not path.is_file() or path.is_symlink():
        return None
    try:
        if path.suffix == ".html":
            from lv4.html_checks import visible_text
            raw = path.read_text(encoding="utf-8", errors="replace")
            m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.S)
            text = (H.unescape(m.group(1)) if m else "") + " " + visible_text(raw, include_hidden=True)
        elif path.suffix == ".pptx":
            rx = re.compile(r'<a:t(?:\s[^>]*)?>([^<]*)</a:t>|\s(?:descr|title)="([^"]*)"|<dc:title>([^<]*)</dc:title>')

            def order(n: str):
                m = re.search(r"(\d+)\.xml$", n)
                return (n.rsplit("/", 1)[0], int(m.group(1)) if m else 0, n)
            parts: list[str] = []
            with zipfile.ZipFile(path) as z:
                names = [n for n in z.namelist() if n.endswith(".xml")
                         and n.startswith(("ppt/slides/slide", "ppt/notesSlides/", "docProps/core"))]
                for n in sorted(names, key=order):
                    xml = z.read(n).decode("utf-8", errors="replace")
                    for m in rx.finditer(xml):
                        t = H.unescape(next(g for g in m.groups() if g is not None))
                        if not t.startswith("lv4:"):      # 引擎写给机器的元数据，读者看不到
                            parts.append(t)
            text = " ".join(parts)
        else:
            return None
    except (OSError, ValueError, KeyError, zipfile.BadZipFile):
        return None
    ver = re.compile(r"(?<![0-9A-Za-z.])" + re.escape(label) + r"(?![0-9]|\.[0-9])")
    return ver.sub(VER_TOKEN, text).split()


def _clip(s: str, n: int = 60) -> str:
    return s if len(s) <= n else s[:n - 1] + "…"


def _window(a: str, b: str, ctx: int = 12, n: int = 70) -> tuple[str, str]:
    """两段文字只截出不同之处前后各 ctx 字（长句开头一样时也看得出改了哪里）。"""
    p = 0
    while p < min(len(a), len(b)) and a[p] == b[p]:
        p += 1
    q = 0
    while q < min(len(a), len(b)) - p and a[len(a) - 1 - q] == b[len(b) - 1 - q]:
        q += 1
    lo = max(0, p - ctx)

    def cut(x: str) -> str:
        hi = min(len(x), len(x) - q + ctx)
        return _clip(("…" if lo else "") + x[lo:hi] + ("…" if hi < len(x) else ""), n)
    return cut(a), cut(b)


def text_changes(w1: list[str], w2: list[str]) -> list[str]:
    """两版可见文字的不同之处（已去掉版本号；只是换行位置不同的不算）。"""
    import difflib
    if "".join(w1) == "".join(w2):
        return []
    out = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, w1, w2, autojunk=False).get_opcodes():
        a, b = " ".join(w1[i1:i2]), " ".join(w2[j1:j2])
        if op == "replace" and a.replace(" ", "") == b.replace(" ", ""):
            continue
        if op == "insert":
            out.append(f"新增“{_clip(b, 70)}”")
        elif op == "delete":
            out.append(f"删去“{_clip(a, 70)}”")
        elif op == "replace":
            wa, wb = _window(a, b)
            out.append(f"“{wa}”改成“{wb}”")
    return out


def cmd_diff(a: Args) -> None:
    ws, _ = workspace(a.pos[0])
    l1, l2 = a["--from"], a["--to"]
    for lab in (l1, l2):
        require(re.fullmatch(r"v\d+(\.\d+){0,2}", lab) and (ws / f"facts.{lab}.json").is_file(),
                f"找不到冻结件 facts.{lab}.json（只能比较已冻结的版本）。")
    f1, f2 = read_json(ws / f"facts.{l1}.json"), read_json(ws / f"facts.{l2}.json")
    r1, r2 = _records(ws / f"facts.{l1}.json"), _records(ws / f"facts.{l2}.json")
    added = sorted(set(r2) - set(r1))
    removed = sorted(set(r1) - set(r2))
    changed = {}
    for rid in sorted(set(r1) & set(r2)):
        if r1[rid] != r2[rid]:
            keys = sorted(k for k in set(r1[rid]) | set(r2[rid]) if r1[rid].get(k) != r2[rid].get(k))
            changed[rid] = keys
    touched = set(added) | set(removed) | set(changed)
    # 记录之外、也会印到图上或页眉的：对外案名、来源登记
    other = []
    if f1.get("matter_label") != f2.get("matter_label"):
        other.append(("对外案名改了", f"对外案名：“{f1.get('matter_label')}”改成“{f2.get('matter_label')}”"
                                    "（印在各受众 HTML 的标题和页眉上）"))
    s1 = {s.get("doc_id"): s for s in f1.get("sources") or () if isinstance(s, dict)}
    s2 = {s.get("doc_id"): s for s in f2.get("sources") or () if isinstance(s, dict)}
    if set(s2) - set(s1):
        other.append((f"新登记材料 {len(set(s2) - set(s1))} 份",
                      f"新登记材料 {len(set(s2) - set(s1))} 份：{'、'.join(sorted(set(s2) - set(s1)))}"))
    if set(s1) - set(s2):
        other.append((f"去掉的材料 {len(set(s1) - set(s2))} 份",
                      f"去掉的材料 {len(set(s1) - set(s2))} 份：{'、'.join(sorted(set(s1) - set(s2)))}"))
    moved = sorted(d for d in set(s1) & set(s2) if s1[d] != s2[d])
    if moved:
        other.append((f"登记信息改过的材料 {len(moved)} 份", f"登记信息改过的材料 {len(moved)} 份：{'、'.join(moved)}"))
    lines = [f"# 版本差异：{l1} → {l2}", "", f"新增 {len(added)} 条、删除 {len(removed)} 条、改动 {len(changed)} 条。", ""]
    if other:
        lines += ["## 记录以外的改动", ""] + [f"- {x[1]}" for x in other] + [""]
    if added:
        lines += ["## 新增", ""] + [f"- {rid} {r2[rid].get('label')}" for rid in added] + [""]
    if removed:
        lines += ["## 删除", ""] + [f"- {rid} {r1[rid].get('label')}" for rid in removed] + [""]
    if changed:
        lines += ["## 改动（括号里是变了的字段）", ""] + [f"- {rid} {r2[rid].get('label')}（{'、'.join(k)}）"
                                                     for rid, k in changed.items()] + [""]
    m1 = ws / "版本" / l1 / "manifest.json"
    m2 = ws / "版本" / l2 / "manifest.json"
    summary = []
    lines += ["## 各受众受影响的情况", ""]
    man2 = read_json(m2) if m2.is_file() else None
    man1 = read_json(m1) if m1.is_file() else None
    detail: list[str] = []

    def svg_shas(man, aud):
        return {(it.get("views") or [it.get("path")])[0]: it.get("sha256") for it in (man or {}).get("artifacts", ())
                if isinstance(it, dict) and it.get("audience") == aud and it.get("kind") == "svg"}

    def pages(man, aud):
        return {Path(str(it.get("path"))).name: it for it in (man or {}).get("artifacts", ())
                if isinstance(it, dict) and it.get("audience") == aud
                and str(it.get("path", "")).endswith((".html", ".pptx"))}

    for aud in AUDS:
        views: set = set()
        changes: dict[str, list[str]] = {}
        if not man2:
            # 新版还没出图：只能按记录估计（图上画到的记录有改动），结论偏宽
            state = "新版本还没出图，下面是按改动记录估计的，出图后再 diff 一次更准"
            sel = read_json(ws / "selection.json") if (ws / "selection.json").is_file() else {}
            for v in ((sel.get("audiences") or {}).get(aud) or {}).get("views") or ():
                if touched & set(v.get("record_ids") or ()):
                    views.add(v.get("view_id"))
        elif man1:
            # 两版都出过图：图按 SVG 摘要比；HTML、PPTX 按读者能看到的全部文字比（去掉版本号后逐词比）
            s1, s2 = svg_shas(man1, aud), svg_shas(man2, aud)
            views = {v for v in set(s1) | set(s2) if s1.get(v) != s2.get(v)}
            p1, p2 = pages(man1, aud), pages(man2, aud)
            unreadable = []
            for name in sorted(set(p1) | set(p2)):
                it1, it2 = p1.get(name), p2.get(name)
                if not it1 or not it2:
                    changes[name] = [f"{'旧版' if not it1 else '新版'}没有这个文件"]
                    continue
                q1, q2 = ws / "版本" / l1 / str(it1["path"]), ws / "版本" / l2 / str(it2["path"])
                ok = all(q.is_file() and not q.is_symlink() and sha_file(q) == it.get("sha256")
                         for q, it in ((q1, it1), (q2, it2)))
                w1, w2 = (page_words(q1, l1), page_words(q2, l2)) if ok else (None, None)
                if w1 is None or w2 is None:
                    unreadable.append(name)
                    continue
                ch = text_changes(w1, w2)
                if ch:
                    changes[name] = ch
            if not (p1 or p2 or s1 or s2):
                state = "两版都没有这个受众的产物"
            elif unreadable:
                state = (f"{'、'.join(unreadable)} 读不出或与清单不符，没法确认是否只差版本号；"
                         f"先 execution verify --label {l1} 和 --label {l2}，再 diff")
            elif views or changes:
                state = "读者能看到的内容有变化（明细见差异文件），是否换发由律师决定"
            else:
                state = ("只有版本号不同（已逐项比对标题、正文、图里的字、图注、出处、附注、折叠区和页眉页脚），"
                         "通常不必重发")
        else:
            for it in man2.get("artifacts", ()):
                if it.get("audience") == aud and it.get("kind") == "svg" and touched & set(it.get("records") or ()):
                    views.update(it.get("views") or ())
            state = "旧版本没出过图，按改动记录判断"
        n_text = sum(len(v) for v in changes.values())
        line = (f"- {AUD_CN[aud]}：受影响的图 {'、'.join(sorted(views)) or '无'}"
                + (f"；可见文字 {n_text} 处不同（{'、'.join(changes)}）" if changes else "") + f"；{state}")
        lines.append(line)
        summary.append(line[2:])
        for name, ch in changes.items():
            detail.append(f"### {AUD_CN[aud]} · {name}（{len(ch)} 处）")
            detail.append("")
            detail += [f"- {c}" for c in ch[:15]] + ([f"- ……另有 {len(ch) - 15} 处"] if len(ch) > 15 else [])
            detail.append("")
    if detail:
        lines += ["", "## 可见文字的不同（版本号已去掉）", ""] + detail
    lines += ["", "说明：产物有变化，不等于必须重发；是否换发对外材料由承办律师决定。只有内部记录变了时，通常只有作战板变。"]
    d = ensure_subdir(ws, "差异")
    put(d / f"{l1}→{l2}.md", "\n".join(lines) + "\n")
    emit(f"{l1} → {l2}：新增 {len(added)}、删除 {len(removed)}、改动 {len(changed)}。"
         + (f"另有：{'；'.join(x[0] for x in other)}。" if other else ""))
    for s in summary:
        emit(s)
    emit(f"明细见 差异/{l1}→{l2}.md。")


def cmd_demo(a: Args) -> None:
    import demo
    demo.run(a.pos[0], sys.modules[__name__])


COMMANDS = {"init": cmd_init, "add-source": cmd_add_source, "status": cmd_status, "check": cmd_check,
            "review": cmd_review, "confirm": cmd_confirm, "freeze": cmd_freeze, "revise": cmd_revise,
            "build": cmd_build, "verify": cmd_verify, "package": cmd_package, "diff": cmd_diff, "demo": cmd_demo}


def main(argv: list[str]) -> int:
    os.umask(0o077)
    try:
        cmd, a = parse(argv)
        verify_pins()
        COMMANDS[cmd](a)
        return 0
    except Stop as exc:
        warn(("用法：" if exc.code == 2 and not str(exc).startswith("用法") else "")
             + ("HOLD：" if exc.code == 3 else "依赖或完整性问题：" if exc.code == 4 else "") + str(exc))
        for d in exc.details:
            warn(f"  - {plugin_wording(str(d))}")
        return exc.code
    except KeyboardInterrupt:
        warn("已中断。")
        return 3
    except Exception as exc:  # noqa: BLE001 - 兜底，不打印内部堆栈
        warn(f"内部错误：{type(exc).__name__}：{exc}")
        return 4


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
