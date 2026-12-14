"""机器检查（只查不改）。

check_scene(scene, facts, view, intent_or_geometry) -> list[Finding]，按固定顺序跑：
  ids            图元编号不重复
  provenance     每段文字二者居一（事实表引用 / 固定用语）、引用取得到、记录存在、固定用语没混进本案事实
  free_text      排版意图/几何里没有自由文字
  fill           填字逐字（各行连起来 == 引用原文）、避头尾、不可拆整体不跨行
  text_rules     字号不低于下限、行高不低于 1.5
  overflow       文字不出槽位
  overlap        文字与文字、文字与形状轮廓、文字与连线、节点与节点不重叠
  occlusion      按绘制先后看可见性：文字、形状边框、连线中段不被后画的不透明形状盖住
  through_box    连线不穿过非端点的节点框
  attach         连线声明的 src/dst 是形状时，端点要接在形状上（不悬空）
  canvas         不出画布
  status         线型与记录的事实状态一致；非 confirmed 的记录必须有标注词，且必须有带线型的形状或连线承载
                 （文字＋线型双重标注，缺一不可）
  grayscale      图上用到的事实状态灰度签名两两不同；角色色灰度过近给提醒
  arrows         箭头必须声明语义；日期未知的节点不画先后箭头；时间先后不画成因果
  coverage       选图清单的记录都画到了、排除的记录没画
  lifecycle      不画 superseded / not_applicable 记录
  proportion     比例检查（按图型注册的钩子；瀑布、桑基、甘特必须注册，时间线按比例时也必须）

另有产物级检查：check_svg_text（在 SVG 上逐字复核）、check_no_external（零外链）、check_no_script（零脚本）、
html_visible_text / text_hash（美化前后可见文字比对）、double_run（确定性双跑）。
"""
from __future__ import annotations

import math
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from .errors import CheckFailed, LV4Error, ProvenanceError, RefError, SceneError
from .fill import (JOINER_GROUP, chrome_leaks, chrome_table, compose, parse_derived_key, reject_free_text,
                   status_tag_key)
from .measure import Metrics, default_metrics, kinsoku_problems
from .model import DateVal, Facts, View, parse_ref
from .scene import (CONNECTORS, SHAPES, Box, Diamond, Ellipse, Group, Path as PathPrim, Prim, Rect, Scene, Text,
                    bbox, connector_segments, parse_path, text_block)
from .style import distinguishable, load_style, relative_luminance

ROLE_LUMINANCE_MIN = 0.015
TOL = 0.5


# ---------------------------------------------------------------------------
# 结果
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Finding:
    code: str
    severity: str  # error | warn
    message: str
    prims: tuple[str, ...] = ()
    refs: tuple[str, ...] = ()

    def __str__(self) -> str:
        where = f"（图元 {', '.join(self.prims)}）" if self.prims else ""
        return f"[{self.severity}] {self.code}：{self.message}{where}"


def errors(findings: Iterable[Finding]) -> list[Finding]:
    return [f for f in findings if f.severity == "error"]


def warnings(findings: Iterable[Finding]) -> list[Finding]:
    return [f for f in findings if f.severity == "warn"]


def format_findings(findings: Iterable[Finding]) -> str:
    return "\n".join(str(f) for f in findings)


def assert_clean(findings: Sequence[Finding], context: str = "") -> None:
    errs = errors(findings)
    if errs:
        raise CheckFailed(f"{context}检查未通过（{len(errs)} 项错误）", [str(f) for f in errs], findings=findings)


# ---------------------------------------------------------------------------
# 几何：凸多边形（矩形、菱形、椭圆 48 边形）
# ---------------------------------------------------------------------------

Poly = list[tuple[float, float]]


def _rect_poly(b: Box) -> Poly:
    return [(b.x, b.y), (b.right, b.y), (b.right, b.bottom), (b.x, b.bottom)]


def shape_poly(p: Prim) -> Poly:
    if isinstance(p, Rect):
        return _rect_poly(p.box)
    if isinstance(p, Diamond):
        return [(x, y) for x, y in p.points()]
    if isinstance(p, Ellipse):
        n = 48
        return [(p.cx + p.rx * math.cos(2 * math.pi * k / n), p.cy + p.ry * math.sin(2 * math.pi * k / n))
                for k in range(n)]
    raise SceneError(f"{p.id} 不是形状")


def _edges(poly: Poly):
    n = len(poly)
    for i in range(n):
        yield poly[i], poly[(i + 1) % n]


def _signed_dists(poly: Poly, px: float, py: float) -> list[float]:
    """点到各边的有向距离（多边形内为正）。多边形顶点按屏幕坐标顺时针给出（y 向下）。"""
    out = []
    area2 = sum(a[0] * b[1] - b[0] * a[1] for a, b in _edges(poly))
    sign = 1.0 if area2 > 0 else -1.0
    for (ax, ay), (bx, by) in _edges(poly):
        ex, ey = bx - ax, by - ay
        length = math.hypot(ex, ey) or 1.0
        cross = ex * (py - ay) - ey * (px - ax)
        out.append(sign * cross / length)
    return out


def point_in_poly(poly: Poly, px: float, py: float, inset: float = 0.0) -> bool:
    return min(_signed_dists(poly, px, py)) >= inset


def poly_contains(outer: Poly, inner: Poly, tol: float = TOL) -> bool:
    return all(point_in_poly(outer, x, y, -tol) for x, y in inner)


def poly_overlap_depth(a: Poly, b: Poly) -> float:
    """分离轴定理：两凸多边形的最小投影重叠量（<=0 表示不相交）。"""
    depth = math.inf
    for poly in (a, b):
        for (ax, ay), (bx, by) in _edges(poly):
            nx, ny = -(by - ay), bx - ax
            ln = math.hypot(nx, ny)
            if ln == 0:
                continue
            nx, ny = nx / ln, ny / ln
            pa = [x * nx + y * ny for x, y in a]
            pb = [x * nx + y * ny for x, y in b]
            ov = min(max(pa), max(pb)) - max(min(pa), min(pb))
            depth = min(depth, ov)
            if depth <= 0:
                return depth
    return depth


def segment_hits_box(p0: tuple[float, float], p1: tuple[float, float], b: Box) -> bool:
    """线段是否穿入矩形内部（Liang–Barsky）。"""
    x1, y1 = p0
    x2, y2 = p1
    dx, dy = x2 - x1, y2 - y1
    lo, hi = 0.0, 1.0
    for p, q in ((-dx, x1 - b.x), (dx, b.right - x1), (-dy, y1 - b.y), (dy, b.bottom - y1)):
        if p == 0:
            if q <= 0:
                return False
            continue
        t = q / p
        if p < 0:
            lo = max(lo, t)
        else:
            hi = min(hi, t)
        if lo >= hi:
            return False
    return True


