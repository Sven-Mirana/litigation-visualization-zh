"""时间类规则型图（时间线 timeline、甘特 gantt、时序 sequence）共用的排版工具（模块私有）。

只给 lv4/layouts/timeline.py、gantt.py、sequence.py 用：
- 排版意图的校验（键表、取值、记录编号；不合格抛 lv4.errors.IntentError，本模块原样再导出）；
- 文字叠放（Piece / fit_stack / place_stack / card）：从事实表或固定用语取字，按宽度换行后放进矩形，
  放不下抛 Overflow（不截断、不缩写、不缩字号）；
- dodge：一维避让（保持先后顺序，尽量贴近理想位置）；
- DayScale：按天数的线性刻度 x = x0 + (日序 − t0) × k。排版与比例检查共用 day_x / slot_x 这一组算式，
  参数写进 Scene.meta（固定 6 位小数，排版本身也用写进去的那个值），检查器按事实表的日期重算位置后逐个比对；
- off_axis_zone：对外保密事件合并提示，与真正的日期未知事项分开。“日期未知的事项（不排先后）”区（不上轴、不画任何先后线）。
"""
from __future__ import annotations

import datetime as _dt
import math
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from ..errors import IntentError, LV4Error, Overflow, SceneError  # noqa: F401（IntentError 供兄弟模块经 tb. 引用）
from ..fill import (chrome, chrome_slot, compose, derived_ordinal, derived_point, derived_text, fill_slot,
                    status_tag_key)
from ..measure import LEGAL_TERMS, Metrics, segments
from ..model import RID_RE, Facts, View
from ..scene import Box, Group, Line, Rect, Text, first_baseline
from . import INTENT_SCHEMA  # noqa: F401（各规则型模块共用的意图格式名）

COMMON_KEYS = ("schema", "view_id", "type")
EPS = 1e-6
TOL = 0.5            # 比例检查容差（px）
CARD_PAD_X = 8.0     # 卡片左右内边距
CARD_PAD_Y = 6.0     # 卡片上下内边距
PIECE_GAP = 2.0      # 卡片里相邻两段文字的间距


# ---------------------------------------------------------------------------
# 排版意图
# ---------------------------------------------------------------------------

def require_view(view: View | None, chart: str) -> None:
    if view is None:
        raise IntentError(f"{chart}：缺少选图清单里的视图（view），无从知道要画哪些记录")
    if view.type != chart:
        raise IntentError(f"{view.view_id}：选图清单里这张图是 {view.type}，不是 {chart}")


def read_intent(intent: Any, keys: Sequence[str], chart: str, view: View) -> dict:
    """排版意图的公共部分：必须是对象；只认 schema/view_id/type 和本图型的键；schema、view_id、type 写了就必须对。"""
    if intent is None:
        return {}
    if not isinstance(intent, Mapping):
        raise IntentError(f"{view.view_id}：排版意图必须是 JSON 对象")
    allowed = tuple(COMMON_KEYS) + tuple(keys)
    problems = []
    extra = sorted(str(k) for k in intent if k not in allowed)
    if extra:
        problems.append(f"不认识的键 {extra}（{chart} 只接受 {', '.join(allowed)}）")
    if "schema" in intent and intent["schema"] != INTENT_SCHEMA:
        problems.append(f"schema={intent['schema']!r}，应为 {INTENT_SCHEMA}")
    if "view_id" in intent and intent["view_id"] != view.view_id:
        problems.append(f"view_id={intent['view_id']!r} 与选图清单 {view.view_id} 不符")
    if "type" in intent and intent["type"] != chart:
        problems.append(f"type={intent['type']!r}，本模块只排 {chart}")
    if problems:
        raise IntentError(f"{view.view_id}：{chart} 的排版意图不合格", problems)
    return dict(intent)


