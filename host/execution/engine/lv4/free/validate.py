"""自由型图的几何校验：validate_geometry(facts, view, geometry, style, metrics) -> Scene。

模型给的几何（lv4.geometry/v0.1，格式见 geometry.schema.json 与 ENGINE.md 附录）只有坐标和引用。
校验顺序（任何一项不过都抛 GeometryError(problems)，由调用方改用 fallback.auto_layout，不留半成品）：

  1. 文字直写：reject_free_text 扫描整份几何，夹带汉字、句子等自由文字即拒收（provenance.free_text）；
  2. 格式：geometry.schema.json（未知键一律拒收——事实状态、颜色、线型、箭头、字号都不许在几何里写）；
  3. 引用：记录存在、在选图清单里、未被排除、lifecycle=current、同一记录只画一次；文字引用只能取本记录或
     与之直接关联的记录的显示字段（label、short_label、detail.*）；角色（颜色）若写了必须等于按记录推出的；
  4. 连线语义（按图型）：关系线连的必须是关系记录的两端、方向一致；资金流向同理；流程图只画阶段顺序
     （order 递增）与日期先后（两端日期已知且先后分明）；状态迁移必须由事件支持、指向该事件所属阶段、
     按日期首尾相接；泳道图只画日期先后。日期未知的事件之间一律不得有先后箭头；
  5. 分区：泳道里的节点必须整个在所属主体的泳道内；维恩集合 2~3 个，每个成员只在它所属的集合里；
     日期未知的事件放进“日期未知的事项（不排先后）”分隔带；分组里只放属于该分组的记录；
  6. 几何：各图型的节点只能是该放的记录类别；节点互不重叠；连线端点落在节点边框上、不穿过无关节点、
     不钻进自己的端点节点、两条连线不叠在一起；
  7. 组装场景（文字放不下即 label.overflow），核文字归属（label.attribution：连线文字挨着自己的线、分区标题在自己的
     表头带、集合名挨着自己的圈），再跑 checks.check_scene：文字不压线不压框、不被后画的形状盖住、不出画布、
     状态线型与标注词、箭头语义、覆盖选图清单等（同一判据再核一遍）。

被拒时 GeometryError.problems 逐条是“[问题代码] 说明”，另有 .codes（问题代码去重后的元组）与 .findings（(代码, 说明) 对）。
"""
from __future__ import annotations

import math
from itertools import combinations
from typing import Any, Mapping

from ..checks import check_scene, errors, point_in_poly, poly_overlap_depth, segment_hits_box, shape_poly
from ..errors import GeometryError, ProvenanceError
from ..fill import JOINER_GROUP, chrome_table, reject_free_text
from ..measure import Metrics, default_metrics
from ..model import Facts, View, parse_ref, thaw
from ..scene import Box, Group, Scene, Text, text_block
from .build import build_scene, edge_points, make_shape, region_role
from .common import (BAND_CHROME_KEYS, ENDPOINT_TOL, FREE_TYPES, GROUP_KINDS, LABEL_GAP, PSEUDO_SHAPES,
                     RECORD_SHAPES, SET_KINDS, SYMMETRIC_VERBS, UNKNOWN_BAND_KEY, EdgeRule, GEdge, Geometry, GNode,
                     GRegion, composition_problem, ellipse_inside, ellipse_outside, event_stage, known_bounds,
                     lane_owner, parse_geometry, schema_problems, set_members, stage_key, strictly_before,
                     text_ref_problem, belongs)

__all__ = ["validate_geometry", "GeometryError", "region_relation", "stacked_pairs"]

STACK_TOL = 1.5        # 两段连线相距不到 1.5px 视为叠在一起
STACK_MIN_RUN = 3.0    # 叠在一起超过 3px 即报
# 文字归属（红队：分区标题、连线文字的槽位不受位置约束，能挪到别人旁边形成错配）
ATTR_SLACK = 14.0      # 连线文字、集合名离自己的线/圈最多 LABEL_GAP + 14px
ATTR_MARGIN = 1.0      # 而且要比离别的线/圈至少近 1px
HEADER_BAND = 48.0     # 矩形分区的标题要在分区内、离上沿（横泳道：离左沿）不超过 48px 的表头带里


class _Problems:
    def __init__(self) -> None:
        self.items: list[tuple[str, str]] = []

    def add(self, code: str, message: str) -> None:
        self.items.append((code, message))

    def __bool__(self) -> bool:
        return bool(self.items)


def _raise(view_id: str, probs: _Problems) -> None:
    if not probs:
        return
    err = GeometryError(f"{view_id} 的几何不合格（{len(probs.items)} 项），应改用兜底自动排版",
                        [f"[{c}] {m}" for c, m in probs.items])
    err.codes = tuple(dict.fromkeys(c for c, _ in probs.items))   # type: ignore[attr-defined]
    err.findings = tuple(probs.items)                              # type: ignore[attr-defined]
    raise err


# ---------------------------------------------------------------------------
# 几何关系
# ---------------------------------------------------------------------------

def region_relation(box: Box, r: GRegion, tol: float = 0.5) -> str:
    """矩形 box 与分区 r 的关系：inside（整个在内）/ outside（整个在外）/ straddle（压在边界上）。"""
    if r.shape == "ellipse":
        cx, cy, rx, ry = r.cx, r.cy, r.w / 2, r.h / 2
        if ellipse_inside(cx, cy, rx, ry, box, margin=1.0):
            return "inside"
        if ellipse_outside(cx, cy, rx, ry, box, margin=1.0):
            return "outside"
        return "straddle"
    rb = r.box
    if rb.contains(box, tol):
        return "inside"
    dx, dy = rb.overlap(box)
    if dx <= tol or dy <= tol:
        return "outside"
    return "straddle"


