"""场景 → HTML：给法官、客户的交付件（零脚本）与律师作战板（内联脚本）。

两种页面都是单文件、零外链（另加 Content-Security-Policy: default-src 'none'，浏览器层面也不放行任何外部请求）。
页面上每一处文字都由代码取出，并带来源属性，交出前用 html_checks 逐字复核，不过即抛 CheckFailed（不留半成品）：
  data-fill="引用…"（+ data-joiner）  事实表字段引用（与 fill.compose 同一规则）
  data-chrome="分组.名称"             固定用语表 lv4/styles/chrome.json
  data-meta="matter_label|version.label|…"  事实表顶层字段（案件名称、事实表版本）
图本身直接内联 render_svg.render 的结果（SVG 文字带 data-fill/data-chrome，产物级再核一遍）。

deliverable(scenes, facts, audience, style, *, print_min_px=None) -> str
    法官版（judge）、客户版（client）。零脚本；A4 打印：每张图起新页、图不拆页（break-inside: avoid）、
    宽图自动用 A4 横向（CSS 命名页）；页眉页脚用 @page 页边框，每页都有“审阅稿”、案件名称、页码；
    图下列出处（文书名、页码）；律师陈述、未知、有争议、推断、缺口在图注里逐条说明（只引用本图画到的记录）。
    打印时不许把字缩到下限以下：图按 A4 可印区缩放后，图上最小字号 × 缩放比 必须 ≥ print_min_px
    （默认等于风格令牌的最小字号），否则抛 Overflow，请排版把画布控制在可印区内或拆图。
board(scenes, facts, style) -> str
    律师作战板。内联脚本（只放行自带脚本的 sha256）：点任意节点或连线，侧栏显示该记录的全部来源
    （文书名、案号、页码、逐字引文）、事实状态、类别、标记；按事实状态、记录类别显隐；阶段筛选（淡化其他阶段）；
    每张图可缩放、拖动平移（Ctrl/⌘ + 滚轮缩放）；顶部显示事实表版本。出处面板是预先生成的静态 HTML（hidden），
    脚本只切换 hidden 和 class，不拼接任何 HTML 字符串，也不往页面里写案件文字。
print_plan(scene, style, print_min_px=None) -> PrintPlan
    某张图的打印方案（方向、缩放比、打印尺寸、打印后的最小字号）。

确定性：不写时间戳和随机数；元素与属性顺序固定；数字统一 render_svg.fmt；同样输入两次生成逐字节一致。
"""
from __future__ import annotations

import base64
import hashlib
import math
import re
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Iterable, Sequence

from . import __version__
from .checks import Finding, assert_clean, check_svg_text
from .errors import LV4Error, Overflow, SceneError
from .fill import chrome, chrome_table, compose, status_tag_key
from .html_checks import (check_board_html, check_deliverable_html, check_html_text, check_zero_script,  # noqa: F401
                          compare_visible_text, css_string, meta_text, scan_external, scan_script_safety,
                          visible_text, visible_text_hash)
from .measure import atom_spans
from .model import KIND_BY_PREFIX, VISUAL_STATUSES, Facts
from .render_svg import fmt, render as render_svg
from .scene import ID_RE, Scene, Text
from .style import COLOR_KEY_RE, Style, load_style

DELIVERABLE_AUDIENCES = ("judge", "client")
GAP_MODES = ("none", "brief", "full")
DEFAULT_GAP_MODE = {"judge": "none", "client": "brief", "board": "full"}


def resolve_gap_mode(gap_mode: str | None, audience: str) -> str:
    """解析缺口原因渲染模式：auto/None 按受众取默认值（judge=none, client=brief, board=full）。"""
    if gap_mode is None or gap_mode == "auto":
        return DEFAULT_GAP_MODE[audience]
    if gap_mode not in GAP_MODES:
        raise LV4Error(f"gap_mode={gap_mode!r} 只能是 auto、{'、'.join(GAP_MODES)}")
    return gap_mode

# --- A4 打印几何（CSS px：1in = 96px）---------------------------------------
PX_PER_MM = 96 / 25.4
A4_MM = (210.0, 297.0)
PAGE_MARGIN_MM = (12.0, 10.0, 12.0, 10.0)   # 上、右、下、左；上下各 12mm 放页眉页脚（一行 12px 字约 4.8mm）
FIT_SAFETY_PX = 6.0                          # 图高再留一点余量，防止取整把图挤到下一页
FIT_SAFETY_W_PX = 2.0                        # 图宽留余量（Chrome 的 A4 比 210mm 窄约 0.4px）

# 事实状态在图注里的说明顺序（confirmed 不需要说明）
NOTE_ORDER = tuple(s for s in VISUAL_STATUSES if s != "confirmed")
KIND_ORDER = tuple(KIND_BY_PREFIX.values())

CSP_DELIVERABLE = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'none'; img-src 'none'; "
                   "font-src 'none'; connect-src 'none'; media-src 'none'; object-src 'none'; frame-src 'none'; "
                   "base-uri 'none'; form-action 'none'")


def _csp_board(script: str) -> str:
    digest = base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode("ascii")
    return (f"default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-{digest}'; img-src 'none'; "
            "font-src 'none'; connect-src 'none'; media-src 'none'; object-src 'none'; frame-src 'none'; "
            "base-uri 'none'; form-action 'none'")


def _as_style(style) -> Style:
    return style if isinstance(style, Style) else load_style(style)


# ---------------------------------------------------------------------------
# 打印方案
# ---------------------------------------------------------------------------

def page_content_px(orient: str) -> tuple[float, float]:
    """A4 某方向下页边距以内的可印区（CSS px）。"""
    top, right, bottom, left = PAGE_MARGIN_MM
    w_mm, h_mm = A4_MM if orient == "portrait" else (A4_MM[1], A4_MM[0])
    return (w_mm - left - right) * PX_PER_MM, (h_mm - top - bottom) * PX_PER_MM


@dataclass(frozen=True)
class PrintPlan:
    orient: str            # portrait | landscape
    scale: float           # 打印缩放比（≤ 1，不放大）
    width_px: float        # 打印宽（CSS px）
    height_px: float
    min_text_px: float     # 图上最小字号
    printed_min_px: float  # 打印后的最小字号 = min_text_px × scale
    floor_px: float        # 打印字号下限


def print_plan(scene: Scene, style, print_min_px: float | None = None) -> PrintPlan:
    """选方向与缩放比：能 1:1 放进 A4 竖向就竖向，否则横向；都放不下取缩放比大的一边。
    打印后最小字号低于下限（默认 = 风格最小字号）抛 Overflow——不许靠缩印把字缩到下限以下。"""
    style = _as_style(style)
    floor = style.min_size if print_min_px is None else float(print_min_px)
    if not floor > 0:
        raise LV4Error(f"print_min_px={print_min_px!r} 必须为正")
    sizes = [t.size for t in scene.texts()]
    min_text = min(sizes) if sizes else math.inf
    scales = {}
    for orient in ("portrait", "landscape"):
        aw, ah = page_content_px(orient)
        scales[orient] = min(1.0, (aw - FIT_SAFETY_W_PX) / scene.width, (ah - FIT_SAFETY_PX) / scene.height)
    if scales["portrait"] >= 1.0:
        orient = "portrait"
    elif scales["landscape"] >= 1.0:
        orient = "landscape"
    else:
        orient = "portrait" if scales["portrait"] >= scales["landscape"] else "landscape"
    s = scales[orient]
    printed = min_text * s
    if printed < floor - 1e-6:
        pw, ph = page_content_px("portrait")
        lw, lh = page_content_px("landscape")
        raise Overflow(
            f"{scene.view_id}：画布 {scene.width:g}×{scene.height:g}px 放进 A4 要缩到 {s:.3f}，"
            f"图上最小字 {min_text:g}px 打印出来只有 {printed:.1f}px，低于下限 {floor:g}px（不许缩字号到下限以下）",
            [f"A4 竖向可印区 {pw - FIT_SAFETY_W_PX:.0f}×{ph - FIT_SAFETY_PX:.0f}px，"
             f"横向 {lw - FIT_SAFETY_W_PX:.0f}×{lh - FIT_SAFETY_PX:.0f}px；"
             "请排版把画布控制在可印区以内，或拆成几张图",
             "确需缩印，调用 deliverable(..., print_min_px=…)（命令行 --print-min-px）明示下限，并在交付说明里写明"],
            text=scene.view_id, width=scales[orient] * scene.width, size=min_text, needed=scene.width)
    return PrintPlan(orient, s, scene.width * s, scene.height * s, min_text, printed, floor)