def choice(spec: Mapping, key: str, options: Sequence[str], default: str, where: str) -> str:
    v = spec.get(key, default)
    if not isinstance(v, str) or v not in options:
        raise IntentError(f"{where}：{key}={v!r} 只能是 {' / '.join(options)}")
    return v


def number(spec: Mapping, key: str, lo: float, hi: float, default: float, where: str) -> float:
    v = spec.get(key, default)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
        raise IntentError(f"{where}：{key}={v!r} 必须是 {lo:g}～{hi:g} 之间的数")
    return float(v)


def boolean(spec: Mapping, key: str, default: bool, where: str) -> bool:
    v = spec.get(key, default)
    if not isinstance(v, bool):
        raise IntentError(f"{where}：{key}={v!r} 必须是 true 或 false")
    return v


def rid_list(spec: Mapping, key: str, where: str, *, facts: Facts, within: Iterable[str] | None = None,
             kinds: Sequence[str] | None = None) -> tuple[str, ...]:
    """意图里的记录编号列表：必须是事实表里的记录、不重复；给了 within/kinds 时还要在其中。"""
    v = spec.get(key, ())
    if not isinstance(v, (list, tuple)):
        raise IntentError(f"{where}：{key} 必须是记录编号列表")
    pool = None if within is None else set(within)
    out: list[str] = []
    for x in v:
        if not isinstance(x, str) or not RID_RE.match(x) or x not in facts:
            raise IntentError(f"{where}：{key} 里的 {x!r} 不是事实表里的记录编号")
        if pool is not None and x not in pool:
            raise IntentError(f"{where}：{key} 里的 {x} 不在本图的记录里")
        if kinds is not None and facts.get(x).kind not in kinds:
            raise IntentError(f"{where}：{key} 里的 {x} 是 {facts.get(x).kind}，这里只能用 {'/'.join(kinds)}")
        if x in out:
            raise IntentError(f"{where}：{key} 里的 {x} 重复")
        out.append(x)
    return tuple(out)


def emphasis_set(spec: Mapping, view: View, facts: Facts, where: str) -> frozenset[str]:
    """强调 = 选图清单 emphasis ∪ 意图 emphasis（后者必须是本图记录）。"""
    extra = rid_list(spec, "emphasis", where, facts=facts, within=view.record_ids)
    return frozenset(view.emphasis) | frozenset(extra)


def usable_record(facts: Facts, view: View, rid: str, what: str) -> None:
    """用作轨道标题、参与方等的记录：必须存在、没被选图清单排除、lifecycle 为 current。"""
    if rid not in facts:
        raise IntentError(f"{view.view_id}：{what} {rid} 不在事实表里")
    if rid in view.excluded_ids:
        raise IntentError(f"{view.view_id}：{what} {rid} 已在选图清单里排除，不能上图")
    if facts.get(rid).lifecycle != "current":
        raise IntentError(f"{view.view_id}：{what} {rid} 的 lifecycle={facts.get(rid).lifecycle}，不能上图")


def checked_ref(facts: Facts, ref: Any, where: str, what: str) -> str:
    """意图里给的字段引用：必须是字符串且取得到文字。"""
    if not isinstance(ref, str):
        raise IntentError(f"{where}：{what} 必须是字段引用（如 C002.label）")
    try:
        facts.text(ref)
    except LV4Error as exc:
        raise IntentError(f"{where}：{what} {ref} 取不到文字：{exc.message}") from None
    return ref


# ---------------------------------------------------------------------------
# 日期与刻度
# ---------------------------------------------------------------------------

def anchor(facts: Facts, rid: str, field: str | None = None) -> tuple[int, int] | None:
    """记录日期覆盖的 (首日, 末日) 日序（date.toordinal()）；日期未知返回 None。"""
    d = facts.date(rid, field)
    if d is None or not d.known:
        return None
    return d.ordinal_bounds()