def _segments(pts):
    return list(zip(pts, pts[1:]))


def _collinear_run(s1, s2) -> float:
    """两段线段叠在一起（共线且相距 < STACK_TOL）的长度。"""
    (ax, ay), (bx, by) = s1
    length = math.hypot(bx - ax, by - ay)
    if length < 1e-9:
        return 0.0
    ux, uy = (bx - ax) / length, (by - ay) / length

    def perp(px: float, py: float) -> float:
        return abs((px - ax) * uy - (py - ay) * ux)

    (cx, cy), (dx, dy) = s2
    if perp(cx, cy) > STACK_TOL or perp(dx, dy) > STACK_TOL:
        return 0.0
    t1 = (cx - ax) * ux + (cy - ay) * uy
    t2 = (dx - ax) * ux + (dy - ay) * uy
    lo, hi = min(t1, t2), max(t1, t2)
    return max(0.0, min(length, hi) - max(0.0, lo))


def stacked_pairs(paths: Mapping[str, tuple]) -> list[tuple[str, str, float]]:
    """找出叠在一起的连线对（读者分不清是两条线）：[(连线甲, 连线乙, 重叠长度)]。"""
    out = []
    ids = list(paths)
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            run = 0.0
            for s1 in _segments(paths[a]):
                for s2 in _segments(paths[b]):
                    run = max(run, _collinear_run(s1, s2), _collinear_run(s2, s1))
            if run > STACK_MIN_RUN:
                out.append((a, b, run))
    return out


def _non_finite(obj: Any, where: str = "$") -> list[str]:
    if isinstance(obj, float) and not math.isfinite(obj):
        return [where]
    if isinstance(obj, Mapping):
        return [w for k, v in obj.items() for w in _non_finite(v, f"{where}.{k}")]
    if isinstance(obj, (list, tuple)):
        return [w for i, v in enumerate(obj) for w in _non_finite(v, f"{where}[{i}]")]
    return []


def _samples(p0, p1, step: float = 2.0):
    n = max(1, math.ceil(math.hypot(p1[0] - p0[0], p1[1] - p0[1]) / step))
    for i in range(n + 1):
        t = i / n
        yield p0[0] + (p1[0] - p0[0]) * t, p0[1] + (p1[1] - p0[1]) * t


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------