# ---------------------------------------------------------------------------
# 写文字：只接受事实表引用、固定用语键、事实表顶层字段
# ---------------------------------------------------------------------------

_ALNUM = re.compile(r"^[A-Za-z0-9]+$")


def _text_html(text: str, atoms: bool = True) -> str:
    """转义；案号、日期、金额等不可拆整体包进 nowrap（纯字母数字串浏览器本来就不拆，不包）。"""
    if not atoms:
        return escape(text, quote=False)
    out, pos = [], 0
    for s, e in atom_spans(text):
        atom = text[s:e]
        if _ALNUM.match(atom):
            continue
        out.append(escape(text[pos:s], quote=False))
        out.append(f'<span class="lv-nb">{escape(atom, quote=False)}</span>')
        pos = e
    out.append(escape(text[pos:], quote=False))
    return "".join(out)


def _a(name: str, value) -> str:
    return f' {name}="{escape(str(value), quote=True)}"'


class _Writer:
    """生成带来源属性的元素。文字只能经由这里进入页面。"""

    def __init__(self, facts: Facts, style: Style):
        self.facts = facts
        self.style = style
        self.table = chrome_table()

    def _el(self, tag: str, src: str, text: str, cls: str | None, extra: str, atoms: bool) -> str:
        c = _a("class", cls) if cls else ""
        return f"<{tag}{c}{extra}{src}>{_text_html(text, atoms)}</{tag}>"

    def fill(self, ref: str | Sequence[str], *, tag: str = "span", cls: str | None = None,
             joiner: str | None = None, extra: str = "", atoms: bool = True) -> str:
        refs = (ref,) if isinstance(ref, str) else tuple(ref)
        text = compose(self.facts, refs, joiner)
        src = _a("data-fill", " ".join(refs)) + (_a("data-joiner", joiner) if joiner else "")
        return self._el(tag, src, text, cls, extra, atoms)

    def chrome(self, key: str, *, tag: str = "span", cls: str | None = None, extra: str = "",
               atoms: bool = True) -> str:
        return self._el(tag, _a("data-chrome", key), chrome(key), cls, extra, atoms)

    def board_label(self, rid: str, **kw) -> str:
        """作战板折叠区外按被引用的记录判定，不能沿用外层面板的权限。"""
        if self.facts.is_confidential(rid):
            return self.chrome("review.court_obtained", **kw)
        if self.facts.is_privacy_restricted(rid):
            return self.chrome("board.privacy", **kw)
        return self.fill(f"{rid}.label", **kw)

    def has(self, key: str) -> bool:
        return key in self.table

    def opt_chrome(self, key: str, **kw) -> str:
        """固定用语表里有这个键才写（待 root 增补的词条，见 ENGINE 报告）。"""
        return self.chrome(key, **kw) if self.has(key) else ""

    def meta(self, key: str, *, tag: str = "span", cls: str | None = None, extra: str = "",
             atoms: bool = True) -> str:
        return self._el(tag, _a("data-meta", key), meta_text(self.facts, key), cls, extra, atoms)

    def has_text(self, rid: str, path: str) -> bool:
        """记录字段存在且是非空文字（可选字段先问一声再取）。"""
        try:
            v = self.facts.resolve(f"{rid}.{path}")
        except LV4Error:
            return False
        return isinstance(v, str) and bool(v.strip())


def _status_sample(style: Style, status: str, w: float = 28, h: float = 14) -> str:
    """状态线型小样（与图例同一画法：legend.sample 角色色 + 状态线型；缺口空心）。"""
    ss = style.status(status)
    paint = style.role("legend.sample")
    sw = style.stroke("default") * ss.width_factor
    fill = style.color("paper") if ss.fill == "hollow" else paint.fill
    dash = ss.svg_dash()
    da = (_a("stroke-dasharray", dash) + _a("stroke-linecap", ss.linecap)) if dash else ""
    inset = sw / 2 + 0.5
    return (f'<svg class="lv-sample"{_a("width", fmt(w))}{_a("height", fmt(h))}'
            f'{_a("viewBox", f"0 0 {fmt(w)} {fmt(h)}")} aria-hidden="true">'
            f'<rect{_a("x", fmt(inset))}{_a("y", fmt(inset))}{_a("width", fmt(w - 2 * inset))}'
            f'{_a("height", fmt(h - 2 * inset))} rx="2"{_a("fill", fill)}{_a("stroke", paint.stroke)}'
            f'{_a("stroke-width", fmt(sw))}{da}/></svg>')


# ---------------------------------------------------------------------------
# 场景
# ---------------------------------------------------------------------------

def _check_scenes(scenes: Iterable[Scene], *, audience: str | None) -> tuple[Scene, ...]:
    scenes = tuple(scenes)
    if not scenes:
        raise SceneError("没有可出的图")
    problems: list[str] = []
    seen: set[str] = set()
    for sc in scenes:
        if not isinstance(sc, Scene):
            problems.append(f"{sc!r} 不是 Scene")
            continue
        if not ID_RE.match(sc.view_id) or "--" in sc.view_id:
            problems.append(f"view_id {sc.view_id!r} 不能用作页面编号")
        if sc.view_id in seen:
            problems.append(f"{sc.view_id} 重复")
        seen.add(sc.view_id)
        if sc.meta_get("finalized") != "1":
            problems.append(f"{sc.view_id}：场景没有经过 legend.finalize（缺标题带和图例带）")
        if audience is not None and sc.meta_get("audience") != audience:
            problems.append(f"{sc.view_id}：这张图是给 {sc.meta_get('audience') or '（未标受众）'} 的，"
                            f"不能放进 {audience} 版（按选图清单分受众出图）")
    if problems:
        raise SceneError("场景不能出 HTML", problems)
    return scenes


def _drawn(scene: Scene, facts: Facts) -> list[str]:
    return [r for r in scene.record_ids() if r in facts]


def _title_html(w: _Writer, scene: Scene, **kw) -> str:
    t = scene.find("title")
    if not isinstance(t, Text):
        return ""
    if t.chrome_key:
        return w.chrome(t.chrome_key, **kw)
    return w.fill(t.refs, joiner=t.joiner, **kw)


def _svg_findings(svg: str, facts: Facts, view_id: str) -> list[Finding]:
    return [Finding(f.code, f.severity, f"{view_id}：{f.message}", f.prims, f.refs)
            for f in check_svg_text(svg, facts)]


# ---------------------------------------------------------------------------
# 图注：状态说明与出处
# ---------------------------------------------------------------------------

def _current(facts: Facts, rid: str) -> bool:
    return rid in facts and facts.get(rid).lifecycle == "current"


def _note_detail(w: _Writer, rid: str, status: str, drawn: set[str], gap_mode: str, *,
                 external: bool = False) -> tuple[str, list[str]]:
    """某条非 confirmed 记录在图注里的说明：(分隔词键, 片段)。相关记录只引用本图画到的（不越过选图清单的排除）。

    gap_mode：
      none  — 不印任何记录的 gap_reason（含 gap、unknown、statement、inference、party_claim、disputed）；
      brief — 不印 gap_reason / detail.missing / detail.next_step（gap 项由外层只印 label 一句话简述）；
      full  — 全印 gap_reason 及 gap 的 detail.missing / detail.next_step。
    """
    f = w.facts
    rec = f.get(rid)
    parts: list[str] = []

    def add(sep_key: str, html: str) -> None:
        if parts:
            parts.append(w.chrome(sep_key))
        parts.append(html)

    def related(field: str) -> list[str]:
        return [x for x in rec.get(field) or ()
                if x in drawn and _current(f, x) and x != rid and not (external and f.is_restricted_external(x))]

    if status == "party_claim":
        tag_k = status_tag_key(f, rid, w.style)
        if tag_k in ("status.team_analysis", "status.transfer_opinion"):
            add("sep.comma", w.chrome(tag_k))
        if w.has_text(rid, "asserted_by"):
            add("sep.comma", w.fill(f"{rid}.asserted_by"))
        if gap_mode == "full" and w.has_text(rid, "gap_reason"):
            add("sep.comma", w.fill(f"{rid}.gap_reason"))
        return "sep.colon", parts
    if status == "statement":
        if w.has_text(rid, "asserted_by"):
            add("sep.comma", w.fill(f"{rid}.asserted_by"))
        if gap_mode == "full" and w.has_text(rid, "gap_reason"):
            add("sep.comma", w.fill(f"{rid}.gap_reason"))
        return "sep.colon", parts
    if status == "unknown":
        if gap_mode == "full" and w.has_text(rid, "gap_reason"):
            add("sep.comma", w.fill(f"{rid}.gap_reason"))
        return "sep.colon", parts
    if status == "disputed":
        for x in related("conflict_refs"):
            add("sep.pause", w.fill(f"{x}.label"))
        if gap_mode == "full" and w.has_text(rid, "gap_reason"):
            add("sep.comma", w.fill(f"{rid}.gap_reason"))
        return "sep.slash", parts
    if status == "inference":
        for x in related("context_refs"):
            add("sep.pause", w.fill(f"{x}.label"))
        if gap_mode == "full" and w.has_text(rid, "gap_reason"):
            add("sep.comma", w.fill(f"{rid}.gap_reason"))
        return "sep.colon", parts
    if status == "gap":
        if gap_mode == "full":
            if w.has_text(rid, "gap_reason"):
                add("sep.comma", w.fill(f"{rid}.gap_reason"))
            if w.has_text(rid, "detail.missing"):
                add("sep.comma", w.fill(f"{rid}.detail.missing"))
            if w.has_text(rid, "detail.next_step"):
                add("sep.comma", w.fill(f"{rid}.detail.next_step"))
        return "sep.colon", parts
    return "sep.colon", parts