def interval_anchor(facts: Facts, rid: str,
                    field: str | None = None) -> tuple[str, tuple[int, int] | None, tuple[int, int] | None] | None:
    """精确日期未知但带 not_before / not_after 区间界限时，返回 ("after"|"before"|"between", nb_ords, na_ords)。"""
    d = facts.date(rid, field)
    if d is None or not d.has_interval:
        return None
    nb, na = d.interval_ordinal_bounds()
    if nb and na:
        return ("between", nb, na)
    if nb:
        return ("after", nb, None)
    return ("before", None, na)


def is_external(view: View | None) -> bool:
    return bool(view is not None and view.audience in ("judge", "client"))


def check_external_privacy(facts: Facts, view: View | None, rids: Iterable[str]) -> None:
    """对外版（法官版、客户版）严禁绘制带 privacy_restricted 标记的记录（如自然人第三人姓名/私密关系）。"""
    if not is_external(view):
        return
    bad = [r for r in rids if r in facts and facts.is_privacy_restricted(r)]
    if bad:
        raise SceneError(f"{view.view_id}：{', '.join(bad)} 含隐私限制信息（privacy_restricted），不得进入对外版（{view.audience}）")


def pad_days(span: int) -> int:
    """时间轴两端各留的天数（跨度的 2%，至少 1 天），让首末事件不贴边。"""
    return max(1, math.ceil(span * 0.02))


def day_x(x0: float, t0: int, k: float, day: float) -> float:
    """按天数的线性刻度：排版和比例检查都只用这一个算式。day 可带 .5（某日的正中）。"""
    return x0 + (day - t0) * k


def slot_x(x0: float, sw: float, i: int) -> float:
    """按顺序刻度：第 i 个时间位置（从 0 起）的中心。"""
    return x0 + (i + 0.5) * sw


def fixed6(v: float) -> float:
    """取到 6 位小数（写进 meta 的就是这个值，排版也用它，检查器读回来逐位相同）。"""
    return float(f"{v:.6f}")


@dataclass(frozen=True)
class DayScale:
    """按时间比例的刻度：日序 t0 在 x0，每天 k 像素；轴覆盖 [t0, t1)（右开）。"""

    t0: int
    t1: int
    x0: float
    k: float

    def x(self, day: float) -> float:
        return day_x(self.x0, self.t0, self.k, day)

    @property
    def x_end(self) -> float:
        return self.x(self.t1)

    def meta(self) -> tuple[tuple[str, str], ...]:
        return (("time_scale", "proportional"), ("time_t0", str(self.t0)), ("time_t1", str(self.t1)),
                ("time_x0", f"{self.x0:.6f}"), ("time_k", f"{self.k:.6f}"))

    @classmethod
    def build(cls, t0: int, t1: int, ax0: float, ax1: float) -> "DayScale":
        if t1 <= t0:
            raise IntentError("时间轴的起止颠倒或为空")
        k = math.floor((ax1 - ax0) / (t1 - t0) * 1e6) / 1e6
        if k <= 0:
            raise Overflow(f"时间跨度 {t1 - t0} 天，在 {ax1 - ax0:.0f}px 宽的轴上排不开（请加宽画布或改按顺序刻度）",
                           width=ax1 - ax0)
        return cls(t0, t1, fixed6(ax0), fixed6(k))

    @classmethod
    def from_meta(cls, scene) -> "DayScale | None":
        try:
            return cls(int(scene.meta_get("time_t0")), int(scene.meta_get("time_t1")),
                       float(scene.meta_get("time_x0")), float(scene.meta_get("time_k")))
        except (TypeError, ValueError):
            return None


# ---------------------------------------------------------------------------
# 时间轴派生刻度（只生成 YYYY年 / YYYY年M月，严格落在事实日期范围内）
# ---------------------------------------------------------------------------

TICK_MARK_LEN = 4.0
TICK_MIN_GAP = 12.0