class _V:
    def __init__(self, facts: Facts, view: View, g: Geometry, style, probs: _Problems):
        self.facts, self.view, self.g, self.style, self.probs = facts, view, g, style, probs
        self.nodes: dict[str, GNode] = {}
        for n in g.nodes:
            self.nodes.setdefault(n.id, n)
        self.rules: dict[str, EdgeRule] = {}
        self.chrome = chrome_table()

    def add(self, code: str, msg: str) -> None:
        self.probs.add(code, msg)

    def kind(self, n: GNode) -> str:
        return "pseudo" if n.ref is None else self.facts.get(n.ref).kind

    # 头、编号、记录 -------------------------------------------------------
    def header(self) -> None:
        g, v = self.g, self.view
        if g.view_id != v.view_id:
            self.add("geometry.view", f"几何的 view_id={g.view_id} 与选图清单的 {v.view_id} 不符")
        if g.type != v.type:
            self.add("geometry.view", f"几何的 type={g.type} 与选图清单的 {v.type} 不符")
        seen: dict[str, str] = {}
        for what, items in (("节点", self.g.nodes), ("连线", self.g.edges), ("分区", self.g.regions)):
            for it in items:
                if it.id in seen:
                    self.add("geometry.id_duplicate", f"编号 {it.id} 重复（{seen[it.id]}与{what}）")
                else:
                    seen[it.id] = what

    def records(self) -> None:
        used: dict[str, list[str]] = {}
        external = self.view.audience in ("judge", "client")
        for it in (*self.g.nodes, *self.g.edges, *self.g.regions):
            if it.ref is None:
                continue
            used.setdefault(it.ref, []).append(it.id)
            self._in_view(it.ref, f"{it.id} 的记录")
            if self.facts.get(it.ref).lifecycle != "current":
                self.add("geometry.lifecycle", f"{it.id} 画的 {it.ref} lifecycle={self.facts.get(it.ref).lifecycle}，不得上图")
            if external and self.facts.is_privacy_restricted(it.ref):
                self.add("confidential.privacy_leak", f"{it.id} 画的 {it.ref} 含隐私限制信息，不得进入对外版")
        for rid, ids in used.items():
            if len(ids) > 1:
                self.add("geometry.duplicate_record", f"{rid} 画了 {len(ids)} 次（{', '.join(ids)}），同一记录只画一处")

    def _in_view(self, rid: str, where: str) -> bool:
        if rid in self.view.excluded_ids:
            self.add("geometry.excluded", f"{where} {rid} 已在选图清单里排除，不得上图")
            return False
        if rid not in self.view.record_ids:
            self.add("geometry.outside_view", f"{where} {rid} 不在选图清单 {self.view.view_id} 的 record_ids 里")
            return False
        return True

    def text(self, owner_id: str, owner_ref: str | None, refs, joiner: str | None, what: str = "文字") -> None:
        for ref in refs:
            prob = text_ref_problem(self.facts, ref, owner_ref)
            if prob:
                self.add("geometry.label_ref", f"{owner_id} 的{what} {ref}：{prob}")
                continue
            p = parse_ref(ref)
            if p.kind == "record" and p.id != owner_ref:
                self._in_view(p.id, f"{owner_id} 的{what}引用的记录")
        if len(refs) > 1 and joiner is None:
            self.add("geometry.joiner", f"{owner_id} 的{what}有 {len(refs)} 个引用，必须给 joiner（sep.* 固定连接词）")
        if joiner is not None and (not joiner.startswith(JOINER_GROUP) or joiner not in self.chrome):
            self.add("geometry.joiner", f"{owner_id} 的 joiner={joiner} 不是固定连接词（sep.*）")
        prob = composition_problem(self.facts, owner_ref, refs, joiner)
        if prob:
            self.add("geometry.joiner", f"{owner_id} 的{what}：{prob}")

    # 节点 ---------------------------------------------------------------
    def check_nodes(self) -> None:
        for n in self.g.nodes:
            if n.ref is None:
                if n.shape not in PSEUDO_SHAPES:
                    self.add("geometry.shape", f"节点 {n.id} 没有 ref：只有起止伪节点（shape=start/end）可以不引用记录")
                elif self.g.type not in ("flowchart", "state"):
                    self.add("geometry.shape", f"{self.g.type} 图不用起止伪节点（{n.id}）")
                if n.label or n.sub or n.label_box:
                    self.add("geometry.label_ref", f"伪节点 {n.id} 不能有文字")
                if abs(n.w - n.h) > 0.5:
                    self.add("geometry.shape", f"伪节点 {n.id} 必须是圆（w = h）")
                if n.role is not None and n.role != "connector":
                    self.add("geometry.role", f"伪节点 {n.id} 的 role 只能是 connector")
                continue
            if n.shape not in RECORD_SHAPES:
                self.add("geometry.shape", f"记录节点 {n.id}（{n.ref}）不能用 {n.shape}（只能是 {'、'.join(RECORD_SHAPES)}）")
            if n.shape == "circle" and abs(n.w - n.h) > 0.5:
                self.add("geometry.shape", f"节点 {n.id} 是 circle，w 与 h 必须相等")
            derived = self.facts.role_key(n.ref)
            if n.role is not None and n.role != derived:
                self.add("geometry.role", f"节点 {n.id} 的 role={n.role} 与记录 {n.ref} 的角色 {derived} 不符"
                                          "（颜色只由主体角色或对象类别决定，几何不能改）")
            if not n.label:
                self.add("geometry.label_missing", f"节点 {n.id}（{n.ref}）没有文字引用 label_ref")
            self.text(n.id, n.ref, n.label, n.joiner)
            if n.sub:
                self.text(n.id, n.ref, (n.sub,), None, "副标")
            if n.label_box is not None and not n.box.contains(n.label_box, 0.5):
                self.add("geometry.label_box", f"节点 {n.id} 的 label_box 必须在节点框内")

    # 分区 ---------------------------------------------------------------
    def check_regions(self) -> None:
        for r in self.g.regions:
            derived = region_role(self.facts, self.g.type, r)
            if r.role is not None and r.role != derived:
                self.add("geometry.role", f"分区 {r.id} 的 role={r.role} 应为 {derived}")
            if r.ref is None:
                if r.label:
                    self.add("geometry.label_ref", f"分区 {r.id} 没有记录，文字只能写 chrome:{UNKNOWN_BAND_KEY}")
                if r.chrome_key is None:
                    self.add("geometry.band", f"无记录的分区 {r.id} 只能是“日期未知的事项”分隔带，"
                                              f"label_ref 写 chrome:{UNKNOWN_BAND_KEY}")
                elif r.chrome_key not in BAND_CHROME_KEYS:
                    self.add("geometry.band", f"分区 {r.id} 的 chrome:{r.chrome_key} 不是分隔带用语（只能是 {UNKNOWN_BAND_KEY}）")
                if r.shape != "rect":
                    self.add("geometry.band", f"分隔带 {r.id} 必须是矩形")
                if self.g.type in ("relation", "venn"):
                    self.add("geometry.band", f"{self.g.type} 图不用分隔带（{r.id}）")
            else:
                if r.chrome_key is not None:
                    self.add("geometry.label_ref", f"分区 {r.id} 有记录 {r.ref}，文字要用事实表引用，不能用固定用语")
                if not r.label:
                    self.add("geometry.label_missing", f"分区 {r.id}（{r.ref}）没有文字引用 label_ref")
                self.text(r.id, r.ref, r.label, r.joiner)
        if self.g.type == "venn":
            self._venn()
        elif self.g.type == "swimlane":
            self._lanes()
        else:
            self._groups()
        if self.g.type in ("flowchart", "state", "swimlane"):
            self._bands()

    def _venn(self) -> None:
        sets: list[GRegion] = []
        for r in self.g.regions:
            if r.ref is None:
                continue
            k = self.facts.get(r.ref).kind
            if r.shape != "ellipse":
                self.add("venn.region", f"集合 {r.id} 必须是椭圆或圆（shape=ellipse）")
            elif k not in SET_KINDS:
                self.add("venn.region", f"{r.ref} 是 {k}，不能作维恩集合（只能是案件、要件、证据、阶段）")
            else:
                sets.append(r)
        if not 2 <= len(sets) <= 3:
            self.add("venn.sets", f"维恩图要 2 到 3 个集合，几何里有 {len(sets)} 个")
        members = {r.id: set_members(self.facts, r.ref) for r in sets}
        for n in self.g.nodes:
            if n.ref is None:
                continue
            want = sorted(r.id for r in sets if n.ref in members[r.id])
            inside, straddle = [], []
            for r in sets:
                rel = region_relation(n.box, r)
                if rel == "inside":
                    inside.append(r.id)
                elif rel == "straddle":
                    straddle.append(r.id)
            if straddle:
                self.add("venn.straddle", f"节点 {n.id}（{n.ref}）压在集合 {', '.join(straddle)} 的边界上")
            elif sorted(inside) != want:
                self.add("venn.membership", f"节点 {n.id}（{n.ref}）按事实表只属于 {', '.join(want) or '（任何集合都不属于）'}，"
                                            f"几何却放在 {', '.join(sorted(inside)) or '（所有集合之外）'}")

    def _lanes(self) -> None:
        lanes = [r for r in self.g.regions if r.ref is not None]
        by_party: dict[str, GRegion] = {}
        for r in lanes:
            if r.shape != "rect":
                self.add("swimlane.lane", f"泳道 {r.id} 必须是矩形")
            if self.facts.get(r.ref).kind != "party":
                self.add("swimlane.lane", f"泳道 {r.id} 必须是主体（P），{r.ref} 是 {self.facts.get(r.ref).kind}")
            else:
                by_party.setdefault(r.ref, r)
        for a, b in combinations(lanes, 2):
            dx, dy = a.box.overlap(b.box)
            if dx > 0.5 and dy > 0.5:
                self.add("swimlane.lane_overlap", f"泳道 {a.id} 与 {b.id} 重叠")
        for n in self.g.nodes:
            if n.ref is None:
                continue
            owner = lane_owner(self.facts, n.ref)
            if owner is None:
                self.add("swimlane.no_owner", f"{n.ref}（{self.kind(n)}）没有执行主体，放不进泳道")
            elif owner not in by_party:
                self.add("swimlane.no_lane", f"{n.ref} 的主体 {owner} 没有泳道")
            else:
                lane = by_party[owner]
                if region_relation(n.box, lane) != "inside":
                    self.add("swimlane.outside_lane", f"节点 {n.id}（{n.ref}）应整个在主体 {owner} 的泳道 {lane.id} 里")

    def _groups(self) -> None:
        for r in self.g.regions:
            if r.ref is None:
                continue
            k = self.facts.get(r.ref).kind
            if r.shape != "rect":
                self.add("geometry.group", f"分组 {r.id} 必须是矩形（椭圆集合只用于维恩图）")
                continue
            if k not in GROUP_KINDS:
                self.add("geometry.group", f"{r.ref} 是 {k}，不能作分组（只能是案件、主体、阶段、要件）")
                continue
            for n in self.g.nodes:
                if n.ref is None:
                    continue
                rel = region_relation(n.box, r)
                if rel == "straddle":
                    self.add("geometry.group", f"节点 {n.id}（{n.ref}）压在分组 {r.id} 的边界上")
                elif rel == "inside" and not belongs(self.facts, n.ref, r.ref):
                    self.add("geometry.group", f"{n.ref} 不属于 {r.ref}，不能放进分组 {r.id}")

    def _undated(self, n: GNode) -> bool:
        """不能按时间排位的节点：泳道图里凡是没有已知主日期（facts.date）的记录；流程、状态图里日期未知的事件
        （阶段按主线顺序排，不按日期）。"""
        if self.g.type == "swimlane":
            return known_bounds(self.facts, n.ref) is None
        return self.kind(n) == "event" and known_bounds(self.facts, n.ref) is None

    def _bands(self) -> None:
        bands = [r for r in self.g.regions if r.ref is None and r.chrome_key == UNKNOWN_BAND_KEY]
        for n in self.g.nodes:
            if n.ref is None:
                continue
            rels = [(b, region_relation(n.box, b)) for b in bands]
            inside = [b.id for b, rel in rels if rel == "inside"]
            straddle = [b.id for b, rel in rels if rel == "straddle"]
            unknown = self._undated(n)
            if straddle:
                self.add("geometry.band", f"节点 {n.id}（{n.ref}）压在分隔带 {', '.join(straddle)} 的边界上")
            elif unknown and not inside:
                self.add("geometry.unknown_date", f"{n.ref} 没有已知日期，要放进“日期未知的事项（不排先后）”分隔带，"
                                                  "不能混在按先后排列的事项里")
            elif inside and not unknown:
                self.add("geometry.band", f"{n.ref} 日期已知（或按主线顺序排位），不应放进日期未知分隔带")

    # 连线 ---------------------------------------------------------------
    def check_edges(self) -> None:
        for e in self.g.edges:
            ok = True
            for end in (e.src, e.dst):
                if end not in self.nodes:
                    self.add("geometry.edge_endpoint", f"连线 {e.id} 的端点 {end} 不是节点")
                    ok = False
            if e.ref is None:
                if e.label:
                    self.add("geometry.label_ref", f"连线 {e.id} 没有记录，不能配文字")
            else:
                self.text(e.id, e.ref, e.label, e.joiner)
            if not ok:
                continue
            rule = self._edge_rule(e, self.nodes[e.src], self.nodes[e.dst])
            if rule is None:
                continue
            if e.ref is not None and not e.label:
                self.add("geometry.label_missing", f"连线 {e.id}（{e.ref}）没有文字引用 label_ref（不标注的连线说不清是什么）")
            if e.role is not None and e.role != rule.role:
                self.add("geometry.role", f"连线 {e.id} 的 role={e.role} 应为 {rule.role}")
            self.rules[e.id] = rule
        if self.g.type == "state":
            self._state_chronology()
        self._edge_geometry()

    def _edge_rule(self, e: GEdge, src: GNode, dst: GNode) -> EdgeRule | None:
        t = self.g.type
        if t == "relation":
            return self._relation_rule(e, src, dst)
        if t == "venn":
            self.add("edge.unsupported", f"维恩图不画连线（{e.id}）")
            return None
        if t == "flowchart":
            return self._flowchart_rule(e, src, dst)
        if t == "state":
            return self._state_rule(e, src, dst)
        return self._swimlane_rule(e, src, dst)

    def _relation_rule(self, e: GEdge, src: GNode, dst: GNode) -> EdgeRule | None:
        if e.ref is None:
            self.add("edge.unsupported", f"关系图的连线 {e.id} 必须引用关系（R）或资金流向（F）记录")
            return None
        r = self.facts.get(e.ref)
        if r.kind not in ("relation", "flow"):
            self.add("edge.unsupported", f"关系图的连线 {e.id} 引用的 {e.ref} 是 {r.kind}，只能是关系或资金流向")
            return None
        frm, to = r.detail.get("from"), r.detail.get("to")
        a, b = src.ref, dst.ref
        sym = r.kind == "relation" and r.detail.get("verb") in SYMMETRIC_VERBS
        if (a, b) == (frm, to) or (sym and (a, b) == (to, frm)):
            if r.kind == "relation":
                return EdgeRule("relation", "relation", not sym, self.facts.role_key(e.ref))
            return EdgeRule("flow", "flow", True, self.facts.role_key(e.ref))
        if (a, b) == (to, frm):
            self.add("edge.direction", f"连线 {e.id} 的方向与 {e.ref} 相反：记录是 {frm}→{to}，几何画成 {a}→{b}")
        else:
            self.add("edge.endpoint_mismatch", f"连线 {e.id}（{e.ref}）应连 {frm} 与 {to}，几何连的是 {a or src.id} 与 {b or dst.id}")
        return None

    def _time_rule(self, e: GEdge, src: GNode, dst: GNode) -> EdgeRule | None:
        if src.ref is None or dst.ref is None:
            self.add("edge.unsupported", f"先后箭头 {e.id} 的两端必须是有日期的记录节点")
            return None
        sb = strictly_before(self.facts, src.ref, dst.ref)
        if sb is None:
            unknown = [r for r in (src.ref, dst.ref) if known_bounds(self.facts, r) is None]
            self.add("edge.unknown_date", f"连线 {e.id}：{'、'.join(unknown)} 日期未知，不得画先后箭头")
            return None
        if not sb:
            if strictly_before(self.facts, dst.ref, src.ref):
                self.add("edge.order_reversed", f"先后箭头 {e.id} 从较晚的 {src.ref} 指向较早的 {dst.ref}")
            else:
                self.add("edge.order_ambiguous", f"连线 {e.id}：{src.ref} 与 {dst.ref} 的日期重叠（同日或精度不足），"
                                                 "分不出先后，不得画先后箭头")
            return None
        return EdgeRule("time", "time_order", True, "connector")

    def _pseudo_rule(self, e: GEdge, src: GNode, dst: GNode, state_only: bool) -> EdgeRule | None:
        if src.shape == "end" or dst.shape == "start" or (src.pseudo and dst.pseudo):
            self.add("edge.pseudo", f"连线 {e.id}：起点伪节点只出不进，终点伪节点只进不出，二者不直接相连")
            return None
        other = dst if src.pseudo else src
        if state_only and self.kind(other) != "stage":
            self.add("edge.pseudo", f"连线 {e.id}：状态图的起止伪节点只连状态（阶段）节点")
            return None
        if e.ref is not None:
            self.add("edge.pseudo", f"起止伪节点的连线 {e.id} 不引用记录")
            return None
        return EdgeRule("pseudo", "transition", True, "connector")

    def _flowchart_rule(self, e: GEdge, src: GNode, dst: GNode) -> EdgeRule | None:
        if src.pseudo or dst.pseudo:
            return self._pseudo_rule(e, src, dst, False)
        if e.ref is not None:
            self.add("edge.unsupported", f"流程图的连线 {e.id} 不引用记录：只画阶段顺序（阶段→阶段）和日期先后（事件→事件）")
            return None
        if e.src == e.dst:
            self.add("edge.unsupported", f"流程图不画自环（{e.id}）")
            return None
        ka, kb = self.kind(src), self.kind(dst)
        if ka == kb == "stage":
            oa, ob = self.facts.get(src.ref).detail.get("order"), self.facts.get(dst.ref).detail.get("order")
            if oa < ob:
                return EdgeRule("order", "transition", True, "connector")
            self.add("edge.order_reversed", f"连线 {e.id}：阶段 {src.ref}（第 {oa} 步）不在 {dst.ref}（第 {ob} 步）之前，"
                                            "流程只能沿执行主线的阶段顺序前进")
            return None
        if ka == kb == "event":
            return self._time_rule(e, src, dst)
        self.add("edge.unsupported", f"流程图的连线 {e.id} 连的是 {ka} 与 {kb}：只能是阶段→阶段或事件→事件")
        return None

    def _state_rule(self, e: GEdge, src: GNode, dst: GNode) -> EdgeRule | None:
        if e.ref is None:
            if src.pseudo or dst.pseudo:
                return self._pseudo_rule(e, src, dst, True)
            self.add("edge.unsupported", f"状态迁移 {e.id} 没有记录：迁移必须引用触发它的事件（E）")
            return None
        r = self.facts.get(e.ref)
        if r.kind != "event":
            self.add("edge.unsupported", f"状态迁移 {e.id} 引用的 {e.ref} 是 {r.kind}，只能是事件（E）")
            return None
        ok = True
        if dst.pseudo or self.kind(dst) != "stage":
            self.add("state.target", f"状态迁移 {e.id} 必须指向状态（阶段）节点")
            ok = False
        elif event_stage(self.facts, e.ref) != stage_key(self.facts, dst.ref):
            self.add("state.target", f"状态迁移 {e.id}：事件 {e.ref} 属于阶段 {event_stage(self.facts, e.ref) or '（未标）'}，"
                                     f"却指向 {dst.ref}（{stage_key(self.facts, dst.ref)}）")
            ok = False
        if not (src.shape == "start" or (not src.pseudo and self.kind(src) == "stage")):
            self.add("state.source", f"状态迁移 {e.id} 必须从状态（阶段）节点或起点伪节点出发")
            ok = False
        if known_bounds(self.facts, e.ref) is None:
            self.add("edge.unknown_date", f"状态迁移 {e.id}：事件 {e.ref} 日期未知，不得作为有先后的状态迁移")
            ok = False
        return EdgeRule("transition", "transition", True, self.facts.role_key(e.ref)) if ok else None

    def _state_chronology(self) -> None:
        """状态迁移按事件日期首尾相接：每次迁移都从上一次迁移进入的状态出发。"""
        trans = [e for e in self.g.edges if e.id in self.rules and self.rules[e.id].kind == "transition"]
        trans.sort(key=lambda e: (known_bounds(self.facts, e.ref), e.id))
        for prev, cur in zip(trans, trans[1:]):
            bp, bc = known_bounds(self.facts, prev.ref), known_bounds(self.facts, cur.ref)
            if not bp[1] < bc[0]:
                self.add("state.ambiguous_order", f"状态迁移 {prev.id}（{prev.ref}）与 {cur.id}（{cur.ref}）的日期重叠，分不出先后")
            elif cur.src != prev.dst:
                self.add("state.chronology", f"状态迁移 {cur.id}（{cur.ref}）应从 {prev.dst} 出发"
                                             f"（按日期，上一次迁移 {prev.id} 之后案件处于该状态），几何画成从 {cur.src} 出发")
        starts = [e for e in self.g.edges if e.id in self.rules and self.rules[e.id].kind == "pseudo"
                  and self.nodes[e.src].shape == "start"]
        if trans and starts:
            first = trans[0]
            init = {e.dst for e in starts}
            if first.src not in init and self.nodes[first.src].shape != "start":
                self.add("state.chronology", f"最早的状态迁移 {first.id}（{first.ref}）应从初始状态 {', '.join(sorted(init))} 出发")

    def _swimlane_rule(self, e: GEdge, src: GNode, dst: GNode) -> EdgeRule | None:
        if e.ref is not None:
            self.add("edge.unsupported", f"泳道图的连线 {e.id} 只画日期先后，不引用记录")
            return None
        if e.src == e.dst:
            self.add("edge.unsupported", f"泳道图不画自环（{e.id}）")
            return None
        return self._time_rule(e, src, dst)

    def _edge_geometry(self) -> None:
        paths = {}
        for e in self.g.edges:
            if e.src not in self.nodes or e.dst not in self.nodes:
                continue
            src, dst = self.nodes[e.src], self.nodes[e.dst]
            pts = edge_points(e, self.nodes)
            paths[e.id] = pts
            if e.src == e.dst and len(pts) < 3:
                self.add("geometry.edge_endpoint", f"自环 {e.id} 至少要三个点")
            polys = {n.id: shape_poly(make_shape(n, self.style)) for n in (src, dst)}
            if e.points is not None:
                for (x, y), n, which in ((pts[0], src, "起点"), (pts[-1], dst, "终点")):
                    poly = polys[n.id]
                    if not point_in_poly(poly, x, y, -ENDPOINT_TOL) or point_in_poly(poly, x, y, ENDPOINT_TOL):
                        self.add("geometry.edge_endpoint",
                                 f"连线 {e.id} 的{which} ({x:g},{y:g}) 不在节点 {n.id} 的边框上（容差 {ENDPOINT_TOL:g}px）")
            # 连线中段不得钻进自己的端点节点（端点附近 6px 以内不算）
            ends = (pts[0], pts[-1])
            hit = False
            for p0, p1 in zip(pts, pts[1:]):
                for x, y in _samples(p0, p1):
                    if min(math.hypot(x - ex, y - ey) for ex, ey in ends) < 6.0:
                        continue
                    if any(point_in_poly(poly, x, y, 2.0) for poly in polys.values()):
                        hit = True
                        break
                if hit:
                    break
            if hit:
                self.add("connector.through_own", f"连线 {e.id} 的中段穿进了自己的端点节点")
        for a, b, run in stacked_pairs(paths):
            self.add("connector.stacked", f"连线 {a} 与 {b} 叠在一起约 {run:.0f}px，读者分不清是两条线")
        # 连线不得穿过无关节点（与 checks 的 connector.through_box 同一判据，这里先查，好与其他几何问题一并报出）
        polys = {n.id: shape_poly(make_shape(n, self.style)) for n in self.g.nodes}
        for e in self.g.edges:
            if e.id not in paths:
                continue
            pts = paths[e.id]
            ends = (pts[0], pts[-1])
            for n in self.g.nodes:
                if n.id in (e.src, e.dst):
                    continue
                poly = polys[n.id]
                if any(point_in_poly(poly, x, y, -3.0) for x, y in ends):
                    continue
                if any(point_in_poly(poly, x, y, 2.0) for p0, p1 in zip(pts, pts[1:]) for x, y in _samples(p0, p1)):
                    self.add("connector.through_box", f"连线 {e.id} 穿过了不是它端点的节点 {n.id}")

    def check_kinds(self) -> None:
        """各图型的节点能是哪类记录：关系、资金流向要画成连线；流程图的节点是阶段或事件；状态图的节点是阶段
        （日期未知的事件只能进分隔带，日期已知的事件要画成状态迁移）；维恩图的案件、要件等画成集合，不画成节点。"""
        t = self.g.type
        for n in self.g.nodes:
            if n.ref is None:
                continue
            k = self.kind(n)
            if t == "relation" and k in ("relation", "flow"):
                self.add("geometry.kind", f"{n.ref} 是{'关系' if k == 'relation' else '资金流向'}，关系图里要画成连线，不画成节点")
            elif t == "flowchart" and k not in ("stage", "event"):
                self.add("geometry.kind", f"流程图的节点只能是阶段或事件，{n.ref} 是 {k}")
            elif t == "state" and k != "stage":
                if k == "event" and known_bounds(self.facts, n.ref) is not None:
                    self.add("geometry.kind", f"{n.ref} 日期已知，状态图里要画成状态迁移（连线），不画成节点")
                elif k != "event":
                    self.add("geometry.kind", f"状态图的节点只能是阶段（状态），{n.ref} 是 {k}")
            elif t == "venn" and k in SET_KINDS:
                self.add("geometry.kind", f"{n.ref} 是 {k}，维恩图里要画成集合（椭圆分区），不画成节点")

    def check_node_overlap(self) -> None:
        """节点之间不得重叠（套在另一个节点里也不行：自由型图的节点没有“包含”的含义，包含用分区表达）。"""
        polys = {n.id: shape_poly(make_shape(n, self.style)) for n in self.g.nodes}
        for a, b in combinations(self.g.nodes, 2):
            if poly_overlap_depth(polys[a.id], polys[b.id]) > 1.0:
                self.add("overlap.shape_shape", f"节点 {a.id} 与 {b.id} 重叠")


