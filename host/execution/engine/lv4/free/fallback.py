"""兜底自动排版：auto_layout(facts, view, style, metrics) -> Scene。

模型给的几何校验不过（或没给）时用它。做法是由代码算出一份同格式的几何（auto_geometry，lv4.geometry/v0.1），
再交给 validate_geometry 走同一套校验——兜底排版不享受任何豁免，过不了自检就报错（引擎缺陷），不出半成品。

  relation 关系 / flowchart 流程 / state 状态：分层布局（layered.py：按边方向分层，层内重心法排序减少交叉，
      正交连线，连线文字在两层之间的文字层里）；
  swimlane 泳道：竖泳道（每个主体一列），按日期分行（日期重叠的同一行，不画先后箭头），
      相邻两行都只有一件事时画先后箭头；
  venn 维恩：2~3 个集合（圆），每个区域里放的成员由事实表算出（set_members），圆的大小按能放下各区域成员求最小；
  日期未知的事件一律放进底部的“日期未知的事项（不排先后）”分隔带，不画任何先后箭头。

文字：节点写记录的 label（主体另加角色小字，泳道里的事件另加日期小字），关系线写关系词，资金流向写流向记录的
label（含金额），状态迁移写“日期 动作”。全部是事实表引用，由 fill 取字。
"""
from __future__ import annotations

import math
from dataclasses import replace
from typing import Any

from ..errors import GeometryError, Overflow, SceneError, SelectionError
from ..measure import Metrics, default_metrics
from ..model import Facts, View
from ..scene import Box, Scene
from .common import (GEOMETRY_SCHEMA, REGION_LABEL, SET_KINDS, SET_LABEL, UNKNOWN_BAND_KEY, GEdge, GNode, GRegion,
                     ceil_to, edge_items, event_stage, inner_box, known_bounds, lane_owner, node_items, r2,
                     region_items, set_members, stack_size, stage_key)
from .layered import LEdge, LNode, LOptions, layered_layout

MAX_NODE_TEXT_W = 176.0
MAX_EDGE_TEXT_W = 150.0
MAX_TRANSITION_TEXT_W = 220.0
MAX_REGION_TEXT_W = 280.0
MIN_CANVAS_W = 480.0
NODE_MIN_W = 112.0
NODE_MIN_H = 44.0
PSEUDO_START = 14.0
PSEUDO_END = 20.0


# ---------------------------------------------------------------------------
# 量尺寸
# ---------------------------------------------------------------------------

def _fit(facts: Facts, items, max_w: float, metrics: Metrics, lh: float) -> tuple[float, float]:
    """各段文字在不超过 max_w 的宽度下竖排所需 (宽, 高)；不可拆整体（如案号）比 max_w 宽时放宽到它的宽度。"""
    w = max_w
    for _ in range(6):
        try:
            return stack_size(facts, items, w, metrics, lh)
        except Overflow as exc:
            if exc.needed is None or exc.needed <= w:
                raise
            w = math.ceil(exc.needed) + 1.0
    return stack_size(facts, items, w, metrics, lh)


def _gnode(nid: str, rid: str | None, shape: str, label=(), joiner=None, sub=None) -> GNode:
    return GNode(id=nid, ref=rid, shape=shape, x=0.0, y=0.0, w=1.0, h=1.0, role=None, label=tuple(label),
                 joiner=joiner, sub=sub, label_box=None)


def _size_nodes(facts: Facts, specs: list[GNode], style, metrics: Metrics, *, min_w: float = NODE_MIN_W,
                min_h: float = NODE_MIN_H, external: bool = False) -> tuple[float, dict[str, float]]:
    """同一张图的记录节点取统一宽度（按最宽的文字），高度各按其文字行数。返回 (宽, {节点编号: 高})。"""
    lh = style.line_height
    if not specs:
        return min_w, {}
    shape = specs[0].shape
    probe = inner_box(shape, Box(0, 0, 400, 100), style)
    hinset = (400 - probe.w) / 2
    vinset = (100 - probe.h) / 2
    need = max(_fit(facts, node_items(facts, s, style, external=external), MAX_NODE_TEXT_W, metrics, lh)[0] for s in specs)
    w = max(min_w, ceil_to(need + 2 * hinset + 1, 4))
    inner_w = inner_box(shape, Box(0, 0, w, 100), style).w
    heights = {}
    for s in specs:
        _, h = stack_size(facts, node_items(facts, s, style, external=external), inner_w, metrics, lh)
        heights[s.id] = max(min_h, ceil_to(h + 2 * vinset + 1, 4))
    return w, heights


def _edge_label_size(facts: Facts, e: GEdge, style, metrics: Metrics,
                     max_w: float = MAX_EDGE_TEXT_W, *, external: bool = False) -> tuple[float, float] | None:
    items = edge_items(facts, e, style, external=external)
    if not items:
        return None
    w, h = _fit(facts, items, max_w, metrics, style.line_height)
    return float(math.ceil(w) + 1), float(math.ceil(h) + 1)


def _region_label_size(facts: Facts, r: GRegion, style, metrics: Metrics, max_w: float,
                       spec=REGION_LABEL, *, external: bool = False) -> tuple[float, float]:
    items = region_items(facts, r, style, spec, external=external)
    w, h = _fit(facts, items, max_w, metrics, style.line_height)
    return float(math.ceil(w) + 1), float(math.ceil(h) + 1)