def _notes_html(w: _Writer, rids: Sequence[str], gap_mode: str, *, external: bool = False) -> str:
    drawn = set(rids)
    blocks = []
    for st in NOTE_ORDER:
        recs = [r for r in rids if w.facts.status(r) == st]
        if not recs:
            continue
        head_tag = w.style.status(st).tag
        if st == "party_claim" and all(
                status_tag_key(w.facts, r, w.style) == "status.team_analysis" for r in recs):
            # 本段全为团队分析表：标题用团队分析，线型仍按 party_claim
            head_tag = "status.team_analysis"
        head = _status_sample(w.style, st) + w.chrome(head_tag)
        if st == "gap" and gap_mode == "none":
            # 法官版缺口只标“缺口”二字，不展开缺口原因、简述或下一步
            blocks.append(f'<div class="lv-note"{_a("data-status", st)}>\n<p class="lv-note-head">{head}</p>\n</div>')
            continue
        items = []
        conf_emitted = False
        for rid in recs:
            if external and w.facts.is_confidential(rid):
                if not conf_emitted:
                    items.append(f'<li class="lv-conf-note">{w.chrome("review.court_obtained")}</li>')
                    conf_emitted = True
                continue
            sep, detail = _note_detail(w, rid, st, drawn, gap_mode, external=external)
            body = w.fill(f"{rid}.label")
            if detail:
                body += w.chrome(sep) + "".join(detail)
            items.append(f'<li{_a("data-rec", rid)}>{body}</li>')
        blocks.append(f'<div class="lv-note"{_a("data-status", st)}>\n<p class="lv-note-head">{head}</p>\n'
                      f'<ul>\n' + "\n".join(items) + "\n</ul>\n</div>")
    computed = [r for r in rids if w.facts.is_computed(r)]
    if computed:
        items = []
        conf_emitted = False
        for rid in computed:
            if external and w.facts.is_confidential(rid):
                if not conf_emitted:
                    items.append(f'<li class="lv-conf-note">{w.chrome("review.court_obtained")}</li>')
                    conf_emitted = True
                continue
            rec = w.facts.get(rid)
            inputs = [x for x in rec.get("context_refs") or ()
                      if x in drawn and _current(w.facts, x) and x != rid
                      and not (external and w.facts.is_restricted_external(x))]
            body = w.fill(f"{rid}.label")
            if inputs:
                inp_html = w.chrome("sep.pause").join(w.fill(f"{x}.label") for x in inputs)
                body += w.chrome("sep.colon") + inp_html
            items.append(f'<li{_a("data-rec", rid)}>{body}</li>')
        head = _status_sample(w.style, "confirmed") + w.chrome("flag.computed")
        blocks.append(f'<div class="lv-note" data-status="confirmed" data-computed="1">\n'
                      f'<p class="lv-note-head">{head}</p>\n'
                      f'<ul>\n' + "\n".join(items) + "\n</ul>\n</div>")
    return "\n".join(blocks)


def _doc_pages(w: _Writer, rids: Sequence[str], *, external: bool = False) -> tuple[dict[str, dict[int | None, str]], bool]:
    """本图记录引用到的来源文书 -> ({doc_id: {页码: 取该页码的引用}}, 是否有法院调取保密材料)。"""
    docs: dict[str, dict[int | None, str]] = {}
    has_conf = False
    for rid in rids:
        if external and w.facts.is_confidential(rid):
            has_conf = True
            continue
        for i, s in enumerate(w.facts.get(rid).sources):
            doc_id = s["doc_id"]
            if external and w.facts.is_confidential_source(doc_id):
                has_conf = True
                continue
            pages = docs.setdefault(doc_id, {})
            pg = s.get("page")
            if pg not in pages:
                pages[pg] = f"{rid}.sources.{i}.page|int"
    return docs, has_conf


def _pages_html(w: _Writer, pages: dict[int | None, str]) -> str:
    nums = sorted(p for p in pages if p is not None)
    if not nums:
        return ""
    seg = [w.chrome("source.page_prefix")]
    for j, pg in enumerate(nums):
        if j:
            seg.append(w.chrome("sep.pause"))
        seg.append(w.fill(pages[pg]))
    seg.append(w.chrome("source.page_suffix"))
    return '<span class="lv-pages">' + "".join(seg) + "</span>"


def _case_no_html(w: _Writer, doc_id: str, cls: str | None = "lv-caseno") -> str:
    """来源文书的案号（标题里已含案号就不重复）。"""
    src = w.facts.source(doc_id)
    cn = src.get("case_no")
    if not isinstance(cn, str) or not cn.strip() or re.sub(r"\s", "", cn) in re.sub(r"\s", "", src["title"]):
        return ""
    body = w.chrome("source.case_no") + w.chrome("sep.colon") + w.fill(f"src:{doc_id}.case_no")
    return f'<span{_a("class", cls)}>{body}</span>' if cls else body


def _sources_html(w: _Writer, rids: Sequence[str], *, external: bool = False, withheld: bool = False) -> str:
    docs, has_conf = _doc_pages(w, rids, external=external)
    has_conf = has_conf or withheld
    order = {s["doc_id"]: i for i, s in enumerate(w.facts.sources())}
    head = w.chrome("source.heading", tag="h2")
    if not docs and not has_conf:
        return f'<div class="lv-sources">\n{head}\n{w.chrome("source.none", tag="p")}\n</div>'
    items = []
    for doc_id in sorted(docs, key=lambda d: (order.get(d, 1 << 30), d)):
        items.append(f'<li class="lv-src"{_a("data-doc", doc_id)}>' + w.fill(f"src:{doc_id}.title", cls="lv-doc")
                     + _case_no_html(w, doc_id) + _pages_html(w, docs[doc_id]) + "</li>")
    if has_conf:
        items.append(f'<li class="lv-src lv-conf-src">{w.chrome("review.court_obtained")}</li>')
    return f'<div class="lv-sources">\n{head}\n<ul>\n' + "\n".join(items) + "\n</ul>\n</div>"


# ---------------------------------------------------------------------------
# CSS
# ---------------------------------------------------------------------------

def _css_vars(style: Style) -> str:
    """颜色令牌 → CSS 变量。键名只收载入时校验过的写法（小写字母数字下划线），值统一 #RRGGBB；
    键名不合规的一律不写（红队：借颜色令牌的键名往交付件注入任意 CSS）。"""
    lines = [f"  --lv-{name}: {style.color(name)};" for name in style.raw()["colors"]
             if isinstance(name, str) and COLOR_KEY_RE.match(name)]
    return ":root {\n" + "\n".join(lines) + "\n}"