def _samples(p0, p1, step: float = 2.0):
    n = max(1, math.ceil(math.hypot(p1[0] - p0[0], p1[1] - p0[1]) / step))
    for i in range(n + 1):
        t = i / n
        yield p0[0] + (p1[0] - p0[0]) * t, p0[1] + (p1[1] - p0[1]) * t


# ---------------------------------------------------------------------------
# 上下文
# ---------------------------------------------------------------------------

class Ctx:
    def __init__(self, scene: Scene, facts: Facts, view: View | None, ig: Any, style, metrics: Metrics):
        self.scene, self.facts, self.view, self.ig = scene, facts, view, ig
        self.style, self.metrics = style, metrics
        self.all = list(scene.walk())
        self.leaves = [p for p in self.all if not isinstance(p, Group)]
        self.by_id: dict[str, Prim] = {}
        for p in self.all:
            self.by_id.setdefault(p.id, p)
        self.texts = [p for p in self.leaves if isinstance(p, Text)]
        self._blocks: dict[str, Box | None] = {}
        self.findings: list[Finding] = []

    def finding(self, code: str, message: str, prims: Sequence[str] = (), refs: Sequence[str] = (),
                severity: str = "error") -> Finding:
        return Finding(code, severity, message, tuple(prims), tuple(refs))

    def block(self, t: Text) -> Box | None:
        if t.id not in self._blocks:
            try:
                self._blocks[t.id] = text_block(t, self.metrics)
            except (ValueError, LV4Error):
                self._blocks[t.id] = None
        return self._blocks[t.id]

    def shapes(self, layers: Sequence[str] = ("node",)) -> list[Prim]:
        return [p for p in self.leaves if isinstance(p, SHAPES) and p.layer in layers]

    def connectors(self, layers: Sequence[str] = ("connector",)) -> list[Prim]:
        return [p for p in self.leaves if isinstance(p, CONNECTORS) and p.layer in layers]

    def primary(self, p: Prim | None) -> str | None:
        if p is None:
            return None
        for rid in p.record_ids():
            if rid in self.facts:
                return rid
        return None

    # 比例检查辅助 ---------------------------------------------------------
    def check_linear(self, pairs: Sequence[tuple[Decimal | float, float]], prim_ids: Sequence[str], code: str,
                     what: str, tol: float = 0.75) -> list[Finding]:
        """数值与长度是否成同一比例（过原点）：长度 = k × 数值，误差不超过 tol 像素。"""
        out = []
        vals = [(float(v), float(l)) for v, l in pairs]
        den = sum(v * v for v, _ in vals)
        if den == 0:
            return [self.finding(code, f"{what}：数值全为 0，无从定比例", prim_ids)]
        k = sum(v * l for v, l in vals) / den
        for (v, l), pid in zip(vals, prim_ids):
            if abs(l - k * v) > tol:
                out.append(self.finding(code, f"{what}：{pid} 长度 {l:.2f}px，按比例应为 {k * v:.2f}px（k={k:.6f}）",
                                        (pid,)))
        return out


CheckFn = Callable[[Ctx], list[Finding]]
PROPORTION_CHECKS: dict[str, CheckFn] = {}
PROPORTION_REQUIRED = ("waterfall", "sankey", "gantt")


def register_proportion(scene_type: str) -> Callable[[CheckFn], CheckFn]:
    """按图型注册比例检查。被注册的函数收到 Ctx，返回 Finding 列表（重算数据、比对柱高/带宽/条长/刻度）。"""
    def deco(fn: CheckFn) -> CheckFn:
        PROPORTION_CHECKS[scene_type] = fn
        return fn
    return deco


# ---------------------------------------------------------------------------
# 各项检查
# ---------------------------------------------------------------------------

def _check_ids(ctx: Ctx) -> list[Finding]:
    dup = [k for k, n in Counter(p.id for p in ctx.all).items() if n > 1]
    return [ctx.finding("id.duplicate", f"图元编号 {d} 重复", (d,)) for d in sorted(dup)]


DERIVED_AXIS_CHARTS = ("timeline", "gantt")


def fact_date_bounds(facts: Facts, rids: Iterable[str], date_refs: Iterable[str] = ()):
    """从给定的事实记录编号和额外日期引用（如甘特参照线 data-date-ref）收集全部已知公历日期的 (最早日, 最晚日)。"""
    lo = hi = None

    def add(dv: DateVal | None) -> None:
        nonlocal lo, hi
        if dv is None:
            return
        dates = []
        if dv.known:
            b = dv.bounds()
            if b is not None:
                dates.extend(b)
        elif dv.has_interval:
            nb, na = dv.interval_date_bounds()
            if nb is not None:
                dates.extend(nb)
            if na is not None:
                dates.extend(na)
        for d in dates:
            lo = d if lo is None else min(lo, d)
            hi = d if hi is None else max(hi, d)

    for rid in rids:
        if rid not in facts:
            continue
        r = facts.get(rid)
        if r.kind == "event":
            add(facts.date(rid, "date"))
        elif r.kind == "period":
            add(facts.date(rid, "start"))
            add(facts.date(rid, "end"))
        elif r.kind == "relation":
            add(facts.date(rid, "since"))
            add(facts.date(rid, "until"))
        elif r.kind == "amount":
            add(facts.date(rid, "as_of"))
        elif r.kind == "flow":
            per = r.detail.get("period") or {}
            if isinstance(per, dict) or hasattr(per, "get"):
                for k in ("start", "end"):
                    if per.get(k):
                        add(DateVal.from_obj(per[k]))
    for dref in date_refs:
        if dref:
            try:
                add(DateVal.from_obj(facts.resolve(dref)))
            except (LV4Error, ValueError, TypeError):
                pass
    return (lo, hi) if lo is not None and hi is not None else None


def check_derived_key_bounds(derived_key: str, chart_type: str | None, role: str | None,
                             date_range) -> list[tuple[str, str]]:
    """核一条派生刻度键的图型、角色、格式白名单与事实日期范围。返回 [(错误码, 说明)]。"""
    out: list[tuple[str, str]] = []
    if role not in ("tick", "axis"):
        out.append(("derived.mixed_with_fact",
                    f"派生刻度 {derived_key} 不得与事实文字混排（仅限 tick/axis 角色）"))
    if chart_type not in DERIVED_AXIS_CHARTS:
        out.append(("derived.unsupported_chart",
                    f"{chart_type or '未知'} 图不允许使用时间轴派生刻度 {derived_key}"))
    try:
        dkind, dy, dmo = parse_derived_key(derived_key)
    except LV4Error as exc:
        out.append(("provenance.bad_derived", f"派生刻度 {derived_key} 不合规：{exc.message}"))
        return out
    if date_range is None:
        out.append(("derived.out_of_range", f"本图没有已知事实日期，不得生成派生刻度 {derived_key}"))
        return out
    d_lo, d_hi = date_range
    if dkind == "year" and not (d_lo.year <= dy <= d_hi.year):
        out.append(("derived.out_of_range",
                    f"派生刻度 {derived_key} 超出本图事实年份范围 {d_lo.year}–{d_hi.year}"))
    elif dkind == "ym" and not ((d_lo.year, d_lo.month) <= (dy, dmo) <= (d_hi.year, d_hi.month)):
        out.append(("derived.out_of_range",
                    f"派生刻度 {derived_key} 超出本图事实年月范围 "
                    f"{d_lo.year}-{d_lo.month:02d}～{d_hi.year}-{d_hi.month:02d}"))
    return out