def _tick_candidates(d_lo: _dt.date, d_hi: _dt.date, step_months: int) -> list[str]:
    """按给定月步长生成严格落在 [d_lo, d_hi] 年份/年月范围内的派生刻度键。"""
    out: list[str] = []
    if step_months >= 12:
        step_y = step_months // 12
        y = d_lo.year
        if step_y > 1 and y % step_y != 0:
            y = y + (step_y - y % step_y)
        while y <= d_hi.year:
            out.append(f"axis.year:{y:04d}")
            y += step_y
        return out
    y, mo = d_lo.year, d_lo.month
    while (y, mo) <= (d_hi.year, d_hi.month):
        if (mo - 1) % step_months == 0:
            out.append(f"axis.ym:{y:04d}-{mo:02d}")
        mo += 1
        if mo > 12:
            y, mo = y + 1, 1
    return out


def axis_ticks(fact_lo_ord: int, fact_hi_ord: int, scale: DayScale, lo: float, hi: float, y_axis: float, style,
               metrics: Metrics, *, above: bool = True, prefix: str = "tick", draw_axis: bool = False
               ) -> tuple[list, float]:
    """为按时间比例的轴生成派生日历刻度（短刻度线 + YYYY年 / YYYY年M月文字）。

    所有刻度严格落在 [fact_lo_ord, fact_hi_ord] 的事实日期范围与 [scale.t0, scale.t1] 轴区间内，
    文字在 [lo, hi] 内零重叠且中心精确对齐 scale.x(derived_ordinal(key))。
    返回 (图元列表, 刻度带占用高度)。
    """
    d_lo = _dt.date.fromordinal(fact_lo_ord)
    d_hi = _dt.date.fromordinal(fact_hi_ord)
    span_days = max(1, fact_hi_ord - fact_lo_ord + 1)
    if span_days <= 180:
        steps = (1, 2, 3, 6, 12)
    elif span_days <= 540:
        steps = (2, 3, 6, 12)
    elif span_days <= 1100:
        steps = (3, 6, 12, 24)
    elif span_days <= 2500:
        steps = (6, 12, 24, 60)
    else:
        steps = (12, 24, 60, 120)

    size, lh = style.size("tick"), style.line_height
    text_h = lh * size

    def layout_step(step: int) -> list[tuple[str, float, float]]:
        items: list[tuple[str, float, float]] = []
        for k in _tick_candidates(d_lo, d_hi, step):
            o = derived_ordinal(k)
            if not (scale.t0 <= o <= scale.t1):
                continue
            x = scale.x(o)
            w = metrics.width(derived_text(k), size, 400)
            if x - w / 2 < lo - EPS or x + w / 2 > hi + EPS:
                continue
            items.append((k, x, w))
        return items

    def fits_clean(items: list[tuple[str, float, float]]) -> bool:
        for (_, x1, w1), (_, x2, w2) in zip(items, items[1:]):
            if (x2 - w2 / 2) - (x1 + w1 / 2) < TICK_MIN_GAP - EPS:
                return False
        return True

    chosen: list[tuple[str, float, float]] = []
    for step in steps:
        cand = layout_step(step)
        if not cand:
            continue
        if len(cand) <= 12 and fits_clean(cand):
            chosen = cand
            break
    if not chosen:
        # 兜底：从最密档贪心挑选互不重叠的子集（绝不越界、绝不重叠）
        for step in reversed(steps):
            cand = layout_step(step)
            picked: list[tuple[str, float, float]] = []
            for item in cand:
                if not picked or (item[1] - item[2] / 2) - (picked[-1][1] + picked[-1][2] / 2) >= TICK_MIN_GAP - EPS:
                    picked.append(item)
            if len(picked) > len(chosen):
                chosen = picked

    prims: list = []
    if draw_axis:
        prims.append(Line(id=f"{prefix}-axis", role="axis", layer="background",
                          x1=scale.x0, y1=y_axis, x2=scale.x_end, y2=y_axis))
    if not chosen:
        return prims, (2.0 if draw_axis else 0.0)
    if above:
        text_top = y_axis - TICK_MARK_LEN - text_h
        base_y = first_baseline(text_top, size, lh)
        mark_y1, mark_y2 = y_axis - TICK_MARK_LEN, y_axis
    else:
        text_top = y_axis + TICK_MARK_LEN
        base_y = first_baseline(text_top, size, lh)
        mark_y1, mark_y2 = y_axis, y_axis + TICK_MARK_LEN
    for i, (k, x, _) in enumerate(chosen):
        prims.append(Line(id=f"{prefix}-m-{i}", role="axis", layer="background", x1=x, y1=mark_y1, x2=x, y2=mark_y2,
                          data=(("time-tick-mark", k),)))
        prims.append(derived_point(k, x, base_y, size, "middle", 400, metrics, id=f"{prefix}-t-{i}", role="tick",
                                   line_height=lh, min_size=style.min_size, data=(("time-tick", k),)))
    return prims, text_h + TICK_MARK_LEN