def _deliverable_css(w: _Writer, audience: str) -> str:
    st = w.style
    sans, serif = st.font_stack("sans"), st.font_stack("serif")
    title_fam = st.font_stack(st.title_family)
    lh = fmt(st.line_height)
    small, label, body, sub, title = (fmt(st.size(k)) for k in ("small", "label", "node", "subtitle", "title"))
    top, right, bottom, left = (fmt(v) for v in PAGE_MARGIN_MM)
    f = w.facts

    def box(content: str, extra: str = "", color: str = "muted") -> str:
        return (f"content: {content}; font-family: {sans}; font-size: {small}px; line-height: {lh}; "
                f"color: {st.color(color)};{extra}")

    matter = css_string(meta_text(f, "matter_label"))
    draft = css_string(chrome("review.draft"))
    not_final = css_string(chrome("review.not_final"))
    aud = css_string(chrome(f"audience.{audience}"))
    dot = css_string(chrome("sep.dot"))
    if audience == "client" and w.has("audience.client_contact"):
        aud = f"{aud} {dot} {css_string(chrome('audience.client_contact'))}"
    ver = css_string(meta_text(f, "version.label"))
    pre, suf = css_string(chrome("source.page_prefix")), css_string(chrome("source.page_suffix"))
    top_right = draft if f.frozen else f"{draft} {dot} {css_string(chrome('review.unconfirmed'))}"
    return f"""{_css_vars(st)}
@page {{
  size: A4 portrait;
  margin: {top}mm {right}mm {bottom}mm {left}mm;
  @top-left {{ {box(matter, " vertical-align: bottom;")} }}
  @top-right {{ {box(top_right, " vertical-align: bottom; font-weight: 600;", "ink")} }}
  @bottom-left {{ {box(not_final, " vertical-align: top;")} }}
  @bottom-center {{ {box(f"{aud} {dot} {ver}", " vertical-align: top;")} }}
  @bottom-right {{ {box(f"{pre} counter(page) {suf}", " vertical-align: top;")} }}
}}
@page lv-landscape {{ size: A4 landscape; }}
*, *::before, *::after {{ box-sizing: border-box; }}
html {{ background: var(--lv-lane); color: var(--lv-ink); font-family: {sans}; font-size: {body}px; line-height: {lh};
  line-break: strict; word-break: normal; overflow-wrap: break-word; overflow-x: clip; -webkit-text-size-adjust: 100%; }}
body {{ margin: 0; padding: 24px 16px; overflow-x: clip; }}
.lv-head {{ max-width: 210mm; margin: 0 auto 16px; }}
.lv-tags {{ display: flex; flex-wrap: wrap; gap: 8px; margin: 0 0 4px; font-size: {small}px; }}
.lv-draft {{ font-weight: 600; border: 1px solid var(--lv-ink); padding: 0 8px; }}
.lv-unconfirmed {{ font-weight: 600; border: 1px dashed var(--lv-ink); padding: 0 8px; }}
.lv-aud {{ color: var(--lv-muted); }}
.lv-matter {{ font-family: {title_fam}; font-size: {title}px; font-weight: 600; margin: 0 0 4px; text-wrap: balance; }}
.lv-headmeta {{ display: flex; flex-wrap: wrap; gap: 4px 16px; margin: 0; font-size: {small}px; color: var(--lv-muted); }}
main {{ display: block; }}
.lv-sheet {{ background: var(--lv-paper); border: 1px solid var(--lv-rule); margin: 0 auto 24px;
  padding: {top}mm {right}mm {bottom}mm {left}mm; }}
.lv-sheet.lv-portrait {{ max-width: 210mm; }}
.lv-sheet.lv-landscape {{ max-width: 297mm; page: lv-landscape; }}
.lv-fig {{ margin: 0; }}
.lv-svgbox {{ overflow-x: auto; }}
.lv-svgbox > svg {{ display: block; max-width: none; }}
.lv-cap {{ margin-top: 12px; font-size: {label}px; }}
.lv-cap-title {{ font-family: {title_fam}; margin: 0 0 4px; font-weight: 600; }}
.lv-cap h2, .lv-note-head {{ display: flex; align-items: center; gap: 8px; font-size: {label}px; font-weight: 600;
  margin: 8px 0 4px; }}
.lv-cap ul {{ list-style: none; margin: 0; padding: 0; }}
.lv-cap li {{ margin: 4px 0; break-inside: avoid; }}
.lv-landscape .lv-sources ul {{ columns: 2; column-gap: 24px; }}
.lv-caseno, .lv-pages {{ margin-left: 8px; }}
.lv-sample {{ flex: none; }}
.lv-nb {{ white-space: nowrap; }}
.lv-quote {{ font-family: {serif}; }}
@media print {{
  html {{ background: none; overflow: visible; }}
  body {{ padding: 0; overflow: visible; }}
  .lv-head {{ display: none; }}
  .lv-sheet {{ border: 0; margin: 0; padding: 0; max-width: none; break-before: page; }}
  main > .lv-sheet:first-of-type {{ break-before: auto; }}
  .lv-svgbox {{ overflow: visible; break-inside: avoid; }}
  .lv-svgbox > svg {{ width: var(--lv-pw); height: var(--lv-ph); }}
  .lv-cap {{ break-inside: avoid; }}
  .lv-cap h2, .lv-note-head, .lv-cap-title {{ break-after: avoid; }}
  .lv-cap li {{ break-inside: avoid; }}
  .lv-cap ul {{ orphans: 3; widows: 3; }}
}}"""


