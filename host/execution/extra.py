"""插件层补充核对与律师核定账（rc.4）。

补充核对（引擎不管、样机核对脚本管过的四条）：
  1. stage_key 必须是随包 stages.json 里的键，或 x- 开头的补充键；
  2. 显示文字里不得有连续 15 位以上的数字（证件号、卡号、账号）；
  3. record_type=inference 的记录必须带 needs_confirmation；
  4. 日期精度为 month 或 year 的记录必须带 date_approx。

另有第三人名称核对：标了 privacy_restricted 的主体的名称、隐私代称主体在 confirm_note 里写明的原名“…”，
不得出现在保密区以外的记录、来源题名、案号、法院和对外案名里（作战板会露出来，对外版也可能带出）。

核定账（核定记录.json，只增不改）：核定条目 {id, digest, at, by, method[, note]}；律师退回的条目带 action="退回"
和 content（规范化内容摘要）；每次 review 记一张核定单 {action="核定单", sheet 编号, draft 草稿, ids} 和单上每条的
action="呈报" 条目（带 sheet 编号：律师看到的是哪一版）。
digest 是记录内容（不含 confirmed_by_root）的摘要。任何 confirmed_by_root=true 的记录，账里都要有同 id、
同 digest、且在最近一次退回之后的核定条目；核定只能针对本草稿最新一张核定单上、之后没改过的记录（出单后
又退回、收回退回的，要重新出单）；与律师退回时内容相同的记录（不论编号）不能核定，也不能进冻结版。
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from wsutil import Stop, dumps, now, put, read_json, require

LEDGER = "核定记录.json"
LEDGER_SCHEMA = "litviz.review-ledger/v1"
STAGES = Path(__file__).resolve().parent.parent.parent / "references" / "execution" / "stages.json"
_LONG_DIGITS = re.compile(r"\d{15,}")
# 冻结前必须核定的：带任何标记，或推断
CATEGORY = [
    ("ocr_corrected", "OCR 更正"),
    ("short_form", "简称"),
    ("privacy_minimized", "隐私代称"),
    ("lawyer_statement", "律师陈述"),
    ("needs_confirmation", "需要确认（含推断）"),
    ("date_approx", "日期只到月或年、或系推算"),
    ("derived_value", "计算所得金额"),
    ("court_obtained", "法院调取材料"),
    ("privacy_restricted", "第三人隐私"),
    ("cross_case", "依据他案"),
]


def stage_keys() -> set[str]:
    try:
        data = json.loads(STAGES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise Stop("随包的 stages.json 读不了，插件不完整。", 4) from None
    stages = data.get("stages") if isinstance(data, dict) else None
    require(isinstance(stages, list), "随包的 stages.json 格式不对，插件不完整。", 4)
    return {s.get("stage_key") for s in stages if isinstance(s, dict) and s.get("stage_key")}


def _shown_strings(rec: dict) -> list[str]:
    out = [rec.get("label") or ""]
    if rec.get("short_label"):
        out.append(rec["short_label"])

    def walk(v):
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
    walk(rec.get("detail") or {})
    return out


def _dates(rec: dict):
    def walk(v, where):
        if isinstance(v, dict):
            if "precision" in v and "value" in v:
                yield where, v
            for k, x in v.items():
                yield from walk(x, f"{where}.{k}")
        elif isinstance(v, list):
            for i, x in enumerate(v):
                yield from walk(x, f"{where}[{i}]")
    yield from walk(rec.get("detail") or {}, "detail")


def extra_problems(facts: dict) -> list[str]:
    keys = stage_keys()
    out: list[str] = []
    srcs = {s.get("doc_id"): s for s in facts.get("sources") or () if isinstance(s, dict)}
    for s in srcs.values():
        for k in ("title", "case_no", "court"):
            v = s.get(k)
            if isinstance(v, str) and _LONG_DIGITS.search(v):
                out.append(f"来源 {s.get('doc_id')}.{k} 里有连续 15 位以上的数字（会印在图注和出处表上；证件号、账号不上图）")
    for rec in facts.get("records") or ():
        if not isinstance(rec, dict):
            continue
        rid = rec.get("id", "?")
        cites = [s for s in rec.get("sources") or () if isinstance(s, dict)]
        dr = (rec.get("detail") or {}).get("doc_ref") if isinstance(rec.get("detail"), dict) else None
        off = sorted({d for d in [c.get("doc_id") for c in cites] + [dr] if d in srcs and srcs[d].get("in_scope") is False})
        if off:
            out.append(f"{rid}：引用了已停用的来源 {'、'.join(off)}（in_scope=false）。停用的来源不能再被引用，改引新登记的来源")
        for c in cites:
            pg = c.get("page")
            if pg is not None and (isinstance(pg, bool) or not isinstance(pg, int)):
                out.append(f"{rid}：来源 {c.get('doc_id')} 的页码 {pg!r} 要写成整数（如 1，不是 1.0 或 \"1\"）")
                break
        pages = (rec.get("detail") or {}).get("pages") if isinstance(rec.get("detail"), dict) else None
        if isinstance(pages, list) and any(isinstance(x, bool) or not isinstance(x, int) for x in pages):
            out.append(f"{rid}：detail.pages 里的页码要写成整数")
        cited = [srcs[s.get("doc_id")] for s in cites if s.get("doc_id") in srcs]
        basis = rec.get("verification_basis")
        if cited and all(c.get("kind") == "分析表" for c in cited) and basis == "文书原文":
            out.append(f"{rec.get('id')}：引用的都是分析表（团队整理的材料），verification_basis 应写“团队分析表”，不能写“文书原文”")
        if cited and all(c.get("court_obtained") for c in cited) and basis in ("文书原文", "团队分析表"):
            out.append(f"{rec.get('id')}：引用的都是法院调取的材料，verification_basis 应写“法院调取、律师留档”"
                       "（与律师自行调查所得区分）")
        for k in ("asserted_by", "gap_reason"):
            v = rec.get(k)
            if isinstance(v, str) and _LONG_DIGITS.search(v):
                out.append(f"{rec.get('id')}：{k} 里有连续 15 位以上的数字（作战板会显示；证件号、账号不写进去）")
    for rec in facts.get("records") or ():
        if not isinstance(rec, dict):
            continue
        rid = rec.get("id", "?")
        flags = set(rec.get("flags") or ())
        sk = rec.get("stage_key")
        if isinstance(sk, str) and sk and sk not in keys and not sk.startswith("x-"):
            out.append(f"{rid}：stage_key {sk} 不在随包 stages.json 里（正式主线没有的阶段用 x- 开头的补充键，并在 confirm_note 说明）")
        det = rec.get("detail") or {}
        if rec.get("kind") == "stage" and isinstance(det.get("stage_key"), str):
            k = det["stage_key"]
            if k not in keys and not k.startswith("x-"):
                out.append(f"{rid}：detail.stage_key {k} 不在随包 stages.json 里")
        for s in _shown_strings(rec):
            m = _LONG_DIGITS.search(s)
            if m:
                out.append(f"{rid}：显示文字里有连续 {len(m.group(0))} 位数字（证件号、卡号、账号不上图；确需显示的写尾号或删掉）")
                break
        if rec.get("record_type") == "inference" and "needs_confirmation" not in flags:
            out.append(f"{rid}：推断记录必须带 needs_confirmation 标记，并在 confirm_note 写明推断依据")
        for where, d in _dates(rec):
            if d.get("precision") in ("month", "year") and "date_approx" not in flags:
                out.append(f"{rid}：{where} 只到{'月' if d['precision'] == 'month' else '年'}，记录必须带 date_approx 标记")
                break
    out += privacy_name_problems(facts)
    return out


# --- 第三人名称：保密区以外不得出现 ---------------------------------------------------

_GENERIC = {"第三人", "案外人", "他人", "亲属", "某某"}
_WS = re.compile(r"[\s\u3000]+")
_REAL_NAME = re.compile(r"原名“([^“”]+)”")
_NOT_NAME = re.compile(r"非人名“([^“”]+)”")
_RID = re.compile(r"[A-Z]\d{3}$")


def _sq(v) -> str:
    return _WS.sub("", v) if isinstance(v, str) else ""


def is_confidential(rec: dict, srcs: dict) -> bool:
    """与引擎 Facts.is_confidential 同一口径：法院调取的材料（对外版只显示固定说明，作战板折叠）。"""
    flags = set(rec.get("flags") or ())
    if "court_obtained" in flags or rec.get("verification_basis") == "法院调取、律师留档":
        return True
    if any(isinstance(s, dict) and srcs.get(s.get("doc_id"), {}).get("court_obtained") for s in rec.get("sources") or ()):
        return True
    dr = (rec.get("detail") or {}).get("doc_ref") if isinstance(rec.get("detail"), dict) else None
    return isinstance(dr, str) and bool(srcs.get(dr, {}).get("court_obtained"))


_PERSON = re.compile(r"(?:[\u4e00-\u9fff·•]{2,16}|[A-Za-z\u00c0-\u024f][A-Za-z\u00c0-\u024f .'\-]{1,59})")
_ORG = re.compile(r"[\u4e00-\u9fffA-Za-z0-9（）()·]{2,58}(?:公司|企业|机构|厂|店|行|中心|合作社|社|所|院|校|学|局|会|集团|部|处|站|馆|室|队|场|园|基金|户|团|署|厅|委|办)")


def real_names(rec: dict) -> list[str]:
    """confirm_note 里写明的原名：原名“丁某”（去掉空白）。"""
    return [n for n in (_sq(x) for x in _REAL_NAME.findall(rec.get("confirm_note") or "")) if n]


def exempt_phrases(rec: dict) -> list[str]:
    """这条记录自己声明的“非人名”短语（只在带标记、要呈律师的记录上算，只管这条记录自己）。"""
    if not rec.get("flags"):
        return []
    return [n for n in (_sq(x) for x in _NOT_NAME.findall(rec.get("confirm_note") or "")) if n]


def _person_like(rec: dict) -> bool | None:
    """主体记录按 party_type 判断；其他记录声明的原名人名、单位名都认（流水的对方户名可能是单位）。"""
    if rec.get("kind") != "party":
        return None
    det = rec.get("detail") if isinstance(rec.get("detail"), dict) else {}
    return str(det.get("party_type") or "自然人") == "自然人"


def _valid_name(name: str, person: bool | None) -> bool:
    """person=True 只认人名，False 只认单位名（以公司、厂、店、院、局等结尾），None 两者都认（非主体记录）。"""
    if name in _GENERIC:
        return False
    if person is None:
        return bool(_PERSON.fullmatch(name) or _ORG.fullmatch(name))
    return bool((_PERSON if person else _ORG).fullmatch(name))


def private_names(facts: dict) -> tuple[list[tuple[str, str]], list[str]]:
    """（第三人名称 [(编号, 名称)]，用来遮挡的其他名称）。

    第三人名称＝privacy_restricted 主体的标签、简称＋所有隐私记录（privacy_minimized、privacy_restricted，
    不论种类）在 confirm_note 里声明的原名。代称本身（“第三人”）和泛称不算。
    其他名称＝其余主体名、法院名（含第三人名称的更长说法先遮掉，免得“张三丰”里的“张三”误报）。"""
    priv: list[tuple[str, str]] = []
    other: list[str] = []
    srcs = [x for x in facts.get("sources") or () if isinstance(x, dict)]
    for r in facts.get("records") or ():
        if not isinstance(r, dict):
            continue
        flags = set(r.get("flags") or ())
        rid = r.get("id", "?")
        if flags & {"privacy_minimized", "privacy_restricted"} and r.get("kind") != "asset":
            priv += [(rid, n) for n in real_names(r) if len(n) >= 2 and n not in _GENERIC]
        if r.get("kind") == "party":
            names = [n for n in (_sq(r.get("label")), _sq(r.get("short_label"))) if n]
            if "privacy_restricted" in flags and "privacy_minimized" not in flags:
                priv += [(rid, n) for n in names if len(n) >= 2 and n not in _GENERIC]
            elif "privacy_minimized" not in flags:
                other += names
        det = r.get("detail") if isinstance(r.get("detail"), dict) else {}
        if r.get("kind") == "case" and isinstance(det.get("court"), str) and not _RID.match(det["court"]):
            other.append(_sq(det["court"]))
    other += [_sq(x.get("court")) for x in srcs if isinstance(x.get("court"), str) and _sq(x.get("court"))]
    return priv, other


def find_name(text, priv: list[tuple[str, str]], other: list[str], mask=()) -> tuple[str, str] | None:
    """text 里有没有第三人名称（不计空白、全角空格）；先遮掉含该名称的更长的其他名称和豁免短语。"""
    t0 = _sq(text)
    if not t0 or not priv:
        return None
    for pid, name in priv:
        if name not in t0:
            continue
        t = t0
        for longer in sorted({o for o in list(other) + list(mask) if name in o and o != name}, key=len, reverse=True):
            t = t.replace(longer, "〓")
        if name in t:
            return pid, name
    return None


_HOW = ("改法：引文截掉这个名字；标签、说明改用代称（如“第三人”）；引文离不开这个名字的，给这条记录打 privacy_minimized"
        "并写 原名“…”（出处原文和说明收进作战板折叠框，律师核定），或打 privacy_restricted（整条只进作战板保密区）。"
        "确实不是指这个人的说法，在这条记录的 confirm_note 写 非人名“…”（连同前后字写成一个短语）并打 needs_confirmation 请律师核定")


def privacy_name_problems(facts: dict) -> list[str]:
    out = []
    srcs = {s.get("doc_id"): s for s in facts.get("sources") or () if isinstance(s, dict)}
    recs = [r for r in facts.get("records") or () if isinstance(r, dict)]
    # 1. 声明本身：原名要像名字；代称记录必须写原名且原名在自己的引文里；受限主体的标签要是纯名称
    for r in recs:
        flags = set(r.get("flags") or ())
        rid, names, person = r.get("id", "?"), real_names(r), _person_like(r)
        if r.get("kind") == "asset":
            continue                      # 标的物的代称是给号牌、识别码打码，不是第三人姓名
        for n in names:
            if not _valid_name(n, person):
                what = "人名" if person else "单位名称" if person is False else "人名或单位名称"
                out.append(f"{rid}：原名“{n}”不像{what}（只写名字本身，不带标点、关系或括注；单位名要以公司、厂、店、院、局等结尾）")
        if "privacy_minimized" in flags:
            if not names:
                out.append(f"{rid}：标了 privacy_minimized（图上用代称），要在 confirm_note 里写机读的原名，如 原名“丁某”"
                           "（原文里被代称的真名）。代码据此核对真名只出现在保密区里")
            quotes = [_sq(x.get("quote")) for x in r.get("sources") or () if isinstance(x, dict)]
            for n in names:
                if not any(n in q for q in quotes):
                    out.append(f"{rid}：原名“{n}”在本记录的引文里找不到（原名要照原文写）")
                if n in _sq(r.get("label")) or n in _sq(r.get("short_label")):
                    out.append(f"{rid}：标签或简称里有原名“{n}”，隐私代称不能写真名")
        elif "privacy_restricted" in flags and r.get("kind") == "party":
            for n in (_sq(r.get("label")), _sq(r.get("short_label"))):
                if n and not _valid_name(n, person):
                    out.append(f"{rid}：第三人隐私主体的标签或简称“{n}”要写纯{'姓名' if person else '单位名称'}"
                               "（括注、关系另写，关系建 R 记录）；代码按它核对真名不出保密区")
    priv, other = private_names(facts)
    # 2. 受限的非主体记录要认得出保护的是谁：声明了原名、文字里有已登记的第三人名称，或 detail 指向隐私主体
    by_id = {r.get("id"): r for r in recs}
    private_parties = {i for i, r in by_id.items() if r.get("kind") == "party"
                       and set(r.get("flags") or ()) & {"privacy_minimized", "privacy_restricted"}}

    def refs_in(v):
        if isinstance(v, str):
            return {v} if _RID.match(v) else set()
        if isinstance(v, dict):
            return set().union(*(refs_in(x) for x in v.values())) if v else set()
        if isinstance(v, list):
            return set().union(*(refs_in(x) for x in v)) if v else set()
        return set()
    for r in recs:
        flags = set(r.get("flags") or ())
        if "privacy_restricted" not in flags or r.get("kind") in ("party", "asset") or real_names(r):
            continue
        if refs_in(r.get("detail") or {}) & private_parties:
            continue
        texts = [r.get("label"), r.get("short_label")] + _shown_strings({"detail": r.get("detail") or {}})[1:] \
            + [x.get("quote") for x in r.get("sources") or () if isinstance(x, dict)]
        if not any(find_name(t, priv, other) for t in texts if isinstance(t, str)):
            out.append(f"{r.get('id', '?')}：标了 privacy_restricted，但认不出它保护的是谁（标签、引文里没有已登记的第三人名称，"
                       "detail 也没指向隐私主体）。在 confirm_note 写 原名“…”（第三人的真名），或先给第三人建隐私主体记录并在 detail 里引用它")
    if not priv:
        return out
    hit = find_name(facts.get("matter_label"), priv, other)
    if hit:
        out.append(f"对外案名里有第三人 {hit[0]} 的名称“{hit[1]}”（印在每一页页眉上）")
    for did, src in srcs.items():
        if src.get("court_obtained") or src.get("in_scope") is False:
            continue                      # 调取材料只显示固定说明；停用的来源不再被引用
        for k, what in (("title", "题名"), ("case_no", "案号"), ("court", "法院")):
            hit = find_name(src.get(k), priv, other)
            if hit:
                out.append(f"来源 {did} 的{what}里有第三人 {hit[0]} 的名称“{hit[1]}”（法官版、客户版的出处表、"
                           "作战板侧栏都会印来源题名、案号、法院）。改成不带姓名的说法，如“情况说明”")
                break
    # 3. 保密区以外的记录
    for rec in recs:
        flags = set(rec.get("flags") or ())
        if "privacy_restricted" in flags or is_confidential(rec, srcs):
            continue                      # 整条在作战板保密区，对外版不出
        minimized = "privacy_minimized" in flags
        fields = [("标签", rec.get("label")), ("简称", rec.get("short_label")),
                  ("陈述人", rec.get("asserted_by")), ("缺口说明", rec.get("gap_reason"))]
        fields += [("detail", v) for v in _shown_strings({"detail": rec.get("detail") or {}})[1:]]
        if not minimized:                 # 代称记录的出处原文、核定说明在作战板折叠框里
            fields.append(("核定说明", rec.get("confirm_note")))
            fields += [(f"引文（{x.get('doc_id')} 第 {x.get('page')} 页）", x.get("quote"))
                       for x in rec.get("sources") or () if isinstance(x, dict)]
        mask = exempt_phrases(rec)
        for where, text in fields:
            hit = find_name(text, priv, other, mask) if isinstance(text, str) else None
            if hit:
                out.append(f"{rec.get('id')}：{where}里有第三人 {hit[0]} 的名称“{hit[1]}”，这条记录不在保密区，"
                           f"作战板会把名字露在折叠区外（对外版也可能带出）。{_HOW}")
                break
    return out


# --- 提醒（不挡核对） ---------------------------------------------------------------

_RESPONDENT = re.compile(r"被执行人|被告|被申请人|被上诉人")


def notes(facts: dict, ledger: dict) -> list[str]:
    """不算错、但要模型想一想的地方：证据挂在对方陈述的“支持”栏；带标记的记录还没核定。"""
    recs = {r.get("id"): r for r in facts.get("records") or () if isinstance(r, dict)}
    resp = {str(r.get("label")).strip() for r in recs.values()
            if r.get("kind") == "party" and _RESPONDENT.search(str((r.get("detail") or {}).get("role") or ""))}
    resp |= {str(r.get("short_label")).strip() for r in recs.values()
             if r.get("kind") == "party" and r.get("short_label")
             and _RESPONDENT.search(str((r.get("detail") or {}).get("role") or ""))}
    out = []
    for r in recs.values():
        if r.get("kind") != "evidence":
            continue
        det = r.get("detail") if isinstance(r.get("detail"), dict) else {}
        for q in det.get("proves") if isinstance(det.get("proves"), list) else ():
            t = recs.get(q) if isinstance(q, str) else None
            who = _sq(t.get("asserted_by")) if t else ""
            own_doc = t is not None and det.get("doc_ref") in {x.get("doc_id") for x in t.get("sources") or ()
                                                               if isinstance(x, dict)}
            if t and not own_doc and t.get("record_type") == "source_statement" \
                    and any(len(n) >= 2 and _sq(n) in who for n in resp):
                out.append(f"{r.get('id')} 把 {q} 写在 proves（矩阵里显示“支持”），而 {q} 是被执行人一方"
                           f"（{t.get('asserted_by')}）自己的说法。这份证据如果是用来反驳他的，应改写进 "
                           f"{r.get('id')} 的 conflict_refs（矩阵显示“反证”）；确实是印证他自认的，可以不改")
    last = latest(ledger)
    rej = rejections(ledger)
    lost = [r.get("id") for r in recs.values() if needs_review(r, rej) and r.get("confirmed_by_root") is not True
            and (last.get(r.get("id")) or {}).get("digest") == digest(r)]
    if lost:
        out.append(f"{len(lost)} 条账里已核定、内容也没变，只是 facts.json 里的 confirmed_by_root 丢了（多半是整表重写）："
                   f"{'、'.join(lost[:10])}{' …' if len(lost) > 10 else ''}。直接 execution confirm --ids 补回即可，不用再呈律师；"
                   "以后改事实表只做定点修改，不要整表重新生成")
    waiting = [r.get("id") for r in recs.values() if needs_review(r, rej) and review_state(r, last) != "已核定"
               and r.get("id") not in lost]
    if waiting:
        out.append(f"{len(waiting)} 条带标记或属推断的记录还没经律师核定（{'、'.join(waiting[:10])}"
                   f"{' …' if len(waiting) > 10 else ''}），freeze 时会拦：execution review 生成核定单，呈律师确认后 execution confirm")
    return out


# --- 材料登记（原件与文字稿的摘要，add-source 写，check/freeze/build 复核） -----------

MATERIALS = "材料登记.json"
MATERIALS_SCHEMA = "litviz.materials/v1"


def load_materials(ws: Path) -> dict:
    p = ws / MATERIALS
    if not p.exists():
        return {"schema": MATERIALS_SCHEMA, "entries": []}
    m = read_json(p)
    require(isinstance(m, dict) and m.get("schema") == MATERIALS_SCHEMA and isinstance(m.get("entries"), list),
            f"{MATERIALS} 格式不对。")
    return m


def material_problems(ws: Path, facts: dict) -> list[str]:
    """来源必须是 add-source 登记的；原件和文字稿的摘要必须和登记时一样（文字稿被改，引文核对就失去意义）。"""
    import hashlib
    reg = {e.get("doc_id"): e for e in load_materials(ws)["entries"] if isinstance(e, dict)}
    out = []
    seen = set()
    for s in facts.get("sources") or ():
        did = s.get("doc_id")
        seen.add(did)
        e = reg.get(did)
        if not e:
            out.append(f"来源 {did} 不是 execution add-source 登记的（来源只能用 add-source 加，不能手写）")
            continue
        if s.get("path") != e.get("path") or s.get("text_path") != e.get("text_path"):
            out.append(f"来源 {did} 的 path 或 text_path 与登记时不同（这两项不能改）")
            continue
        if "court_obtained" in e and bool(s.get("court_obtained")) != bool(e["court_obtained"]):
            out.append(f"来源 {did} 的 court_obtained 与登记时不同（法院调取的标记在登记时定，不能在 facts.json 里改。"
                       "漏加了：把这条 in_scope 改成 false，用同一原件加 --court-obtained 重新登记；"
                       "加错了（其实不是法院调取的）：标记去不掉，请告诉律师，另建工作区重新登记）")
        if "kind" in e and s.get("kind") != e["kind"]:
            out.append(f"来源 {did} 的 kind 与登记时不同（种类在登记时定，不能在 facts.json 里改。选错了：把这条 "
                       "in_scope 改成 false，用同一原件换 --kind 重新登记，--text 用原来的文字稿，记录改引新编号）")
        for rel, want, what in ((e["path"], e.get("sha256"), "原件"), (e["text_path"], e.get("text_sha256"), "文字稿")):
            p = ws / rel
            if p.is_symlink() or not p.is_file():
                out.append(f"来源 {did} 的{what} {rel} 不见了，或变成了链接")
            elif hashlib.sha256(p.read_bytes()).hexdigest() != want:
                out.append(f"来源 {did} 的{what} {rel} 在登记后被改过（{what}不能改，请恢复原样。转写有错的做法："
                           f"把 {did} 的 in_scope 改成 false、引用它的记录改引新来源，再对同一原件 add-source --text 新文字稿）")
    for did in sorted(set(reg) - seen):
        out.append(f"材料登记里有 {did}，事实表 sources 里却没有了（已登记的来源不要删；不用了就把 in_scope 改成 false）")
    by_sha: dict[str, list[str]] = {}
    for s in facts.get("sources") or ():
        if isinstance(s, dict) and s.get("in_scope") is not False and s.get("sha256"):
            by_sha.setdefault(s["sha256"], []).append(str(s.get("doc_id")))
    for ids in by_sha.values():
        if len(ids) > 1:
            out.append(f"来源 {'、'.join(ids)} 是同一份原件，只能有一个在用（其余的 in_scope 改成 false）")
    return out


def add_material(ws: Path, entry_: dict) -> None:
    m = load_materials(ws)
    m["entries"].append(entry_)
    put(ws / MATERIALS, dumps(m))


# --- 核定账 -------------------------------------------------------------------

def digest(rec: dict) -> str:
    body = {k: v for k, v in rec.items() if k != "confirmed_by_root"}
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


_NUM = re.compile(r"-?\d+(?:\.\d+)?")


def _canon(v):
    """规范化：去空白；金额等数字串去掉多余的 0；空值、空列表不算；列表不计顺序。"""
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, float):
        return int(v) if v.is_integer() else v
    if isinstance(v, str):
        t = _WS.sub("", v)
        if _NUM.fullmatch(t):
            from decimal import Decimal, InvalidOperation
            try:
                return format(Decimal(t).normalize(), "f")
            except InvalidOperation:
                return t
        return t
    if isinstance(v, dict):
        out = {}
        for k, x in v.items():
            c = _canon(x)
            if c not in (None, "", [], {}):
                out[k] = c
        return out
    if isinstance(v, list):
        items = [c for c in (_canon(x) for x in v) if c not in (None, "", [], {})]
        return sorted(items, key=lambda x: json.dumps(x, ensure_ascii=False, sort_keys=True))
    return v


def content_digest(rec: dict) -> str:
    """规范化的内容摘要，用来认“律师退回的内容原样回来了”。不计：编号、confirmed_by_root、核定说明的措辞
    （只留其中的原名、非人名声明）、任何列表的顺序（含 sources）、空白、空字段、数字末尾的 0。"""
    body = {k: v for k, v in rec.items() if k not in ("id", "confirmed_by_root", "confirm_note")}
    body["_声明"] = sorted(real_names(rec)) + sorted(_sq(x) for x in _NOT_NAME.findall(rec.get("confirm_note") or ""))
    raw = json.dumps(_canon(body), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def needs_review(rec: dict, rej: dict | None = None) -> bool:
    """冻结前须律师核定：带标记、属推断，或律师退回过（改写后要重新呈律师确认）。"""
    return bool(rec.get("flags")) or rec.get("record_type") == "inference" or bool(rej and rec.get("id") in rej)


def load_ledger(ws: Path) -> dict:
    p = ws / LEDGER
    if not p.exists():
        return {"schema": LEDGER_SCHEMA, "entries": []}
    led = read_json(p)
    require(isinstance(led, dict) and led.get("schema") == LEDGER_SCHEMA and isinstance(led.get("entries"), list),
            f"{LEDGER} 格式不对。")
    return led


REJECT = "退回"
PRESENT = "呈报"
DROP = "删除"
UNREJECT = "收回退回"
SHEET = "核定单"          # 每次 execution review 记一张（编号、给哪份草稿、单上有哪些记录）；没有 id 字段


def sheet_no(ledger: dict) -> int:
    """账里最后一张核定单的编号（还没有为 0）。"""
    return max((e["sheet"] for e in ledger["entries"] if isinstance(e, dict) and e.get("action") == SHEET
                and isinstance(e.get("sheet"), int)), default=0)


def draft_key(facts: dict) -> str:
    """这份草稿是谁：草稿号＋所基于的冻结版。revise 另起草稿后，上一份草稿的核定单一律作废。"""
    v = facts.get("version") or {}
    return f"{v.get('label')}｜{v.get('based_on')}"


def current_sheet(ledger: dict, facts: dict) -> dict | None:
    """本草稿最新的一张核定单：账里最后一张，而且是给这份草稿出的；否则 None（要先 execution review）。"""
    last = None
    for e in ledger["entries"]:
        if isinstance(e, dict) and e.get("action") == SHEET:
            last = e
    return last if last is not None and last.get("draft") == draft_key(facts) else None


def sheet_entry(n: int, facts: dict, ids: list[str]) -> dict:
    return {"action": SHEET, "sheet": n, "draft": draft_key(facts), "at": now(), "by": "execution review", "ids": ids}


def presented(ledger: dict, facts: dict) -> dict[str, dict]:
    """律师在本草稿最新一张核定单上看到的记录：{编号: 呈报条目}。只认最新一张：旧单上的、上一份草稿的都不算；
    出单后律师又退回、收回退回或同意删除的，这次呈报作废，要重新 execution review 出单。"""
    cur = current_sheet(ledger, facts)
    out: dict[str, dict] = {}
    if cur is None:
        return out
    for e in ledger["entries"]:
        if not (isinstance(e, dict) and isinstance(e.get("id"), str)):
            continue
        if e.get("action") == PRESENT and e.get("sheet") == cur.get("sheet"):
            out[e["id"]] = e
        elif e.get("action") in (REJECT, UNREJECT, DROP):
            out.pop(e["id"], None)
    return out


def latest(ledger: dict) -> dict[str, dict]:
    """每条记录在最近一次退回之后的最新核定条目（退回清掉此前的核定；呈报、核定单条目不算核定）。"""
    out: dict[str, dict] = {}
    for e in ledger["entries"]:
        if not (isinstance(e, dict) and isinstance(e.get("id"), str)):
            continue
        if e.get("action") == REJECT:
            out.pop(e["id"], None)
        elif e.get("action") is None:
            out[e["id"]] = e
    return out


def rejected_contents(ledger: dict) -> dict[str, str]:
    """{退回时的规范化内容摘要: 退回的记录编号}；律师收回退回的编号，它被退回过的内容都不再算。"""
    out: dict[str, str] = {}
    for e in ledger["entries"]:
        if not (isinstance(e, dict) and isinstance(e.get("id"), str)):
            continue
        if e.get("action") == REJECT and isinstance(e.get("content"), str):
            out[e["content"]] = e["id"]
        elif e.get("action") == UNREJECT:
            out = {c: i for c, i in out.items() if i != e["id"]}
    return out


def open_rejections(ledger: dict) -> set[str]:
    """最近一次动作是“退回”的编号（之后既没核定，也没经律师同意删除或收回）。"""
    state: dict[str, str | None] = {}
    for e in ledger["entries"]:
        if isinstance(e, dict) and isinstance(e.get("id"), str) and e.get("action") != PRESENT:
            state[e["id"]] = e.get("action")
    return {i for i, a in state.items() if a == REJECT}


def rejections(ledger: dict) -> dict[str, list[dict]]:
    """律师退回过的记录：{编号: [退回条目…]}（按时间先后）。"""
    out: dict[str, list[dict]] = {}
    for e in ledger["entries"]:
        if isinstance(e, dict) and isinstance(e.get("id"), str) and e.get("action") == REJECT:
            out.setdefault(e["id"], []).append(e)
    return out


def rejected_match(rec: dict, contents: dict[str, str]) -> str | None:
    """这条记录的内容与律师退回过的哪条相同（不论编号）；没有返回 None。"""
    return contents.get(content_digest(rec))


def review_state(rec: dict, last: dict[str, dict]) -> str:
    """已核定 / 核定已失效 / 未核定（账面）。"""
    e = last.get(rec.get("id"))
    if e and e.get("digest") == digest(rec) and rec.get("confirmed_by_root") is True:
        return "已核定"
    if e and rec.get("confirmed_by_root") is True:
        return "核定已失效"
    if rec.get("confirmed_by_root") is True:
        return "未经 confirm 核定"
    return "未核定"


def ledger_problems(facts: dict, ledger: dict, *, for_freeze: bool) -> list[str]:
    last = latest(ledger)
    rej = rejections(ledger)
    rc = rejected_contents(ledger)
    out = []
    ids = {r.get("id") for r in facts.get("records") or () if isinstance(r, dict)}
    for rid in sorted(open_rejections(ledger) - ids):
        out.append(f"律师退回的 {rid} 不在事实表里了。删掉它要律师同意：律师同意后 execution confirm --drop {rid} "
                   "--note “律师原话”；要改写请保留原编号，原位改写后重新 review 呈律师")
    for rec in facts.get("records") or ():
        if not isinstance(rec, dict):
            continue
        st = review_state(rec, last)
        rid = rec.get("id", "?")
        if st in ("核定已失效", "未经 confirm 核定") and not needs_review(rec, rej):
            out.append(f"{rid}：这条已不需要律师核定（没有标记、不是推断），confirmed_by_root 留着会被当成律师核定过现在的内容。"
                       "把 confirmed_by_root 删掉")
        elif st == "核定已失效":
            out.append(f"{rid}：核定后记录又被改过，核定已失效。请把改动告诉律师，律师确认后重新 execution confirm")
        elif st == "未经 confirm 核定":
            out.append(f"{rid}：confirmed_by_root 不能手填，须律师确认后由 execution confirm 写入")
        elif for_freeze and st == "未核定" and needs_review(rec, rej):
            why = "律师退回过，改写后" if rid in rej and not needs_review(rec) else "带标记或属推断，"
            out.append(f"{rid}：{why}冻结前须经律师核定（execution review 列出，律师确认后 execution confirm）")
        back = rejected_match(rec, rc)
        if back:
            out.append(f"{rid}：内容与律师退回的 {back} 相同（改编号、调顺序、改空白、改核定说明的措辞都不算改写）。"
                       "请按律师意见改写，重新 review 呈律师确认；律师说原样保留的，律师同意后 "
                       f"execution confirm --unreject {back} --note “律师原话”")
    return out


def append_ledger(ws: Path, ledger: dict, entries: list[dict]) -> None:
    ledger["entries"].extend(entries)
    put(ws / LEDGER, dumps(ledger))


def entry(rec: dict, by: str, method: str, note: str | None = None, action: str | None = None,
          sheet: int | None = None) -> dict:
    e = {"id": rec["id"], "digest": digest(rec), "at": now(), "by": by, "method": method}
    if action:
        e["action"] = action
    if sheet is not None:
        e["sheet"] = sheet
    if action in (REJECT, UNREJECT):
        e["content"] = content_digest(rec)
    if note:
        e["note"] = note
    return e


# --- 对外版产物扫描（交付前最后一道：第三人名称不得出现） ------------------------------

def visible_texts(path: Path) -> str:
    """HTML、SVG、PPTX 里的文字：去掉标签后连成一串、去掉空白（换行拆开的名字也能接上）；
    另附解码后的原文（属性里、PPTX 说明里 URL 编码的文字）。"""
    import html as _h
    import zipfile
    from urllib.parse import unquote
    tag = re.compile(r"<[^>]+>")
    ws_ = re.compile(r"\s+")

    def both(raw: str) -> str:
        return ws_.sub("", _h.unescape(tag.sub("", raw))) + "\n" + ws_.sub("", unquote(_h.unescape(raw)))
    if path.suffix in (".html", ".svg"):
        return both(path.read_text(encoding="utf-8", errors="replace"))
    if path.suffix == ".pptx":
        with zipfile.ZipFile(path) as z:
            return "\n".join(both(z.read(n).decode("utf-8", errors="replace")) for n in z.namelist()
                             if n.endswith(".xml") and n.startswith(("ppt/slides/", "ppt/notesSlides/", "docProps/")))
    return ""


def _name_lists(facts_list) -> tuple[list[tuple[str, str]], list[str]]:
    """几份事实表（交付的冻结版＋现行草稿）合起来的第三人名称和遮挡用名称。"""
    priv: list[tuple[str, str]] = []
    other: list[str] = []
    for facts in facts_list:
        p, o = private_names(facts)
        o = o + [m for r in facts.get("records") or () if isinstance(r, dict) for m in exempt_phrases(r)]
        priv += [x for x in p if x not in priv]
        other += [x for x in o if x not in other]
    return priv, other


def scan_outputs(files: list[Path], *facts_list: dict) -> list[str]:
    """对外版文件里有没有第三人隐私记录的名称（交付前最后一道检查；正常情况下引擎已保证不会有）。
    名单取所给的每份事实表（交付的冻结版，以及现行草稿里新认出的第三人）。"""
    priv, other = _name_lists(facts_list)
    out = []
    for f in files:
        hit = find_name(visible_texts(f), priv, other)
        if hit:
            out.append(f"{f.name}：出现了第三人隐私记录 {hit[0]} 的名称“{hit[1]}”")
    return out


def scan_text(name: str, text: str, *facts_list: dict) -> list[str]:
    """交付目录里插件自己写的文字（文件清单）也查一遍第三人名称。"""
    priv, other = _name_lists(facts_list)
    hit = find_name(text, priv, other)
    return [f"{name}：出现了第三人隐私记录 {hit[0]} 的名称“{hit[1]}”"] if hit else []


# --- 律师作战板覆盖（团队全量） ------------------------------------------------------

_TEAM_BASIS = ("团队分析表", "律师本人陈述")
BOARD_HOW = ("作战板是团队全量用的，上面这些只有内部能看的记录（未核实的线索、电话联系等团队记录、缺口和待办、保密记录）"
             "哪张图上都没有，board.html 里就找不到。改法：放进作战板的图——待核线索、电话记录等事件加一张 timeline 单列，"
             "未核实的照样按“未核实”画；缺口和待办放进 relation（不给几何就兜底排版），挂了要件或命题的（context_refs）"
             "也可放进 trace_matrix；保留 needs_confirmation 等标记，不要为上图改事实表。"
             "律师明确不要上板的，在作战板某张图的 excluded 里列出编号、写 reason，note 记律师原话")


def internal_only(rec: dict) -> list[str]:
    """这条记录为什么只有内部能看（对外版不放或只放固定说明）；不是这类返回空。"""
    flags = set(rec.get("flags") or ())
    why = []
    if rec.get("fact_status") == "unknown":
        why.append("未核实")
    if rec.get("kind") == "gap":
        why.append("缺口或待办")
    if rec.get("verification_basis") in _TEAM_BASIS or "lawyer_statement" in flags:
        why.append("团队记录")
    if flags & {"privacy_restricted", "court_obtained"} or rec.get("verification_basis") == "法院调取、律师留档":
        why.append("保密")
    return why


def board_coverage_problems(facts: dict, sel) -> list[str]:
    """作战板（board.html 含三受众全部的图）没画到、也没在作战板图的 excluded 里写明理由的内部记录。"""
    auds = sel.get("audiences") if isinstance(sel, dict) else None
    if not isinstance(auds, dict) or not isinstance(auds.get("board"), dict) or not auds["board"].get("views"):
        return []                       # 不出作战板（没有这个受众，或 views 为空）
    views = [v for a in auds.values() if isinstance(a, dict) for v in a.get("views") or () if isinstance(v, dict)]
    drawn = {x for v in views for x in v.get("record_ids") or () if isinstance(x, str)}
    excused = {x for v in auds["board"].get("views") or () if isinstance(v, dict)
               for e in v.get("excluded") or () if isinstance(e, dict) and e.get("reason")
               for x in e.get("record_ids") or () if isinstance(x, str)}
    out = []
    for r in facts.get("records") or ():
        if not isinstance(r, dict) or r.get("lifecycle", "current") != "current":
            continue
        why = internal_only(r)
        if why and r.get("id") not in drawn and r.get("id") not in excused:
            out.append(f"{r.get('id')} {r.get('label')}（{'、'.join(why)}）")
    return out