def _scene_fact_date_bounds(ctx: Ctx):
    """独立从本图涉及的事实记录（及甘特参照线 date-ref）收集全部已知公历日期的 (最早日, 最晚日)。"""
    date_refs = [p.data_get("date-ref") for p in ctx.leaves if p.data_get("date-ref")]
    return fact_date_bounds(ctx.facts, ctx.scene.record_ids(), date_refs)


def _check_provenance(ctx: Ctx) -> list[Finding]:
    out: list[Finding] = []
    table = chrome_table()
    used_chrome: set[str] = set()
    date_range = None
    date_range_loaded = False
    for t in ctx.texts:
        has_refs = bool(t.refs)
        has_chrome = t.chrome_key is not None
        has_derived = t.derived_key is not None
        if int(has_refs) + int(has_chrome) + int(has_derived) != 1:
            out.append(ctx.finding("text.unsourced", "文字来源必须三者居一：事实表引用、固定用语键或派生刻度键", (t.id,)))
            continue
        if has_chrome:
            used_chrome.add(t.chrome_key)
            if t.chrome_key not in table:
                out.append(ctx.finding("provenance.bad_chrome", f"固定用语键 {t.chrome_key} 不存在", (t.id,)))
        if has_derived:
            if t.refs or t.chrome_key is not None or t.joiner is not None or t.about or t.role not in ("tick", "axis"):
                out.append(ctx.finding("derived.mixed_with_fact",
                                       f"派生刻度 {t.derived_key} 不得与事实文字混排（仅限 tick/axis，无 refs/joiner/about）",
                                       (t.id,)))
            if ctx.scene.type not in DERIVED_AXIS_CHARTS:
                out.append(ctx.finding("derived.unsupported_chart",
                                       f"{ctx.scene.type} 图不允许使用时间轴派生刻度 {t.derived_key}", (t.id,)))
            try:
                dkind, dy, dmo = parse_derived_key(t.derived_key)
            except LV4Error as exc:
                out.append(ctx.finding("provenance.bad_derived", f"派生刻度 {t.derived_key} 不合规：{exc.message}",
                                       (t.id,)))
            else:
                if not date_range_loaded:
                    date_range = _scene_fact_date_bounds(ctx)
                    date_range_loaded = True
                if date_range is None:
                    out.append(ctx.finding("derived.out_of_range",
                                           f"本图没有已知事实日期，不得生成派生刻度 {t.derived_key}", (t.id,)))
                else:
                    d_lo, d_hi = date_range
                    if dkind == "year" and not (d_lo.year <= dy <= d_hi.year):
                        out.append(ctx.finding("derived.out_of_range",
                                               f"派生刻度 {t.derived_key} 超出本图事实年份范围 {d_lo.year}–{d_hi.year}",
                                               (t.id,)))
                    elif dkind == "ym" and not ((d_lo.year, d_lo.month) <= (dy, dmo) <= (d_hi.year, d_hi.month)):
                        out.append(ctx.finding("derived.out_of_range",
                                               f"派生刻度 {t.derived_key} 超出本图事实年月范围 "
                                               f"{d_lo.year}-{d_lo.month:02d}～{d_hi.year}-{d_hi.month:02d}",
                                               (t.id,)))
        for r in t.refs:
            try:
                pr = parse_ref(r)
                if pr.kind == "record" and pr.path and pr.path[0] == "gap_reason":
                    out.append(ctx.finding("provenance.gap_reason_on_chart",
                                           f"图上文字 {t.id} 不得直接引用 {r}（gap_reason 只允许按受众在图注/侧栏显示）",
                                           (t.id,), (pr.id,)))
                ctx.facts.text(r)
            except (RefError, LV4Error) as exc:
                out.append(ctx.finding("provenance.bad_ref", f"引用 {r} 取不到文字：{exc.message}", (t.id,), (r,)))
        if t.joiner is not None:
            used_chrome.add(t.joiner)
            if not t.joiner.startswith(JOINER_GROUP) or t.joiner not in table:
                out.append(ctx.finding("provenance.bad_joiner", f"连接词 {t.joiner} 不是 sep.* 固定连接词", (t.id,)))
        for a in t.about:
            if a not in ctx.facts:
                out.append(ctx.finding("provenance.unknown_record", f"about 里的 {a} 不在事实表里", (t.id,), (a,)))
    for p in ctx.leaves:
        if isinstance(p, Text):
            continue
        for r in p.refs:
            try:
                pr = parse_ref(r)
                if pr.path:
                    ctx.facts.resolve(pr)
                elif pr.kind == "record":
                    ctx.facts.get(pr.id)
                else:
                    ctx.facts.source(pr.id)
            except (RefError, LV4Error) as exc:
                out.append(ctx.finding("provenance.unknown_record", f"引用 {r} 不在事实表里：{exc.message}",
                                       (p.id,), (r,)))
    for msg in chrome_leaks(ctx.facts, sorted(k for k in used_chrome if k in table)):
        out.append(ctx.finding("chrome.leak", msg))
    if not ctx.facts.frozen and ctx.scene.meta_get("finalized") == "1":
        if not any(t.chrome_key == "review.unconfirmed" for t in ctx.texts):
            out.append(ctx.finding("review.no_unconfirmed_mark",
                                   "事实表未冻结（frozen=false），已收尾场景必须标“事实未确认”（review.unconfirmed）"))
    return out


def _check_confidential(ctx: Ctx) -> list[Finding]:
    """对外版（judge/client）保密与隐私硬门：
    1. 法院调取保密材料（court_obtained / 法院调取、律师留档）与隐私限制记录（privacy_restricted）的任何字段引用
       均不得出现在对外版图上文字中；
    2. 隐私限制记录（自然人第三人姓名/亲密关系）连图形/data-ref 也不得进入对外版；
    3. 瀑布图、桑基图按数值比例画图，对外版严禁纳入任何法院调取保密或隐私限制记录。"""
    aud = ctx.view.audience if ctx.view is not None else ctx.scene.meta_get("audience")
    if aud not in ("judge", "client"):
        return []
    out: list[Finding] = []
    for t in ctx.texts:
        for r in t.refs:
            try:
                if ctx.facts.ref_is_restricted_external(r):
                    out.append(ctx.finding(
                        "confidential.leak",
                        f"对外版（{aud}）图上文字 {t.id} 不得引用保密或隐私限制字段 {r}（只许用固定用语 review.court_obtained）",
                        (t.id,), (r,)))
            except LV4Error:
                pass
    for p in ctx.leaves:
        for rid in p.record_ids():
            if rid not in ctx.facts:
                continue
            if ctx.facts.is_privacy_restricted(rid):
                out.append(ctx.finding(
                    "confidential.privacy_leak",
                    f"对外版（{aud}）图元 {p.id} 不得包含隐私限制记录 {rid}（自然人第三人信息仅限作战板折叠保密区）",
                    (p.id,), (rid,)))
            elif ctx.scene.type in ("waterfall", "sankey") and ctx.facts.is_confidential(rid):
                out.append(ctx.finding(
                    "confidential.leak",
                    f"对外版（{aud}）的 {ctx.scene.type} 图不得包含法院调取保密记录 {rid}（防按几何比例暴露数值）",
                    (p.id,), (rid,)))
    return out


