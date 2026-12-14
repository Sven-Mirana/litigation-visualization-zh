"""命令行：出图（build）与复核产物目录（verify）。

  python -m lv4 build --facts F --selection S [--intents-dir D] [--geometry-dir D] [--style base]
                      [--audience all|judge|client|board ...] --out DIR
                      [--case-root DIR] [--pdf] [--png] [--png-scale 2] [--chrome PATH]
                      [--print-min-px N] [--double-run]
  python -m lv4 verify --out DIR [--facts F [--selection S --intents-dir D --geometry-dir D --case-root D]] [--style base]

build（fail closed：任何一张图、任何一个产物不合格，整批不出，不留半成品）：
  1. 载入并校验事实表（给了 --case-root 再核 quote 与文字稿、原件 sha256）、选图清单、风格令牌；
     导入全部七个规则型排版模块（同时注册比例检查）。
  2. 按受众逐张图：规则型 layouts.<type>.layout(意图)；自由型先 free.validate_geometry(模型几何)，不过再
     free.fallback.auto_layout（记下走了兜底和被拒理由）→ legend.finalize → checks.check_scene（error 即不合格）；
     法官版、客户版另核 1:1 放进 A4（render_html.print_plan：打印不许把字缩到最小字号以下）。
     全部图都过了才往下走；不过的逐条列出，一个产物都不写。
  3. 渲染：每张图一份 SVG（check_svg_text 逐字复核）；法官版、客户版交付 HTML（零脚本）；律师作战板 HTML
     （作战板的图在前，另含同批出的法官版、客户版各图，点节点看出处）；每个受众一份原生 PPTX。
     各渲染器出图后自检，不过即抛；这里再跑一遍产物级检查，结果记进 manifest。
  4. --double-run：从读文件起整批重跑一遍，SVG、HTML、PPTX 和 manifest 逐字节比对，不一致即不合格。
  5. --pdf（法官版、客户版 A4 PDF）、--png（每张图 PNG）：无头 Chrome（临时 user-data-dir、超时、按进程组收尾），
     不要求逐字节一致，manifest 里标 deterministic=false。
  6. manifest.json：输入文件、引擎文件的 sha256，每张图的来源（意图／模型几何／兜底）、用到的记录与来源文书、检查结果，
     每个产物的 sha256、字节数、用到的记录、检查结果。不写时间戳、不写绝对路径（同样输入两次逐字节一致）。
     全部产物先写进 --out 同级的临时目录，成功后整体换入 --out；--out 已存在时，只有它是 lv4 的产物目录
     （有 lv4 的 manifest.json）、而且里面的文件都没被改动过（sha256 与旧 manifest 相符）才替换，否则拒绝，一个字节都不动。

verify：按 manifest 逐个核产物的 sha256；给了 --facts 再在产物上逐字复核文字来源（SVG、HTML、PPTX）；
  再给 --selection（及出图时的 --intents-dir、--geometry-dir、--case-root、--style）就按同样输入重新出图，
  SVG、HTML、PPTX 与 manifest 逐字节比对（完整复核：文字连同来源属性一起调包、manifest 哈希一起改，也藏不住）。
退出码：0 成功；1 不合格（已拒收，未写任何产物）；2 参数错误。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import tempfile
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from . import __version__
from .errors import CheckFailed, GeometryError, LV4Error, SceneError

MANIFEST_SCHEMA = "lv4.manifest/v0.1"
MANIFEST_NAME = "manifest.json"
DELIVERABLE = ("judge", "client")
ENGINE_DIR = Path(__file__).resolve().parent


class OutputError(LV4Error):
    """输出目录不能写（已存在且不是 lv4 产物目录、旧产物被改动过等）。为免误删，一个字节都不动。"""


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(Path(path).read_bytes())


def engine_digest() -> dict[str, Any]:
    """引擎本身（lv4 包里的代码、风格令牌、固定用语表、字宽表）的 sha256：同一份引擎、同样输入，产物应逐字节一致。"""
    files = sorted(p for p in ENGINE_DIR.rglob("*")
                   if p.is_file() and p.suffix in (".py", ".json") and "__pycache__" not in p.parts)
    h = hashlib.sha256()
    for p in files:
        rel = p.relative_to(ENGINE_DIR).as_posix()
        h.update(rel.encode("utf-8") + b"\0" + p.read_bytes() + b"\0")
    return {"version": __version__, "files": len(files), "sha256": h.hexdigest()}


def _dump_json(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _num(v: float) -> float | int:
    """manifest 里的数字：固定两位小数，整数写整数（确定性）。"""
    r = round(float(v), 2)
    return int(r) if r == int(r) else r


def _finding(f) -> dict[str, Any]:
    d: dict[str, Any] = {"code": f.code, "message": f.message}
    if f.prims:
        d["prims"] = list(f.prims)
    if f.refs:
        d["refs"] = list(f.refs)
    return d


def _parse_audiences(values: Sequence[str] | None) -> tuple[str, ...]:
    from .model import AUDIENCES
    if values is None:
        return AUDIENCES
    if not values:
        raise LV4Error("受众不能为空")
    want: set[str] = set()
    for v in values:
        for a in str(v).split(","):
            a = a.strip()
            if not a:
                raise LV4Error("--audience 中有空项，拒绝出图")
            if a == "all":
                want.update(AUDIENCES)
            elif a in AUDIENCES:
                want.add(a)
            else:
                raise LV4Error(f"--audience 只能是 all 或 {', '.join(AUDIENCES)}（收到 {a!r}）")
    return tuple(a for a in AUDIENCES if a in want)


def _parse_style_map(raw: str | None) -> tuple[tuple[str, str], ...]:
    """解析 --style-map judge=court,client=business,board=editorial，按 AUDIENCES 顺序归一化。"""
    if not raw:
        return ()
    from .model import AUDIENCES
    mapping: dict[str, str] = {}
    for part in str(raw).split(","):
        part = part.strip()
        if not part:
            continue
        aud, sep, st = part.partition("=")
        aud, st = aud.strip(), st.strip()
        if not sep or aud not in AUDIENCES or not st:
            raise LV4Error(f"--style-map 项 {part!r} 格式应为 <{'|'.join(AUDIENCES)}>=<风格名或路径>")
        mapping[aud] = st
    return tuple((a, mapping[a]) for a in AUDIENCES if a in mapping)


# ---------------------------------------------------------------------------
# 出图
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Config:
    facts: Path
    selection: Path
    intents_dir: Path | None
    geometry_dir: Path | None
    style: str
    audiences: tuple[str, ...]
    case_root: Path | None = None
    print_min_px: float | None = None
    gap_mode: str = "auto"
    non_strict: bool = False
    style_map: tuple[tuple[str, str], ...] = ()


@dataclass
class BuiltView:
    view: Any                 # model.View
    scene: Any                # 已收尾的 Scene
    kind: str                 # rule | free
    source: dict[str, Any]    # 意图／模型几何／兜底
    findings: list            # check_scene 的结果（只剩 warn）
    plan: Any = None          # 法官版、客户版：render_html.PrintPlan


@dataclass
class Bundle:
    """一次出图的全部确定性产物（相对路径 -> 字节）和写 manifest 用的信息。"""
    files: dict[str, bytes] = field(default_factory=dict)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    views: list[BuiltView] = field(default_factory=list)
    inputs: dict[str, Any] = field(default_factory=dict)
    facts: Any = None
    style: Any = None
    metrics: Any = None


class BuildRefused(LV4Error):
    """出图不合格（fail closed）。problems 逐条列出全部不合格的图和产物。"""


def _input_file(path: Path, **extra) -> dict[str, Any]:
    return {"file": path.name, "sha256": sha256_file(path), **extra}


def _load_inputs(cfg: Config):
    from .layouts import load_all
    from .measure import default_metrics
    from .model import load_facts, load_selection
    from .render_html import GAP_MODES
    from .style import load_style
    from .fill import CHROME_PATH
    from .measure import TABLE_PATH

    if cfg.gap_mode != "auto" and cfg.gap_mode not in GAP_MODES:
        raise LV4Error(f"--gap-mode 只能是 auto 或 {', '.join(GAP_MODES)}（收到 {cfg.gap_mode!r}）")
    facts = load_facts(cfg.facts, strict=not cfg.non_strict, case_root=cfg.case_root)
    if cfg.non_strict and facts.frozen:
        raise LV4Error("--non-strict 仅用于未冻结事实表（version.frozen=false）出样张；已冻结事实表必须通过严格校验")
    from . import registry
    reg_status, reg_probs = registry.check(cfg.facts)
    if reg_probs:
        raise LV4Error(f"事实表与 {registry.REGISTRY_NAME} 不符（冻结件不可原地改）", reg_probs)
    selection = load_selection(cfg.selection, facts)
    style = load_style(cfg.style)
    smap = dict(cfg.style_map)
    aud_styles = {a: (load_style(smap[a]) if a in smap else style) for a in cfg.audiences}
    metrics = default_metrics()
    load_all()
    facts_meta: dict[str, Any] = dict(case_id=facts.case_id, version=facts.version_label, records=len(facts),
                                      frozen=facts.frozen, registry=reg_status)
    if cfg.non_strict:
        facts_meta["non_strict"] = True
        facts_meta["non_strict_problems"] = len(facts.problems)
    inputs: dict[str, Any] = {
        "facts": _input_file(cfg.facts, **facts_meta),
        "selection": _input_file(cfg.selection, fact_table_version=selection.fact_table_version),
        "style": {"name": style.name, "sha256": style.source_sha256},
        "chrome": {"file": CHROME_PATH.name, "sha256": sha256_file(CHROME_PATH)},
        "char_widths": {"file": TABLE_PATH.name, "sha256": sha256_file(TABLE_PATH)},
        "sources_verified": cfg.case_root is not None,
    }
    if set(smap).intersection(cfg.audiences):
        inputs["audience_styles"] = {
            a: {"name": st.name, "sha256": st.source_sha256}
            for a, st in aud_styles.items()
        }
    return facts, selection, style, aud_styles, metrics, inputs


def _with_fallback_reasons(exc: LV4Error, source: dict[str, Any]) -> LV4Error:
    """兜底的图也不合格时，把模型几何被拒的理由一并报出，便于改几何。"""
    if source.get("kind") == "fallback":
        if list(source["reasons"]) == ["没有提供几何，直接兜底自动排版"]:
            exc.problems = (*exc.problems, "（这张图没有提供几何，兜底自动排版也不合格；请给这张图写几何）")
        else:
            exc.problems = (*exc.problems, "（这张图的模型几何没有通过校验，已改用兜底自动排版；被拒理由如下）",
                            *source["reasons"])
    return exc


def _build_view(cfg: Config, facts, view, style, metrics) -> BuiltView:
    """一张图：排版（规则型）或几何校验＋兜底（自由型）→ 收尾 → 场景检查 → 交付件另核 A4。不合格抛 LV4Error。"""
    from . import checks, legend
    from .free import FREE_TYPES, auto_layout, load_geometry, validate_geometry
    from .layouts import RULE_TYPES, layout, load_intent

    source: dict[str, Any]
    if view.type in RULE_TYPES:
        kind = "rule"
        path = cfg.intents_dir / f"{view.view_id}.json" if cfg.intents_dir else None
        intent = load_intent(path) if path is not None else None       # 坏 JSON 抛 IntentError（规则型不兜底）
        if intent is None:
            source = {"kind": "default_intent"}
        else:
            source = {"kind": "intent", "file": path.name, "sha256": sha256_file(path)}
        scene = layout(facts, view, intent, style, metrics)
        ig = intent
    elif view.type in FREE_TYPES:
        # 与 free.free_scene 同一流程（先校验模型几何，不过再兜底），拆开写是为了兜底也失败时报出被拒理由
        kind = "free"
        path = cfg.geometry_dir / f"{view.view_id}.json" if cfg.geometry_dir else None
        geo, scene, reasons = None, None, ()
        if path is not None:
            try:
                geo = load_geometry(path)
            except GeometryError as exc:
                reasons = (f"[geometry.json] {exc.message}", *exc.problems)
        if geo is not None:
            try:
                scene = validate_geometry(facts, view, geo, style, metrics)
            except GeometryError as exc:
                reasons = tuple(exc.problems) or (exc.message,)
        if scene is not None:
            source = {"kind": "geometry", "file": path.name, "sha256": sha256_file(path)}
            ig = geo
        else:
            source = {"kind": "fallback", "reasons": list(reasons or ("没有提供几何，直接兜底自动排版",))}
            if path is not None and path.is_file():
                source["rejected_file"] = path.name
                source["rejected_sha256"] = sha256_file(path)
            ig = None      # 兜底几何是代码算的；被拒的模型几何不再参与检查
            try:
                scene = auto_layout(facts, view, style, metrics)
            except LV4Error as exc:
                raise _with_fallback_reasons(exc, source)
    else:  # pragma: no cover - selection.schema 已限定 12 种
        raise SceneError(f"{view.view_id}：不认识的图型 {view.type}")
    try:
        fin = legend.finalize(scene, facts, view, style, metrics)
        findings = checks.check_scene(fin, facts, view, ig, style=style, metrics=metrics)
        errs = checks.errors(findings)
        if errs:
            raise CheckFailed(f"{view.view_id}（{view.type}）没有通过场景检查", [str(f) for f in errs],
                              findings=findings)
        plan = None
        if view.audience in DELIVERABLE:
            from .render_html import print_plan
            plan = print_plan(fin, style, cfg.print_min_px)   # 放不进 A4（要缩字）抛 Overflow
    except LV4Error as exc:
        raise _with_fallback_reasons(exc, source)
    return BuiltView(view, fin, kind, source, checks.warnings(findings), plan)


def _drawn(scene, facts) -> list[str]:
    return sorted(r for r in scene.record_ids() if r in facts)


def _source_docs(facts, rids: Sequence[str]) -> list[str]:
    return sorted({s["doc_id"] for r in rids for s in facts.get(r).sources})


def build_bundle(cfg: Config) -> Bundle:
    """整批出图（只在内存里）。任何不合格抛 BuildRefused（列出全部问题）。"""
    from . import checks, render_html, render_pptx, render_svg
    from .html_checks import check_board_html, check_deliverable_html

    if not cfg.audiences:
        raise BuildRefused("受众不能为空")
    facts, selection, style, aud_styles, metrics, inputs = _load_inputs(cfg)
    b = Bundle(inputs=inputs, facts=facts, style=style, metrics=metrics)
    problems: list[str] = []
    for aud in cfg.audiences:
        st = aud_styles[aud]
        views = selection.audience(aud).views
        if not views:
            raise BuildRefused(f"{aud} 没有选图，拒绝生成空交付包")
        for view in views:
            try:
                b.views.append(_build_view(cfg, facts, view, st, metrics))
            except LV4Error as exc:
                problems.append(f"{view.view_id}（{view.type}）：{type(exc).__name__}：{exc.message}")
                problems.extend(f"      · {p}" for p in exc.problems)
    if problems:
        raise BuildRefused("下列图不合格，整批不出", problems)

    # 每张图一份 SVG ----------------------------------------------------------
    for bv in b.views:
        st = aud_styles[bv.view.audience]
        svg = render_svg.render(bv.scene, st)
        found = checks.check_svg_text(svg, facts) + checks.check_no_external(svg) + checks.check_no_script(svg)
        if checks.errors(found):
            problems.extend(f"svg/{bv.view.view_id}.svg：{f}" for f in checks.errors(found))
            continue
        rel = f"svg/{bv.view.view_id}.svg"
        b.files[rel] = svg.encode("utf-8")
        drawn = _drawn(bv.scene, facts)
        b.artifacts.append({"path": rel, "kind": "svg", "audience": bv.view.audience, "views": [bv.view.view_id],
                            "records": drawn, "source_docs": _source_docs(facts, drawn),
                            "checks": [{"name": "checks.check_svg_text+check_no_external+check_no_script",
                                        "errors": 0, "warnings": len(checks.warnings(found))}]})
    if problems:
        raise BuildRefused("SVG 产物复核不过，整批不出", problems)

    by_aud = {a: [bv for bv in b.views if bv.view.audience == a] for a in cfg.audiences}
    # 交付件（法官版、客户版）与律师作战板 ------------------------------------------
    pages: list[tuple[str, str, list[BuiltView], Any]] = []
    for aud in DELIVERABLE:
        if aud in by_aud:
            pages.append((aud, "deliverable_html", by_aud[aud], aud_styles[aud]))
    if "board" in by_aud:
        bstyle = aud_styles["board"]
        extra_board: list[BuiltView] = []
        for a in DELIVERABLE:
            if a not in by_aud:
                continue
            if aud_styles[a].name == bstyle.name and aud_styles[a].path == bstyle.path:
                extra_board.extend(by_aud[a])
            else:
                for bv in by_aud[a]:
                    extra_board.append(_build_view(cfg, facts, bv.view, bstyle, metrics))
        board_views = by_aud["board"] + extra_board
        pages.append(("board", "board_html", board_views, bstyle))
    for aud, kind, bvs, st in pages:
        scenes = [bv.scene for bv in bvs]
        try:
            if kind == "deliverable_html":
                html = render_html.deliverable(scenes, facts, aud, st, print_min_px=cfg.print_min_px,
                                               gap_mode=cfg.gap_mode)
                found = check_deliverable_html(html, facts, st)
                check_name = "html_checks.check_deliverable_html"
            else:
                html = render_html.board(scenes, facts, st, gap_mode=cfg.gap_mode)
                found = check_board_html(html, facts, st)
                check_name = "html_checks.check_board_html"
        except LV4Error as exc:
            problems.append(f"{aud}.html：{type(exc).__name__}：{exc.message}")
            problems.extend(f"      · {p}" for p in exc.problems)
            continue
        if checks.errors(found):
            problems.extend(f"{aud}.html：{f}" for f in checks.errors(found))
            continue
        rel = f"{aud}.html"
        b.files[rel] = html.encode("utf-8")
        drawn = sorted({r for bv in bvs for r in _drawn(bv.scene, facts)})
        b.artifacts.append({"path": rel, "kind": kind, "audience": aud, "views": [bv.view.view_id for bv in bvs],
                            "records": drawn, "source_docs": _source_docs(facts, drawn),
                            "checks": [{"name": check_name, "errors": 0, "warnings": len(checks.warnings(found))}]})
    # PPTX（每个受众一份） -------------------------------------------------------
    for aud in cfg.audiences:
        bvs = by_aud[aud]
        st = aud_styles[aud]
        try:
            data = render_pptx.build([bv.scene for bv in bvs], st, facts, metrics=metrics)   # 出图后自检
            found = render_pptx.check_pptx(data, [bv.scene for bv in bvs], facts=facts, style=st, metrics=metrics)
        except LV4Error as exc:
            problems.append(f"{aud}.pptx：{type(exc).__name__}：{exc.message}")
            problems.extend(f"      · {p}" for p in exc.problems)
            continue
        if checks.errors(found):
            problems.extend(f"{aud}.pptx：{f}" for f in checks.errors(found))
            continue
        rel = f"{aud}.pptx"
        b.files[rel] = data
        drawn = sorted({r for bv in bvs for r in _drawn(bv.scene, facts)})
        b.artifacts.append({"path": rel, "kind": "pptx", "audience": aud, "views": [bv.view.view_id for bv in bvs],
                            "records": drawn, "source_docs": _source_docs(facts, drawn),
                            "checks": [{"name": "render_pptx.check_pptx", "errors": 0,
                                        "warnings": len(checks.warnings(found))}]})
    if problems:
        raise BuildRefused("产物复核不过，整批不出", problems)
    return b


def _view_entry(bv: BuiltView, facts) -> dict[str, Any]:
    v, sc = bv.view, bv.scene
    drawn = _drawn(sc, facts)
    d: dict[str, Any] = {
        "view_id": v.view_id, "audience": v.audience, "type": v.type, "kind": bv.kind, "title_ref": v.title_ref,
        "source": bv.source,
        "canvas": {"w": _num(sc.width), "h": _num(sc.height)},
        "records_selected": list(v.record_ids),
        "records_excluded": sorted(v.excluded_ids),
        "records_drawn": drawn,
        "source_docs": _source_docs(facts, drawn),
        "checks": {"check_scene": {"errors": 0, "warnings": [_finding(f) for f in bv.findings]}},
        "svg": f"svg/{v.view_id}.svg",
    }
    if bv.plan is not None:
        d["checks"]["a4_print"] = {"orient": bv.plan.orient, "scale": _num(bv.plan.scale),
                                   "printed_min_px": _num(bv.plan.printed_min_px), "floor_px": _num(bv.plan.floor_px)}
    return d


def manifest_dict(b: Bundle, cfg: Config, *, determinism: dict[str, Any],
                  extra_artifacts: Sequence[dict[str, Any]] = ()) -> dict[str, Any]:
    arts = []
    for a in b.artifacts:
        data = b.files[a["path"]]
        arts.append({**a, "sha256": sha256_bytes(data), "bytes": len(data), "deterministic": True})
    arts.extend(extra_artifacts)
    style_names = {a: b.inputs["audience_styles"][a]["name"] for a, _ in cfg.style_map if a in cfg.audiences}
    return {
        "schema": MANIFEST_SCHEMA,
        "generator": "lv4",
        "engine": engine_digest(),
        "inputs": {**b.inputs,
                   "intents": [bv.source["file"] for bv in b.views if bv.source["kind"] == "intent"],
                   "geometry": [bv.source["file"] for bv in b.views if bv.source["kind"] == "geometry"]},
        "options": {"audiences": list(cfg.audiences), "print_min_px": cfg.print_min_px, "gap_mode": cfg.gap_mode,
                    **({"non_strict": True} if cfg.non_strict else {}),
                    **({"style_map": style_names} if style_names else {})},
        "views": [_view_entry(bv, b.facts) for bv in b.views],
        "fallbacks": [{"view_id": bv.view.view_id, "reasons": bv.source["reasons"]}
                      for bv in b.views if bv.source["kind"] == "fallback"],
        "artifacts": arts,
        "determinism": determinism,
    }


def _compare(a: dict[str, bytes], b: dict[str, bytes]) -> list[str]:
    out = []
    for k in sorted(set(a) | set(b)):
        if k not in a or k not in b:
            out.append(f"{k}：只在一次产物里出现")
        elif a[k] != b[k]:
            x, y = a[k], b[k]
            i = next((j for j in range(min(len(x), len(y))) if x[j] != y[j]), min(len(x), len(y)))
            out.append(f"{k}：两次产物不一致（长度 {len(x)} 对 {len(y)}，首个差异在第 {i} 字节）")
    return out


def _export(b: Bundle, cfg_out: Path, args) -> list[dict[str, Any]]:
    """PDF、PNG（无头 Chrome）。写进 cfg_out（临时目录），返回 manifest 条目。"""
    from . import export
    extra: list[dict[str, Any]] = []
    if args.pdf:
        for aud in DELIVERABLE:
            rel = f"{aud}.html"
            if rel not in b.files:
                continue
            out = cfg_out / f"{aud}.pdf"
            export.html_to_pdf(b.files[rel].decode("utf-8"), out, timeout=args.chrome_timeout, chrome=args.chrome)
            data = out.read_bytes()
            src = next(a for a in b.artifacts if a["path"] == rel)
            extra.append({"path": f"{aud}.pdf", "kind": "pdf", "audience": aud, "views": src["views"],
                          "records": src["records"], "source_docs": src["source_docs"],
                          "made_from": rel, "pages": len(export.pdf_pages(data)),
                          "checks": [{"name": "export.html_to_pdf（每页 A4）", "errors": 0, "warnings": 0}],
                          "sha256": sha256_bytes(data), "bytes": len(data), "deterministic": False})
    if args.png:
        for a in [x for x in b.artifacts if x["kind"] == "svg"]:
            vid = a["views"][0]
            out = cfg_out / "png" / f"{vid}.png"
            export.svg_to_png(b.files[a["path"]].decode("utf-8"), out, scale=args.png_scale,
                              timeout=args.chrome_timeout, chrome=args.chrome)
            data = out.read_bytes()
            w, h = export.png_size(data)
            extra.append({"path": f"png/{vid}.png", "kind": "png", "audience": a["audience"], "views": [vid],
                          "records": a["records"], "source_docs": a["source_docs"], "made_from": a["path"],
                          "pixels": [w, h], "scale": _num(args.png_scale),
                          "checks": [{"name": "export.svg_to_png（像素 = 画布 × 倍率）", "errors": 0, "warnings": 0}],
                          "sha256": sha256_bytes(data), "bytes": len(data), "deterministic": False})
    return extra


# ---------------------------------------------------------------------------
# 输出目录：先写临时目录，成功后整体换入；旧目录“证明是自己的、且没被改过”才替换
# ---------------------------------------------------------------------------

def _safe_rel(rel: str) -> bool:
    p = Path(rel)
    return bool(rel) and not p.is_absolute() and ".." not in p.parts and "\\" not in rel


def _output_root(raw: str | Path) -> Path:
    path = Path(raw).absolute()
    if ".." in path.parts or path == path.parent:
        raise OutputError(f"输出目录不可为根目录或包含上级跳转：{path}")
    for part in (*reversed(path.parents), path):
        if part.is_symlink():
            # macOS 自带的临时目录入口，不能把用户创建的链接当作系统别名。
            if (sys.platform == "darwin" and part in (Path("/var"), Path("/tmp"))
                    and part.resolve() == Path("/private") / part.name and part != path):
                continue
            raise OutputError(f"输出路径含符号链接：{part}")
    return path


def _require_file(path: Path) -> None:
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise OutputError(f"{path} 必须是普通文件，不可为符号链接、硬链接或设备文件")


def _expected_files(man: dict) -> dict[str, dict]:
    """由受众、选图反推允许的文件和各自来源。不可让清单自行增加任意路径。"""
    from .model import AUDIENCES
    if (not isinstance(man, dict) or man.get("generator") != "lv4" or man.get("schema") != MANIFEST_SCHEMA
            or not isinstance(man.get("options"), dict) or not isinstance(man.get("inputs"), dict)
            or not isinstance(man.get("artifacts"), list) or not man["artifacts"]
            or not isinstance(man.get("views"), list) or not man["views"]):
        raise OutputError("manifest 结构不合格，受众、图及产物清单均不能为空")
    audiences = man["options"].get("audiences")
    if (not isinstance(audiences, list) or not audiences
            or audiences != [a for a in AUDIENCES if a in audiences]):
        raise OutputError("清单的受众为空、重复或不合规")
    from .style import NAME_RE
    inputs = man["inputs"]
    smap = man["options"].get("style_map", {})
    styles = inputs.get("audience_styles", {})
    if (not isinstance(smap, dict) or not isinstance(styles, dict)
            or set(styles) != (set(audiences) if smap else set()) or not set(smap) <= set(styles)):
        raise OutputError("受众和风格映射不匹配")
    for meta in [inputs.get("style"), *styles.values()]:
        if (not isinstance(meta, dict) or not isinstance(meta.get("name"), str)
                or not NAME_RE.fullmatch(meta["name"]) or not isinstance(meta.get("sha256"), str)
                or not re.fullmatch("[0-9a-f]{64}", meta["sha256"])):
            raise OutputError("风格须记录逻辑名称及完整摘要")
    if any(name != styles[aud]["name"] for aud, name in smap.items()):
        raise OutputError("风格映射与风格记录不匹配")
    for key in ("facts", "selection", "char_widths", "chrome"):
        info = inputs.get(key)
        if (not isinstance(info, dict) or not isinstance(info.get("sha256"), str)
                or not re.fullmatch("[0-9a-f]{64}", info["sha256"])):
            raise OutputError(f"清单缺少输入 {key} 的完整摘要")
    groups = {aud: [] for aud in audiences}
    # path -> (类别、受众、视图、可选导出的来源)
    expected = {}
    for view in man["views"]:
        if not isinstance(view, dict):
            raise OutputError("清单中的图格式错误")
        vid, aud = view.get("view_id"), view.get("audience")
        if (aud not in audiences or not isinstance(vid, str) or not re.fullmatch(r"[a-z]+-[0-9]{2}", vid)
                or f"svg/{vid}.svg" in expected):
            raise OutputError("清单的图号重复、格式或受众不合规")
        groups[aud].append(vid)
        svg = f"svg/{vid}.svg"
        expected[svg] = ("svg", aud, [vid], None)
        expected[f"png/{vid}.png"] = ("png", aud, [vid], svg)
    for aud, ids in groups.items():
        if not ids:
            raise OutputError(f"{aud} 没有任何图")
        expected[f"{aud}.pptx"] = ("pptx", aud, ids, None)
        html = f"{aud}.html"
        if aud == "board":
            all_ids = ids + [v for a in DELIVERABLE for v in groups.get(a, [])]
            expected[html] = ("board_html", aud, all_ids, None)
        else:
            expected[html] = ("deliverable_html", aud, ids, None)
            expected[f"{aud}.pdf"] = ("pdf", aud, ids, html)

    listed = {}
    for item in man["artifacts"]:
        if not isinstance(item, dict):
            raise OutputError("清单产物必须是对象")
        rel = item.get("path")
        if not isinstance(rel, str) or rel not in expected or rel in listed:
            raise OutputError(f"清单路径重复或超出受众交付范围：{rel!r}")
        kind, aud, ids, source = expected[rel]
        if (item.get("kind") != kind or item.get("audience") != aud or item.get("views") != ids
                or item.get("made_from") != source or item.get("deterministic") is not (source is None)
                or type(item.get("bytes")) is not int or item["bytes"] <= 0
                or not isinstance(item.get("sha256"), str) or not re.fullmatch("[0-9a-f]{64}", item["sha256"])):
            raise OutputError(f"{rel} 的受众、格式、来源或摘要信息不符")
        listed[rel] = item
    for rel, (kind, _, _, source) in expected.items():
        if rel not in listed and (source is None or any(a["kind"] == kind for a in listed.values())):
            raise OutputError(f"清单缺少必要产物 {rel}")
    det = [item for item in listed.values() if item["deterministic"]]
    allowed = ({"double_run": "not_run"}, {"double_run": "identical", "compared": len(det) + 1,
               "kinds": sorted({a["kind"] for a in det}) + ["manifest"]})
    if man.get("determinism") not in allowed:
        raise OutputError("清单双跑声明与产物数量或类别不符")
    return listed


def _inventory(out: Path, man: dict) -> dict[str, dict]:
    listed = _expected_files(man)
    remaining = {MANIFEST_NAME, *listed}
    dirs = {str(Path(rel).parent) for rel in listed}
    def scan(folder: Path) -> None:
        for p in folder.iterdir():
            rel = p.relative_to(out).as_posix()
            # Finder 浏览过的目录会自动生成 .DS_Store：只放行普通文件形态的它，不算产物、不核、不删
            if p.name == ".DS_Store" and stat.S_ISREG(p.lstat().st_mode):
                continue
            if rel in dirs and stat.S_ISDIR(p.lstat().st_mode):
                scan(p)
            elif rel in remaining:
                _require_file(p)
                remaining.remove(rel)
            else:
                raise OutputError(f"{rel} 不在旧 manifest 里，或包含链接／额外目录，拒绝继续")
    scan(out)
    if remaining:
        raise OutputError(f"清单产物不存在：{sorted(remaining)}")
    return listed


def owned_files(out: Path) -> list[Path]:
    """替换前确认产物目录精确匹配清单，且所有文件都未被改动。"""
    out = _output_root(out)
    man = out / MANIFEST_NAME
    if not man.is_file():
        raise OutputError(f"输出目录 {out} 没有 lv4 的 {MANIFEST_NAME}，拒绝写入")
    _require_file(man)
    try:
        old = json.loads(man.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise OutputError(f"{man} 读不了，拒绝写入", [str(exc)]) from None
    listed = _inventory(out, old)
    for rel, item in listed.items():
        path = out / rel
        if path.stat().st_size != item["bytes"] or sha256_file(path) != item["sha256"]:
            raise OutputError(f"{rel} 在出图后被改动过，不能替换")
    return [man, *(out / rel for rel in listed)]


def _remove_owned(root: Path, files: Sequence[Path]) -> None:
    """只删 owned_files 证明过的文件，再自下而上删空目录；删不掉的留着（不强删）。"""
    for p in files:
        try:
            p.unlink()
        except FileNotFoundError:
            pass
    for d in sorted((p for p in root.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        try:
            d.rmdir()
        except OSError:
            pass
    try:
        root.rmdir()
    except OSError:
        pass


def _swap_directories(staging: Path, out: Path) -> None:
    """一次系统调用交换两棵目录。断电或进程退出均无先移走旧版的时间窗。"""
    if os.name == "nt":      # 插件 rc.6：Windows 没有目录原子交换，改名两次（见 _win.swap_dirs）
        from . import _win
        try:
            _win.swap_dirs(staging, out)
        except OSError as exc:
            raise OutputError(f"目录替换失败，原目录未动，请改用新目录：{exc}") from None
        return
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    path, integer = ctypes.c_char_p, ctypes.c_int
    a, b = os.fsencode(staging), os.fsencode(out)
    if sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        swap = libc.renamex_np
        swap.argtypes = (path, path, ctypes.c_uint)
        rc = swap(a, b, 0x2)   # RENAME_SWAP
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        swap = libc.renameat2
        swap.argtypes = (integer, path, integer, path, ctypes.c_uint)
        rc = swap(-100, a, -100, b, 0x2)  # AT_FDCWD, RENAME_EXCHANGE
    else:
        raise OutputError("系统不支持原子交换目录，原目录未动，请改用新输出目录")
    if rc:
        raise OutputError(f"目录原子交换失败，原目录未动，请改用新目录：{os.strerror(ctypes.get_errno())}")


def commit_output(staging: Path, out: Path) -> None:
    """目录存在时原子交换，交换后只处理已验过的旧目录。"""
    out = _output_root(out)
    staging = _output_root(staging)
    if out == staging or out.parent != staging.parent:
        raise OutputError("暂存目录必须与交付目录同级、不同名")
    if not out.exists():
        os.replace(staging, out)
        return
    if not out.is_dir():
        raise OutputError(f"{out} 已存在且不是目录，拒绝写入")
    old = out.stat()
    files = owned_files(out) if any(out.iterdir()) else []
    _swap_directories(staging, out)
    try:
        if os.path.samestat(old, staging.lstat()):
            if files:
                owned_files(staging)
            _remove_owned(staging, [staging / p.relative_to(out) for p in files])
    except (OSError, OutputError) as exc:
        print(f"新目录已提交，保留未清理的旧目录 {staging}：{exc}", file=sys.stderr)


def _write_staging(staging: Path, files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        p = staging / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------

def cmd_build(args) -> int:
    cfg = Config(
        facts=Path(args.facts), selection=Path(args.selection),
        intents_dir=Path(args.intents_dir) if args.intents_dir else None,
        geometry_dir=Path(args.geometry_dir) if args.geometry_dir else None,
        style=args.style, audiences=_parse_audiences(args.audience),
        case_root=Path(args.case_root) if args.case_root else None, print_min_px=args.print_min_px,
        gap_mode=args.gap_mode, non_strict=args.non_strict, style_map=_parse_style_map(args.style_map),
    )
    out = _output_root(args.out)
    for d, name in ((cfg.intents_dir, "--intents-dir"), (cfg.geometry_dir, "--geometry-dir")):
        if d is not None and not d.is_dir():
            raise LV4Error(f"{name} {d} 不是目录")
    if out.is_symlink() or (out.exists() and not out.is_dir()):
        raise OutputError(f"{out} 已存在且不是目录；拒绝写入")
    if out.is_dir() and any(out.iterdir()):
        owned_files(out)          # 先确认旧目录能替换，免得白跑一整批
    b = build_bundle(cfg)
    determinism: dict[str, Any] = {"double_run": "not_run"}
    if args.double_run:
        b2 = build_bundle(cfg)
        diff = _compare(b.files, b2.files)
        m1 = _dump_json(manifest_dict(b, cfg, determinism={}))
        m2 = _dump_json(manifest_dict(b2, cfg, determinism={}))
        if m1 != m2:
            diff.append(f"{MANIFEST_NAME}：两次不一致")
        if diff:
            raise BuildRefused("确定性双跑不一致：同样输入两次产物不同，整批不出", diff)
        determinism = {"double_run": "identical", "compared": len(b.files) + 1,
                       "kinds": sorted({a["kind"] for a in b.artifacts}) + ["manifest"]}
    out.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{out.name}.lv4-staging-", dir=out.parent))
    staged_id = staging.stat()
    try:
        _write_staging(staging, b.files)
        extra = _export(b, staging, args) if (args.pdf or args.png) else []
        manifest = manifest_dict(b, cfg, determinism=determinism, extra_artifacts=extra)
        (staging / MANIFEST_NAME).write_bytes(_dump_json(manifest))
        owned_files(staging)
        commit_output(staging, out)
    except BaseException:
        # 交换已提交时 staging 是旧版，不能把它当成未提交的临时文件删掉。
        if staging.is_dir() and os.path.samestat(staged_id, staging.lstat()):
            _remove_owned(staging, [p for p in staging.rglob("*") if p.is_file()])
        raise
    _print_summary(b, manifest, out)
    return 0


def _print_summary(b: Bundle, manifest: dict[str, Any], out: Path) -> None:
    kind_cn = {"intent": "排版意图", "default_intent": "缺省意图", "geometry": "模型几何", "fallback": "兜底自动排版"}
    print(f"lv4 {__version__} 出图完成：{len(b.views)} 张图，{len(manifest['artifacts'])} 个产物 → {out}")
    scaled: list[str] = []
    for v in manifest["views"]:
        src = v["source"]
        warn = v["checks"]["check_scene"]["warnings"]
        a4 = v["checks"].get("a4_print")
        a4s = ""
        if a4:
            orient = "竖" if a4["orient"] == "portrait" else "横"
            if a4["scale"] >= 1:
                a4s = f"  A4{orient}向 1:1"
            else:   # 缩印：按真实比例写出来，提醒在交付说明里写明（红队：缩印时摘要仍写“1:1”）
                a4s = (f"  A4{orient}向 缩印 {a4['scale']}（打印后最小字 {a4['printed_min_px']}px，"
                       f"下限 {a4['floor_px']}px）※须在交付说明写明")
                scaled.append(v["view_id"])
        print(f"  {v['view_id']:<10} {v['type']:<12} {kind_cn[src['kind']]:<6} "
              f"{v['canvas']['w']}×{v['canvas']['h']}px  错误 0  提醒 {len(warn)}{a4s}")
        for w in warn:
            print(f"      提醒 {w['code']}：{w['message']}")
    for fb in manifest["fallbacks"]:
        if list(fb["reasons"]) == ["没有提供几何，直接兜底自动排版"]:
            print(f"  {fb['view_id']} 没有提供几何，走了兜底自动排版")
            continue
        print(f"  {fb['view_id']} 走了兜底自动排版，模型几何被拒的理由：")
        for r in fb["reasons"]:
            print(f"      {r}")
    det = manifest["determinism"]
    if det.get("double_run") == "identical":
        print(f"  确定性双跑：{det['compared']} 个文件逐字节一致")
    if scaled:
        print(f"  注意：{', '.join(scaled)} 是缩印的（不是 1:1），交付说明里必须写明缩印比例和打印后的最小字号")


def _resolve_verify_style(args, man: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    man_style = (man.get("inputs") or {}).get("style") or {}
    if args.style is not None:
        return args.style, man_style
    return str(man_style.get("name") or "base"), man_style


def _verify_style_map(args, man: dict) -> dict[str, str]:
    # 清单只能指向内置风格，额外文件必须由复核者明确指定。
    recorded = man["options"].get("style_map", {})
    override = dict(_parse_style_map(args.style_map))
    if not set(override) <= set(recorded):
        raise OutputError("复核指定的风格受众超出清单记录")
    return {**recorded, **override}


def _verify_rebuild(args, man: dict[str, Any], out: Path) -> tuple[list[str], int]:
    """给齐了出图输入：按同样输入在内存里重新出图，SVG、HTML、PPTX 与产物目录逐字节比，manifest 除 PDF、PNG 外也逐字节比。
    （只核 sha256 和逐字来源，查不出“文字连同来源属性一起调包”——红队把两条轨道标题连同 data-fill 互换、
    再改掉 manifest 的哈希，旧 verify 照样报通过。重新出图比对，任何改动都藏不住。）"""
    from .model import AUDIENCES
    opts = man.get("options") or {}
    style_arg, _ = _resolve_verify_style(args, man)
    smap_raw = _verify_style_map(args, man)
    smap = tuple((a, smap_raw[a]) for a in AUDIENCES if a in smap_raw)
    cfg = Config(
        facts=Path(args.facts), selection=Path(args.selection),
        intents_dir=Path(args.intents_dir) if args.intents_dir else None,
        geometry_dir=Path(args.geometry_dir) if args.geometry_dir else None,
        style=style_arg, audiences=tuple(opts.get("audiences") or AUDIENCES),
        case_root=Path(args.case_root) if args.case_root else None, print_min_px=opts.get("print_min_px"),
        gap_mode=opts.get("gap_mode", "auto"), non_strict=bool(opts.get("non_strict", False)),
        style_map=smap,
    )
    b = build_bundle(cfg)
    problems: list[str] = []
    for rel, data in sorted(b.files.items()):
        p = out / rel
        if not p.is_file():
            problems.append(f"{rel}：按同样输入重新出图有这个产物，产物目录里却没有")
        elif p.read_bytes() != data:
            problems.append(f"{rel}：与按同样输入重新出图的结果不一致（产物被改过，或给的输入不是出图时那一份）")
    for a in man.get("artifacts", []):
        if a.get("deterministic") and a.get("path") not in b.files:
            problems.append(f"{a.get('path')}：manifest 里有，按同样输入重新出图却没有这个产物")
    extra = [a for a in man.get("artifacts", []) if not a.get("deterministic")]
    again = manifest_dict(b, cfg, determinism=man.get("determinism") or {"double_run": "not_run"},
                          extra_artifacts=extra)
    # 历史版本：事实表只能从冻结件（facts.<版本号>.json）读，文件名和版本登记状态（现行 → 已被取代）必然与出图时不同。
    # 内容摘要一致时只放过这两项，其余照样逐字节比（0.3.0）。
    fa = (again.get("inputs") or {}).get("facts")
    fm = (man.get("inputs") or {}).get("facts")
    if isinstance(fa, dict) and isinstance(fm, dict) and fa.get("sha256") and fa.get("sha256") == fm.get("sha256"):
        for k in ("file", "registry"):
            if k in fm:
                fa[k] = fm[k]
    if _dump_json(again) != _dump_json(man):
        diff = [k for k in sorted(set(again) | set(man)) if again.get(k) != man.get(k)]
        problems.append(f"{MANIFEST_NAME}：与按同样输入重新出图的结果不一致（不同的字段：{', '.join(diff)}）")
    return problems, len(b.files)


def cmd_verify(args) -> int:
    from . import checks
    out = _output_root(args.out)
    man_path = out / MANIFEST_NAME
    _require_file(man_path)
    try:
        man = json.loads(man_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LV4Error(f"读不了 {man_path}", [str(exc)]) from None
    _inventory(out, man)
    if args.audience and tuple(man["options"]["audiences"]) != _parse_audiences(args.audience):
        raise OutputError("清单受众与本次要求交付的受众不符")
    if args.selection and not args.facts:
        raise LV4Error("重新出图比对要同时给 --facts 和 --selection（以及出图时用的 --intents-dir、--geometry-dir）")
    problems: list[str] = []
    facts = style = None
    aud_styles: dict[str, Any] = {}
    if args.facts:
        from .model import load_facts
        from .style import load_style
        non_strict = bool((man.get("options") or {}).get("non_strict", False))
        facts = load_facts(args.facts, strict=not non_strict)
        if non_strict and facts.frozen:
            problems.append("manifest 记录了 non_strict=true，但当前事实表已冻结（frozen=true）")
        from . import registry
        problems.extend(registry.check(args.facts)[1])
        style_arg, man_style = _resolve_verify_style(args, man)
        try:
            style = load_style(style_arg)
        except LV4Error as exc:
            if args.style is None and man_style.get("name"):
                raise LV4Error(
                    f"manifest 记录的风格 {man_style['name']!r} 不在内置风格目录里，请用 --style 指定风格 JSON 路径",
                    [exc.message, *exc.problems],
                ) from None
            raise
        want_style_name = man_style.get("name")
        if want_style_name and style.name != want_style_name:
            problems.append(f"风格令牌与 manifest 不符（产物不是用这套风格出的）：{style.name!r} ≠ {want_style_name!r}")
        want_style_sha = man_style.get("sha256")
        if style.source_sha256 != want_style_sha:
            got_sha = style.source_sha256
            problems.append(f"风格令牌 {style.name} 的 sha256 与 manifest 不符：{got_sha[:12]}… ≠ {want_style_sha[:12]}…")
        smap = _verify_style_map(args, man)
        for aud, meta in man["inputs"].get("audience_styles", {}).items():
            sname = meta.get("name")
            ast = load_style(smap[aud]) if aud in smap else style
            if ast.name != sname or ast.source_sha256 != meta["sha256"]:
                problems.append(f"受众 {aud} 风格令牌 {ast.name} 的 sha256 与 manifest 不符")
            aud_styles[aud] = ast
        want = man.get("inputs", {}).get("facts", {}).get("sha256")
        if want and want != facts.sha256:
            problems.append(f"事实表 sha256 与 manifest 不符（产物不是用这份事实表出的）：{facts.sha256[:12]}… ≠ {want[:12]}…")
    checked = 0
    for a in man.get("artifacts", []):
        rel = a.get("path")
        if not isinstance(rel, str) or not _safe_rel(rel):
            problems.append(f"manifest 里的产物路径 {rel!r} 不合规")
            continue
        p = out / rel
        if not p.is_file():
            problems.append(f"{rel}：文件不存在")
            continue
        data = p.read_bytes()
        if len(data) != a["bytes"] or sha256_bytes(data) != a.get("sha256"):
            problems.append(f"{rel}：sha256 与 manifest 不符（出图后被改动过）")
            continue
        checked += 1
        if facts is None:
            continue
        st_for_art = aud_styles.get(a.get("audience"), style)
        found = []
        if a["kind"] == "svg":
            svg = data.decode("utf-8")
            found = checks.check_svg_text(svg, facts) + checks.check_no_script(svg)
        elif a["kind"] == "deliverable_html":
            from .html_checks import check_deliverable_html
            found = check_deliverable_html(data.decode("utf-8"), facts, st_for_art)
        elif a["kind"] == "board_html":
            from .html_checks import check_board_html
            found = check_board_html(data.decode("utf-8"), facts, st_for_art)
        elif a["kind"] == "pptx":
            from .render_pptx import check_pptx
            found = check_pptx(data, facts=facts, style=st_for_art)
        problems.extend(f"{rel}：{f}" for f in checks.errors(found))
    rebuilt = 0
    if args.selection and not problems:
        more, rebuilt = _verify_rebuild(args, man, out)
        problems.extend(more)
    if problems:
        print(f"复核不通过：{len(problems)} 项", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 1
    if rebuilt:
        print(f"复核通过：{checked} 个产物的 sha256 与 manifest 相符；按同样输入重新出图，{rebuilt} 个确定性产物与 manifest "
              "内容一致（PDF、PNG 只核了清单哈希；历史双跑是构建方记录，本次未重做双跑）")
    elif facts is not None:
        print(f"复核通过（部分）：{checked} 个产物的 sha256 与 manifest 相符，并按事实表逐字复核了文字来源。"
              "注意：这只说明每段字都取自事实表，没有核“哪段字挂在谁旁边”（文字连同来源属性一起调包查不出来）；"
              "要完整复核，请再给 --selection（及出图时的 --intents-dir、--geometry-dir），verify 会重新出图逐字节比对")
    else:
        print(f"复核通过（部分）：{checked} 个产物的 sha256 与 manifest 相符（没给 --facts，没有核文字来源；"
              "manifest 本身被改过时 sha256 也会一起被改，要完整复核请给齐出图输入）")
    return 0


def make_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m lv4", description="诉讼可视化 r4 出图引擎（lv4）")
    sub = p.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="按事实表与选图清单出图（fail closed）")
    b.add_argument("--facts", required=True, help="图用事实表 facts.json")
    b.add_argument("--selection", required=True, help="选图清单 selection.json")
    b.add_argument("--intents-dir", help="排版意图目录（<view_id>.json；没有的图按缺省意图排）")
    b.add_argument("--geometry-dir", help="自由型图的几何目录（<view_id>.json；没有或不合格的走兜底自动排版）")
    b.add_argument("--style", default="base", help="风格令牌：lv4/styles 下的名字或 JSON 路径（缺省 base）")
    b.add_argument("--style-map", default=None,
                   help="按受众分别指定风格，如 judge=court,client=business,board=editorial（未列受众回退 --style）")
    b.add_argument("--audience", action="append",
                   help="受众：all（缺省）、judge、client、board；可写多次或用逗号分隔")
    b.add_argument("--out", required=True, help="输出目录（不存在会新建；已存在时只替换 lv4 自己写的、未被改动的产物）")
    b.add_argument("--case-root", help="案卷根目录：给了就核 quote 是否逐字在文字稿该页、原件 sha256")
    b.add_argument("--print-min-px", type=float, default=None,
                   help="交付件打印字号下限（缺省 = 风格最小字号，不许缩印）；放宽须经 root 同意并在交付说明写明")
    b.add_argument("--gap-mode", choices=["auto", "none", "brief", "full"], default="auto",
                   help="缺口原因显示：auto（缺省：法官版不印、客户版一句话简述、作战板全印）、none、brief、full")
    b.add_argument("--non-strict", action="store_true",
                   help="仅限未冻结事实表（version.frozen=false）出样张：跳过严格校验，产物全标“事实未确认”")
    b.add_argument("--double-run", action="store_true", help="整批重跑一遍，逐字节比对 SVG、HTML、PPTX、manifest")
    b.add_argument("--pdf", action="store_true", help="另出法官版、客户版 A4 PDF（无头 Chrome）")
    b.add_argument("--png", action="store_true", help="另出每张图的 PNG（无头 Chrome）")
    b.add_argument("--png-scale", type=float, default=2.0, help="PNG 设备像素比（缺省 2）")
    b.add_argument("--chrome", help="Chrome 可执行文件路径（缺省找 /Applications/Google Chrome.app）")
    b.add_argument("--chrome-timeout", type=float, default=120.0, help="每次调用 Chrome 的超时秒数（缺省 120）")
    b.set_defaults(func=cmd_build)
    v = sub.add_parser("verify", help="按 manifest 复核产物目录（sha256；给了 --facts 再逐字复核文字来源）")
    v.add_argument("--out", required=True, help="产物目录（含 manifest.json）")
    v.add_argument("--audience", action="append", help="要求产物受众完全匹配，防止误选交付目录")
    v.add_argument("--facts", help="事实表：给了就在产物上逐字复核文字来源")
    v.add_argument("--selection", help="选图清单：与 --facts 一起给，就按同样输入重新出图、逐字节比对（完整复核）")
    v.add_argument("--intents-dir", help="出图时的排版意图目录（重新出图比对用）")
    v.add_argument("--geometry-dir", help="出图时的几何目录（重新出图比对用）")
    v.add_argument("--case-root", help="出图时的案卷根目录（重新出图比对用）")
    v.add_argument("--style-map", help="自定义风格需显式提供，如 client=/本机/自定义.json，逐个核对名称和摘要")
    v.add_argument("--style", default=None, help="风格令牌（复核 HTML、PPTX 用；缺省按 manifest 记录的风格载入）")
    v.set_defaults(func=cmd_verify)
    f = sub.add_parser("freeze", help="把现行事实表冻结为新版本号（写只读冻结件 facts.<版本号>.json 并登记到 版本登记.json）")
    f.add_argument("--facts", required=True, help="现行事实表 facts.json")
    f.add_argument("--label", required=True, help="新版本号，如 v1.1（已登记的版本号一律拒绝）")
    f.add_argument("--as-of", required=True, help="冻结日期 YYYY-MM-DD")
    f.add_argument("--based-on", default=None, help="谱系说明（缺省写上一版本号及其 freeze_sha256）")
    f.add_argument("--change", action="append", default=[], help="本版改动说明，可写多次")
    f.add_argument("--case-root", help="案卷根目录：给了就在冻结前核 quote 与原件 sha256")
    f.set_defaults(func=cmd_freeze)
    return p


def cmd_freeze(args) -> int:
    from . import registry
    entry = registry.freeze(args.facts, args.label, args.as_of, based_on=args.based_on,
                            changes=args.change, case_root=args.case_root)
    print(f"已冻结为 {entry['label']}：freeze_sha256 {entry['freeze_sha256']}；冻结件 {entry['file']}（只读）；"
          f"已登记到 {registry.REGISTRY_NAME}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = make_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except OSError as exc:
        print(f"文件操作失败：{exc}", file=sys.stderr)
        return 1
    except LV4Error as exc:
        head = {"build": "出图未通过（fail closed，未写任何产物）", "freeze": "冻结未完成，请核对版本状态"}.get(
            args.command, "复核未完成")
        what = exc.message if isinstance(exc, BuildRefused) else f"{type(exc).__name__}：{exc.message}"
        print(f"{head}：{what}", file=sys.stderr)
        for p in exc.problems:
            print(p if p.startswith(" ") else f"  - {p}", file=sys.stderr)
        return 1


__all__ = ["main", "make_parser", "build_bundle", "manifest_dict", "Config", "Bundle", "BuildRefused", "OutputError",
           "owned_files", "commit_output", "engine_digest", "MANIFEST_SCHEMA"]
