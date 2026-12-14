"""几何 -> 场景图元（validate 与 fallback 共用；调用前几何必须已过 validate.py 的语义校验）。

- 颜色只按角色：节点 role = facts.role_key(记录)；泳道 lane、分隔带 band（边框要看得清）、伪节点与无记录连线 connector。
- 事实状态只按记录：status = facts.status(主记录)，线型由风格令牌决定；非 confirmed 一律在旁边放标注词
  （固定用语，about=该记录），“文字＋线型”双重标注。
- 文字一律经 fill_slot / chrome_slot 从事实表或固定用语表取出（common.stack_texts）。
- 每个节点、连线、分区包成一个 Group（refs=主记录，status=事实状态），作战板按 data-status 整组显隐。
- 绘制顺序：有底色的分区（泳道）→ 没底色的分区（分隔带、分组、集合）→ 连线 → 节点，连线两端藏在节点下面。
"""
from __future__ import annotations

import math
from typing import Mapping, Sequence

from ..errors import ChromeError, LV4Error, Overflow, ProvenanceError, RefError
from ..measure import Metrics
from ..model import Facts, View
from ..scene import Box, Diamond, Ellipse, Group, Line, Polyline, Prim, Rect, Scene
from .common import (GEOMETRY_SCHEMA, LABEL_GAP, REGION_LABEL, SET_LABEL, EdgeRule, GEdge, Geometry, GNode,
                     GRegion, edge_items, inner_box, node_items, region_items, round_rx, stack_size, stack_texts)

REGION_LABEL_MAX_W = 280.0
EDGE_LABEL_MAX_W = 160.0


# ---------------------------------------------------------------------------
# 角色
# ---------------------------------------------------------------------------

def region_role(facts: Facts, view_type: str, r: GRegion) -> str:
    if r.ref is None:
        return "band"      # “日期未知的事项”分隔带：边框用看得清的灰（原先用网格色，几乎看不见）
    if view_type == "swimlane":
        return "lane"
    return facts.role_key(r.ref)


def node_role(facts: Facts, n: GNode) -> str:
    return "connector" if n.ref is None else facts.role_key(n.ref)


# ---------------------------------------------------------------------------
# 形状
# ---------------------------------------------------------------------------

def make_shape(n: GNode, style, *, role: str = "connector", status: str | None = None, refs: tuple = (),
               emphasis: bool = False) -> Prim:
    """节点的形状图元（编号 = 节点编号，连线的 src/dst 指向它）。"""
    common = dict(id=n.id, role=role, status=status, refs=refs, emphasis=emphasis)
    if n.shape == "rect":
        return Rect(x=n.x, y=n.y, w=n.w, h=n.h, rx=style.radius("node"), **common)
    if n.shape == "round":
        return Rect(x=n.x, y=n.y, w=n.w, h=n.h, rx=round_rx(style, n.h), **common)
    if n.shape in ("ellipse", "circle", "start", "end"):
        return Ellipse(cx=n.cx, cy=n.cy, rx=n.w / 2, ry=n.h / 2, **common)
    if n.shape == "diamond":
        return Diamond(cx=n.cx, cy=n.cy, w=n.w, h=n.h, **common)
    raise ValueError(f"不认识的形状 {n.shape}")


def boundary_point(n: GNode, tx: float, ty: float) -> tuple[float, float]:
    """从节点中心朝 (tx, ty) 方向与节点边框的交点。"""
    dx, dy = tx - n.cx, ty - n.cy
    if abs(dx) < 1e-9 and abs(dy) < 1e-9:
        return n.cx, n.cy
    a, b = n.w / 2, n.h / 2
    if n.shape in ("ellipse", "circle", "start", "end"):
        t = 1.0 / math.sqrt((dx / a) ** 2 + (dy / b) ** 2)
    elif n.shape == "diamond":
        t = 1.0 / (abs(dx) / a + abs(dy) / b)
    else:
        t = min(a / abs(dx) if dx else math.inf, b / abs(dy) if dy else math.inf)
    return n.cx + dx * t, n.cy + dy * t


def default_points(e: GEdge, src: GNode, dst: GNode) -> tuple[tuple[float, float], ...]:
    """几何没给折线时：自环画在节点右侧；其余按两节点中心连直线（截到边框）。"""
    if src.id == dst.id:
        x0, x1 = src.x + src.w, src.x + src.w + 20
        return ((x0, src.cy - 8), (x1, src.cy - 8), (x1, src.cy + 8), (x0, src.cy + 8))
    p0 = boundary_point(src, dst.cx, dst.cy)
    p1 = boundary_point(dst, src.cx, src.cy)
    return (p0, p1)