def _check_free_text(ctx: Ctx) -> list[Finding]:
    if ctx.ig is None:
        return []
    try:
        reject_free_text(ctx.ig, ctx.facts)
    except ProvenanceError as exc:
        return [ctx.finding("provenance.free_text", p) for p in exc.problems]
    return []


def _check_fill(ctx: Ctx) -> list[Finding]:
    out: list[Finding] = []
    for t in ctx.texts:
        try:
            expected = compose(ctx.facts, t.refs, t.joiner, t.chrome_key, t.derived_key)
        except LV4Error:
            continue  # 来源问题已由 provenance 报
        actual = "".join(t.lines)
        if actual != expected:
            out.append(ctx.finding("fill.not_verbatim", f"图上文字“{actual}”与来源“{expected}”不逐字一致",
                                   (t.id,), t.refs))
        for prob in kinsoku_problems(t.lines):
            out.append(ctx.finding("fill.kinsoku", f"“{actual}”：{prob}", (t.id,), t.refs))
    return out


def _check_text_rules(ctx: Ctx) -> list[Finding]:
    out = []
    for t in ctx.texts:
        if t.size < ctx.style.min_size - 1e-9:
            out.append(ctx.finding("text.min_size", f"字号 {t.size}px 低于下限 {ctx.style.min_size}px", (t.id,)))
        if t.line_height < 1.5 - 1e-9:
            out.append(ctx.finding("text.line_height", f"行高 {t.line_height} 低于 1.5", (t.id,)))
    return out


def _check_overflow(ctx: Ctx) -> list[Finding]:
    out = []
    for t in ctx.texts:
        blk = ctx.block(t)
        if blk is None:
            out.append(ctx.finding("text.unmeasurable", "文字含不能量宽的字符", (t.id,)))
            continue
        if not t.box.contains(blk, TOL):
            sides = []
            if blk.x < t.box.x - TOL:
                sides.append(f"左出 {t.box.x - blk.x:.1f}px")
            if blk.right > t.box.right + TOL:
                sides.append(f"右出 {blk.right - t.box.right:.1f}px")
            if blk.y < t.box.y - TOL:
                sides.append(f"上出 {t.box.y - blk.y:.1f}px")
            if blk.bottom > t.box.bottom + TOL:
                sides.append(f"下出 {blk.bottom - t.box.bottom:.1f}px")
            out.append(ctx.finding("text.overflow", f"“{t.content}”超出槽位（{'，'.join(sides)}）", (t.id,), t.refs))
    return out


def _check_overlap(ctx: Ctx) -> list[Finding]:
    out: list[Finding] = []
    blocks = [(t, ctx.block(t)) for t in ctx.texts]
    blocks = [(t, b) for t, b in blocks if b is not None]
    for i, (a, ba) in enumerate(blocks):
        for b, bb in blocks[i + 1:]:
            dx, dy = ba.overlap(bb)
            if dx > TOL and dy > TOL:
                out.append(ctx.finding("overlap.text_text", f"文字“{a.content}”与“{b.content}”重叠 {dx:.1f}×{dy:.1f}px",
                                       (a.id, b.id)))
    shapes = [p for p in ctx.leaves if isinstance(p, SHAPES)]
    polys = {p.id: shape_poly(p) for p in shapes}
    for t, bt in blocks:
        tp = _rect_poly(bt)
        for s in shapes:
            sp = polys[s.id]
            if poly_overlap_depth(tp, sp) > TOL and not poly_contains(sp, tp):
                out.append(ctx.finding("overlap.text_shape", f"文字“{t.content}”压在 {s.id} 的轮廓上（应完全在框内或框外）",
                                       (t.id, s.id)))
        inner = bt.inset(1.0)
        for c in ctx.connectors():
            if any(segment_hits_box(p0, p1, inner) for p0, p1 in connector_segments(c)):
                out.append(ctx.finding("overlap.text_connector", f"文字“{t.content}”压在连线 {c.id} 上", (t.id, c.id)))
    nodes = [p for p in shapes if p.layer == "node"]
    for i, a in enumerate(nodes):
        for b in nodes[i + 1:]:
            pa, pb = polys[a.id], polys[b.id]
            if poly_overlap_depth(pa, pb) > 1.0 and not poly_contains(pa, pb) and not poly_contains(pb, pa):
                out.append(ctx.finding("overlap.shape_shape", f"节点 {a.id} 与 {b.id} 部分重叠", (a.id, b.id)))
    return out


def _opaque(ctx: Ctx, p: Prim) -> bool:
    """形状画出来是不是不透明的（后画的不透明形状会盖住先画的东西）。与 render_svg.shape_fill 同一口径。"""
    if not isinstance(p, SHAPES):
        return False
    if p.status and ctx.style.status(p.status).fill == "hollow":
        return True
    return getattr(p, "fill", "role") != "none"


OCCLUSION_EXEMPT_ROLES = ("tick",)   # 时间轴上的小标记没有记录、不带文字，不算“被盖住的事实”