def _board_css(w: _Writer) -> str:
    st = w.style
    sans, serif = st.font_stack("sans"), st.font_stack("serif")
    title_fam = st.font_stack(st.title_family)
    lh = fmt(st.line_height)
    small, label, body, sub = (fmt(st.size(k)) for k in ("small", "label", "node", "subtitle"))
    return f"""{_css_vars(st)}
*, *::before, *::after {{ box-sizing: border-box; }}
html {{ background: var(--lv-lane); color: var(--lv-ink); font-family: {sans}; font-size: {body}px; line-height: {lh};
  line-break: strict; word-break: normal; overflow-wrap: break-word; overflow-x: clip; -webkit-text-size-adjust: 100%; }}
body {{ margin: 0; overflow-x: clip; }}
button, select, input {{ font-family: {sans}; font-size: {label}px; line-height: {lh}; color: var(--lv-ink); }}
button {{ background: var(--lv-paper); border: 1px solid var(--lv-rule); border-radius: 4px; padding: 4px 12px;
  cursor: pointer; text-align: left; }}
button:hover, button:focus-visible {{ border-color: var(--lv-muted); }}
button:active {{ opacity: 0.8; }}
button:disabled {{ opacity: 0.45; cursor: not-allowed; }}
select {{ background: var(--lv-paper); border: 1px solid var(--lv-rule); border-radius: 4px; padding: 4px;
  max-width: 100%; }}
.lv-bar {{ position: sticky; top: 0; z-index: 2; display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 16px;
  padding: 12px 16px; background: var(--lv-paper); border-bottom: 1px solid var(--lv-rule); }}
.lv-bar h1 {{ font-family: {title_fam}; font-size: {sub}px; margin: 0; text-wrap: balance; }}
.lv-matter {{ margin: 0; font-weight: 600; }}
.lv-ver {{ margin: 0; font-size: {small}px; color: var(--lv-muted); border: 1px solid var(--lv-rule); padding: 0 8px;
  border-radius: 4px; }}
.lv-unconfirmed {{ margin: 0; font-size: {small}px; font-weight: 600; border: 1px dashed var(--lv-ink); padding: 0 8px;
  border-radius: 4px; }}
.lv-wrap {{ display: grid; grid-template-columns: 220px minmax(0, 1fr) 340px; gap: 16px; padding: 16px;
  align-items: start; }}
.lv-panel {{ position: sticky; top: 64px; max-height: calc(100vh - 80px); overflow: auto; background: var(--lv-paper);
  border: 1px solid var(--lv-rule); padding: 8px 12px 12px; }}
.lv-panel h2 {{ font-size: {label}px; margin: 12px 0 4px; color: var(--lv-muted); text-wrap: balance; }}
.lv-fset {{ margin: 0 0 8px; }}
.lv-chk {{ display: flex; align-items: center; gap: 8px; margin: 4px 0; cursor: pointer; }}
.lv-figlist {{ display: flex; flex-direction: column; gap: 4px; }}
.lv-figs {{ display: flex; flex-direction: column; gap: 16px; min-width: 0; }}
.lv-figbox {{ background: var(--lv-paper); border: 1px solid var(--lv-rule); scroll-margin-top: 64px; }}
.lv-tools {{ display: flex; gap: 8px; padding: 8px; border-bottom: 1px solid var(--lv-rule); }}
.lv-viewport {{ overflow: auto; max-height: 78vh; }}
.lv-viewport.lv-grab {{ cursor: grabbing; user-select: none; }}
.lv-viewport > svg {{ display: block; max-width: none; }}
.lv-figs svg [data-ref]:not([data-ref=""]) {{ cursor: pointer; }}
.lv-figs svg .lv-off, .lv-figs svg .lv-off + .lv-hit {{ display: none; }}
.lv-figs svg .lv-dim {{ opacity: 0.18; }}
.lv-figs svg .lv-dim .lv-dim {{ opacity: 1; }}
.lv-figs svg .lv-sel {{ filter: drop-shadow(0 0 2px var(--lv-ink)); }}
.lv-rec {{ border-top: 1px solid var(--lv-rule); margin-top: 8px; padding-top: 8px; }}
.lv-rec h3 {{ font-size: {body}px; margin: 0; }}
.lv-rec-id {{ margin: 0; font-size: {small}px; color: var(--lv-muted); }}
.lv-kv {{ margin: 8px 0; }}
.lv-kv > div {{ display: grid; grid-template-columns: 5.5em minmax(0, 1fr); gap: 0 8px; padding: 1px 0; }}
.lv-kv dt {{ font-size: {small}px; color: var(--lv-muted); padding-top: 1px; }}
.lv-kv dd {{ margin: 0; min-width: 0; }}
.lv-kv .lv-sample {{ vertical-align: -2px; margin-right: 4px; }}
.lv-rec-note {{ margin: 4px 0; }}
.lv-rec h4 {{ font-size: {label}px; margin: 12px 0 4px; color: var(--lv-muted); }}
.lv-srcs {{ list-style: none; margin: 0; padding: 0; }}
.lv-src {{ border: 1px solid var(--lv-rule); border-radius: 4px; margin: 8px 0; padding: 4px 8px; }}
.lv-src p {{ margin: 4px 0; }}
.lv-quote {{ font-family: {serif}; }}
.lv-flag {{ display: inline-block; font-family: {sans}; font-size: {small}px; border: 1px solid var(--lv-rule);
  border-radius: 4px; padding: 0 4px; margin: 0 4px 4px 0; }}
.lv-link {{ border: 0; padding: 0; margin: 0 8px 4px 0; background: none; text-decoration: underline; }}
.lv-src .lv-pages {{ margin-left: 8px; }}
.lv-nb {{ white-space: nowrap; }}
.lv-sample {{ flex: none; }}
.lv-conf-box {{ border: 1px dashed var(--lv-muted); border-radius: 4px; padding: 6px 8px; margin: 8px 0; background: var(--lv-lane); }}
.lv-conf-sum {{ cursor: pointer; font-weight: 600; font-size: {label}px; color: var(--lv-ink); }}
.lv-conf-fig {{ border-top: 1px solid var(--lv-rule); }}
.lv-conf-fig > summary {{ cursor: pointer; font-weight: 600; font-size: {label}px; padding: 8px 12px; color: var(--lv-ink); background: var(--lv-lane); }}
@media (max-width: 1100px) {{
  .lv-wrap {{ grid-template-columns: minmax(0, 1fr); }}
  .lv-panel {{ position: static; max-height: none; }}
}}
@media print {{
  html, body {{ overflow: visible; }}
  .lv-filters, .lv-side, .lv-tools {{ display: none; }}
  .lv-viewport {{ max-height: none; overflow: visible; }}
}}"""


# ---------------------------------------------------------------------------
# 交付件（法官版、客户版）
# ---------------------------------------------------------------------------

def _head(w: _Writer, audience: str, csp: str, css: str, *, gap_mode: str | None = None) -> str:
    f = w.facts
    gm = _a("data-gap-mode", gap_mode) if gap_mode else ""
    return ("<!doctype html>\n"
            f'<html lang="zh-CN"{_a("data-audience", audience)}{gm}{_a("data-case", f.case_id)}'
            f'{_a("data-facts-version", f.version_label)}{_a("data-facts-sha256", f.sha256 or "")}>\n'
            "<head>\n"
            '<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            f'<meta http-equiv="Content-Security-Policy"{_a("content", csp)}>\n'
            '<meta name="referrer" content="no-referrer">\n'
            f'<meta name="generator"{_a("content", f"lv4/{__version__}")}>\n'
            f'{w.meta("matter_label", tag="title", atoms=False)}\n'
            f"<style>\n{css}\n</style>\n"
            "</head>\n")


def deliverable(scenes: Iterable[Scene], facts: Facts, audience: str, style, *,
                print_min_px: float | None = None, gap_mode: str | None = "auto") -> str:
    """法官版或客户版单文件 HTML（零脚本、零外链、A4 打印、每页“审阅稿”、图下列出处）。不合格抛错，不出半成品。"""
    style = _as_style(style)
    if audience not in DELIVERABLE_AUDIENCES:
        raise LV4Error(f"交付件只有 {'、'.join(DELIVERABLE_AUDIENCES)} 两种受众；律师作战板请用 board()")
    gm = resolve_gap_mode(gap_mode, audience)
    scenes = _check_scenes(scenes, audience=audience)
    for sc in scenes:
        bad_priv = [r for r in _drawn(sc, facts) if facts.is_privacy_restricted(r)]
        if bad_priv:
            raise SceneError(f"{sc.view_id}：{', '.join(bad_priv)} 含隐私限制信息，不得进入对外版（{audience}）")
    w = _Writer(facts, style)
    findings: list[Finding] = []
    sheets = []
    for sc in scenes:
        plan = print_plan(sc, style, print_min_px)
        svg = render_svg(sc, style)
        findings.extend(_svg_findings(svg, facts, sc.view_id))
        rids = _drawn(sc, facts)
        notes = _notes_html(w, rids, gm, external=True)
        # 图注开头重复图题：图注放不下同一页时整块挪到下一页（break-inside: avoid），挪过去也认得出是哪张图的
        cap_title = _title_html(w, sc, tag="p", cls="lv-cap-title")
        caption = (cap_title + "\n" if cap_title else "") + (notes + "\n" if notes else "") + _sources_html(
            w, rids, external=True, withheld=bool(sc.meta_get("withheld_time_records")))
        dims = f"--lv-pw:{fmt(plan.width_px)}px;--lv-ph:{fmt(plan.height_px)}px"
        sheets.append(
            f'<section class="lv-sheet lv-{plan.orient}"{_a("id", f"sheet-{sc.view_id}")}{_a("data-view", sc.view_id)}'
            f'{_a("data-type", sc.type)}{_a("data-orient", plan.orient)}{_a("data-print-scale", fmt(plan.scale))}'
            f'{_a("data-print-min-px", fmt(plan.printed_min_px))}{_a("style", dims)}>\n'
            '<figure class="lv-fig">\n'
            f'<div class="lv-svgbox">\n{svg}</div>\n'
            f'<figcaption class="lv-cap">\n{caption}\n</figcaption>\n'
            "</figure>\n"
            "</section>")
    unconf = w.chrome("review.unconfirmed", cls="lv-unconfirmed") if not facts.frozen else ""
    aud_html = w.chrome(f"audience.{audience}", cls="lv-aud")
    if audience == "client" and w.has("audience.client_contact"):
        aud_html += w.chrome("sep.dot", cls="lv-aud") + w.chrome("audience.client_contact", cls="lv-aud")
    header = ('<header class="lv-head">\n'
              f'<p class="lv-tags">{w.chrome("review.draft", cls="lv-draft")}{unconf}'
              f'{aud_html}</p>\n'
              f'{w.meta("matter_label", tag="h1", cls="lv-matter")}\n'
              f'<p class="lv-headmeta">{w.chrome("review.not_final")}{w.meta("version.label", cls="lv-ver")}</p>\n'
              "</header>\n")
    html = (_head(w, audience, CSP_DELIVERABLE, _deliverable_css(w, audience), gap_mode=gm)
            + f'<body class="lv-deliverable">\n{header}<main>\n' + "\n".join(sheets) + "\n</main>\n</body>\n</html>\n")
    findings.extend(check_deliverable_html(html, facts, style))
    assert_clean(findings, f"{audience} 版 HTML ")
    return html


# ---------------------------------------------------------------------------
# 律师作战板
# ---------------------------------------------------------------------------

def _stage_key(rec) -> str | None:
    v = rec.get("stage_key")
    if not v and rec.kind == "stage":
        v = rec.detail.get("stage_key")
    return v if isinstance(v, str) and v else None


