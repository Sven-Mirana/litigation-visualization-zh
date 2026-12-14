"""时间线（timeline，规则型）：事件按事实表日期精确排在时间轴上。

画法（参照 diagram-design 2.6.192 references/type-timeline.md，MIT，Copyright (c) 2025 Cathryn Lavery，经改写吸收，未复制代码）：
- 多轨：默认每个案号一条轨（没有 case_ref 的事件按实施主体 actor 成轨），也可按意图显式分轨；
  轨道标题取 <轨道记录>.label（案号、主体名称）；
- 刻度：按时间比例（x = x0 + (日序 − t0) × k，间隔诚实，不为好看拉匀）或按先后顺序（等距，只表达先后）；
- 每个事件：轴上一个标记（同轨同一日期的事件共用一个标记），轴下（排不下时上下交替）一张卡片：
  日期（<E>.detail.date|date）、事件（<E>.label）、非“文书支持”时的状态标注词；
  卡片按先后一维避让、用引线连回标记，同日多事件并排、不重叠；
- 日期精度：到日的画圆点，只到月、只到年的画成覆盖整月、整年的区间条（按顺序刻度时画定宽短条），
  卡片上的日期也只写到月、年；
- 日期未知的事件不上轴，单独放在“日期未知的事项（不排先后）”区，不画任何先后线；
- 阶段分隔带：按事件的 stage_key 归入执行主线阶段（S 记录），每段从该阶段最早的事件起、到下一阶段起点止；
  轨道上方画分段色带、标阶段名，各轨画分隔线；
- 不画先后箭头（先后由时间轴表达，也免得把先后画成因果）。

排版意图（模型只给结构，文字一律写记录编号或英文标识符）：
  {"schema": "lv4.intent/v0.1", "view_id": "judge-01", "type": "timeline",
   "scale": "proportional",        # 或 "ordinal"（按先后顺序等距）
   "tracks": "by_case",            # 或 "by_actor" / "single"
                                   # / [{"key": "C002", "records": ["E003", …], "label": "C002.label"}]（显式分轨：
                                   #   key 必须是本图 record_ids 里的案件或主体；标题只能是 key 自己的 label/short_label；
                                   #   records 里的事件必须属于 key——案件看 case_ref，主体看 actor）
   "track_order": ["C001", …],     # 可省：缺省按各轨最早日期
   "phases": "by_stage",           # "auto"（缺省：阶段记录都在本图记录里才画）/ "by_stage" / "none"
   "emphasis": ["E007"],           # 可省：与选图清单 emphasis 合并
   "label_field": "label",         # 或 "short_label"（有简称的用简称）
   "color_by": "actor",            # 卡片按实施主体的角色着色；"kind" 则一律按对象类别
   "rows": "auto",                 # "auto"（先只排轴下，排不下再上下交替）/ "below" / "both"
   "card_width": 144, "width": 1000}

比例检查：@register_proportion("timeline") 从事实表重算每个标记该在的位置（按比例：日序映射；按顺序：名次映射）、
标记的点/区间画法是否与日期精度相符、阶段色带的起点与连续性、轨道卡片是否都有标记、日期未知的是否没上轴，容差 0.5px；
另按事实表重算每张卡片、每个标记该在哪条轨（案件轨看 case_ref，主体轨看 actor），轨道标题必须是轨道记录自己的
label/short_label（红队：两个案号的轨道标题互换，民初案的事件就画到了“执0001号”名下，检查全过）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping

from ..checks import Ctx, Finding, register_proportion
from ..errors import Overflow
from ..fill import reject_free_text
from ..measure import Metrics, default_metrics
from ..model import RID_RE, Facts, View
from ..scene import Ellipse, Line, Path, Polyline, Rect, Scene, bbox, path_d
from . import _timebase as tb

TYPE = "timeline"
INTENT_KEYS = ("scale", "tracks", "track_order", "phases", "emphasis", "label_field", "color_by", "rows",
               "card_width", "width", "ticks")
MARKER_R = 5.0          # 到日的事件：轴上圆点半径
RANGE_H = 8.0           # 只到月/年的事件：轴上区间条高
BRACKET_H = 5.0         # 区间日期（not_before/not_after）：括号半高
BRACKET_HOOK = 4.0      # 括号折耳宽
INTERVAL_OPEN_MIN = 36.0  # 开口区间括号最短长度（px）
RANGE_W_ORDINAL = 20.0  # 按顺序刻度时区间条的定宽
LEADER_MIN = 10.0       # 引线区最小高度（v0.2 收短，少斜穿）
LEADER_MAX = 22.0
TAB_H = 10.0            # 阶段色带高
LANE_PAD = 4.0          # 轨道上下留白
MAX_CARD_W = 360.0
TIGHT_CARD_W = 64.0


def _is_interval(a: tuple) -> bool:
    return len(a) == 3 and isinstance(a[0], str)


def _sort_span(a: tuple) -> tuple[int, int]:
    return (a[1], a[2]) if _is_interval(a) else (a[0], a[1])


def _event_anchor(facts: Facts, rid: str) -> tuple | None:
    """事件的轴锚点：精确日期返回 (首日, 末日)，区间日期返回 ("after"|"before"|"between", s0, s1)，完全未知返回 None。"""
    a = tb.anchor(facts, rid)
    if a is not None:
        return a
    iv = tb.interval_anchor(facts, rid)
    if iv is None:
        return None
    kind, nb, na = iv
    if kind == "after":
        return ("after", nb[0], nb[1])
    if kind == "before":
        return ("before", na[0], na[1])
    return ("between", nb[0], na[1])


def _bracket_path(kind: str, x0: float, x1: float, y: float) -> str:
    """区间日期的括号段路径（[──▶ / ◀──] / [──]）。"""
    h = BRACKET_H
    hk = min(BRACKET_HOOK, max(1.5, (x1 - x0) / 4))
    if kind == "after":
        return path_d([("M", (x0 + hk, y - h)), ("L", (x0, y - h)), ("L", (x0, y + h)), ("L", (x0 + hk, y + h)),
                       ("M", (x0, y)), ("L", (x1, y))])
    if kind == "before":
        return path_d([("M", (x0, y)), ("L", (x1, y)),
                       ("M", (x1 - hk, y - h)), ("L", (x1, y - h)), ("L", (x1, y + h)), ("L", (x1 - hk, y + h))])
    return path_d([("M", (x0 + hk, y - h)), ("L", (x0, y - h)), ("L", (x0, y + h)), ("L", (x0 + hk, y + h)),
                   ("M", (x0, y)), ("L", (x1, y)),
                   ("M", (x1 - hk, y - h)), ("L", (x1, y - h)), ("L", (x1, y + h)), ("L", (x1 - hk, y + h))])


@dataclass(frozen=True)
class _Spec:
    scale: str
    tracks: Any
    track_order: tuple[str, ...]
    phases: str
    emphasis: frozenset
    label_field: str
    color_by: str
    rows: str
    card_width: float
    width: float
    ticks: bool = True


@dataclass
class _Track:
    key: str | None          # 轨道记录（案件、主体等）；single 模式为 None
    label_ref: str | None    # 轨道标题引用
    events: list             # 日期已知的事件，按日期排好


@dataclass
class _Phase:
    sid: str
    members: list
    start: tuple             # 本阶段最早事件的 (首日, 末日)
    left: float = 0.0
    right: float = 0.0


def _parse(intent: Any, facts: Facts, view: View) -> _Spec:
    where = view.view_id
    spec = tb.read_intent(intent, INTENT_KEYS, TYPE, view)
    tracks = spec.get("tracks", "by_case")
    if isinstance(tracks, str):
        if tracks not in ("by_case", "by_actor", "single"):
            raise tb.IntentError(f"{where}：tracks={tracks!r} 只能是 by_case / by_actor / single 或显式分轨列表")
    elif not isinstance(tracks, (list, tuple)) or not tracks:
        raise tb.IntentError(f"{where}：tracks 必须是 by_case / by_actor / single 或非空的显式分轨列表")
    return _Spec(
        scale=tb.choice(spec, "scale", ("proportional", "ordinal"), "proportional", where),
        tracks=tracks,
        track_order=tb.rid_list(spec, "track_order", where, facts=facts),
        phases=tb.choice(spec, "phases", ("auto", "by_stage", "none"), "auto", where),
        emphasis=tb.emphasis_set(spec, view, facts, where),
        label_field=tb.choice(spec, "label_field", ("label", "short_label"), "label", where),
        color_by=tb.choice(spec, "color_by", ("actor", "kind"), "actor", where),
        rows=tb.choice(spec, "rows", ("auto", "below", "both"), "auto", where),
        card_width=tb.number(spec, "card_width", 96, 320, 144, where),
        width=tb.number(spec, "width", 640, 2400, 1000, where),
        ticks=tb.boolean(spec, "ticks", True, where),
    )


TRACK_KINDS = ("case", "party")


def on_track(facts: Facts, rid: str, key: str) -> bool:
    """事件 rid 是否属于轨道 key：案件轨看事件的 case_ref，主体轨看事件的实施主体 actor（按事实表，不看意图）。"""
    r = facts.get(rid)
    k = facts.get(key).kind
    if k == "case":
        return r.get("case_ref") == key
    if k == "party":
        return r.detail.get("actor") == key
    return False


def track_rule(facts: Facts, key: str) -> str:
    return "案件轨只放 case_ref 是它的事件" if facts.get(key).kind == "case" else "主体轨只放实施主体（actor）是它的事件"


def track_label_ref(facts: Facts, key: str, label: Any, where: str, i: int) -> str:
    """轨道标题只能是轨道记录自己的 label 或 short_label（意图不能指定别的字段、别的记录）。"""
    allowed = [f"{key}.label"] + ([f"{key}.short_label"] if facts.get(key).short_label else [])
    if label is None:
        return allowed[0]
    if label not in allowed:
        raise tb.IntentError(f"{where}：tracks[{i}].label={label!r} 不行：轨道标题只能是 {' 或 '.join(allowed)}")
    return label


def _build_tracks(facts: Facts, view: View, spec: _Spec, events: list, anchors: dict, order: dict) -> list[_Track]:
    where = view.view_id

    def key_of(rid: str) -> tuple:
        s0, s1 = _sort_span(anchors[rid])
        return (s0, s1, 1 if _is_interval(anchors[rid]) else 0, order[rid])

    known = [r for r in events if r in anchors]
    tracks: list[_Track] = []
    if isinstance(spec.tracks, str):
        groups: dict = {}
        problems = []
        for rid in known:
            r = facts.get(rid)
            if spec.tracks == "single":
                key = None
            elif spec.tracks == "by_case":
                key = r.get("case_ref") or r.detail.get("actor")
            else:
                key = r.detail.get("actor")
            if spec.tracks != "single" and key is None:
                need = "案号（case_ref）也没有实施主体（actor）" if spec.tracks == "by_case" else "实施主体（actor）"
                problems.append(f"{rid} 没有{need}")
                continue
            groups.setdefault(key, []).append(rid)
        if problems:
            raise tb.IntentError(f"{where}：时间线自动分轨失败（请在 tracks 里显式分轨）", problems)
        for key, rids in groups.items():
            tracks.append(_Track(key, None if key is None else f"{key}.label", sorted(rids, key=key_of)))
    else:
        seen: dict = {}
        for i, item in enumerate(spec.tracks):
            if (not isinstance(item, Mapping) or "key" not in item or "records" not in item
                    or set(item) - {"key", "records", "label"}):
                raise tb.IntentError(f"{where}：tracks[{i}] 必须是 {{key, records[, label]}}")
            key = item["key"]
            if not isinstance(key, str) or not RID_RE.match(key) or key not in facts:
                raise tb.IntentError(f"{where}：tracks[{i}].key={key!r} 不是事实表里的记录编号")
            if key not in view.record_ids:
                raise tb.IntentError(f"{where}：tracks[{i}].key={key} 不在本图的 record_ids 里（轨道标题也要在选图清单里）")
            if facts.get(key).kind not in TRACK_KINDS:
                raise tb.IntentError(f"{where}：tracks[{i}].key={key} 是 {facts.get(key).kind}，轨道只能是案件或主体")
            if any(t.key == key for t in tracks):
                raise tb.IntentError(f"{where}：轨道 {key} 重复")
            label = track_label_ref(facts, key, item.get("label"), where, i)
            recs = item["records"]
            if not isinstance(recs, (list, tuple)) or not recs:
                raise tb.IntentError(f"{where}：tracks[{i}].records 必须是非空的事件编号列表")
            mine = []
            for rid in recs:
                if rid not in events:
                    raise tb.IntentError(f"{where}：tracks[{i}].records 里的 {rid!r} 不是本图的事件记录")
                if rid in seen:
                    raise tb.IntentError(f"{where}：{rid} 同时分在轨道 {seen[rid]} 和 {key} 上")
                if not on_track(facts, rid, key):
                    raise tb.IntentError(f"{where}：{rid} 不属于轨道 {key}（{track_rule(facts, key)}），不能画在 {key} 名下")
                seen[rid] = key
                if rid in anchors:
                    mine.append(rid)
            tracks.append(_Track(key, label, sorted(mine, key=key_of)))
        missing = [r for r in known if r not in seen]
        if missing:
            raise tb.IntentError(f"{where}：这些日期已知的事件没有分到任何轨道：{missing}")
    for t in tracks:
        if t.key is not None:
            tb.usable_record(facts, view, t.key, "轨道记录")
    keys = [t.key for t in tracks]
    for k in spec.track_order:
        if k not in keys:
            raise tb.IntentError(f"{where}：track_order 里的 {k} 不是任何一条轨道")
    rank = {k: i for i, k in enumerate(spec.track_order)}

    def track_sort(t: _Track) -> tuple:
        first = _sort_span(anchors[t.events[0]]) if t.events else (math.inf, math.inf)
        return (0, rank[t.key], (0, 0), "") if t.key in rank else (1, 0, first, t.key or "")

    tracks.sort(key=track_sort)
    return tracks


def _build_phases(facts: Facts, view: View, spec: _Spec, known: list, anchors: dict) -> list[_Phase]:
    if spec.phases == "none":
        return []
    where = view.view_id
    by_key: dict = {}
    for s in facts.by_kind("stage"):
        k = s.detail.get("stage_key")
        if k and s.lifecycle == "current" and s.id not in view.excluded_ids:
            by_key.setdefault(k, s.id)
    members: dict = {}
    orphans = []
    for rid in known:
        sk = facts.get(rid).get("stage_key")
        if not sk:
            continue
        sid = by_key.get(sk)
        if sid is None:
            orphans.append(f"{rid}（stage_key={sk}）")
            continue
        members.setdefault(sid, []).append(rid)
    if spec.phases == "auto":
        if not members or any(sid not in view.record_ids for sid in members):
            return []
    else:
        if not members:
            raise tb.IntentError(f"{where}：phases=by_stage，但本图没有带 stage_key 的事件")
        if orphans:
            raise tb.IntentError(f"{where}：这些事件的 stage_key 在事实表里找不到对应的阶段记录", orphans)
    phases = [_Phase(sid, mem, min(mem, key=lambda r: _sort_span(anchors[r]))) for sid, mem in members.items()]
    phases = [_Phase(p.sid, p.members, anchors[p.start]) for p in phases]
    phases.sort(key=lambda p: (_sort_span(p.start), facts.get(p.sid).detail.get("order", 0), p.sid))
    return phases


# ---------------------------------------------------------------------------
# 横向位置：按比例（日序）或按顺序（名次）
# ---------------------------------------------------------------------------

class _XMap:
    def __init__(self, mode: str, anchors: dict, ax0: float, ax1: float):
        self.mode = mode
        values = sorted(set(anchors.values()), key=lambda a: (_sort_span(a), 1 if _is_interval(a) else 0, str(a)))
        if mode == "proportional":
            t_min = min(_sort_span(a)[0] for a in values)
            t_max = max(_sort_span(a)[1] for a in values) + 1
            pd = tb.pad_days(t_max - t_min)
            t0, t1 = t_min - pd, t_max + pd
            sc = tb.DayScale.build(t0, t1, ax0, ax1)
            for _ in range(8):
                right = left = 0.0
                for a in values:
                    if not _is_interval(a):
                        continue
                    if a[0] == "after":
                        right = max(right, INTERVAL_OPEN_MIN - (sc.x_end - sc.x(a[1])))
                    elif a[0] == "before":
                        left = max(left, INTERVAL_OPEN_MIN - (sc.x(a[2] + 1) - sc.x0))
                if right <= 0 and left <= 0:
                    break
                t1 += math.ceil(right / sc.k) + 1 if right > 0 else 0
                t0 -= math.ceil(left / sc.k) + 1 if left > 0 else 0
                sc = tb.DayScale.build(t0, t1, ax0, ax1)
            self.scale = sc
            self.left, self.right = self.scale.x0, self.scale.x_end
        else:
            self.slots = values
            self.index = {a: i for i, a in enumerate(values)}
            self.x0 = tb.fixed6(ax0)
            self.sw = tb.fixed6(math.floor((ax1 - ax0) / len(values) * 1e6) / 1e6)
            self.left, self.right = self.x0, self.x0 + len(values) * self.sw

    def marker(self, a: tuple) -> tuple[float, float | None]:
        """标记的 (左, 右)；圆点返回 (中心, None)。"""
        if self.mode == "proportional":
            if _is_interval(a):
                kind, s0, s1 = a
                if kind == "after":
                    return self.scale.x(s0), self.scale.x_end
                if kind == "before":
                    return self.scale.x0, self.scale.x(s1 + 1)
                return self.scale.x(s0), self.scale.x(s1 + 1)
            if a[0] == a[1]:
                return self.scale.x(a[0] + 0.5), None
            return self.scale.x(a[0]), self.scale.x(a[1] + 1)
        c = tb.slot_x(self.x0, self.sw, self.index[a])
        if not _is_interval(a) and a[0] == a[1]:
            return c, None
        w = min(RANGE_W_ORDINAL, max(6.0, self.sw - 4.0))
        return c - w / 2, c + w / 2

    def center(self, a: tuple) -> float:
        left, right = self.marker(a)
        return left if right is None else (left + right) / 2

    def band_left(self, a: tuple) -> float:
        if self.mode == "proportional":
            return self.scale.x(_sort_span(a)[0])
        return self.x0 + self.index[a] * self.sw

    def meta(self) -> tuple:
        if self.mode == "proportional":
            out = self.scale.meta()
        else:
            out = (("time_scale", "ordinal"), ("time_x0", f"{self.x0:.6f}"), ("time_slot_w", f"{self.sw:.6f}"),
                   ("time_slots", str(len(self.slots))))
        return out + (("time_axis_left", f"{self.left:.6f}"), ("time_axis_right", f"{self.right:.6f}"))


# ---------------------------------------------------------------------------
# 排版
# ---------------------------------------------------------------------------

def _pieces(facts: Facts, rid: str, style, spec: _Spec) -> list:
    return [tb.ref_piece(f"{rid}.detail.date|date", size=style.size("tick"), name="date", role="tick", max_lines=1),
            tb.ref_piece(tb.label_ref(facts, rid, spec.label_field), size=style.size("label"), name="lab",
                         weight=600 if rid in spec.emphasis else 400, max_lines=4),
            tb.tag_piece(facts, rid, style)]


def _arrange(track: _Track, sizes: dict, xmap: _XMap, anchors: dict, mode: str, lo: float, hi: float,
             gap: float) -> dict | None:
    """一条轨的卡片分到轴下（below）/轴上（above）两行，每行按先后一维避让。返回 {记录: (行, 左端)}；放不下返回 None。"""
    rows: dict = {"below": [], "above": []}
    if mode == "below":
        rows["below"] = list(track.events)
    else:
        # 贪心就近分上下两行：孤立事件留在轴下，扎堆事件自然分到轴上/轴下，缩短引线、减少斜穿
        right_edge = {"below": -math.inf, "above": -math.inf}
        ordered = sorted(track.events, key=lambda r: (xmap.center(anchors[r]), _sort_span(anchors[r]),
                                                      track.events.index(r)))
        for rid in ordered:
            cx = xmap.center(anchors[rid])
            w = sizes[rid][0]
            ideal_left = cx - w / 2
            if ideal_left >= right_edge["below"] + gap:
                side = "below"
            elif ideal_left >= right_edge["above"] + gap:
                side = "above"
            else:
                side = "below" if right_edge["below"] <= right_edge["above"] else "above"
            rows[side].append(rid)
            right_edge[side] = max(right_edge[side] + gap, ideal_left) + w
    out = {}
    for side in ("below", "above"):
        rids = sorted(rows[side], key=lambda r: (xmap.center(anchors[r]), _sort_span(anchors[r]),
                                                 track.events.index(r)))
        lefts = tb.dodge([xmap.center(anchors[r]) for r in rids], [sizes[r][0] for r in rids], lo, hi, gap)
        if lefts is None:
            return None
        for r, left in zip(rids, lefts):
            out[r] = (side, left)
    return out


def _phase_band(facts: Facts, style, m: Metrics, phases: list, xmap: _XMap, lo: float, hi: float,
                top: float) -> tuple[list, float, list]:
    """轨道上方的阶段分隔带：阶段名一行（必要时两行换行）一维避让 + 分段色带 + 引线。返回 (图元, 下沿, 分隔线 x)。"""
    lh = style.line_height
    for p in phases:
        p.left = xmap.band_left(p.start)
    for a, b in zip(phases, phases[1:]):
        a.right = b.left
    phases[-1].right = xmap.right
    bad = [p.sid for p in phases if p.right - p.left <= tb.EPS]
    if bad:
        raise tb.IntentError(f"阶段 {bad} 的起点与下一阶段相同，分隔带画不出来（可改 phases=none）")
    ideal = [(p.left + p.right) / 2 for p in phases]
    chosen = None
    for max_lines in (1, 2):
        stacks = [tb.fit_stack(facts, [tb.ref_piece(f"{p.sid}.label", size=style.size("tick"), name="lab",
                                                    max_lines=max_lines)],
                               m, lh, min_w=0, max_w=hi - lo, what=f"阶段 {p.sid} 的名称") for p in phases]
        lefts = tb.dodge(ideal, [s.width for s in stacks], lo, hi, style.spacing("pad"))
        if lefts is not None:
            chosen = (stacks, lefts)
            break
    if chosen is None:
        raise Overflow(f"{len(phases)} 个阶段名在 {hi - lo:.0f}px 宽内一行排不下（已试两行换行）；可改 phases=none、"
                       "加宽画布或拆图", width=hi - lo)
    stacks, lefts = chosen
    row_h = max(s.height for s in stacks)
    y_tab = top + row_h + 12
    prims = []
    for i, (p, s, left) in enumerate(zip(phases, stacks, lefts)):
        texts = tb.place_stack(facts, s, left, top, style, m, owner=p.sid)
        st = facts.status(p.sid)
        tab = Rect(id=f"band-{p.sid}", role="obj.stage", status=st, refs=(p.sid,), layer="background",
                   x=p.left, y=y_tab, w=p.right - p.left, h=TAB_H, fill="role" if i % 2 == 0 else "paper",
                   data=(("time-band", p.sid), ("records", " ".join(p.members))))
        cx = left + s.width / 2
        bx = tb.clamp(cx, p.left + 1, p.right - 1) if p.right - p.left > 2 else (p.left + p.right) / 2
        pts = [(cx, top + s.height + 2), (cx, top + row_h + 4), (bx, y_tab)]
        pts = [q for k, q in enumerate(pts) if k == 0 or q != pts[k - 1]]
        leader = Polyline(id=f"band-{p.sid}.ld", role="connector", status=st, refs=(p.sid,), pts=tuple(pts),
                          semantic="pointer", src=texts[0].id, dst=tab.id)
        prims.append(tb.record_group(facts, p.sid, "obj.stage", (tab, leader, *texts), gid=f"phase-{p.sid}",
                                     layer="background"))
    return prims, y_tab + TAB_H + 8, [p.left for p in phases] + [phases[-1].right]


def _lane(facts: Facts, style, m: Metrics, spec: _Spec, i: int, tr: _Track, xmap: _XMap, anchors: dict,
          boundaries: list, top: float, b0: float, b1: float, lo: float, hi: float, *,
          multi_track: bool = True) -> tuple[list, float]:
    """一条轨：底板、标题、阶段分隔线、时间轴、标记、事件卡片与引线。返回 (图元, 下沿)。"""
    lh = style.line_height
    pad = style.spacing("pad")
    y = top + LANE_PAD
    header = []
    if tr.label_ref:
        h_weight = 600 if tr.key in spec.emphasis else 400
        hs = tb.fit_stack(facts, [tb.ref_piece(tr.label_ref, size=style.size("node"), name="lanelab", weight=h_weight,
                                               role="lane_label", max_lines=2)],
                          m, lh, min_w=b1 - b0 - 2 * pad, max_w=b1 - b0 - 2 * pad, what=f"轨道 {tr.key} 的标题")
        header = tb.place_stack(facts, hs, b0 + pad, y, style, m, owner=str(i))
        y += hs.height + 2
    content_top = y
    max_w = min(MAX_CARD_W, hi - lo) - 2 * tb.CARD_PAD_X

    def try_fit(mode: str, tight: bool):
        min_w = (TIGHT_CARD_W if tight else spec.card_width) - 2 * tb.CARD_PAD_X
        st_map = {rid: tb.fit_stack(facts, _pieces(facts, rid, style, spec), m, lh, min_w=min_w, max_w=max_w,
                                    what=f"{rid} 的卡片") for rid in tr.events}
        sz_map = {rid: tb.card_size(s) for rid, s in st_map.items()}
        cand = _arrange(tr, sz_map, xmap, anchors, mode, lo, hi, pad)
        return cand, st_map, sz_map

    arr, stacks, sizes = None, {}, {}
    tries = {"below": [("below", False), ("below", True)],
             "both": [("both", False), ("both", True)],
             "auto": [("below", False), ("both", False), ("below", True), ("both", True)]}[spec.rows]
    for mode, tight in tries:
        arr, stacks, sizes = try_fit(mode, tight)
        if arr is not None:
            break
    if arr is None:
        raise Overflow(f"轨道 {tr.key or '（单轨）'} 的 {len(tr.events)} 张事件卡片在 {hi - lo:.0f}px 宽内排不下"
                       "（已试轴上下两行、最窄卡片）；可改按顺序刻度、加宽画布或拆图", width=hi - lo)

    def end_x(rid: str) -> float:
        left, w = arr[rid][1], sizes[rid][0]
        return tb.clamp(xmap.center(anchors[rid]), left + 6, left + w - 6)

    def leader_gap(side: str) -> float:
        ds = [abs(end_x(r) - xmap.center(anchors[r])) for r in tr.events if arr[r][0] == side]
        return tb.clamp(LEADER_MIN + 0.08 * max(ds, default=0.0), LEADER_MIN, LEADER_MAX)

    above = [r for r in tr.events if arr[r][0] == "above"]
    below = [r for r in tr.events if arr[r][0] == "below"]
    above_bottom = below_top = 0.0
    if above:
        above_bottom = y + max(sizes[r][1] for r in above)
        y = above_bottom + leader_gap("above")
    y_axis = y + MARKER_R
    y = y_axis + MARKER_R
    if below:
        below_top = y + leader_gap("below")
        y = below_top + max(sizes[r][1] for r in below)
    bottom = y + LANE_PAD
    lane = Rect(id=f"lane-{i}", role="lane", layer="background", x=b0, y=top, w=b1 - b0, h=bottom - top,
                fill="role" if (multi_track and i % 2 == 0) else "paper", refs=(tr.key,) if tr.key else (),
                status=facts.status(tr.key) if tr.key else None, data=(("time-lane", str(i)),))
    prims: list = [lane, *header]
    for j, bx in enumerate(boundaries):
        prims.append(Line(id=f"lane-{i}.sep-{j}", role="grid", layer="background", x1=bx, y1=content_top, x2=bx,
                          y2=bottom))
    prims.append(Line(id=f"lane-{i}.axis", role="axis", layer="background", x1=xmap.left, y1=y_axis, x2=xmap.right,
                      y2=y_axis))
    mk_of: dict = {}
    distinct: list = []
    for rid in tr.events:
        if anchors[rid] not in distinct:
            distinct.append(anchors[rid])
    for j, a in enumerate(distinct):
        rids = [r for r in tr.events if anchors[r] == a]
        mid = f"mk-{i}-{j}"
        left, right = xmap.marker(a)
        if _is_interval(a):
            ikind = a[0]
            data = (("time-anchor", "interval"), ("interval-kind", ikind), ("records", " ".join(rids)))
            prims.append(Path(id=mid, role="tick", layer="background", d=_bracket_path(ikind, left, right, y_axis),
                              arrow_end=(ikind == "after"), arrow_start=(ikind == "before"),
                              semantic="pointer" if ikind in ("after", "before") else None, data=data))
        elif right is None:
            data = (("time-anchor", "point"), ("records", " ".join(rids)))
            prims.append(Ellipse(id=mid, role="tick", layer="background", cx=left, cy=y_axis, rx=MARKER_R,
                                 ry=MARKER_R, data=data))
        else:
            data = (("time-anchor", "range"), ("records", " ".join(rids)))
            prims.append(Rect(id=mid, role="tick", layer="background", x=left, y=y_axis - RANGE_H / 2, w=right - left,
                              h=RANGE_H, rx=RANGE_H / 2, data=data))
        for r in rids:
            mk_of[r] = (mid, left, right, _is_interval(a))
    for rid in tr.events:
        side, left = arr[rid]
        w, h = sizes[rid]
        ctop = below_top if side == "below" else above_bottom - h
        role = tb.event_role(facts, rid, spec.color_by)
        rect, texts = tb.card(facts, style, m, stacks[rid], rid=rid, owner=rid, x=left, y=ctop, role=role,
                              emphasis=rid in spec.emphasis, data=(("time-card", "lane"),))
        mid, ml, mr, is_iv = mk_of[rid]
        ex = end_x(rid)
        if mr is None:
            sx, half = ml, MARKER_R
        elif is_iv:
            sx, half = (tb.clamp(ex, ml + 2, mr - 2) if mr - ml > 4 else (ml + mr) / 2), BRACKET_H
        else:
            sx, half = (tb.clamp(ex, ml + 1, mr - 1) if mr - ml > 2 else (ml + mr) / 2), RANGE_H / 2
        sy = y_axis + half if side == "below" else y_axis - half
        ey = ctop if side == "below" else ctop + h
        leader = Line(id=f"ld-{rid}", role="connector", status=facts.status(rid), refs=(rid,), x1=sx, y1=sy, x2=ex,
                      y2=ey, semantic="pointer", src=mid, dst=rect.id)
        prims.append(tb.record_group(facts, rid, role, (leader, rect, *texts)))
    return prims, bottom


def layout(facts: Facts, view: View, intent: Any, style, metrics: Metrics | None = None) -> Scene:
    """时间线排版。返回未收尾的场景（标题、图例由 legend.finalize 统一加）。放不下抛 Overflow，意图不合格抛 IntentError。"""
    m = metrics or default_metrics()
    tb.require_view(view, TYPE)
    tb.check_external_privacy(facts, view, view.record_ids)
    external = tb.is_external(view)
    reject_free_text(intent if intent is not None else {}, facts)
    spec = _parse(intent, facts, view)
    where = view.view_id
    order = {rid: i for i, rid in enumerate(view.record_ids)}
    events = [r for r in view.record_ids if facts.get(r).kind == "event"]
    if not events:
        raise tb.IntentError(f"{where}：时间线没有事件（E）记录可画")
    anchors = {}
    for rid in events:
        if external and facts.is_confidential(rid):
            continue  # 对外版保密材料不排上时间轴，避免泄露日期与具体内容，汇总为一条固定说明
        a = _event_anchor(facts, rid)
        if a is not None:
            anchors[rid] = a
    known = [r for r in events if r in anchors]
    unknown = [r for r in events if r not in anchors]
    if not known:
        raise tb.IntentError(f"{where}：没有日期已知的事件，时间轴无从排（日期未知的事件不排先后）")
    tracks = _build_tracks(facts, view, spec, events, anchors, order)
    phases = _build_phases(facts, view, spec, known, anchors)
    used = set(events) | {t.key for t in tracks if t.key} | {p.sid for p in phases}
    leftover = [r for r in view.record_ids if r not in used]
    if leftover:
        raise tb.IntentError(f"{where}：时间线只把事件（E）排上轴；这些记录既不是事件，也没有用作轨道或阶段：{leftover}")

    width = spec.width
    margin, pad, gap = style.spacing("margin"), style.spacing("pad"), style.spacing("gap")
    b0, b1 = margin, width - margin
    lo, hi = b0 + 2.0, b1 - 2.0
    xmap = _XMap(spec.scale, anchors, b0 + gap, b1 - gap)
    prims: list = []
    y = margin
    boundaries: list = []
    if phases:
        band, y, boundaries = _phase_band(facts, style, m, phases, xmap, lo, hi, y)
        prims += band
    if spec.scale == "proportional" and spec.ticks:
        fact_lo = min(_sort_span(a)[0] for a in anchors.values())
        fact_hi = max(_sort_span(a)[1] for a in anchors.values())
        tick_h = style.line_height * style.size("tick") + tb.TICK_MARK_LEN
        y_tick_axis = y + tick_h
        tick_prims, _ = tb.axis_ticks(fact_lo, fact_hi, xmap.scale, lo, hi, y_tick_axis, style, m,
                                      above=True, prefix="tick", draw_axis=True)
        prims += tick_prims
        y = y_tick_axis + 2.0
    for i, tr in enumerate(tracks):
        lane, y = _lane(facts, style, m, spec, i, tr, xmap, anchors, boundaries, y, b0, b1, lo, hi,
                        multi_track=len(tracks) > 1)
        prims += lane
    off_axis_meta = ()
    if unknown:
        zone, y, off_axis_meta = tb.off_axis_zone(facts, style, m, unknown, top=y + gap, x0=b0, x1=b1,
                                  role_of=lambda r: tb.event_role(facts, r, spec.color_by), emphasis=spec.emphasis,
                                  label_field=spec.label_field, min_card_w=spec.card_width, external=external)
        prims += zone
    return Scene(view.view_id, TYPE, width, y + margin, tuple(prims), (), xmap.meta() + off_axis_meta)


# ---------------------------------------------------------------------------
# 比例检查
# ---------------------------------------------------------------------------

def _check_tracks(ctx: Ctx) -> list[Finding]:
    """轨道归属按事实表重算（不信意图）：每条轨的标题必须是轨道记录自己的 label/short_label；
    轨上的每张卡片、每个标记，事件都必须属于这条轨（案件轨看 case_ref，主体轨看 actor）。"""
    facts = ctx.facts
    out: list[Finding] = []
    lanes = [p for p in ctx.leaves if isinstance(p, Rect) and p.data_get("time-lane") is not None]

    def lane_of(box) -> Rect | None:
        for ln in lanes:
            if ln.box.contains(box, tb.TOL):
                return ln
        return None

    for ln in lanes:
        key = ctx.primary(ln)
        titles = [t for t in ctx.texts if t.role == "lane_label" and t.refs
                  and ctx.block(t) is not None and ln.box.contains(ctx.block(t), tb.TOL)]
        if key is None:
            if ln.record_ids():
                out.append(ctx.finding("proportion.timeline_track", f"轨道 {ln.id} 的记录不在事实表里", (ln.id,)))
            elif titles:
                out.append(ctx.finding("proportion.timeline_track", f"单轨 {ln.id} 不该有取自事实表的轨道标题",
                                       (ln.id, *(t.id for t in titles))))
            continue
        if facts.get(key).kind not in TRACK_KINDS:
            out.append(ctx.finding("proportion.timeline_track", f"轨道 {ln.id} 的记录 {key} 不是案件或主体", (ln.id,), (key,)))
            continue
        allowed = {(f"{key}.label",)} | ({(f"{key}.short_label",)} if facts.get(key).short_label else set())
        if not titles:
            out.append(ctx.finding("proportion.timeline_track", f"轨道 {ln.id}（{key}）没有标题", (ln.id,), (key,)))
        for t in titles:
            if tuple(t.refs) not in allowed:
                out.append(ctx.finding("proportion.timeline_track",
                                       f"轨道 {ln.id} 属于 {key}，标题却取自 {' '.join(t.refs)}（只能是 {key} 自己的 label/short_label）",
                                       (ln.id, t.id), (key,)))
    for p in ctx.leaves:
        where = p.data_get("time-card")
        if where == "lane":
            rid = ctx.primary(p)
            ln = lane_of(p.box) if isinstance(p, Rect) else None
            if ln is None:
                out.append(ctx.finding("proportion.timeline_track", f"卡片 {p.id} 不在任何一条轨道里", (p.id,)))
                continue
            key = ctx.primary(ln)
            if rid is not None and key is not None and not on_track(facts, rid, key):
                out.append(ctx.finding("proportion.timeline_track",
                                       f"{rid} 画在轨道 {key} 名下，但按事实表它不属于 {key}（{track_rule(facts, key)}）",
                                       (p.id, ln.id), (rid, key)))
        elif p.data_get("time-anchor") in ("point", "range", "interval"):
            ln = lane_of(bbox(p))
            key = ctx.primary(ln) if ln is not None else None
            for rid in (p.data_get("records") or "").split():
                if ln is None:
                    out.append(ctx.finding("proportion.timeline_track", f"标记 {p.id} 不在任何一条轨道里", (p.id,)))
                    break
                if rid in facts and key is not None and not on_track(facts, rid, key):
                    out.append(ctx.finding("proportion.timeline_track",
                                           f"标记 {p.id} 的 {rid} 不属于它所在的轨道 {key}", (p.id, ln.id), (rid, key)))
    return out


@register_proportion(TYPE)
def check_proportion(ctx: Ctx) -> list[Finding]:
    """从事实表的日期重算：标记位置（按比例 / 按顺序）、点与区间画法、阶段色带起点与连续、卡片与标记的对应；
    轨道归属与轨道标题（_check_tracks）。"""
    facts, scene = ctx.facts, ctx.scene
    out: list[Finding] = _check_tracks(ctx)
    markers = [p for p in ctx.leaves if p.data_get("time-anchor") in ("point", "range", "interval")]
    anchor_of: dict = {}
    marked: dict = {}
    for mk in markers:
        rids = (mk.data_get("records") or "").split()
        if not rids:
            out.append(ctx.finding("proportion.timeline_marker", f"轴上标记 {mk.id} 没有记下对应的事件", (mk.id,)))
            continue
        found = set()
        for rid in rids:
            if rid in marked:
                out.append(ctx.finding("proportion.timeline_marker", f"{rid} 在轴上有两个标记（{marked[rid]}、{mk.id}）",
                                       (mk.id,), (rid,)))
            marked[rid] = mk.id
            a = _event_anchor(facts, rid) if rid in facts else None
            if a is None:
                out.append(ctx.finding("proportion.timeline_unknown_on_axis",
                                       f"{rid} 日期未知（或不在事实表里），却排在了时间轴上", (mk.id,), (rid,)))
            else:
                found.add(a)
        if len(found) > 1:
            out.append(ctx.finding("proportion.timeline_marker", f"标记 {mk.id} 下的事件日期不同", (mk.id,)))
        elif found:
            a = next(iter(found))
            anchor_of[mk.id] = a
            akind = mk.data_get("time-anchor")
            if _is_interval(a):
                if akind != "interval" or not isinstance(mk, Path) or mk.data_get("interval-kind") != a[0]:
                    out.append(ctx.finding("proportion.timeline_precision",
                                           f"区间日期标记 {mk.id} 应画成括号段（interval/{a[0]}）", (mk.id,)))
            else:
                point = akind == "point"
                shape_ok = isinstance(mk, Ellipse) if point else isinstance(mk, Rect)
                if akind == "interval" or point != (a[0] == a[1]) or not shape_ok:
                    out.append(ctx.finding("proportion.timeline_precision",
                                           f"标记 {mk.id} 的画法与日期精度不符（到日画圆点，只到月/年画区间条）", (mk.id,)))
    for p in ctx.leaves:
        where = p.data_get("time-card")
        rid = ctx.primary(p) if where else None
        if rid is None:
            continue
        if where == "lane" and rid not in marked:
            out.append(ctx.finding("proportion.timeline_unanchored", f"{rid} 的卡片排在轨道上，轴上却没有它的标记",
                                   (p.id,), (rid,)))
        if where == "zone" and _event_anchor(facts, rid) is not None:
            out.append(ctx.finding("proportion.timeline_zone", f"{rid} 日期已知，却放进了“日期未知”区", (p.id,), (rid,)))
    mode = scene.meta_get("time_scale")
    if mode == "proportional":
        sc = tb.DayScale.from_meta(scene)
        if sc is None or sc.k <= 0:
            return out + [ctx.finding("proportion.timeline_meta", "按时间比例的时间线缺少刻度参数（time_t0/t1/x0/k）")]

        def expect(a):
            if _is_interval(a):
                if a[0] == "after":
                    return (sc.x(a[1]), sc.x_end)
                if a[0] == "before":
                    return (sc.x0, sc.x(a[2] + 1))
                return (sc.x(a[1]), sc.x(a[2] + 1))
            return (sc.x(a[0] + 0.5), None) if a[0] == a[1] else (sc.x(a[0]), sc.x(a[1] + 1))

        def band_left(a):
            return sc.x(_sort_span(a)[0])

        axis_right = sc.x_end
        out += tb.check_axis_ticks(ctx, sc)
    elif mode == "ordinal":
        try:
            x0, sw = float(scene.meta_get("time_x0")), float(scene.meta_get("time_slot_w"))
            n = int(scene.meta_get("time_slots"))
        except (TypeError, ValueError):
            return out + [ctx.finding("proportion.timeline_meta", "按顺序的时间线缺少刻度参数（time_x0/slot_w/slots）")]
        slots = sorted(set(anchor_of.values()), key=lambda a: (_sort_span(a), 1 if _is_interval(a) else 0, str(a)))
        idx = {a: i for i, a in enumerate(slots)}
        if n != len(slots):
            out.append(ctx.finding("proportion.timeline_order",
                                   f"声明了 {n} 个时间位置，图上事件实有 {len(slots)} 个不同日期"))

        def expect(a):
            c = tb.slot_x(x0, sw, idx[a])
            return (c, None) if (not _is_interval(a) and a[0] == a[1]) else (c, c)

        def band_left(a):
            return x0 + idx[a] * sw if a in idx else None

        axis_right = x0 + len(slots) * sw
        for t in ctx.texts:
            if t.derived_key is not None:
                out.append(ctx.finding("derived.unsupported_chart",
                                       f"按顺序刻度（ordinal）的时间线没有日历轴，不允许使用派生刻度 {t.derived_key}",
                                       (t.id,)))
    else:
        return out + [ctx.finding("proportion.timeline_meta", f"time_scale={mode!r} 不认识（只能是 proportional / ordinal）")]
    for mk in markers:
        a = anchor_of.get(mk.id)
        if a is None:
            continue
        el, er = expect(a)
        if isinstance(mk, Ellipse):
            got = ((mk.cx, el),)
        elif isinstance(mk, Path):
            xs = [q[0] for q in mk.points()]
            if mode == "proportional":
                got = ((min(xs), el), (max(xs), er))
            else:
                got = (((min(xs) + max(xs)) / 2, el),)
        elif mode == "proportional":
            got = ((mk.x, el), (mk.x + mk.w, er))
        else:
            got = ((mk.x + mk.w / 2, el),)
        for actual, want in got:
            if abs(actual - want) > tb.TOL:
                out.append(ctx.finding("proportion.timeline_position",
                                       f"标记 {mk.id}（{mk.data_get('records')}）在 x={actual:.2f}，按日期应在 {want:.2f}",
                                       (mk.id,), tuple((mk.data_get("records") or "").split())))
    tabs = sorted((p for p in ctx.leaves if isinstance(p, Rect) and p.data_get("time-band")), key=lambda p: p.x)
    for t in tabs:
        known = [_event_anchor(facts, r) for r in (t.data_get("records") or "").split() if r in facts]
        known = [a for a in known if a is not None]
        exp = band_left(min(known, key=lambda a: (_sort_span(a), 1 if _is_interval(a) else 0, str(a)))) if known else None
        if exp is None or abs(t.x - exp) > tb.TOL:
            out.append(ctx.finding("proportion.timeline_band",
                                   f"阶段色带 {t.id} 起点 x={t.x:.2f}，按该阶段最早的事件应为 {exp}", (t.id,)))
    for a, b in zip(tabs, tabs[1:]):
        if abs(a.x + a.w - b.x) > tb.TOL:
            out.append(ctx.finding("proportion.timeline_band", f"阶段色带 {a.id} 与 {b.id} 没有首尾相接", (a.id, b.id)))
    if tabs and abs(tabs[-1].x + tabs[-1].w - axis_right) > tb.TOL:
        out.append(ctx.finding("proportion.timeline_band", f"最后一段阶段色带 {tabs[-1].id} 没有延到轴尾", (tabs[-1].id,)))
    return out