# ---------------------------------------------------------------------------
# 文字归属：文字必须挨着它所属的线、圈、分区
# ---------------------------------------------------------------------------

def _pt_box(px: float, py: float, b: Box) -> float:
    dx = max(b.x - px, 0.0, px - b.right)
    dy = max(b.y - py, 0.0, py - b.bottom)
    return math.hypot(dx, dy)


def _pt_seg(px: float, py: float, a, b) -> float:
    ax, ay = a
    bx, by = b
    vx, vy = bx - ax, by - ay
    ln = vx * vx + vy * vy
    t = 0.0 if ln == 0 else max(0.0, min(1.0, ((px - ax) * vx + (py - ay) * vy) / ln))
    return math.hypot(px - (ax + t * vx), py - (ay + t * vy))


def box_polyline_gap(box: Box, pts) -> float:
    """文字块到折线的最近距离（相交为 0）。"""
    best = math.inf
    corners = ((box.x, box.y), (box.right, box.y), (box.right, box.bottom), (box.x, box.bottom))
    for a, b in zip(pts, pts[1:]):
        if segment_hits_box(a, b, box) or box.contains_point(*a):
            return 0.0
        best = min(best, _pt_box(*a, box), _pt_box(*b, box), *(_pt_seg(cx, cy, a, b) for cx, cy in corners))
    return best