def edge_points(e: GEdge, nodes: Mapping[str, GNode]) -> tuple[tuple[float, float], ...]:
    return e.points if e.points is not None else default_points(e, nodes[e.src], nodes[e.dst])


# ---------------------------------------------------------------------------
# 文字槽位的默认位置
# ---------------------------------------------------------------------------

def default_edge_label_box(pts: Sequence[tuple[float, float]], size: tuple[float, float]) -> Box:
    """连线文字默认放在最长一段的旁边：横段放上方、竖段放右侧、斜段放在线的外侧，都留 6px。"""
    w, h = size
    best, seg = -1.0, (pts[0], pts[1])
    for a, b in zip(pts, pts[1:]):
        length = math.hypot(b[0] - a[0], b[1] - a[1])
        if length > best + 1e-9:
            best, seg = length, (a, b)
    (ax, ay), (bx, by) = seg
    mx, my = (ax + bx) / 2, (ay + by) / 2
    dx, dy = bx - ax, by - ay
    if abs(dy) < 1.0:
        return Box(mx - w / 2, my - LABEL_GAP - h, w, h)
    if abs(dx) < 1.0:
        return Box(mx + LABEL_GAP, my - h / 2, w, h)
    if dx * dy > 0:   # 往右下（或左上）走：文字放右上
        return Box(mx + LABEL_GAP, my - LABEL_GAP - h, w, h)
    return Box(mx + LABEL_GAP, my + LABEL_GAP, w, h)   # 往右上（或左下）走：文字放右下


def default_region_label_box(r: GRegion, view_type: str, size_fn) -> Box:
    """分区文字默认位置：集合（椭圆）放在上方圈外；竖泳道放顶部表头；横泳道放左侧表头；其余放左上角。"""
    if r.shape == "ellipse":
        w, h = size_fn(REGION_LABEL_MAX_W)
        return Box(r.cx - w / 2, r.y - LABEL_GAP - h, w, h)
    pad = 8.0
    if view_type == "swimlane" and r.ref is not None and r.h < r.w:
        cw = min(r.w * 0.25, 136.0)
        return Box(r.x + pad, r.y + pad, cw - pad, r.h - 2 * pad)
    w, h = size_fn(max(r.w - 2 * pad, 1.0))
    return Box(r.x + pad, r.y + pad, r.w - 2 * pad, h)


# ---------------------------------------------------------------------------
# 组装
# ---------------------------------------------------------------------------

def region_fill(view_type: str, r: GRegion) -> str:
    """分区的底色：只有泳道（泳道图里有记录的分区）有底色，其余（分隔带、分组、维恩集合）只描边。"""
    return "role" if (view_type == "swimlane" and r.ref) else "none"


def _region_group(facts: Facts, view: View, r: GRegion, style, metrics: Metrics, emph) -> Group:
    role = region_role(facts, view.type, r)
    status = facts.status(r.ref) if r.ref else None
    refs = (r.ref,) if r.ref else ()
    fill = region_fill(view.type, r)
    common = dict(id=r.id, role=role, status=status, refs=refs, layer="background", emphasis=r.ref in emph,
                  fill=fill)
    if r.shape == "ellipse":
        shape: Prim = Ellipse(cx=r.cx, cy=r.cy, rx=r.w / 2, ry=r.h / 2, **common)
    else:
        shape = Rect(x=r.x, y=r.y, w=r.w, h=r.h, rx=style.radius("lane"), **common)
    spec = SET_LABEL if r.shape == "ellipse" else REGION_LABEL
    external = view.audience in ("judge", "client")
    items = region_items(facts, r, style, spec, external=external)
    children: list[Prim] = [shape]
    if items:
        box = r.label_box or default_region_label_box(
            r, view.type, lambda mw: stack_size(facts, items, mw, metrics, style.line_height))
        align = "middle" if r.shape == "ellipse" else "start"
        children += stack_texts(facts, items, box, style, metrics, align=align)
    return Group(id=f"{r.id}.g", role=role, status=status, refs=refs, layer="background", children=tuple(children))


def edge_extra_refs(facts: Facts, view: View, e: GEdge) -> tuple[str, ...]:
    """连线的附属记录：资金流向的金额记录（在选图清单里、且是 confirmed 时）随线一起标出处。"""
    if e.ref is None:
        return ()
    r = facts.get(e.ref)
    if r.kind == "flow":
        m = r.detail.get("amount_ref")
        if m and m in view.record_ids and facts.status(m) == "confirmed" and not facts.is_computed(m):
            return (m,)
    return ()