def check_axis_ticks(ctx, scale: DayScale) -> list:
    """核时间轴上每个派生刻度文字的位置是否精确等于 scale.x(derived_ordinal(derived_key))。"""
    out = []
    for t in ctx.texts:
        if t.derived_key is None:
            continue
        try:
            want_x = scale.x(derived_ordinal(t.derived_key))
        except LV4Error:
            continue  # 格式错误已由 provenance 报出
        if abs(t.x - want_x) > TOL:
            out.append(ctx.finding("proportion.tick_position",
                                   f"时间刻度 {t.id}（{t.derived_key}）在 x={t.x:.2f}，按日期应在 {want_x:.2f}",
                                   (t.id,)))
    return out


# ---------------------------------------------------------------------------
# 文字叠放与卡片
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Piece:
    """卡片里的一段文字：事实表引用（refs，多个时 joiner 连接）或固定用语（key）。"""

    refs: tuple[str, ...] = ()
    key: str | None = None
    joiner: str | None = None
    size: float = 13.0
    weight: int = 400
    role: str = "label"
    about: tuple[str, ...] = ()
    max_lines: int | None = 4
    name: str = "t"          # 文字图元编号 = <name>-<owner>

    def content(self, facts: Facts) -> str:
        if self.key is not None:
            return chrome(self.key)
        return compose(facts, self.refs, self.joiner)


def ref_piece(ref: str | Sequence[str], *, size: float, name: str, weight: int = 400, role: str = "label",
              joiner: str | None = None, about: Sequence[str] = (), max_lines: int | None = 4) -> Piece:
    refs = (ref,) if isinstance(ref, str) else tuple(ref)
    return Piece(refs=refs, joiner=joiner, size=size, weight=weight, role=role, about=tuple(about),
                 max_lines=max_lines, name=name)


def chrome_piece(key: str, *, size: float, name: str, weight: int = 400, role: str = "label",
                 about: Sequence[str] = (), max_lines: int | None = 2) -> Piece:
    return Piece(key=key, size=size, weight=weight, role=role, about=tuple(about), max_lines=max_lines, name=name)


def tag_piece(facts: Facts, rid: str, style, *, max_lines: int | None = 2) -> Piece | None:
    """非“文书支持”记录的状态标注词（与 fill.status_tag 同键、同角色、同编号 tag-<记录>）。"""
    key = status_tag_key(facts, rid, style)
    if key is None:
        return None
    return Piece(key=key, size=style.size("tag"), role="tag", about=(rid,), max_lines=max_lines, name="tag")


def min_width(facts: Facts, pieces: Sequence[Piece], metrics: Metrics) -> float:
    """所有文字都能换行放下的最小宽度 = 最宽的不可拆片段（案号、日期、金额等）。"""
    need = 0.0
    for p in pieces:
        for seg in segments(p.content(facts)):
            if seg.strip():   # 与 wrap 同一口径：片段含行尾空格一起量
                need = max(need, metrics.width(seg, p.size, p.weight))
    return need