def _kv(head: str, value: str) -> str:
    return f"<div>{head}<dd>{value}</dd></div>" if head else f"<div><dd>{value}</dd></div>"


def _dt(w: _Writer, key: str, fallback: str | None = None) -> str:
    if w.has(key):
        return w.chrome(key, tag="dt")
    if fallback and w.has(fallback):
        return w.chrome(fallback, tag="dt")
    return "<dt></dt>"


def _date_html(w: _Writer, rid: str, path: str) -> str:
    try:
        v = w.facts.resolve(f"{rid}.{path}")
    except LV4Error:
        return ""
    if not hasattr(v, "get"):
        return ""
    if v.get("precision") == "unknown" or not v.get("value"):
        if v.get("not_before") or v.get("not_after"):
            return w.fill(f"{rid}.{path}|date")
        return w.chrome("date.unknown")
    return w.fill(f"{rid}.{path}|date")


def _related_buttons(w: _Writer, ids: Sequence[str], panel_ids: set[str]) -> str:
    """相关记录（冲突、前提）：有面板的做成可点的跳转；已被取代的不列。保密/隐私记录按钮只显脱敏标题。"""
    out = []
    for x in ids:
        if not _current(w.facts, x):
            continue
        label = w.board_label(x)
        if x in panel_ids:
            out.append(f'<button type="button" class="lv-link"{_a("data-goto", x)}>{label}</button>')
        else:
            out.append(label)
    return "".join(out)


def _panel(w: _Writer, rid: str, stage_rec: dict[str, str], panel_ids: set[str], gap_mode: str = "full") -> str:
    f, st = w.facts, w.style
    rec = f.get(rid)
    status = f.status(rid)
    stage = _stage_key(rec)
    rows: list[str] = []
    if status == "party_claim":
        st_label = w.chrome(status_tag_key(f, rid, st) or st.status(status).legend)
    elif status == "confirmed" and f.is_computed(rid):
        st_label = w.chrome(st.status(status).legend) + w.chrome("sep.space") + w.chrome("flag.computed", cls="lv-flag")
    else:
        st_label = w.chrome(st.status(status).legend)
    rows.append(_kv(w.chrome("legend.status", tag="dt"), _status_sample(st, status) + st_label))
    rows.append(_kv(w.chrome("legend.category", tag="dt"), w.chrome(f"kind.{rec.kind}")))
    when = ""
    if rec.kind == "event":
        when = _date_html(w, rid, "detail.date")
    elif rec.kind == "period":
        a, b = _date_html(w, rid, "detail.start"), _date_html(w, rid, "detail.end")
        when = a + (w.chrome("sep.to") + b if a and b else b)
    elif rec.kind == "relation" and rec.detail.get("since"):
        a = _date_html(w, rid, "detail.since")
        b = _date_html(w, rid, "detail.until") if rec.detail.get("until") else ""
        when = a + (w.chrome("sep.to") + b if b else "")
    if when:
        rows.append(_kv(w.chrome("axis.time", tag="dt"), when))
    money = ""
    if rec.kind == "amount":
        money = w.fill(f"{rid}.detail.value|money")
    elif rec.kind == "flow":
        aref = rec.detail.get("amount_ref")
        if aref and f.is_restricted_external(aref):
            rows.append(_kv(w.chrome("axis.amount", tag="dt"), w.board_label(aref)))
        else:
            money = w.fill(f"{aref or rid}.detail.value|money")
    if money:
        rows.append(_kv(w.chrome("axis.amount", tag="dt"), money + w.chrome("unit.yuan")))
    if stage and stage in stage_rec and rec.kind != "stage":
        rows.append(_kv(w.chrome("kind.stage", tag="dt"), w.board_label(stage_rec[stage])))
    case_ref = rec.get("case_ref")
    if case_ref and case_ref in f and rec.kind != "case":
        rows.append(_kv(w.chrome("kind.case", tag="dt"), w.board_label(case_ref)))
    if (status in ("statement", "party_claim") or rec.record_type == "source_statement") and w.has_text(rid, "asserted_by"):
        rows.append(_kv(_dt(w, "board.asserted_by"), w.fill(f"{rid}.asserted_by")))
    if gap_mode == "full":
        if w.has_text(rid, "gap_reason"):
            rows.append(_kv(_dt(w, "board.reason"), w.fill(f"{rid}.gap_reason")))
        if rec.kind == "gap":
            if w.has_text(rid, "detail.missing"):
                rows.append(_kv(_dt(w, "board.missing"), w.fill(f"{rid}.detail.missing")))
            if w.has_text(rid, "detail.next_step"):
                rows.append(_kv(_dt(w, "board.next_step"), w.fill(f"{rid}.detail.next_step")))
    conflicts = _related_buttons(w, rec.get("conflict_refs") or (), panel_ids)
    if conflicts:
        rows.append(_kv(_dt(w, "board.conflicts", "status.disputed"), conflicts))
    premises = _related_buttons(w, rec.get("context_refs") or (), panel_ids)
    if premises:
        # 算出来的金额（derived_value / 可复算）标计算依据；一般推断标推断前提；其余标相关记录
        if f.is_computed(rid) or "derived_value" in rec.flags:
            head = _dt(w, "board.derived_from")
        elif rec.record_type == "inference":
            head = _dt(w, "board.premises", "status.inference")
        else:
            head = _dt(w, "board.context")
        rows.append(_kv(head, premises))
    flags = []
    for i, flag in enumerate(rec.flags):
        key = f"flag.{flag}"
        flags.append(w.chrome(key, cls="lv-flag") if w.has(key) else w.fill(f"{rid}.flags.{i}", cls="lv-flag"))
    if flags:
        rows.append(_kv(_dt(w, "board.flags"), "".join(flags)))
    minimized = "privacy_minimized" in rec.flags and not f.is_restricted_external(rid)
    note_row = ""
    if w.has_text(rid, "confirm_note"):
        note_row = _kv(_dt(w, "board.confirm_note"), w.fill(f"{rid}.confirm_note"))
        if not minimized:
            rows.append(note_row)
    srcs = []
    for i, s in enumerate(rec.sources):
        doc = s["doc_id"]
        page = ""
        if s.get("page") is not None:
            page = ('<span class="lv-pages">' + w.chrome("source.page_prefix")
                    + w.fill(f"{rid}.sources.{i}.page|int") + w.chrome("source.page_suffix") + "</span>")
        case_no = _case_no_html(w, doc, cls=None)
        srcs.append('<li class="lv-src">'
                    f'<p>{w.chrome("source.document")}{w.chrome("sep.colon")}{w.fill(f"src:{doc}.title")}{page}</p>'
                    + (f"<p>{case_no}</p>" if case_no else "")
                    + f'<p>{w.chrome("source.quote")}{w.chrome("sep.colon")}'
                      f'{w.fill(f"{rid}.sources.{i}.quote", cls="lv-quote")}</p></li>')
    src_html = ('<ul class="lv-srcs">\n' + "\n".join(srcs) + "\n</ul>") if srcs else w.chrome("source.none", tag="p")
    is_conf = f.is_confidential(rid)
    is_priv = f.is_privacy_restricted(rid)
    if minimized and (srcs or note_row):
        # 隐私代称记录：图上用代称，出处原文和核定说明里有真名——收进默认折叠的保密框（0.3.0）
        src_html = ('<details class="lv-conf-box">\n'
                    f'<summary class="lv-conf-sum">{w.chrome("board.privacy")}</summary>\n'
                    + ('<dl class="lv-kv">\n' + note_row + "\n</dl>\n" if note_row else "")
                    + src_html + "\n</details>")
    attrs = (_a("id", f"rec-{rid}") + ' class="lv-rec"' + _a("data-rec", rid) + _a("data-status", status)
             + _a("data-kind", rec.kind) + _a("data-stage", stage or "")
             + (_a("data-confidential", "1") if is_conf else "")
             + (_a("data-privacy", "1") if is_priv else ""))
    if is_conf or is_priv:
        banner_key = "board.confidential" if is_conf else "board.privacy"
        head_key = "review.court_obtained" if is_conf else "board.privacy"
        return (f"<section{attrs} hidden>\n"
                f'{w.chrome(head_key, tag="h3")}\n'
                f'<details class="lv-conf-box">\n'
                f'<summary class="lv-conf-sum">{w.chrome(banner_key)}</summary>\n'
                f'{w.fill(f"{rid}.id", tag="p", cls="lv-rec-id")}\n'
                f'{w.fill(f"{rid}.label", tag="p", cls="lv-rec-note")}\n'
                '<dl class="lv-kv">\n' + "\n".join(rows) + "\n</dl>\n"
                f'{w.chrome("source.heading", tag="h4")}\n{src_html}\n'
                "</details>\n"
                "</section>")
    return (f"<section{attrs} hidden>\n"
            f'{w.fill(f"{rid}.label", tag="h3")}\n'
            f'{w.fill(f"{rid}.id", tag="p", cls="lv-rec-id")}\n'
            '<dl class="lv-kv">\n' + "\n".join(rows) + "\n</dl>\n"
            f'{w.chrome("source.heading", tag="h4")}\n{src_html}\n'
            "</section>")