# ---------------------------------------------------------------------------
# 几何 JSON
# ---------------------------------------------------------------------------

def _node_json(n: GNode, box: Box) -> dict[str, Any]:
    out: dict[str, Any] = {"id": n.id}
    if n.ref:
        out["ref"] = n.ref
    out.update(shape=n.shape, x=r2(box.x), y=r2(box.y), w=r2(box.w), h=r2(box.h))
    if n.label:
        out["label_ref"] = n.label[0] if len(n.label) == 1 else list(n.label)
    if n.joiner:
        out["joiner"] = n.joiner
    if n.sub:
        out["sublabel_ref"] = n.sub
    return out


def _edge_json(e: GEdge, pts, label_box: Box | None) -> dict[str, Any]:
    out: dict[str, Any] = {"id": e.id}
    if e.ref:
        out["ref"] = e.ref
    out.update({"from": e.src, "to": e.dst, "points": [[r2(x), r2(y)] for x, y in pts]})
    if e.label:
        out["label_ref"] = e.label[0] if len(e.label) == 1 else list(e.label)
    if e.joiner:
        out["joiner"] = e.joiner
    if label_box is not None:
        out["label_box"] = [r2(label_box.x), r2(label_box.y), r2(label_box.w), r2(label_box.h)]
    return out


def _region_json(rid_id: str, ref: str | None, shape: str, box: Box, label: Any, label_box: Box | None,
                 joiner: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"id": rid_id}
    if ref:
        out["ref"] = ref
    out.update(shape=shape, x=r2(box.x), y=r2(box.y), w=r2(box.w), h=r2(box.h))
    if label is not None:
        out["label_ref"] = label
    if joiner:
        out["joiner"] = joiner
    if label_box is not None:
        out["label_box"] = [r2(label_box.x), r2(label_box.y), r2(label_box.w), r2(label_box.h)]
    return out


def _geometry(view: View, width: float, height: float, nodes, edges, regions) -> dict[str, Any]:
    return {"schema": GEOMETRY_SCHEMA, "view_id": view.view_id, "type": view.type,
            "canvas": {"w": r2(math.ceil(width)), "h": r2(math.ceil(height))},
            "nodes": nodes, "edges": edges, "regions": regions}


# ---------------------------------------------------------------------------
# 日期未知分隔带（流程、状态图用；泳道图另排）
# ---------------------------------------------------------------------------