@dataclass(frozen=True)
class Stack:
    """量好的一叠文字：宽度、各段的行、各段高度。"""

    pieces: tuple[Piece, ...]
    width: float
    lines: tuple[tuple[str, ...], ...]
    heights: tuple[float, ...]
    gap: float

    @property
    def height(self) -> float:
        return sum(self.heights) + self.gap * max(0, len(self.heights) - 1)


def _orphans(lines: Sequence[Sequence[str]]) -> int:
    """多行文字里末行只剩一两个字的段数（如“罪）”单独成行），换行好看与否的粗指标。"""
    return sum(1 for ls in lines if len(ls) > 1 and len(ls[-1].strip()) <= 2)


def fit_stack(facts: Facts, pieces: Sequence[Piece | None], metrics: Metrics, line_height: float, *,
              min_w: float, max_w: float, gap: float = PIECE_GAP, step: float = 4.0, what: str = "文字",
              orphan_slack: float = 48.0) -> Stack:
    """在 [min_w, max_w] 里找最窄、能让每段都不超过其行数上限的宽度（4px 一档）；找不到抛 Overflow。
    找到后若有末行只剩一两个字的段，再在 orphan_slack 像素内逐档加宽，能消掉且总行数不增就用加宽后的宽度。"""
    ps = tuple(p for p in pieces if p is not None)
    if not ps:
        raise SceneError(f"{what}：没有文字可放")
    need = min_width(facts, ps, metrics)
    # 起点取到 0.25px 一档，但不越过 max_w（正好放得下时不误报）；比 max_w 还宽时由 wrap 报 Overflow
    w = max(float(min_w), min(math.ceil(need * 4.0) / 4.0, float(max_w)))
    last: Overflow | None = None

    def wrap_all(width: float):
        return tuple(
            metrics.wrap(p.content(facts), width, p.size, p.max_lines, p.weight,
                         keep_together=LEGAL_TERMS if p.key is not None else facts.keep_terms)
            for p in ps
        )

    while w <= max_w + EPS:
        try:
            lines = wrap_all(w)
        except Overflow as exc:
            last = exc
            w += step
            continue
        if _orphans(lines):
            extra = step
            while extra <= orphan_slack + EPS and w + extra <= max_w + EPS:
                try:
                    wider = wrap_all(w + extra)
                except Overflow:
                    extra += step
                    continue
                if _orphans(wider) < _orphans(lines) and sum(map(len, wider)) <= sum(map(len, lines)):
                    w, lines = w + extra, wider
                    break
                extra += step
        heights = tuple(len(ls) * line_height * p.size for ls, p in zip(lines, ps))
        return Stack(ps, w, lines, heights, gap)
    if last is not None:
        raise Overflow(f"{what}在 {max_w:.0f}px 宽内放不下：{last.message}", text=last.text, width=max_w,
                       size=last.size, max_lines=last.max_lines, needed=last.needed)
    raise Overflow(f"{what}里有不可拆的整体宽 {need:.1f}px，超过可用宽度 {max_w:.1f}px", width=max_w, needed=need)


def natural_width(facts: Facts, pieces: Sequence[Piece | None], metrics: Metrics) -> float:
    """各段都排成一行时的宽度（最长那段）。用来“放得下就不换行”。"""
    return max((metrics.width(p.content(facts), p.size, p.weight) for p in pieces if p is not None), default=0.0)