def box_ellipse_gap(box: Box, r: GRegion) -> float:
    """文字块到椭圆边界（圈外一侧）的距离；与椭圆相交为 0。对圆是精确值。"""
    rx, ry = r.w / 2, r.h / 2
    px = min(max(r.cx, box.x), box.right)
    py = min(max(r.cy, box.y), box.bottom)
    d = math.hypot((px - r.cx) / rx, (py - r.cy) / ry)
    return max(0.0, (d - 1.0) * min(rx, ry))


def _texts_block(scene: Scene, gid: str, metrics: Metrics) -> Box | None:
    g = scene.find(gid)
    if not isinstance(g, Group):
        return None
    blk = None
    for t in g.children:
        if isinstance(t, Text):
            b = text_block(t, metrics)
            blk = b if blk is None else blk.union(b)
    return blk


def check_attribution(scene: Scene, g: Geometry, nodes: Mapping[str, GNode], metrics: Metrics, probs: _Problems) -> None:
    """文字归属（几何里的 label_box 模型可以随便给，这里按位置核“这段字属于谁”）：
      - 连线文字（含状态标注词）离自己的线不超过 LABEL_GAP + 14px，并且比离别的任何连线都近；不得放进节点框里；
      - 矩形分区（泳道、分组、分隔带）的标题必须在本分区内、在表头带里（竖排离上沿、横泳道离左沿不超过 48px）；
      - 维恩集合名离自己的圈不超过 LABEL_GAP + 14px、比离别的圈都近，且不压在别的圈上或圈里。"""
    paths = {e.id: edge_points(e, nodes) for e in g.edges if e.src in nodes and e.dst in nodes}
    node_boxes = {n.id: n.box for n in g.nodes}
    for e in g.edges:
        blk = _texts_block(scene, f"{e.id}.g", metrics)
        if blk is None or e.id not in paths:
            continue
        own = box_polyline_gap(blk, paths[e.id])
        if own > LABEL_GAP + ATTR_SLACK:
            probs.add("label.attribution", f"连线 {e.id} 的文字离自己的线 {own:.1f}px，超过 {LABEL_GAP + ATTR_SLACK:g}px，"
                                           "读者认不出它属于哪条线")
            continue
        for oid, pts in paths.items():
            if oid == e.id:
                continue
            other = box_polyline_gap(blk, pts)
            if other <= own + ATTR_MARGIN:
                probs.add("label.attribution", f"连线 {e.id} 的文字离别的连线 {oid}（{other:.1f}px）不比离自己的线"
                                               f"（{own:.1f}px）远，会被认成 {oid} 的文字")
                break
        for nid, nb in node_boxes.items():
            if nb.contains(blk, 0.5):
                probs.add("label.attribution", f"连线 {e.id} 的文字放在节点 {nid} 的框里，会被认成节点的文字")
                break
    sets = [r for r in g.regions if r.shape == "ellipse"]
    for r in g.regions:
        blk = _texts_block(scene, f"{r.id}.g", metrics)
        if blk is None:
            continue
        if r.shape == "rect":
            if not r.box.contains(blk, 0.5):
                probs.add("label.attribution", f"分区 {r.id} 的标题不在它自己的范围里，会被认成别的分区的标题")
                continue
            horizontal = g.type == "swimlane" and r.ref is not None and r.h < r.w
            off = (blk.x - r.x) if horizontal else (blk.y - r.y)
            if off > HEADER_BAND:
                probs.add("label.attribution", f"分区 {r.id} 的标题离{'左' if horizontal else '上'}沿 {off:.1f}px，"
                                               f"要放在表头带里（{HEADER_BAND:g}px 以内）")
            for nid, nb in node_boxes.items():
                if nb.contains(blk, 0.5):
                    probs.add("label.attribution", f"分区 {r.id} 的标题放在节点 {nid} 的框里")
                    break
            continue
        own = box_ellipse_gap(blk, r)
        if own > LABEL_GAP + ATTR_SLACK:
            probs.add("label.attribution", f"集合 {r.id} 的名称离自己的圈 {own:.1f}px，超过 {LABEL_GAP + ATTR_SLACK:g}px")
            continue
        for o in sets:
            if o.id == r.id:
                continue
            if region_relation(blk, o) != "outside":
                probs.add("label.attribution", f"集合 {r.id} 的名称压在别的集合 {o.id} 上或圈里，分不清是谁的名称")
                break
            if box_ellipse_gap(blk, o) <= own + ATTR_MARGIN:
                probs.add("label.attribution", f"集合 {r.id} 的名称离别的集合 {o.id} 不比离自己的圈远，会被认成 {o.id} 的名称")
                break