def _edge_group(facts: Facts, view: View, e: GEdge, nodes: Mapping[str, GNode], rule: EdgeRule, style,
                metrics: Metrics, emph) -> Group:
    pts = edge_points(e, nodes)
    status = facts.status(e.ref) if e.ref else None
    refs = ((e.ref,) + edge_extra_refs(facts, view, e)) if e.ref else ()
    common = dict(id=e.id, role=rule.role, status=status, refs=refs, arrow_end=rule.arrow_end, src=e.src,
                  dst=e.dst, semantic=rule.semantic, emphasis=bool(e.ref and e.ref in emph))
    if len(pts) == 2:
        conn: Prim = Line(x1=pts[0][0], y1=pts[0][1], x2=pts[1][0], y2=pts[1][1], **common)
    else:
        conn = Polyline(pts=tuple(pts), **common)
    children: list[Prim] = [conn]
    external = view.audience in ("judge", "client")
    items = edge_items(facts, e, style, external=external)
    if items:
        box = e.label_box or default_edge_label_box(
            pts, stack_size(facts, items, EDGE_LABEL_MAX_W, metrics, style.line_height))
        children += stack_texts(facts, items, box, style, metrics, align="middle")
    return Group(id=f"{e.id}.g", role=rule.role, status=status, refs=refs, layer="connector",
                 children=tuple(children))


def _node_group(facts: Facts, view: View, n: GNode, style, metrics: Metrics, emph) -> Group:
    if n.ref is None:   # 起止伪节点：没有记录、没有文字
        children: list[Prim] = [make_shape(n, style)]
        if n.shape == "end":
            inner = GNode(id=f"{n.id}.inner", ref=None, shape="end", x=n.cx - n.w / 4, y=n.cy - n.h / 4,
                          w=n.w / 2, h=n.h / 2, role=None, label=(), joiner=None, sub=None, label_box=None)
            children.append(make_shape(inner, style))
        return Group(id=f"{n.id}.g", role="connector", layer="node", children=tuple(children))
    role, status, refs = facts.role_key(n.ref), facts.status(n.ref), (n.ref,)
    shape = make_shape(n, style, role=role, status=status, refs=refs, emphasis=n.ref in emph)
    items = node_items(facts, n, style, external=view.audience in ("judge", "client"))
    box = n.label_box or inner_box(n.shape, n.box, style)
    texts = stack_texts(facts, items, box, style, metrics, align="middle")
    return Group(id=f"{n.id}.g", role=role, status=status, refs=refs, layer="node", children=(shape, *texts))


def _build_error(exc: Exception) -> tuple[str, str]:
    if isinstance(exc, Overflow):
        return "label.overflow", f"文字放不下：{exc.message}"
    if isinstance(exc, (ChromeError, RefError, ProvenanceError)):
        return "geometry.label_ref", exc.message
    if isinstance(exc, LV4Error):
        return "geometry.build", exc.message
    return "geometry.build", str(exc)


def build_scene(facts: Facts, view: View, g: Geometry, rules: Mapping[str, EdgeRule], style,
                metrics: Metrics, *, errors: list[tuple[str, str]] | None = None) -> Scene:
    """把校验过的几何组装成场景（未收尾：标题和图例由 legend.finalize 统一加）。

    errors 给了列表时，逐个元素组装、把每个元素的问题（文字放不下等）收进列表并跳过该元素，
    以便一次报全；没给时遇错直接抛出。调用方见到 errors 非空必须拒收整张图。
    """
    emph = frozenset(view.emphasis)
    nodes = {n.id: n for n in g.nodes}
    # 有底色的分区（泳道）先画，没有底色的（分隔带、分组、集合）后画：几何里的先后不许把分隔带和标题压在泳道底色下面
    # （红队：把“日期未知”分隔带列在泳道前面，整条带被泳道底色盖住）
    regions = sorted(g.regions, key=lambda r: 0 if region_fill(view.type, r) != "none" else 1)
    jobs = [(r.id, lambda r=r: _region_group(facts, view, r, style, metrics, emph)) for r in regions]
    jobs += [(e.id, lambda e=e: _edge_group(facts, view, e, nodes, rules[e.id], style, metrics, emph))
             for e in g.edges]
    jobs += [(n.id, lambda n=n: _node_group(facts, view, n, style, metrics, emph)) for n in g.nodes]
    prims: list[Prim] = []
    for eid, job in jobs:
        if errors is None:
            prims.append(job())
            continue
        try:
            prims.append(job())
        except (LV4Error, ValueError) as exc:
            code, msg = _build_error(exc)
            errors.append((code, f"{eid}：{msg}"))
    meta = (("source", "geometry"), ("geometry_schema", GEOMETRY_SCHEMA))
    return Scene(view.view_id, view.type, g.width, g.height, tuple(prims), meta=meta)