def place_stack(facts: Facts, stack: Stack, x: float, y: float, style, metrics: Metrics, *, owner: str,
                align: str = "start") -> list[Text]:
    """把量好的一叠文字从 (x, y) 起自上而下放好。每段经 fill_slot / chrome_slot 取字，结果必须与量字一致。"""
    out: list[Text] = []
    lh = style.line_height
    cy = y
    for p, lines, h in zip(stack.pieces, stack.lines, stack.heights):
        box = Box(x, cy, stack.width, h)
        tid = f"{p.name}-{owner}"
        if p.key is not None:
            t = chrome_slot(p.key, box, p.size, p.weight, align, p.max_lines, metrics, id=tid, role=p.role,
                            line_height=lh, valign="top", about=p.about, min_size=style.min_size)
        else:
            ref = p.refs[0] if len(p.refs) == 1 else p.refs
            t = fill_slot(facts, ref, box, p.size, p.weight, align, p.max_lines, metrics, id=tid, role=p.role,
                          line_height=lh, valign="top", joiner=p.joiner, about=p.about, min_size=style.min_size)
        if t.lines != lines:
            raise SceneError(f"{tid}：放字结果与量字结果不一致（{t.lines} ≠ {lines}）")
        out.append(t)
        cy += h + stack.gap
    return out


def card_size(stack: Stack) -> tuple[float, float]:
    return stack.width + 2 * CARD_PAD_X, stack.height + 2 * CARD_PAD_Y


def card(facts: Facts, style, metrics: Metrics, stack: Stack, *, rid: str, owner: str, x: float, y: float,
         role: str, emphasis: bool = False, align: str = "start", data: tuple = ()) -> tuple[Rect, list[Text]]:
    """一张记录卡片：矩形（线型按记录的事实状态、颜色按角色）+ 里面的文字。"""
    w, h = card_size(stack)
    rect = Rect(id=f"card-{owner}", role=role, status=facts.status(rid), refs=(rid,), x=x, y=y, w=w, h=h,
                rx=style.radius("node"), emphasis=emphasis, data=data)
    texts = place_stack(facts, stack, x + CARD_PAD_X, y + CARD_PAD_Y, style, metrics, owner=owner, align=align)
    return rect, texts


def event_role(facts: Facts, rid: str, color_by: str) -> str:
    """颜色只区分主体角色或对象类别：color_by=actor 按实施主体的角色着色，否则按对象类别（obj.event）。"""
    if color_by == "actor":
        actor = facts.get(rid).detail.get("actor")
        if isinstance(actor, str) and actor in facts:
            return facts.role_key(actor)
    return facts.role_key(rid)


def label_ref(facts: Facts, rid: str, field: str = "label") -> str:
    if field == "short_label" and facts.get(rid).short_label:
        return f"{rid}.short_label"
    return f"{rid}.label"


def record_group(facts: Facts, rid: str, role: str, children: Sequence, *, gid: str | None = None,
                 layer: str = "node") -> Group:
    """把一条记录的形状、连线、文字包成一组（作战板按 data-status 显隐整组）。"""
    return Group(id=gid or f"ev-{rid}", role=role, status=facts.status(rid), refs=(rid,), layer=layer,
                 children=tuple(children))


# ---------------------------------------------------------------------------
# 一维避让
# ---------------------------------------------------------------------------

def dodge(ideal: Sequence[float], widths: Sequence[float], lo: float, hi: float, gap: float) -> list[float] | None:
    """一维避让：若干段按 ideal（理想中心，须已升序）的顺序排开，相邻间距 ≥ gap，都在 [lo, hi] 内，
    并在每个挤在一起的簇内使“中心离理想位置的平方和”最小。返回各段左端；总宽放不下返回 None。"""
    n = len(ideal)
    if n == 0:
        return []
    if sum(widths) + gap * (n - 1) > hi - lo + EPS:
        return None

    def span(a: int, b: int) -> float:
        return sum(widths[a:b + 1]) + gap * (b - a)

    def best(a: int, b: int) -> float:
        acc, off = 0.0, 0.0
        for j in range(a, b + 1):
            acc += ideal[j] - widths[j] / 2 - off
            off += widths[j] + gap
        left = acc / (b - a + 1)
        return min(max(left, lo), hi - span(a, b))

    clusters: list[tuple[int, int, float]] = []
    for i in range(n):
        a, b = i, i
        left = best(a, b)
        while clusters:
            pa, pb, pl = clusters[-1]
            if pl + span(pa, pb) + gap <= left + EPS:
                break
            clusters.pop()
            a = pa
            left = best(a, b)
        clusters.append((a, b, left))
    out: list[float] = []
    for a, b, left in clusters:
        x = left
        for j in range(a, b + 1):
            out.append(x)
            x += widths[j] + gap
    return out