BOARD_JS = r"""(function () {
  "use strict";
  var d = document;
  function all(sel, root) { return Array.prototype.slice.call((root || d).querySelectorAll(sel)); }
  function refs(el) { var v = el.getAttribute("data-ref") || ""; return v ? v.split(",") : []; }
  var side = d.getElementById("lv-side");
  var panels = {}, meta = {};
  all("section.lv-rec[data-rec]", side).forEach(function (s) {
    var rid = s.getAttribute("data-rec");
    panels[rid] = s;
    meta[rid] = { s: s.getAttribute("data-status") || "", k: s.getAttribute("data-kind") || "",
                  g: s.getAttribute("data-stage") || "" };
  });
  var items = all(".lv-figs svg [data-ref]").filter(function (el) { return refs(el).length > 0; });
  var conns = all(".lv-figs svg [data-src], .lv-figs svg [data-dst]");
  var marks = all(".lv-figs svg [data-records]").filter(function (el) { return refs(el).length === 0; });
  var selected = [];
  var focusable = { rect: 1, ellipse: 1, polygon: 1, line: 1, polyline: 1, path: 1 };
  items.forEach(function (el) {
    var tag = el.tagName.toLowerCase();
    if (focusable[tag]) { el.setAttribute("tabindex", "0"); }
    var thin = tag === "line" || tag === "polyline" || (tag === "path" && el.getAttribute("fill") === "none");
    if (!thin) { return; }
    var hit = el.cloneNode(false);
    ["id", "class", "tabindex", "marker-start", "marker-end", "stroke-dasharray", "stroke-linecap"].forEach(
      function (a) { hit.removeAttribute(a); });
    hit.setAttribute("class", "lv-hit");
    hit.setAttribute("stroke", "transparent");
    hit.setAttribute("stroke-width", "12");
    hit.setAttribute("fill", "none");
    el.parentNode.insertBefore(hit, el.nextSibling);
  });

  function showRecords(rids, reveal) {
    selected.forEach(function (el) { el.classList.remove("lv-sel"); });
    selected = [];
    Object.keys(panels).forEach(function (k) { panels[k].hidden = true; });
    var want = {};
    rids.forEach(function (r) { want[r] = true; });
    items.forEach(function (el) {
      if (want[refs(el)[0]]) { el.classList.add("lv-sel"); selected.push(el); }
    });
    var first = null;
    rids.forEach(function (r) {
      var p = panels[r];
      if (p) { p.hidden = false; if (!first) { first = p; } }
    });
    side.setAttribute("data-selected", rids.join(","));
    if (first) { first.scrollIntoView({ block: "nearest" }); }
    if (reveal && selected.length) { selected[0].scrollIntoView({ block: "center", inline: "center" }); }
  }

  var sBoxes = all('input[data-filter="status"]');
  var kBoxes = all('input[data-filter="kind"]');
  var stageSel = d.querySelector('select[data-filter="stage"]');
  function checked(boxes) {
    var o = {};
    boxes.forEach(function (b) { if (b.checked) { o[b.value] = true; } });
    return o;
  }
  function apply() {
    var onS = checked(sBoxes), onK = checked(kBoxes), stage = stageSel ? stageSel.value : "";
    var hidden = new Set();
    items.forEach(function (el) {
      var m = meta[refs(el)[0]];
      var hide = !!m && (!onS[m.s] || !onK[m.k]);
      var dim = !!stage && !(m && m.g === stage);
      if (hide) { hidden.add(el); }
      el.classList.toggle("lv-off", hide);
      el.classList.toggle("lv-dim", dim && !hide);
    });
    conns.forEach(function (el) {
      var endOff = [el.getAttribute("data-src"), el.getAttribute("data-dst")].some(function (id) {
        var t = id ? d.getElementById(id) : null;
        return !!(t && t.closest(".lv-off"));
      });
      el.classList.toggle("lv-off", hidden.has(el) || endOff);
      // 端点被隐藏的连线：连同它的文字、标注词（同一记录的组）一起隐藏，免得文字悬空
      var g = el.parentNode;
      if (endOff && g && g.tagName && g.tagName.toLowerCase() === "g" &&
          g.getAttribute("data-ref") === el.getAttribute("data-ref")) {
        g.classList.add("lv-off");
      }
    });
    // 时间轴上的标记（没有 data-ref，只记 data-records）：它的事件都被筛掉时一并隐藏
    marks.forEach(function (el) {
      var rs = (el.getAttribute("data-records") || "").split(" ").filter(function (x) { return !!x; });
      var off = rs.length > 0 && rs.every(function (r) {
        var m = meta[r];
        return !!m && (!onS[m.s] || !onK[m.k]);
      });
      el.classList.toggle("lv-off", off);
    });
  }
  sBoxes.concat(kBoxes).forEach(function (b) { b.addEventListener("change", apply); });
  if (stageSel) { stageSel.addEventListener("change", apply); }
  all('[data-action="show-all"]').forEach(function (b) {
    b.addEventListener("click", function () {
      sBoxes.concat(kBoxes).forEach(function (x) { x.checked = true; });
      if (stageSel) { stageSel.value = ""; }
      apply();
    });
  });

  all(".lv-figbox").forEach(function (box) {
    var vp = box.querySelector(".lv-viewport");
    var svg = vp.querySelector("svg");
    var W = parseFloat(svg.getAttribute("width")), H = parseFloat(svg.getAttribute("height"));
    var z = 1, drag = null, moved = false;
    function setZoom(nz, cx, cy) {
      nz = Math.max(0.25, Math.min(4, nz));
      var r = vp.getBoundingClientRect();
      var px = cx === undefined ? r.width / 2 : cx - r.left;
      var py = cy === undefined ? r.height / 2 : cy - r.top;
      var ux = (vp.scrollLeft + px) / z, uy = (vp.scrollTop + py) / z;
      z = nz;
      svg.style.width = (W * z) + "px";
      svg.style.height = (H * z) + "px";
      vp.scrollLeft = ux * z - px;
      vp.scrollTop = uy * z - py;
      box.setAttribute("data-scale", String(Math.round(z * 100)));
    }
    box.querySelector('[data-zoom="in"]').addEventListener("click", function () { setZoom(z * 1.25); });
    box.querySelector('[data-zoom="out"]').addEventListener("click", function () { setZoom(z / 1.25); });
    box.querySelector('[data-zoom="reset"]').addEventListener("click", function () {
      setZoom(1); vp.scrollLeft = 0; vp.scrollTop = 0;
    });
    vp.addEventListener("wheel", function (e) {
      if (!(e.ctrlKey || e.metaKey)) { return; }
      e.preventDefault();
      setZoom(z * Math.exp(-e.deltaY * 0.002), e.clientX, e.clientY);
    }, { passive: false });
    vp.addEventListener("pointerdown", function (e) {
      if (e.button !== 0) { return; }
      drag = { x: e.clientX, y: e.clientY, l: vp.scrollLeft, t: vp.scrollTop, id: e.pointerId };
      moved = false;
    });
    vp.addEventListener("pointermove", function (e) {
      if (!drag) { return; }
      var dx = e.clientX - drag.x, dy = e.clientY - drag.y;
      if (!moved && Math.abs(dx) + Math.abs(dy) > 4) {
        moved = true;
        vp.classList.add("lv-grab");
        try { vp.setPointerCapture(drag.id); } catch (err) { drag.lost = true; }
      }
      if (moved) { vp.scrollLeft = drag.l - dx; vp.scrollTop = drag.t - dy; }
    });
    function end() { vp.classList.remove("lv-grab"); drag = null; }
    vp.addEventListener("pointerup", end);
    vp.addEventListener("pointercancel", end);
    vp.addEventListener("click", function (e) {
      if (moved) { moved = false; return; }
      var el = e.target.closest ? e.target.closest('[data-ref]:not([data-ref=""])') : null;
      showRecords(el ? refs(el) : [], false);
    });
  });

  d.addEventListener("keydown", function (e) {
    if (e.key === "Escape") { showRecords([], false); return; }
    var t = e.target;
    if ((e.key === "Enter" || e.key === " ") && t && t.getAttribute && refs(t).length && t.closest(".lv-figs")) {
      e.preventDefault();
      showRecords(refs(t), false);
    }
  });
  side.addEventListener("click", function (e) {
    var b = e.target.closest ? e.target.closest("[data-goto]") : null;
    if (b) { showRecords([b.getAttribute("data-goto")], true); }
  });
  all("[data-goto-fig]").forEach(function (b) {
    b.addEventListener("click", function () {
      var t = d.getElementById("fig-" + b.getAttribute("data-goto-fig"));
      if (t) { t.scrollIntoView({ block: "start" }); }
    });
  });
  apply();
}());
"""