def _check_occlusion(ctx: Ctx) -> list[Finding]:
    """检查器按绘制先后看可见性（红队：标注词、整条“日期未知”分隔带被后画的有底色形状盖住，字还在、检查全过，
    读者却看不见）：
      occlusion.text       文字之后画的不透明形状压在文字块上；
      occlusion.shape      形状（带记录的、泳道、分隔带等）之后画的不透明形状压在它的边框上（后者整个在前者里面不算）；
      occlusion.connector  连线层的连线之后画的不透明形状盖住连线中段（两端 6px 以内、连线自己的端点形状不算；
                           背景层的轴线、生命线、网格线本来就垫在节点下面，不算）。"""
    out: list[Finding] = []
    order = ctx.leaves
    later_opaque: list[tuple[int, Prim, Box, Poly]] = []
    for j, p in enumerate(order):
        if _opaque(ctx, p):
            later_opaque.append((j, p, bbox(p, ctx.metrics), shape_poly(p)))
    if not later_opaque:
        return out

    def after(i: int):
        return (x for x in later_opaque if x[0] > i)

    for i, p in enumerate(order):
        if isinstance(p, Text):
            blk = ctx.block(p)
            if blk is None:
                continue
            tp = _rect_poly(blk)
            for _, s, sb, sp in after(i):
                dx, dy = blk.overlap(sb)
                if dx > TOL and dy > TOL and poly_overlap_depth(tp, sp) > TOL:
                    out.append(ctx.finding("occlusion.text", f"文字“{p.content}”被后画的不透明形状 {s.id} 盖住（读者看不见）",
                                           (p.id, s.id), p.record_ids()))
                    break
        elif isinstance(p, SHAPES):
            if p.role in OCCLUSION_EXEMPT_ROLES and not p.record_ids():
                continue
            ab = bbox(p, ctx.metrics)
            ap = shape_poly(p)
            for _, s, sb, sp in after(i):
                dx, dy = ab.overlap(sb)
                if dx > TOL and dy > TOL and poly_overlap_depth(ap, sp) > TOL and not poly_contains(ap, sp):
                    out.append(ctx.finding("occlusion.shape", f"{p.id} 的边框被后画的不透明形状 {s.id} 盖住（读者看不见它的范围和线型）",
                                           (p.id, s.id), p.record_ids()))
                    break
        elif isinstance(p, CONNECTORS):
            # 只核连线层（关系、流向、先后、引线等）；背景层的轴线、生命线、网格线本来就垫在节点下面
            if (isinstance(p, PathPrim) and p.filled) or p.layer != "connector":
                continue
            segs = connector_segments(p)
            if not segs:
                continue
            ends = (segs[0][0], segs[-1][1])
            cb = bbox(p, ctx.metrics)
            for _, s, sb, sp in after(i):
                if s.id in (p.src, p.dst):
                    continue
                if s.role in OCCLUSION_EXEMPT_ROLES and not s.record_ids():
                    continue      # 时间轴上的标记本来就压在轴线上
                dx, dy = cb.inset(-1).overlap(sb)
                if dx <= 0 or dy <= 0:
                    continue
                hidden = any(point_in_poly(sp, x, y, 1.0) for a, b in segs for x, y in _samples(a, b)
                             if min(math.hypot(x - ex, y - ey) for ex, ey in ends) >= 6.0)
                if hidden:
                    out.append(ctx.finding("occlusion.connector", f"连线 {p.id} 有一段被后画的不透明形状 {s.id} 盖住",
                                           (p.id, s.id), p.record_ids()))
                    break
    return out


def _check_through_box(ctx: Ctx) -> list[Finding]:
    out: list[Finding] = []
    nodes = ctx.shapes(("node",))
    polys = {p.id: shape_poly(p) for p in nodes}
    for c in ctx.connectors():
        if isinstance(c, PathPrim) and c.filled:
            continue
        segs = connector_segments(c)
        if not segs:
            continue
        ends = (segs[0][0], segs[-1][1])
        for s in nodes:
            if s.id in (c.src, c.dst):
                continue
            poly = polys[s.id]
            if any(point_in_poly(poly, x, y, -3.0) for x, y in ends):
                continue
            hit = False
            for p0, p1 in segs:
                if any(point_in_poly(poly, x, y, 2.0) for x, y in _samples(p0, p1)):
                    hit = True
                    break
            if hit:
                out.append(ctx.finding("connector.through_box", f"连线 {c.id} 穿过了不是它端点的节点 {s.id}",
                                       (c.id, s.id)))
    return out


def _check_attach(ctx: Ctx) -> list[Finding]:
    """连线声明了 src/dst 且对方是形状时，端点必须落在该形状上或贴边（4px 内），不能悬空。"""
    out: list[Finding] = []
    for c in ctx.connectors():
        segs = connector_segments(c)
        if not segs or (isinstance(c, PathPrim) and c.filled):
            continue
        for end, pid in ((segs[0][0], c.src), (segs[-1][1], c.dst)):
            if not pid:
                continue
            target = ctx.by_id.get(pid)
            if target is None:
                out.append(ctx.finding("connector.bad_endpoint", f"连线 {c.id} 的端点图元 {pid} 不存在", (c.id,)))
                continue
            if isinstance(target, SHAPES) and not point_in_poly(shape_poly(target), end[0], end[1], -4.0):
                out.append(ctx.finding("connector.detached",
                                       f"连线 {c.id} 的端点 ({end[0]:.1f},{end[1]:.1f}) 没有接到 {pid} 上", (c.id, pid)))
    return out


def _check_canvas(ctx: Ctx) -> list[Finding]:
    out = []
    canvas = Box(0, 0, ctx.scene.width, ctx.scene.height)
    hw_shape = ctx.style.stroke("strong") * ctx.style.stroke("emphasis_factor") / 2
    hw_arrow = max(hw_shape, ctx.style.arrow("width") / 2)
    for p in ctx.leaves:
        if isinstance(p, Text):
            b = ctx.block(p)
            if b is None:
                continue
            pad = 0.0
        else:
            b = bbox(p, ctx.metrics)
            arrowed = isinstance(p, CONNECTORS) and (p.arrow_start or p.arrow_end)
            pad = hw_arrow if arrowed else hw_shape
        if not canvas.contains(b.inset(-pad), TOL):
            out.append(ctx.finding("canvas.out_of_bounds",
                                   f"{p.id} 出了画布（外框 {b.x:.1f},{b.y:.1f},{b.w:.1f}×{b.h:.1f}；画布 "
                                   f"{ctx.scene.width:g}×{ctx.scene.height:g}）", (p.id,)))
    for p in ctx.leaves:
        if isinstance(p, PathPrim):
            try:
                parse_path(p.d)
            except SceneError as exc:
                out.append(ctx.finding("geometry.path", f"{p.id}：{exc.message}", (p.id,)))
    return out