def _band_below(facts: Facts, view: View, top: float, width: float, rids: list[str], specs: dict[str, GNode],
                node_w: float, heights: dict[str, float], style, metrics: Metrics, margin: float
                ) -> tuple[list[dict], dict, float]:
    """在 top 以下排“日期未知的事项（不排先后）”分隔带。返回 (节点 JSON, 分区 JSON, 新的底边)。"""
    band = GRegion(id="band-unknown", ref=None, shape="rect", x=0, y=0, w=1, h=1, role=None, label=(),
                   chrome_key=UNKNOWN_BAND_KEY, joiner=None, label_box=None)
    lw, lh = _region_label_size(facts, band, style, metrics, max(width - 2 * margin - 16, 120.0))
    x0 = margin
    inner_left = x0 + 12
    usable = max(width - 2 * margin - 24, node_w)
    per_row = max(1, int((usable + 24) // (node_w + 24)))
    y = top + 12 + lh + 12
    nodes = []
    rows = [rids[i:i + per_row] for i in range(0, len(rids), per_row)]
    for row in rows:
        row_h = max(heights[specs[r].id] for r in row)
        for i, r in enumerate(row):
            n = specs[r]
            nodes.append(_node_json(n, Box(inner_left + i * (node_w + 24), y, node_w, heights[n.id])))
        y += row_h + 16
    bottom = y - 16 + 12
    bw = max(width - 2 * margin, per_row * (node_w + 24) - 24 + 24)
    region = _region_json("band-unknown", None, "rect", Box(x0, top, bw, bottom - top),
                          f"chrome:{UNKNOWN_BAND_KEY}", Box(x0 + 12, top + 12, lw, lh))
    return nodes, region, bottom


# ---------------------------------------------------------------------------
# 分层图：relation / flowchart / state
# ---------------------------------------------------------------------------

def _layered_geometry(facts: Facts, view: View, style, metrics: Metrics, node_specs: list[GNode],
                      edge_specs: list[GEdge], band_rids: list[str], band_specs: dict[str, GNode],
                      pseudo_sizes: dict[str, float], edge_text_w: float = MAX_EDGE_TEXT_W) -> dict[str, Any]:
    external = view.audience in ("judge", "client")
    record_specs = [n for n in node_specs if n.ref is not None] + list(band_specs.values())
    node_w, heights = _size_nodes(facts, record_specs, style, metrics, external=external)
    lnodes = []
    for n in node_specs:
        if n.ref is None:
            s = pseudo_sizes[n.id]
            lnodes.append(LNode(n.id, s, s))
        else:
            lnodes.append(LNode(n.id, node_w, heights[n.id]))
    ledges = [LEdge(e.id, e.src, e.dst, _edge_label_size(facts, e, style, metrics, edge_text_w, external=external))
              for e in edge_specs]
    opt = LOptions(margin=style.spacing("margin"), min_width=MIN_CANVAS_W)
    res = layered_layout(lnodes, ledges, opt)
    nodes = [_node_json(n, res.nodes[n.id]) for n in node_specs]
    edges = [_edge_json(e, res.paths[e.id], res.labels.get(e.id)) for e in edge_specs]
    regions = []
    width, height = res.width, res.height
    if band_rids:
        band_nodes, band, bottom = _band_below(facts, view, height - opt.margin + 8, width, band_rids, band_specs,
                                               node_w, heights, style, metrics, opt.margin)
        nodes += band_nodes
        regions.append(band)
        height = bottom + opt.margin
    return _geometry(view, width, height, nodes, edges, regions)


def _relation_asset_hub(facts: Facts, view: View, style, metrics: Metrics, hub_rid: str,
                        node_specs: list[GNode], edge_specs: list[GEdge]) -> dict[str, Any]:
    """单一标的物居中星型布局：标的物居中放在中层，相关案件/主体均分放在上下两排，正交连线无交叉无叠线。"""
    external = view.audience in ("judge", "client")
    margin = style.spacing("margin")
    by_id = {n.id: n for n in node_specs}
    hub_id = f"n-{hub_rid}"
    spokes = [n for n in node_specs if n.id != hub_id]
    node_w, heights = _size_nodes(facts, node_specs, style, metrics, external=external)
    esizes = {e.id: _edge_label_size(facts, e, style, metrics, MAX_EDGE_TEXT_W, external=external) or (0.0, 0.0)
              for e in edge_specs}
    # 按每个辐射节点的连线映射（保证同排只连一条或顺序不交叉）
    edges_of: dict[str, list[GEdge]] = {s.id: [] for s in spokes}
    for e in edge_specs:
        other = e.dst if e.src == hub_id else e.src
        edges_of[other].append(e)
    split = (len(spokes) + 1) // 2
    top_spokes = spokes[:split]
    bot_spokes = spokes[split:]
    max_lw = max((w for w, _ in esizes.values()), default=0.0)
    max_lh = max((h for _, h in esizes.values()), default=0.0)
    # 留出足够间距让竖段右侧的标签绝不碰到相邻节点的竖段
    h_gap = max(24.0, max_lw + 22.0 - node_w / 2)
    h_gap = max(24.0, ceil_to(h_gap, 4))
    hub_w = max(node_w, float(max(len(top_spokes), len(bot_spokes)) * 24 + 24))
    hub_h = heights[hub_id]

    def row_width(rs: list[GNode]) -> float:
        return len(rs) * node_w + max(0, len(rs) - 1) * h_gap

    # 右侧预留标签突出空间（最右辐射节点竖段右侧的连线标签）
    right_pad = max(0.0, 6.0 + max_lw - node_w / 2 + 8.0)
    content_w = max(row_width(top_spokes), row_width(bot_spokes), hub_w) + right_pad
    width = max(MIN_CANVAS_W, content_w + 2 * margin)
    cx_mid = (width - right_pad) / 2.0

    ch_step = 12.0
    top_h = max((heights[s.id] for s in top_spokes), default=0.0)
    bot_h = max((heights[s.id] for s in bot_spokes), default=0.0)
    top_band = (6.0 + max_lh + 16.0 + max(1, len(top_spokes)) * ch_step + 14.0) if top_spokes else 0.0
    bot_band = (6.0 + max_lh + 16.0 + max(1, len(bot_spokes)) * ch_step + 14.0) if bot_spokes else 0.0

    y_top = margin
    y_hub = y_top + top_h + top_band
    y_bot = y_hub + hub_h + bot_band
    height = y_bot + bot_h + margin

    boxes: dict[str, Box] = {}
    boxes[hub_id] = Box(cx_mid - hub_w / 2.0, y_hub, hub_w, hub_h)
    for row, ry, rh in ((top_spokes, y_top, top_h), (bot_spokes, y_bot, bot_h)):
        rw = row_width(row)
        x = cx_mid - rw / 2.0
        for s in row:
            h = heights[s.id]
            boxes[s.id] = Box(x, ry + (rh - h if row is top_spokes else 0.0), node_w, h)
            x += node_w + h_gap

    edge_jsons: list[dict] = []
    hb = boxes[hub_id]
    for is_top, row in ((True, top_spokes), (False, bot_spokes)):
        n_row = len(row)
        for idx, s in enumerate(row):
            sb = boxes[s.id]
            px = hb.x + hb.w * (idx + 1) / (n_row + 1)
            for e in edges_of[s.id]:
                lw, lh = esizes[e.id]
                if is_top:
                    y_ch = (y_top + top_h) + 6.0 + max_lh + 16.0 + idx * ch_step
                    if abs(sb.cx - px) < 0.5:
                        pts = [(sb.cx, sb.bottom), (sb.cx, hb.y)]
                    else:
                        pts = [(sb.cx, sb.bottom), (sb.cx, y_ch), (px, y_ch), (px, hb.y)]
                    lbox = Box(sb.cx + 6.0, sb.bottom + 6.0, lw, lh) if lw > 0 else None
                else:
                    y_ch = y_bot - (6.0 + max_lh + 16.0 + idx * ch_step)
                    if abs(sb.cx - px) < 0.5:
                        pts = [(sb.cx, sb.y), (sb.cx, hb.bottom)]
                    else:
                        pts = [(sb.cx, sb.y), (sb.cx, y_ch), (px, y_ch), (px, hb.bottom)]
                    lbox = Box(sb.cx + 6.0, sb.y - 6.0 - lh, lw, lh) if lw > 0 else None
                if e.src == hub_id:
                    pts = list(reversed(pts))
                edge_jsons.append(_edge_json(e, pts, lbox))

    node_jsons = [_node_json(n, boxes[n.id]) for n in node_specs]
    return _geometry(view, width, height, node_jsons, edge_jsons, [])


def _relation(facts: Facts, view: View, style, metrics: Metrics) -> dict[str, Any]:
    rids = list(view.record_ids)
    if view.audience in ("judge", "client"):
        bad = [r for r in rids if r in facts and facts.is_privacy_restricted(r)]
        if bad:
            raise SceneError(f"{view.view_id}：{', '.join(bad)} 含隐私限制信息，不得进入对外版（{view.audience}）")
    links = [r for r in rids if facts.get(r).kind in ("relation", "flow")]
    attached = set()
    for f in links:
        r = facts.get(f)
        m = r.detail.get("amount_ref") if r.kind == "flow" else None
        if m and m in rids and facts.status(m) == "confirmed" and not facts.is_computed(m):
            attached.add(m)   # 金额随资金流向线标出（连线 refs 带上金额记录），不另画节点
    node_rids = [r for r in rids if r not in links and r not in attached]
    for f in links:
        d = facts.get(f).detail
        for end in (d.get("from"), d.get("to")):
            if end not in node_rids:
                raise SelectionError(f"{view.view_id}：{f} 的端点 {end} 不在选图清单里（或不是节点），关系图画不出这条线")
    node_specs = []
    for r in node_rids:
        rk = facts.get(r).kind
        sub = (f"{r}.detail.role" if rk == "party" else
               f"{r}.detail.asset_type" if rk == "asset" else
               f"{r}.detail.case_type" if rk == "case" else None)
        node_specs.append(_gnode(f"n-{r}", r, "rect", (f"{r}.label",), sub=sub))
    edge_specs = []
    for f in links:
        rec = facts.get(f)
        label = (f"{f}.detail.verb",) if rec.kind == "relation" else (f"{f}.label",)
        edge_specs.append(GEdge(id=f"e-{f}", ref=f, src=f"n-{rec.detail['from']}", dst=f"n-{rec.detail['to']}",
                                points=None, role=None, label=label, joiner=None, label_box=None))
    # 单标的物星型拓扑（每条连线一端是该标的物、无平行重边）：标的物居中排布
    assets = [r for r in node_rids if facts.get(r).kind == "asset"]
    if len(assets) == 1 and len(node_rids) >= 3 and edge_specs:
        hub_id = f"n-{assets[0]}"
        spoke_counts: dict[str, int] = {}
        pure_star = True
        for e in edge_specs:
            if hub_id not in (e.src, e.dst) or e.src == e.dst:
                pure_star = False
                break
            other = e.dst if e.src == hub_id else e.src
            spoke_counts[other] = spoke_counts.get(other, 0) + 1
            if spoke_counts[other] > 1:
                pure_star = False
                break
        if pure_star and len(spoke_counts) == len(node_rids) - 1:
            return _relation_asset_hub(facts, view, style, metrics, assets[0], node_specs, edge_specs)
    return _layered_geometry(facts, view, style, metrics, node_specs, edge_specs, [], {}, {})


def _date_groups(facts: Facts, rids: list[str], order: dict[str, int]) -> list[list[str]]:
    """按日期分组：日期区间互相重叠（含同日、精度不足）的连成一组；组与组之间先后分明。"""
    dated = sorted(rids, key=lambda r: (known_bounds(facts, r), order[r]))
    groups: list[list[str]] = []
    last_end = None
    for r in dated:
        b = known_bounds(facts, r)
        if groups and b[0] <= last_end:
            groups[-1].append(r)
            last_end = max(last_end, b[1])
        else:
            groups.append([r])
            last_end = b[1]
    return groups


def _time_chain(groups: list[list[str]], nid) -> list[GEdge]:
    """相邻两组都只有一件事时画先后箭头（组内日期重叠，分不出先后，不画）。"""
    out = []
    for a, b in zip(groups, groups[1:]):
        if len(a) == 1 and len(b) == 1:
            out.append(GEdge(id=f"t-{a[0]}-{b[0]}", ref=None, src=nid(a[0]), dst=nid(b[0]), points=None, role=None,
                             label=(), joiner=None, label_box=None))
    return out


def _flowchart(facts: Facts, view: View, style, metrics: Metrics) -> dict[str, Any]:
    rids = list(view.record_ids)
    order = {r: i for i, r in enumerate(rids)}
    bad = [r for r in rids if facts.get(r).kind not in ("stage", "event")]
    if bad:
        raise SelectionError(f"{view.view_id}：流程图只画阶段和事件，{'、'.join(bad)} 放不进去")
    stages = sorted((r for r in rids if facts.get(r).kind == "stage"),
                    key=lambda r: (facts.get(r).detail.get("order"), order[r]))
    events = [r for r in rids if facts.get(r).kind == "event"]
    dated = [e for e in events if known_bounds(facts, e) is not None]
    undated = [e for e in events if known_bounds(facts, e) is None]
    node_specs = [_gnode("start", None, "start")]
    for s in stages:
        node_specs.append(_gnode(f"n-{s}", s, "rect", (f"{s}.label",)))
    for e in sorted(dated, key=lambda r: (known_bounds(facts, r), order[r])):
        node_specs.append(_gnode(f"n-{e}", e, "rect", (f"{e}.label",), sub=f"{e}.detail.date|date"))
    node_specs.append(_gnode("end", None, "end"))
    edges: list[GEdge] = []

    def mk(eid: str, a: str, b: str) -> GEdge:
        return GEdge(id=eid, ref=None, src=a, dst=b, points=None, role=None, label=(), joiner=None, label_box=None)

    for a, b in zip(stages, stages[1:]):
        if facts.get(a).detail.get("order") < facts.get(b).detail.get("order"):
            edges.append(mk(f"o-{a}-{b}", f"n-{a}", f"n-{b}"))
    groups = _date_groups(facts, dated, order)
    edges += _time_chain(groups, lambda r: f"n-{r}")
    # 起止伪节点接主线（阶段）；没有阶段时接最早、最晚的事件——但同组（日期重叠）的几件分不出谁先谁后，就不接
    first = f"n-{stages[0]}" if stages else (f"n-{groups[0][0]}" if groups and len(groups[0]) == 1 else None)
    last = f"n-{stages[-1]}" if stages else (f"n-{groups[-1][0]}" if groups and len(groups[-1]) == 1 else None)
    if first is None:
        node_specs = [n for n in node_specs if n.id != "start"]
    else:
        edges.insert(0, mk("p-start", "start", first))
    if last is None:
        node_specs = [n for n in node_specs if n.id != "end"]
    else:
        edges.append(mk("p-end", last, "end"))
    band = {e: _gnode(f"n-{e}", e, "rect", (f"{e}.label",)) for e in undated}
    if not node_specs:
        return _band_only(facts, view, style, metrics, undated, band)
    return _layered_geometry(facts, view, style, metrics, node_specs, edges, undated, band,
                             {"start": PSEUDO_START, "end": PSEUDO_END})


def _state(facts: Facts, view: View, style, metrics: Metrics) -> dict[str, Any]:
    rids = list(view.record_ids)
    order = {r: i for i, r in enumerate(rids)}
    bad = [r for r in rids if facts.get(r).kind not in ("stage", "event")]
    if bad:
        raise SelectionError(f"{view.view_id}：状态图只画阶段（状态）和事件（迁移），{'、'.join(bad)} 放不进去")
    stages = sorted((r for r in rids if facts.get(r).kind == "stage"),
                    key=lambda r: (facts.get(r).detail.get("order"), order[r]))
    if not stages:
        raise SelectionError(f"{view.view_id}：状态图至少要一个阶段（状态）")
    by_key = {}
    for s in stages:
        by_key.setdefault(stage_key(facts, s), s)
    events = [r for r in rids if facts.get(r).kind == "event"]
    undated = [e for e in events if known_bounds(facts, e) is None]
    trans = sorted((e for e in events if known_bounds(facts, e) is not None),
                   key=lambda r: (known_bounds(facts, r), order[r]))
    for e in trans:
        if event_stage(facts, e) not in by_key:
            raise SelectionError(f"{view.view_id}：事件 {e} 属于阶段 {event_stage(facts, e) or '（未标）'}，"
                                 "该阶段不在选图清单里，画不出它进入的状态")
    for a, b in zip(trans, trans[1:]):
        if not known_bounds(facts, a)[1] < known_bounds(facts, b)[0]:
            raise SelectionError(f"{view.view_id}：事件 {a} 与 {b} 日期重叠（同日或精度不足），分不出先后，"
                                 "状态迁移排不出来；请拆图或改用时间线")
    targeted = {by_key[event_stage(facts, e)] for e in trans}
    untargeted = [s for s in stages if s not in targeted]
    node_specs = [_gnode("start", None, "start")]
    node_specs += [_gnode(f"n-{s}", s, "round", (f"{s}.label",)) for s in stages]
    edges: list[GEdge] = []
    cur = "start"
    if untargeted:
        edges.append(GEdge(id="p-start", ref=None, src="start", dst=f"n-{untargeted[0]}", points=None, role=None,
                           label=(), joiner=None, label_box=None))
        cur = f"n-{untargeted[0]}"
    for e in trans:
        dst = f"n-{by_key[event_stage(facts, e)]}"
        edges.append(GEdge(id=f"t-{e}", ref=e, src=cur, dst=dst, points=None, role=None,
                           label=(f"{e}.detail.date|date", f"{e}.detail.action"), joiner="sep.space",
                           label_box=None))
        cur = dst
    band = {e: _gnode(f"n-{e}", e, "rect", (f"{e}.label",)) for e in undated}
    return _layered_geometry(facts, view, style, metrics, node_specs, edges, undated, band,
                             {"start": PSEUDO_START}, MAX_TRANSITION_TEXT_W)


def _band_only(facts: Facts, view: View, style, metrics: Metrics, rids: list[str], specs: dict[str, GNode]
               ) -> dict[str, Any]:
    node_w, heights = _size_nodes(facts, list(specs.values()), style, metrics)
    margin = style.spacing("margin")
    nodes, region, bottom = _band_below(facts, view, margin, MIN_CANVAS_W, rids, specs, node_w, heights, style,
                                        metrics, margin)
    return _geometry(view, MIN_CANVAS_W, bottom + margin, nodes, [], [region])


# ---------------------------------------------------------------------------
# 泳道图
# ---------------------------------------------------------------------------

LANE_PAD = 16.0
ROW_GAP = 36.0
STACK_GAP = 12.0


def _swimlane(facts: Facts, view: View, style, metrics: Metrics) -> dict[str, Any]:
    rids = list(view.record_ids)
    order = {r: i for i, r in enumerate(rids)}
    parties = [r for r in rids if facts.get(r).kind == "party"]
    items = [r for r in rids if facts.get(r).kind != "party"]
    owner: dict[str, str] = {}
    for r in items:
        o = lane_owner(facts, r)
        if o is None:
            raise SelectionError(f"{view.view_id}：{r}（{facts.get(r).kind}）没有执行主体，泳道图放不进去")
        if o not in parties:
            raise SelectionError(f"{view.view_id}：{r} 的主体 {o} 不在选图清单里，没有它的泳道")
        owner[r] = o
    if not parties:
        raise SelectionError(f"{view.view_id}：泳道图至少要一个主体")
    margin = style.spacing("margin")
    lh = style.line_height
    specs: dict[str, GNode] = {}
    for r in items:
        sub = f"{r}.detail.date|date" if facts.get(r).kind == "event" and known_bounds(facts, r) else None
        specs[r] = _gnode(f"n-{r}", r, "rect", (f"{r}.label",), sub=sub)
    node_w, heights = _size_nodes(facts, list(specs.values()), style, metrics)
    lanes = {p: GRegion(id=f"lane-{p}", ref=p, shape="rect", x=0, y=0, w=1, h=1, role=None, label=(f"{p}.label",),
                        chrome_key=None, joiner=None, label_box=None) for p in parties}
    lane_w = node_w + 2 * LANE_PAD
    label_sizes = {p: _region_label_size(facts, lanes[p], style, metrics, lane_w - 16) for p in parties}
    lane_w = max(lane_w, max(w for w, _ in label_sizes.values()) + 16)
    header_h = max(h for _, h in label_sizes.values()) + 16
    lane_x = {p: margin + i * lane_w for i, p in enumerate(parties)}
    top = margin
    y = top + header_h + 16
    boxes: dict[str, Box] = {}
    dated = [r for r in items if known_bounds(facts, r) is not None]
    undated = [r for r in items if known_bounds(facts, r) is None]
    groups = _date_groups(facts, dated, order)
    # 行：日期组依次成行。相邻两组都只有一件事、后一件又在更靠右的泳道时并进同一行，用横向箭头相连
    # （从左往右读，省纸）；日期重叠的组自成一行，组内不画先后箭头。
    lane_idx = {p: i for i, p in enumerate(parties)}
    rows: list[list[list[str]]] = []
    for g in groups:
        if (rows and len(g) == 1 and all(len(x) == 1 for x in rows[-1])
                and lane_idx[owner[g[0]]] > lane_idx[owner[rows[-1][-1][0]]]):
            rows[-1].append(g)
        else:
            rows.append([g])
    row_of: dict[str, int] = {}
    row_bounds: list[tuple[float, float]] = []
    for ri, row in enumerate(rows):
        members = [r for g in row for r in g]
        stack_h = {}
        for p in parties:
            here = [r for r in members if owner[r] == p]
            yy = y
            for r in here:
                boxes[r] = Box(lane_x[p] + (lane_w - node_w) / 2, yy, node_w, heights[specs[r].id])
                yy += heights[specs[r].id] + STACK_GAP
                row_of[r] = ri
            stack_h[p] = yy - y - STACK_GAP if here else 0.0
        row_h = max(stack_h.values())
        row_bounds.append((y, y + row_h))
        y += row_h + ROW_GAP
    bands = []
    if undated:
        band_top = y - ROW_GAP + 24 if groups else y
        band = GRegion(id="band-unknown", ref=None, shape="rect", x=0, y=0, w=1, h=1, role=None, label=(),
                       chrome_key=UNKNOWN_BAND_KEY, joiner=None, label_box=None)
        bw, bh = _region_label_size(facts, band, style, metrics, lane_w - 24)
        yy0 = band_top + 12 + bh + 12
        bottom = yy0
        for p in parties:
            yy = yy0
            for r in (r for r in undated if owner[r] == p):
                boxes[r] = Box(lane_x[p] + (lane_w - node_w) / 2, yy, node_w, heights[specs[r].id])
                yy += heights[specs[r].id] + STACK_GAP
            bottom = max(bottom, yy - STACK_GAP)
        band_box = Box(lane_x[parties[0]] + 4, band_top, len(parties) * lane_w - 8, bottom + 12 - band_top)
        bands.append(_region_json("band-unknown", None, "rect", band_box, f"chrome:{UNKNOWN_BAND_KEY}",
                                  Box(lane_x[parties[0]] + 12, band_top + 12, bw, bh)))
        y = band_box.bottom + 16
    else:
        y = y - ROW_GAP + 24 if groups else y
    lane_bottom = y
    # 先画泳道，再画分隔带（分隔带只描边，压在泳道底色上）
    regions = [_region_json(f"lane-{p}", p, "rect", Box(lane_x[p], top, lane_w, lane_bottom - top), f"{p}.label",
                            Box(lane_x[p] + 8, top + 8, lane_w - 16, header_h - 16)) for p in parties] + bands
    nodes = [_node_json(specs[r], boxes[r]) for r in items]
    edges = []
    for a, b in zip(groups, groups[1:]):
        if len(a) != 1 or len(b) != 1:
            continue
        ra, rb = a[0], b[0]
        ba, bb = boxes[ra], boxes[rb]
        if row_of[ra] == row_of[rb]:            # 同一行：左边一道的右边框 → 右边一道的左边框
            yy = ba.y + min(ba.h, bb.h) / 2
            pts = [(ba.right, yy), (bb.x, yy)]
        elif abs(ba.cx - bb.cx) < 0.5:          # 同一道：竖直向下
            pts = [(ba.cx, ba.bottom), (bb.cx, bb.y)]
        else:                                   # 换道换行：下、横（走两行之间的空当）、下
            ymid = row_bounds[row_of[ra]][1] + ROW_GAP / 2
            pts = [(ba.cx, ba.bottom), (ba.cx, ymid), (bb.cx, ymid), (bb.cx, bb.y)]
        e = GEdge(id=f"t-{ra}-{rb}", ref=None, src=specs[ra].id, dst=specs[rb].id, points=None, role=None,
                  label=(), joiner=None, label_box=None)
        edges.append(_edge_json(e, pts, None))
    width = margin * 2 + len(parties) * lane_w
    return _geometry(view, width, lane_bottom + margin, nodes, edges, regions)


# ---------------------------------------------------------------------------
# 维恩图
# ---------------------------------------------------------------------------

VENN_MARGIN = 8.0
VENN_GAP = 12.0


VENN_RATIOS = (1.0, 1.15, 1.3)   # 圆心距 / 半径：先试经典比例，放不下再拉开（两两交集变大）


def _venn_centers(n: int, d: float) -> list[tuple[float, float]]:
    if n == 2:
        return [(-d / 2, 0.0), (d / 2, 0.0)]
    h = d * math.sqrt(3) / 2
    return [(-d / 2, -h / 3), (d / 2, -h / 3), (0.0, 2 * h / 3)]


def _place_block(sig: tuple[int, ...], count: int, centers, R: float, w: float, h: float
                 ) -> tuple[float, float, int] | None:
    """在“只属于 sig 这几个集合”的区域里找一块地方放 count 个节点（尝试 1~3 列），取离各圆边界最远处。
    返回 (中心 x, 中心 y, 列数)；放不下返回 None。圆的内外用精确距离判断，各留 VENN_MARGIN。"""
    best = None
    inside = [centers[i] for i in sig]
    outside = [c for i, c in enumerate(centers) if i not in sig]
    x_lo = max(cx - R for cx, _ in inside)
    x_hi = min(cx + R for cx, _ in inside)
    y_lo = max(cy - R for _, cy in inside)
    y_hi = min(cy + R for _, cy in inside)
    step = max(4.0, R / 20)
    for cols in range(1, min(count, 3) + 1):
        rows = math.ceil(count / cols)
        bw, bh = cols * w + (cols - 1) * VENN_GAP, rows * h + (rows - 1) * VENN_GAP
        nx = int((x_hi - x_lo) / step) + 1
        ny = int((y_hi - y_lo) / step) + 1
        for j in range(ny):
            py = y_lo + j * step
            for i in range(nx):
                px = x_lo + i * step
                x0, y0, x1, y1 = px - bw / 2, py - bh / 2, px + bw / 2, py + bh / 2
                score = math.inf
                for cx, cy in inside:     # 四角都在圆内（留边）
                    far = max(math.hypot(x - cx, y - cy) for x, y in ((x0, y0), (x1, y0), (x0, y1), (x1, y1)))
                    score = min(score, R - far)
                if score < VENN_MARGIN:
                    continue
                for cx, cy in outside:    # 矩形上离圆心最近的点在圆外（留边）
                    qx, qy = min(max(cx, x0), x1), min(max(cy, y0), y1)
                    score = min(score, math.hypot(qx - cx, qy - cy) - R)
                if score < VENN_MARGIN:
                    continue
                key = (round(score, 6), -abs(round(py, 6)), -abs(round(px, 6)), -cols)
                if best is None or key > best[0]:
                    best = (key, (px, py, cols))
    return None if best is None else best[1]


def _venn(facts: Facts, view: View, style, metrics: Metrics) -> dict[str, Any]:
    rids = list(view.record_ids)
    sets = [r for r in rids if facts.get(r).kind in SET_KINDS]
    if not 2 <= len(sets) <= 3:
        raise SelectionError(f"{view.view_id}：维恩图只支持 2 到 3 个集合（案件、要件、证据或阶段），选图清单里有 {len(sets)} 个；"
                             "4 个以上请改用矩阵")
    members = [r for r in rids if r not in sets]
    mem = {s: set_members(facts, s) for s in sets}
    sig = {r: tuple(i for i, s in enumerate(sets) if r in mem[s]) for r in members}
    specs = {r: _gnode(f"n-{r}", r, "rect", (f"{r}.label",)) for r in members}
    node_w, heights = _size_nodes(facts, list(specs.values()), style, metrics, min_w=96.0, min_h=40.0)
    node_h = max(heights.values()) if heights else 40.0
    groups: dict[tuple[int, ...], list[str]] = {}
    for r in members:
        groups.setdefault(sig[r], []).append(r)
    inner = {k: v for k, v in groups.items() if k}
    R = max(96.0, node_w * 0.9)
    placement = None
    for _ in range(40):
        for ratio in VENN_RATIOS:
            centers = _venn_centers(len(sets), R * ratio)
            placement = {}
            for k in sorted(inner, key=lambda k: (-len(k), k)):
                p = _place_block(k, len(inner[k]), centers, R, node_w, node_h)
                if p is None:
                    placement = None
                    break
                placement[k] = p
            if placement is not None:
                break
        if placement is not None:
            break
        R = math.ceil(R * 1.08)
    if placement is None:
        raise SceneError(f"{view.view_id}：维恩图的区域放不下成员（半径加到 {R:g}px 仍不够）")
    boxes: dict[str, Box] = {}
    for k, (px, py, cols) in placement.items():
        rs = inner[k]
        rows = math.ceil(len(rs) / cols)
        bw, bh = cols * node_w + (cols - 1) * VENN_GAP, rows * node_h + (rows - 1) * VENN_GAP
        for i, r in enumerate(rs):
            c, rr = i % cols, i // cols
            boxes[r] = Box(px - bw / 2 + c * (node_w + VENN_GAP), py - bh / 2 + rr * (node_h + VENN_GAP),
                           node_w, node_h)
    if () in groups:   # 不属于任何集合的成员：放在圆右侧一列
        rs = groups[()]
        x = max(cx + R for cx, _ in centers) + 32
        total = len(rs) * node_h + (len(rs) - 1) * VENN_GAP
        for i, r in enumerate(rs):
            boxes[r] = Box(x, -total / 2 + i * (node_h + VENN_GAP), node_w, node_h)
    # 集合标签：上方两个圆的标签放在圆顶之上（左圆的靠左、右圆的靠右），下方圆的标签放在圆底之下
    regions_spec = []
    for i, s in enumerate(sets):
        cx, cy = centers[i]
        reg = GRegion(id=f"set-{s}", ref=s, shape="ellipse", x=cx - R, y=cy - R, w=2 * R, h=2 * R, role=None,
                      label=(f"{s}.label",), chrome_key=None, joiner=None, label_box=None)
        lw, lh = _region_label_size(facts, reg, style, metrics, MAX_REGION_TEXT_W, SET_LABEL)
        top_y = min(c[1] for c in centers) - R
        if len(sets) == 3 and i == 2:
            lb = Box(cx - lw / 2, cy + R + 8, lw, lh)          # 下方的圆：标签在圆底之下
        elif i == 0:
            lb = Box(-8.0 - lw, top_y - 8 - lh, lw, lh)       # 左上的圆：标签在圆顶之上、中线左侧
        else:
            lb = Box(8.0, top_y - 8 - lh, lw, lh)             # 右上的圆：标签在圆顶之上、中线右侧
        regions_spec.append((reg, lb))
    # 平移到画布
    xs = [b.x for b in boxes.values()] + [r.x for r, _ in regions_spec] + [lb.x for _, lb in regions_spec]
    ys = [b.y for b in boxes.values()] + [r.y for r, _ in regions_spec] + [lb.y for _, lb in regions_spec]
    xe = [b.right for b in boxes.values()] + [r.x + r.w for r, _ in regions_spec] + [lb.right for _, lb in regions_spec]
    ye = [b.bottom for b in boxes.values()] + [r.y + r.h for r, _ in regions_spec] + [lb.bottom for _, lb in regions_spec]
    margin = style.spacing("margin")
    content_w = max(xe) - min(xs)
    width = max(content_w + 2 * margin, MIN_CANVAS_W)
    dx = (width - content_w) / 2 - min(xs)
    dy = margin - min(ys)
    height = max(ye) - min(ys) + 2 * margin

    def mv(b: Box) -> Box:
        return Box(b.x + dx, b.y + dy, b.w, b.h)

    nodes = [_node_json(specs[r], mv(boxes[r])) for r in members]
    regions = [_region_json(reg.id, reg.ref, "ellipse", mv(Box(reg.x, reg.y, reg.w, reg.h)), reg.label[0], mv(lb))
               for reg, lb in regions_spec]
    return _geometry(view, width, height, nodes, [], regions)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

_BUILDERS = {"relation": _relation, "flowchart": _flowchart, "state": _state, "swimlane": _swimlane, "venn": _venn}


def auto_geometry(facts: Facts, view: View, style, metrics: Metrics | None = None) -> dict[str, Any]:
    """由代码算出一份几何（lv4.geometry/v0.1）。选图清单的内容放不进该图型时抛 SelectionError。"""
    if view is None or view.type not in _BUILDERS:
        raise SelectionError(f"{getattr(view, 'view_id', '?')}：{getattr(view, 'type', '?')} 不是自由型图")
    return _BUILDERS[view.type](facts, view, style, metrics or default_metrics())


def auto_layout(facts: Facts, view: View, style, metrics: Metrics | None = None) -> Scene:
    """兜底自动排版：auto_geometry 算几何，再走 validate_geometry 同一套校验；返回（未收尾的）场景。

    自检不过说明引擎有缺陷，抛 SceneError（附全部问题），不出半成品。
    """
    from .validate import validate_geometry

    m = metrics or default_metrics()
    geo = auto_geometry(facts, view, style, m)
    try:
        scene = validate_geometry(facts, view, geo, style, m)
    except GeometryError as exc:
        raise SceneError(f"{view.view_id} 的兜底自动排版没有通过自检（引擎缺陷，请报告）", exc.problems) from exc
    meta = tuple((k, "fallback" if k == "source" else v) for k, v in scene.meta)
    return replace(scene, meta=meta)