def board(scenes: Iterable[Scene], facts: Facts, style, *, gap_mode: str | None = "auto") -> str:
    """律师作战板单文件 HTML（内联脚本、零外链）。不合格抛错，不出半成品。"""
    style = _as_style(style)
    gm = resolve_gap_mode(gap_mode, "board")
    scenes = _check_scenes(scenes, audience=None)
    w = _Writer(facts, style)
    findings: list[Finding] = []

    drawn: set[str] = set()
    for sc in scenes:
        drawn.update(_drawn(sc, facts))
    related: set[str] = set()
    for rid in drawn:
        rec = facts.get(rid)
        for key in ("conflict_refs", "context_refs", "support_refs"):
            related.update(x for x in rec.get(key) or () if x in facts)
    panel_ids = [rid for rid in facts.ids() if (rid in drawn or rid in related) and _current(facts, rid)]
    panel_set = set(panel_ids)
    stage_rec: dict[str, str] = {}
    for r in sorted(facts.by_kind("stage"), key=lambda r: (r.detail.get("order", 0), r.id)):
        key = r.detail.get("stage_key")
        if r.lifecycle == "current" and isinstance(key, str) and key not in stage_rec:
            stage_rec[key] = r.id

    # 筛选：事实状态、记录类别、阶段
    statuses = [s for s in VISUAL_STATUSES if s == "confirmed" or any(facts.status(r) == s for r in drawn)]
    status_boxes = "\n".join(
        f'<label class="lv-chk"><input type="checkbox" data-filter="status"{_a("value", s)} checked>'
        f'{_status_sample(style, s)}{w.chrome(style.status(s).legend)}</label>' for s in statuses)
    kinds = [k for k in KIND_ORDER if any(facts.get(r).kind == k for r in drawn)]
    kind_boxes = "\n".join(
        f'<label class="lv-chk"><input type="checkbox" data-filter="kind"{_a("value", k)} checked>'
        f'{w.chrome(f"kind.{k}")}</label>' for k in kinds)
    used_stages = {_stage_key(facts.get(r)) for r in drawn} - {None}
    stage_opts = [w.chrome("board.show_all", tag="option", extra=_a("value", ""), atoms=False)]
    for key, srid in stage_rec.items():
        if key in used_stages:
            stage_opts.append(w.board_label(srid, tag="option", extra=_a("value", key), atoms=False))
    stage_block = ""
    if len(stage_opts) > 1:
        stage_block = ('<section class="lv-fset">\n' + w.chrome("kind.stage", tag="h2") + "\n"
                       '<select data-filter="stage">\n' + "\n".join(stage_opts) + "\n</select>\n</section>\n")
    # 标题可能就是受限姓名。导航与折叠标题在展开前已可见，只放固定提示。
    banners = {}
    for sc in scenes:
        if sc.meta_get("audience") not in DELIVERABLE_AUDIENCES:
            ids = _drawn(sc, facts)
            banners[sc.view_id] = (any(facts.is_confidential(r) for r in ids),
                                   any(facts.is_privacy_restricted(r) for r in ids))

    def board_title(sc: Scene) -> str:
        confidential, private = banners.get(sc.view_id, (False, False))
        if confidential or private:
            return w.chrome("board.confidential" if confidential else "board.privacy")
        return _title_html(w, sc)

    fig_buttons = []
    for sc in scenes:
        title = board_title(sc)
        if title:
            fig_buttons.append(f'<button type="button"{_a("data-goto-fig", sc.view_id)}>{title}</button>')
    nav = ('<nav class="lv-panel lv-filters">\n'
           + (('<section class="lv-fset lv-figlist">\n' + "\n".join(fig_buttons) + "\n</section>\n")
              if fig_buttons else "")
           + '<section class="lv-fset">\n' + w.chrome("board.filter", tag="h2") + "\n" + status_boxes + "\n</section>\n"
           + '<section class="lv-fset">\n' + w.chrome("legend.category", tag="h2") + "\n" + kind_boxes + "\n</section>\n"
           + stage_block
           + '<section class="lv-fset">\n<button type="button" data-action="show-all">'
           + w.chrome("board.show_all") + "</button>\n</section>\n</nav>\n")

    figs = []
    for sc in scenes:
        svg = render_svg(sc, style)
        findings.extend(_svg_findings(svg, facts, sc.view_id))
        tools = "".join(f'<button type="button"{_a("data-zoom", z)}>{w.chrome(k)}</button>'
                        for z, k in (("in", "board.zoom_in"), ("out", "board.zoom_out"), ("reset", "board.reset")))
        fig_conf, fig_priv = banners.get(sc.view_id, (False, False))
        extra_fig = ((_a("data-confidential", "1") if fig_conf else "")
                     + (_a("data-privacy", "1") if fig_priv else ""))
        inner = f'<div class="lv-tools">{tools}</div>\n<div class="lv-viewport" tabindex="0">\n{svg}</div>\n'
        if fig_conf or fig_priv:
            sum_html = board_title(sc)
            body = f'<details class="lv-conf-fig">\n<summary>{sum_html}</summary>\n{inner}</details>\n'
        else:
            body = inner
        figs.append(f'<section class="lv-figbox"{_a("id", f"fig-{sc.view_id}")}{_a("data-view", sc.view_id)}'
                    f'{_a("data-type", sc.type)}{extra_fig}>\n{body}</section>')

    panels = "\n".join(_panel(w, rid, stage_rec, panel_set, gm) for rid in panel_ids)
    ver_head = (w.opt_chrome("board.version") + w.chrome("sep.colon")) if w.has("board.version") else ""
    unconf = (w.chrome("review.unconfirmed", tag="p", cls="lv-unconfirmed") + "\n") if not facts.frozen else ""
    bar = ('<header class="lv-bar">\n'
           f'{w.chrome("audience.board", tag="h1")}\n'
           f'{w.meta("matter_label", tag="p", cls="lv-matter")}\n'
           f'<p class="lv-ver">{ver_head}{w.meta("version.label")}</p>\n'
           f'{unconf}'
           "</header>\n")
    html = (_head(w, "board", _csp_board(BOARD_JS), _board_css(w), gap_mode=gm)
            + '<body class="lv-board">\n' + bar + '<div class="lv-wrap">\n' + nav
            + '<main class="lv-figs">\n' + "\n".join(figs) + "\n</main>\n"
            + '<aside class="lv-panel lv-side" id="lv-side" aria-live="polite">\n'
            + w.chrome("board.provenance", tag="h2") + "\n" + panels + "\n</aside>\n</div>\n"
            + f"<script>{BOARD_JS}</script>\n</body>\n</html>\n")
    findings.extend(check_board_html(html, facts, style))
    assert_clean(findings, "律师作战板 HTML ")
    return html


def write(html: str, path: str | Path) -> Path:
    """写出 HTML（UTF-8，不改换行）。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(html.encode("utf-8"))
    return p


__all__ = [
    "deliverable", "board", "print_plan", "PrintPlan", "page_content_px", "write", "BOARD_JS",
    "GAP_MODES", "DEFAULT_GAP_MODE", "resolve_gap_mode",
    "scan_external", "scan_script_safety", "check_html_text", "check_zero_script", "check_deliverable_html",
    "check_board_html", "visible_text", "visible_text_hash", "compare_visible_text",
]