def _check_status(ctx: Ctx) -> list[Finding]:
    out: list[Finding] = []
    needs_tag: list[tuple[Prim, str, str]] = []
    for p in ctx.leaves:
        if isinstance(p, Text):
            continue
        rid = ctx.primary(p)  # 任何层的形状/连线只要关联了记录，就按记录核线型（含背景层的期间色带等）
        if rid is None:
            if p.status is not None and p.layer != "background" and not p.role.startswith("legend"):
                out.append(ctx.finding("status.unbacked", f"{p.id} 标了状态 {p.status} 却没有关联记录", (p.id,),
                                       severity="warn"))
            continue
        expected = ctx.facts.status(rid)
        if p.status is None:
            out.append(ctx.finding("status.missing", f"{p.id} 关联 {rid}，但没标事实状态（应为 {expected}）", (p.id,), (rid,)))
        elif p.status != expected:
            out.append(ctx.finding("status.mismatch",
                                   f"{p.id} 画成 {p.status}，但主记录 {rid} 的事实状态是 {expected}", (p.id,), (rid,)))
        if expected != "confirmed" or ctx.facts.is_computed(rid):
            needs_tag.append((p, rid, expected))
    # 只画成文字的可复算金额同样必须带“计算所得（可复算）”标注词（防纯文本绕过）
    for t in ctx.texts:
        for r in t.refs:
            try:
                pr = parse_ref(r)
            except LV4Error:
                continue
            if pr.kind == "record" and pr.id in ctx.facts and ctx.facts.is_computed(pr.id):
                needs_tag.append((t, pr.id, ctx.facts.status(pr.id)))
    tags: dict[str, set[str]] = {}
    for t in ctx.texts:
        if t.chrome_key:
            for a in t.about:
                tags.setdefault(a, set()).add(t.chrome_key)
    done: set[tuple[str, str]] = set()
    for p, rid, st in needs_tag:
        key = status_tag_key(ctx.facts, rid, ctx.style)
        if key is None or (rid, key) in done:
            continue
        if key not in tags.get(rid, set()):
            what = "计算所得（可复算）" if st == "confirmed" else f"“{st}”"
            out.append(ctx.finding("status.no_tag",
                                   f"{rid} 是{what}，图上必须有标注词（固定用语 {key}，about={rid}）——文字＋线型双重标注",
                                   (p.id,), (rid,)))
        done.add((rid, key))
    # 反向核验：禁止将“计算所得（可复算）”贴给不满足条件的记录，禁止给记录贴错状态标注词
    for t in ctx.texts:
        if not t.chrome_key or t.id.startswith("legend.") or t.role.startswith("legend"):
            continue
        if t.chrome_key == "flag.computed":
            if not t.about:
                out.append(ctx.finding("status.invalid_computed_tag",
                                       "“计算所得（可复算）”标注词必须通过 about 关联可复算金额记录", (t.id,)))
                continue
            for a in t.about:
                if a not in ctx.facts or not ctx.facts.is_computed(a):
                    out.append(ctx.finding("status.invalid_computed_tag",
                                           f"{a} 不满足计算所得（可复算）条件，不得贴“计算所得（可复算）”标注",
                                           (t.id,), (a,)))
        elif t.chrome_key.startswith("status.") and t.about:
            for a in t.about:
                if a not in ctx.facts:
                    continue
                want = status_tag_key(ctx.facts, a, ctx.style)
                if want != t.chrome_key:
                    out.append(ctx.finding("status.wrong_tag",
                                           f"{a} 的状态标注词应为 {want or '无'}，图上错标为 {t.chrome_key}",
                                           (t.id,), (a,)))
    # 反过来：非 confirmed 的记录只画成文字、没有任何带线型的形状或连线承载它，也不行
    styled = {rid for p, rid, st in needs_tag if st != "confirmed"}
    for t in ctx.texts:
        for rid in t.record_ids():
            if rid in ctx.facts and rid not in styled and ctx.facts.status(rid) != "confirmed":
                out.append(ctx.finding("status.no_linestyle",
                                       f"{rid} 是“{ctx.facts.status(rid)}”，只画成了文字，没有以它为主记录的形状或连线承载线型"
                                       "——文字＋线型双重标注", (t.id,), (rid,)))
                styled.add(rid)
    return out


def _check_grayscale(ctx: Ctx) -> list[Finding]:
    out: list[Finding] = []
    used = sorted({p.status for p in ctx.leaves if p.status and not isinstance(p, Text)})
    w = ctx.style.stroke("default")
    prof = {s: ctx.style.status(s).profile(w) for s in used}
    for i, a in enumerate(used):
        for b in used[i + 1:]:
            if not distinguishable(prof[a], prof[b]):
                out.append(ctx.finding("grayscale.status_collision",
                                       f"事实状态 {a} 与 {b} 的线型看不出不同，转灰度后分不清"))
    roles = sorted({p.role for p in ctx.leaves
                    if not isinstance(p, Text) and p.layer in ("node", "connector") and ctx.style.has_role(p.role)})
    strokes = {r: ctx.style.role(r).stroke for r in roles}
    for i, a in enumerate(roles):
        for b in roles[i + 1:]:
            if strokes[a] == strokes[b]:
                continue
            d = abs(relative_luminance(strokes[a]) - relative_luminance(strokes[b]))
            if d < ROLE_LUMINANCE_MIN:
                out.append(ctx.finding("grayscale.role_close",
                                       f"角色 {a} 与 {b} 的描边转灰度后亮度只差 {d:.3f}（靠文字区分）", severity="warn"))
    return out


def _check_arrows(ctx: Ctx) -> list[Finding]:
    out: list[Finding] = []
    for c in ctx.leaves:
        if not isinstance(c, CONNECTORS):
            continue
        if c.id.startswith("legend.") or c.role.startswith("legend"):
            continue
        arrowed = c.arrow_start or c.arrow_end
        if arrowed and not c.semantic:
            out.append(ctx.finding("arrow.no_semantic", f"带箭头的连线 {c.id} 没有声明语义（time_order/relation/flow/…）",
                                   (c.id,)))
            continue
        sem = c.semantic
        recs = [r for r in c.record_ids() if r in ctx.facts]
        if sem == "time_order" and arrowed:
            if c.arrow_start and c.arrow_end:
                out.append(ctx.finding("arrow.bidirectional_time", f"先后箭头 {c.id} 两头都有箭头", (c.id,)))
                continue
            sp, dp = ctx.by_id.get(c.src or ""), ctx.by_id.get(c.dst or "")
            rs, rd = ctx.primary(sp), ctx.primary(dp)
            if rs is None or rd is None:
                out.append(ctx.finding("arrow.endpoint_missing", f"先后箭头 {c.id} 的两端必须是关联了记录的图元（src/dst）",
                                       (c.id,)))
                continue
            first, second = (rs, rd) if c.arrow_end else (rd, rs)
            d1, d2 = ctx.facts.date(first), ctx.facts.date(second)
            if d1 is None or d2 is None or not d1.known or not d2.known:
                unknown = [r for r, d in ((first, d1), (second, d2)) if d is None or not d.known]
                out.append(ctx.finding("arrow.unknown_date", f"{'、'.join(unknown)} 日期未知，不得画先后箭头 {c.id}",
                                       (c.id,), tuple(unknown)))
                continue
            if d1.ordinal_bounds()[0] > d2.ordinal_bounds()[1]:
                out.append(ctx.finding("arrow.order_reversed", f"先后箭头 {c.id} 从较晚的 {first} 指向较早的 {second}",
                                       (c.id,), (first, second)))
        elif sem == "message":
            rid = recs[0] if recs else None
            d = ctx.facts.date(rid) if rid else None
            if rid is None or d is None or not d.known:
                out.append(ctx.finding("arrow.unknown_date",
                                       f"时序消息 {c.id} 的记录 {rid} 日期未知，不得按先后排进时序", (c.id,),
                                       (rid,) if rid else ()))
        elif sem == "causal":
            if not any(ctx.facts.get(r).kind in ("relation", "flow") for r in recs):
                out.append(ctx.finding("arrow.causal_unsupported",
                                       f"因果连线 {c.id} 没有关系或资金流向记录支持——时间先后不得画成因果", (c.id,)))
        elif sem == "relation":
            if not recs or ctx.facts.get(recs[0]).kind != "relation":
                out.append(ctx.finding("arrow.relation_unsupported", f"关系连线 {c.id} 的主记录必须是关系（R）记录", (c.id,)))
        elif sem == "flow":
            if not recs or ctx.facts.get(recs[0]).kind != "flow":
                out.append(ctx.finding("arrow.flow_unsupported", f"资金流向连线 {c.id} 的主记录必须是流向（F）记录", (c.id,)))
    return out