def validate_geometry(facts: Facts, view: View, geometry: Any, style, metrics: Metrics | None = None) -> Scene:
    """校验模型给的几何，合格则返回（未收尾的）场景；不合格抛 GeometryError（problems 逐条列出，codes 为问题代码）。

    调用方：捕获 GeometryError 后改用 lv4.free.fallback.auto_layout（或直接用 lv4.free.free_scene）。
    """
    m = metrics or default_metrics()
    probs = _Problems()
    if view is None:
        probs.add("geometry.view", "没有选图清单视图（view），无从校验")
        _raise("?", probs)
    vid = view.view_id
    if view.type not in FREE_TYPES:
        probs.add("geometry.view", f"{vid} 是 {view.type}，不是自由型图（{'、'.join(FREE_TYPES)}）")
        _raise(vid, probs)
    if not isinstance(geometry, Mapping):
        probs.add("geometry.schema", "几何必须是 JSON 对象")
        _raise(vid, probs)
    # 1. 文字直写
    try:
        reject_free_text(geometry, facts)
    except ProvenanceError as exc:
        for p in exc.problems:
            probs.add("provenance.free_text", p)
    # 2. 格式（另核数字都是有限数：JSON 解析器可能放进 NaN/Infinity，schema 的大小比较拦不住）
    plain = thaw(geometry)
    for p in schema_problems(plain):
        probs.add("geometry.schema", p)
    for where in _non_finite(plain):
        probs.add("geometry.schema", f"{where}：数字必须是有限数")
    _raise(vid, probs)
    g = parse_geometry(plain)
    # 3~6. 引用、连线语义、分区、连线几何
    v = _V(facts, view, g, style, probs)
    v.header()
    v.records()
    v.check_nodes()
    v.check_kinds()
    v.check_node_overlap()
    v.check_regions()
    v.check_edges()
    _raise(vid, probs)
    # 7. 组装 + 场景检查
    build_errors: list[tuple[str, str]] = []
    scene = build_scene(facts, view, g, v.rules, style, m, errors=build_errors)
    for code, msg in build_errors:
        probs.add(code, msg)
    _raise(vid, probs)
    check_attribution(scene, g, v.nodes, m, probs)
    _raise(vid, probs)
    for f in errors(check_scene(scene, facts, view, geometry, style=style, metrics=m)):
        where = f"（图元 {', '.join(f.prims)}）" if f.prims else ""
        probs.add(f.code, f.message + where)
    _raise(vid, probs)
    return scene