# ---------------------------------------------------------------------------
# 日期未知区
# ---------------------------------------------------------------------------

def unknown_card_pieces(facts: Facts, rid: str, style, *, label_field: str, emphasized: bool) -> list[Piece | None]:
    return [chrome_piece("date.unknown", size=style.size("tick"), name="date", role="tick", about=(rid,), max_lines=1),
            ref_piece(label_ref(facts, rid, label_field), size=style.size("label"), name="lab",
                      weight=600 if emphasized else 400, max_lines=4),
            tag_piece(facts, rid, style)]


def off_axis_zone(facts: Facts, style, metrics: Metrics, rids: Sequence[str], *, top: float, x0: float, x1: float,
                 role_of, emphasis: frozenset[str], label_field: str, min_card_w: float,
                 external: bool = False) -> tuple[list, float, tuple]:
    """将不入时间轴的记录分组。受限记录编号只留在内存，用于核对覆盖率，不写入任何图元。"""
    pad = style.spacing("pad")
    lh = style.line_height
    size = style.size("label")
    inner0, inner1 = x0 + pad, x1 - pad
    title_h = lh * size
    held = {r for r in rids if external and facts.is_confidential(r)}
    meta = ()
    notes = []
    if held:
        meta = (("withheld_time_records", " ".join(sorted(held))),)
        notes.append(chrome_slot("review.court_obtained", Box(inner0, top, inner1 - inner0, title_h),
                                 size, 400, "start", 1, metrics, id="time.withheld", role="lane_label",
                                 line_height=lh, min_size=style.min_size))
        top += title_h
        rids = [r for r in rids if r not in held]
        if not rids:
            return notes, top, meta
        top += style.spacing("gap")
    title = chrome_slot("date.unknown_group", Box(inner0, top + pad, inner1 - inner0, title_h), size, 400, "start",
                        1, metrics, id="unk.title", role="lane_label", line_height=lh, min_size=style.min_size)
    y = top + pad + title_h + pad
    x, row_h = inner0, 0.0
    groups = []
    for rid in rids:
        pieces = unknown_card_pieces(facts, rid, style, label_field=label_field, emphasized=rid in emphasis)
        stack = fit_stack(facts, pieces, metrics, lh, min_w=min_card_w - 2 * CARD_PAD_X,
                          max_w=inner1 - inner0 - 2 * CARD_PAD_X, what=f"{rid} 的卡片")
        w, h = card_size(stack)
        if x > inner0 and x + w > inner1 + EPS:
            y += row_h + pad
            x, row_h = inner0, 0.0
        role = role_of(rid)
        rect, texts = card(facts, style, metrics, stack, rid=rid, owner=rid, x=x, y=y, role=role,
                           emphasis=rid in emphasis, data=(("time-card", "zone"),))
        groups.append(record_group(facts, rid, role, (rect, *texts)))
        x += w + pad
        row_h = max(row_h, h)
    bottom = y + row_h + pad
    zone = Rect(id="unk", role="lane", layer="background", x=x0, y=top, w=x1 - x0, h=bottom - top, fill="role")
    return [*notes, zone, title, *groups], bottom, meta


def clamp(v: float, lo: float, hi: float) -> float:
    return min(max(v, lo), hi)