def _drawn_records(ctx: Ctx) -> set[str]:
    out: set[str] = set()
    for p in ctx.all:
        for rid in p.record_ids():
            out.add(rid)
    return out


def _withheld_time_records(ctx: Ctx) -> set[str]:
    """只有对外时序类图的保密事件、期间允许合并。不得用汇总标志跳过普通记录的覆盖检查。"""
    if ctx.view is None or ctx.view.audience not in ("judge", "client"):
        return set()
    kinds = {"timeline": ("event",), "sequence": ("event",), "gantt": ("event", "period")}
    return {rid for rid in ctx.view.record_ids if rid in ctx.facts
            and ctx.facts.get(rid).kind in kinds.get(ctx.scene.type, ())
            and ctx.facts.is_confidential(rid) and not ctx.facts.is_privacy_restricted(rid)}


def _check_coverage(ctx: Ctx) -> list[Finding]:
    if ctx.view is None:
        return []
    out: list[Finding] = []
    drawn = _drawn_records(ctx)
    held = _withheld_time_records(ctx)
    claimed = set((ctx.scene.meta_get("withheld_time_records") or "").split())
    notes = [t for t in ctx.texts if t.id == "time.withheld"]
    if (claimed != held or drawn & held or len(notes) != int(bool(held))
            or any(t.chrome_key != "review.court_obtained" or t.record_ids() for t in notes)):
        out.append(ctx.finding("confidential.time_summary",
                               "对外时间图须以一条固定说明合并保密事项，不显示逐项编号、日期或数量"))
    else:
        drawn.update(held)
    for rid in ctx.view.record_ids:
        if rid not in drawn:
            out.append(ctx.finding("coverage.record_not_drawn", f"选图清单里的 {rid} 没画到图上", refs=(rid,)))
    for rid in sorted(drawn & ctx.view.excluded_ids):
        out.append(ctx.finding("coverage.excluded_drawn", f"{rid} 已在选图清单里排除，却画到了图上", refs=(rid,)))
    extra = sorted(drawn - set(ctx.view.record_ids) - ctx.view.excluded_ids)
    if extra:
        out.append(ctx.finding("coverage.outside_view", f"图上用到了选图清单之外的记录 {', '.join(extra)}",
                               refs=tuple(extra), severity="warn"))
    return out


def _check_lifecycle(ctx: Ctx) -> list[Finding]:
    out = []
    for rid in sorted(_drawn_records(ctx) | _withheld_time_records(ctx)):
        if rid in ctx.facts and ctx.facts.get(rid).lifecycle != "current":
            out.append(ctx.finding("lifecycle.not_current",
                                   f"{rid} 的 lifecycle={ctx.facts.get(rid).lifecycle}，不得上图", refs=(rid,)))
    return out


def _check_proportion(ctx: Ctx) -> list[Finding]:
    t = ctx.scene.type
    fn = PROPORTION_CHECKS.get(t)
    required = t in PROPORTION_REQUIRED or (t == "timeline" and ctx.scene.meta_get("time_scale") == "proportional")
    if fn is None:
        if required:
            return [ctx.finding("proportion.missing_checker", f"{t} 图必须注册比例检查（checks.register_proportion）")]
        return []
    return list(fn(ctx))


CORE_CHECKS: list[tuple[str, CheckFn]] = [
    ("ids", _check_ids),
    ("provenance", _check_provenance),
    ("confidential", _check_confidential),
    ("free_text", _check_free_text),
    ("fill", _check_fill),
    ("text_rules", _check_text_rules),
    ("overflow", _check_overflow),
    ("overlap", _check_overlap),
    ("occlusion", _check_occlusion),
    ("through_box", _check_through_box),
    ("attach", _check_attach),
    ("canvas", _check_canvas),
    ("status", _check_status),
    ("grayscale", _check_grayscale),
    ("arrows", _check_arrows),
    ("coverage", _check_coverage),
    ("lifecycle", _check_lifecycle),
    ("proportion", _check_proportion),
]


def check_scene(scene: Scene, facts: Facts, view: View | None = None, intent_or_geometry: Any = None, *,
                style=None, metrics: Metrics | None = None, skip: Sequence[str] = ()) -> list[Finding]:
    """对一个场景跑全部检查，返回 Finding 列表（error 与 warn）。skip 可跳过某些检查名（仅供调试）。"""
    ctx = Ctx(scene, facts, view, intent_or_geometry, style or load_style("base"), metrics or default_metrics())
    out: list[Finding] = []
    for name, fn in CORE_CHECKS:
        if name in skip:
            continue
        out.extend(fn(ctx))
    return out


# ---------------------------------------------------------------------------
# 产物级检查
# ---------------------------------------------------------------------------

SVG_NS = "{http://www.w3.org/2000/svg}"
_NO_REF_TAGS = {"svg", "defs", "marker", "title", "desc", "tspan", "style"}


def required_board_badge(facts: Facts, rids: Iterable[str]) -> str | None:
    """单件检查不能依赖原场景。按本图/本页引用重算应有提示，法院调取优先。"""
    badge = None
    for rid in rids:
        if rid not in facts:
            continue
        if facts.is_confidential(rid):
            return "board.confidential"
        if facts.is_privacy_restricted(rid):
            badge = "board.privacy"
    return badge


def check_svg_text(svg: str, facts: Facts) -> list[Finding]:
    """在渲染出来的 SVG 上逐字复核：每个 <text> 都有来源属性，且各 tspan 连起来 == 来源原文；每个图元带 data-ref。"""
    out: list[Finding] = []
    try:
        root = ET.fromstring(svg)
    except ET.ParseError as exc:
        return [Finding("svg.parse", "error", f"SVG 解析失败：{exc}")]
    inside_marker: set[int] = set()
    for m in root.iter(SVG_NS + "marker"):
        for el in m.iter():
            inside_marker.add(id(el))
    svg_rids: list[str] = []
    svg_date_refs: list[str] = []
    for el in root.iter():
        tag = el.tag.replace(SVG_NS, "")
        if tag in _NO_REF_TAGS or id(el) in inside_marker:
            continue
        dref_val = el.get("data-ref")
        if dref_val is None:
            out.append(Finding("svg.no_data_ref", "error", f"<{tag} id={el.get('id')}> 没有 data-ref"))
        elif dref_val:
            for r in dref_val.split(","):
                if r and r not in svg_rids:
                    svg_rids.append(r)
        if el.get("data-date-ref"):
            svg_date_refs.append(el.get("data-date-ref"))
    chart_type = root.get("data-type")
    audience = root.get("data-audience")
    external = audience in ("judge", "client")
    if external:
        for r in svg_rids:
            if r not in facts:
                continue
            if facts.is_privacy_restricted(r):
                out.append(Finding("svg.privacy_leak", "error",
                                   f"对外版（{audience}）SVG 不得包含隐私限制记录 {r}"))
            elif chart_type in ("waterfall", "sankey") and facts.is_confidential(r):
                out.append(Finding("svg.confidential_leak", "error",
                                   f"对外版（{audience}）{chart_type} SVG 不得包含法院调取保密记录 {r}"))
    date_range = None
    date_range_loaded = False
    has_unconfirmed = False
    for el in root.iter(SVG_NS + "text"):
        eid = el.get("id", "?")
        fill, ch, derived, joiner = el.get("data-fill"), el.get("data-chrome"), el.get("data-derived"), el.get("data-joiner")
        # itertext() 捕获 <text> 与所有 <tspan> 内部及同级裸文字，杜绝在 <tspan> 外夹带自由文字
        actual = "".join(el.itertext())
        if int(fill is not None) + int(ch is not None) + int(derived is not None) != 1:
            out.append(Finding("svg.text_unsourced", "error",
                               f"<text id={eid}> 没有（或同时有）data-fill / data-chrome / data-derived"))
            continue
        if ch == "review.unconfirmed":
            has_unconfirmed = True
        if fill is not None:
            for r in fill.split():
                try:
                    pr = parse_ref(r)
                    if pr.kind == "record" and pr.path and pr.path[0] == "gap_reason":
                        out.append(Finding("svg.gap_reason_on_chart", "error",
                                           f"<text id={eid}> 不得引用 {r}（gap_reason 不得上 SVG 图）"))
                    if external and facts.ref_is_restricted_external(r):
                        out.append(Finding("svg.confidential_leak", "error",
                                           f"对外版（{audience}）<text id={eid}> 不得引用保密或隐私限制字段 {r}"))
                except LV4Error:
                    pass
        if derived is not None:
            if (el.get("data-ref") or "").strip():
                out.append(Finding("derived.mixed_with_fact", "error",
                                   f"<text id={eid}> 派生刻度不得带 data-ref（不与事实混排）"))
            if not date_range_loaded:
                date_range = fact_date_bounds(facts, svg_rids, svg_date_refs)
                date_range_loaded = True
            for code, msg in check_derived_key_bounds(derived, chart_type, el.get("data-role"), date_range):
                out.append(Finding(code, "error", f"<text id={eid}>：{msg}"))
        try:
            expected = compose(facts, tuple(fill.split()) if fill is not None else (), joiner, ch, derived)
        except LV4Error as exc:
            out.append(Finding("svg.text_bad_source", "error", f"<text id={eid}> 的来源取不到：{exc.message}"))
            continue
        if actual != expected:
            out.append(Finding("svg.text_mismatch", "error", f"<text id={eid}> 显示“{actual}”，来源是“{expected}”"))
    if audience == "board":
        badge = required_board_badge(facts, svg_rids)
        if badge and not any(el.get("data-chrome") == badge for el in root.iter(SVG_NS + "text")):
            out.append(Finding("svg.confidential_unmarked", "error", f"作战板 SVG 缺少保密角标 {badge}"))
    if not facts.frozen and not has_unconfirmed:
        out.append(Finding("svg.no_unconfirmed_mark", "error",
                           "事实表未冻结（frozen=false），SVG 必须标“事实未确认”（data-chrome=\"review.unconfirmed\"）"))
    out.extend(check_no_external(svg))
    return out


def check_no_external(markup: str) -> list[Finding]:
    """零外链：不得引用任何外部字体、图片、脚本、样式（xmlns 命名空间声明、页内锚点除外）。

    解析树版（与 html_checks.scan_external 同一实现）：只看元素、属性、CSS 与脚本，不看文字内容——标签文字里写到
    网址或“onerror=”只是字，不是外链（红队：原先用正则扫原文，正常文字被误判，整批拒收）。"""
    from .html_checks import scan_external  # 延迟导入：html_checks 依赖本模块的 Finding

    return [f for f in scan_external(markup) if f.severity == "error"]


def check_no_script(html: str) -> list[Finding]:
    """零脚本（给法官和客户的 HTML、每张 SVG）：没有 <script>、没有 on* 事件属性、没有 javascript: 链接。
    解析树版（与 html_checks.check_zero_script 同一实现），只看元素和属性，不看文字内容。"""
    from .html_checks import check_zero_script

    return check_zero_script(html)


def html_visible_text(html: str) -> str:
    """页面可见文字（去掉 script/style/head/title/desc/defs 和 hidden、aria-hidden 元素；空白折叠成一个空格），
    另含 CSS content 生成的文字（交付件的页眉页脚“审阅稿”等）。

    集成后只有一套实现：转调 html_checks.visible_text（解析树版，也给 render_html 的逐字复核用）。"""
    from .html_checks import visible_text  # 延迟导入：html_checks 依赖本模块的 Finding

    return visible_text(html)


def text_hash(html: str) -> str:
    """可见文字的 sha256（空白不计：美化工具常改缩进和换行，这不算改字）。转调 html_checks.visible_text_hash。"""
    from .html_checks import visible_text_hash

    return visible_text_hash(html)


def _as_bytes(v: Any) -> bytes:
    if isinstance(v, bytes):
        return v
    if isinstance(v, str):
        return v.encode("utf-8")
    if isinstance(v, Path):
        return v.read_bytes()
    raise TypeError(f"double_run 只比较 str/bytes/Path，收到 {type(v).__name__}")


def double_run(fn: Callable[..., Any], *args, **kwargs) -> list[Finding]:
    """同样输入跑两次，产物（str/bytes/文件路径）必须逐字节一致。"""
    a = _as_bytes(fn(*args, **kwargs))
    b = _as_bytes(fn(*args, **kwargs))
    if a == b:
        return []
    i = next((k for k in range(min(len(a), len(b))) if a[k] != b[k]), min(len(a), len(b)))
    ctx_a = a[max(0, i - 40):i + 40].decode("utf-8", "replace")
    ctx_b = b[max(0, i - 40):i + 40].decode("utf-8", "replace")
    return [Finding("determinism.diff", "error",
                    f"两次产物不一致（长度 {len(a)} 对 {len(b)}，首个差异在第 {i} 字节）：…{ctx_a}… ≠ …{ctx_b}…")]
