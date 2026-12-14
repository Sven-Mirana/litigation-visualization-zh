"""瀑布图（规则型）：起点总额 → 逐项加减 → （小计）→ 终点余额。

数据来自事实表的金额记录：终点记录（如“尚欠金额”）带 components（[{ref, sign}]），
它的分项按 components 的顺序排成走势；第一个分项若本身带 components 且也在选图清单里，
就地展开并在其后画一根小计柱；另有分项恰为终点分项前缀的金额记录（如“合计应付”），也画成小计柱。

硬规矩（代码强制）：
- 柱高严格按金额：同一比例 k（像素/元），各级水平用 Decimal 精确累加，柱的上下沿 = 基线 − k × 水平；
- 终点与每个小计都必须对得上账（facts.reconcile 精确相等，且等于走势到该处的累计数），
  对不上抛 ReconciliationError，不出图；
- 零值分项不画（抛错：在事实表里另建不含该分项的合计，或改用文字表）；起点必须为正；分项、小计、终点都必须在选图清单里；
- 增减方向用“几何（从哪一端接结转线）＋空心/实底＋固定用语标注（增加/减少）”表达，不靠颜色；
- 图上文字全部来自事实表或固定用语表：金额 = <M>.detail.value|money，类目 = <M>.label，
  柱型标注 = waterfall.*，单位 = unit.unit_yuan；不印纵轴刻度（刻度数字不在事实表里，不得由代码编造）。

排版意图（模型只给结构，文字一律写记录编号或英文标识符）：
  {"schema": "lv4.intent/v0.1", "view_id": "client-02", "type": "waterfall",
   "end": "M005",          # 可省：自动取选图清单里分项最全、不被别的金额引用的那条
   "emphasis": ["M005"]}   # 可省：须是 record_ids 的子集（与选图清单的 emphasis 合并）

比例检查：@register_proportion("waterfall") 从事实表重算走势与各级水平，比对柱高（同一比例）、
柱的上下沿、结转线高度与跨度、金额标注的位置；值或走势与事实表不符即报错。

画法参考 diagram-design 2.6.192 references/type-waterfall.md（MIT，Copyright (c) 2025 Cathryn Lavery）：
合计柱落地、过桥柱悬空、结转线承接累计数、增减按填充深浅区分、零值不画、对账先于几何。经改写吸收，未复制代码。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping, Sequence

from ..checks import Ctx, Finding, register_proportion
from ..errors import IntentError, LV4Error, Overflow, ReconciliationError, SceneError
from ..fill import compose, chrome_slot, fill_slot, reject_free_text, status_tag, status_tag_key
from ..measure import LEGAL_TERMS, Metrics, default_metrics
from ..model import Facts, View, parse_ref
from ..scene import Box, Group, Line, Rect, Scene, Text, text_block
from . import INTENT_SCHEMA

TYPE = "waterfall"
INTENT_KEYS = ("schema", "view_id", "type", "end", "emphasis")
BAR_KINDS = ("start", "up", "down", "subtotal", "end")
KIND_CHROME = {"start": "waterfall.start", "up": "waterfall.increase", "down": "waterfall.decrease",
               "subtotal": "waterfall.total", "end": "waterfall.end"}
KIND_ROLE = {"start": "bar.total", "subtotal": "bar.total", "end": "bar.total", "up": "bar.up", "down": "bar.down"}
TOTAL_KINDS = ("start", "subtotal", "end")

PLOT_H = 300.0      # 柱区高度（px）：最高水平到最低水平
MAX_BARS = 12       # 含起点、小计、终点；再多请拆图
MIN_BAR_W = 88.0
MIN_PITCH = 120.0
MAX_PITCH = 240.0   # 类目名放不进 3 行时逐步加宽到此为止，再放不下就报错
# 对外版（法官版、客户版）要 1:1 放进 A4 横向。照常排宽过了可印宽时，改用紧凑排法：柱距取放得下 A4 的最宽值
# （柱间至少留 2×COMPACT_GAP），类目名最多折 COMPACT_CAT_LINES 行（不缩字号、不截断）；紧凑排法也放不下，
# 照常排、交给 A4 检查报错。照常排能放下的图一律不变。
COMPACT_GAP = 6.0
COMPACT_CAT_LINES = 5
LABEL_GAP = 4.0     # 金额标注与柱沿的间距
TOL = 0.75          # 比例检查容差（px）


# ---------------------------------------------------------------------------
# 走势
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Bar:
    """一根柱：frm → to 是柱两端的水平（金额）。合计柱（起点除外）frm=0。"""

    rid: str
    kind: str
    frm: Decimal
    to: Decimal

    @property
    def lo(self) -> Decimal:
        return min(self.frm, self.to)

    @property
    def hi(self) -> Decimal:
        return max(self.frm, self.to)


def _dec(d: Decimal) -> str:
    return format(d, "f")


def _comps(facts: Facts, rid: str) -> list[tuple[str, str]]:
    return [(c["ref"], c["sign"]) for c in (facts.get(rid).detail.get("components") or ())]


def flatten(facts: Facts, rid: str, expandable: set[str], _stack: tuple[str, ...] = ()) -> list[tuple[str, str, str]]:
    """把金额记录的 components 展开成走势序列 [("step", 记录, 符号) | ("subtotal", 记录, "+")]。

    第一个分项若本身带 components、符号为 + 且在 expandable（选图清单）里，就地展开，其后加一根小计柱。
    """
    if rid in _stack:
        raise SceneError(f"金额记录的 components 循环引用：{' → '.join(_stack + (rid,))}")
    seq: list[tuple[str, str, str]] = []
    for i, (ref, sign) in enumerate(_comps(facts, rid)):
        if i == 0 and sign == "+" and ref in expandable and facts.get(ref).detail.get("components"):
            seq.extend(flatten(facts, ref, expandable, _stack + (rid,)))
            seq.append(("subtotal", ref, "+"))
        else:
            seq.append(("step", ref, sign))
    return seq


def _steps(seq: Sequence[tuple[str, str, str]]) -> list[tuple[str, str]]:
    return [(ref, sign) for kind, ref, sign in seq if kind == "step"]


def _auto_end(facts: Facts, ids: Sequence[str]) -> str:
    in_view = set(ids)
    with_comps = [r for r in ids if facts.get(r).detail.get("components")]
    referenced = {ref for r in ids for ref, _ in _comps(facts, r)}
    cands = [r for r in with_comps if r not in referenced]
    step_sets = {r: {ref for ref, _ in _steps(flatten(facts, r, in_view))} for r in cands}
    maximal = [r for r in cands if not any(step_sets[r] < step_sets[o] for o in cands if o != r)]
    if len(maximal) != 1:
        raise SceneError("瀑布图无法确定终点：选图清单里带 components、又不被别的金额引用的记录"
                         f"{'有多条' if maximal else '一条也没有'}（{', '.join(maximal) or '无'}）；请在排版意图里写 end")
    return maximal[0]


def plan(facts: Facts, view: View, end: str | None = None) -> list[Bar]:
    """按事实表排出瀑布走势（不涉几何）。对不上账抛 ReconciliationError，结构不合格抛 SceneError。"""
    ids = tuple(view.record_ids)
    in_view = set(ids)
    problems = [f"{rid} 是 {facts.get(rid).kind} 记录，瀑布图只画金额（M）记录" for rid in ids
                if facts.get(rid).kind != "amount"]
    if problems:
        raise SceneError(f"{view.view_id}：瀑布图的选图清单不合格", problems)
    if end is None:
        end = _auto_end(facts, ids)
    if not facts.get(end).detail.get("components"):
        raise SceneError(f"{view.view_id}：终点 {end} 没有 components，画不出走势")
    seq = flatten(facts, end, in_view)
    steps = _steps(seq)
    used = {ref for _, ref, _ in seq} | {end}
    # 恰为终点分项前缀的金额记录：画成小计柱
    for rid in ids:
        if rid in used or not facts.get(rid).detail.get("components"):
            continue
        sub = _steps(flatten(facts, rid, in_view))
        n = len(sub)
        if 0 < n < len(steps) and steps[:n] == sub:
            pos, count = 0, 0
            for pos, (kind, _, _) in enumerate(seq):
                if kind == "step":
                    count += 1
                    if count == n:
                        break
            pos += 1
            while pos < len(seq) and seq[pos][0] == "subtotal":
                problems.append(f"{rid} 与 {seq[pos][1]} 是同一处的小计，只能画一根")
                pos += 1
            seq.insert(pos, ("subtotal", rid, "+"))
            used.add(rid)
        elif n == len(steps) and steps == sub:
            problems.append(f"{rid} 与终点 {end} 的分项完全相同，属同一口径，请只选一条")
    for rid in ids:
        if rid not in used:
            problems.append(f"{rid} 既不是 {end} 的分项，也不是它分项的前缀小计，瀑布图里没有它的位置")
    for kind, ref, _ in seq:
        if ref not in in_view:
            problems.append(f"{ref} 是 {end} 的分项，但不在选图清单 record_ids 里（请补进去）")
        if ref in view.excluded_ids:
            problems.append(f"{ref} 是 {end} 的分项，却在选图清单里被排除")
    if len(seq) + 1 > MAX_BARS:
        problems.append(f"共 {len(seq) + 1} 根柱，超过上限 {MAX_BARS}；请拆成两张图（总览＋明细）")
    if problems:
        raise SceneError(f"{view.view_id}：瀑布图排不出走势", problems)

    bars: list[Bar] = []
    recon: list[str] = []
    running = Decimal(0)
    for kind, ref, sign in seq:
        value = facts.amount(ref)
        if kind == "step":
            delta = value if sign == "+" else -value
            if delta == 0:
                problems.append(f"{ref} 金额为 0：零值分项不画。请在事实表里另建一条不含该分项的合计（components 去掉它）再画，或改用文字表")
                continue
            if not bars:
                if delta <= 0:
                    problems.append(f"起点 {ref} 的金额为 {_dec(delta)}：起点必须为正")
                    continue
                bar_kind = "start"
            else:
                bar_kind = "up" if delta > 0 else "down"
            bars.append(Bar(ref, bar_kind, running, running + delta))
            running += delta
        else:
            ok, total, computed = facts.reconcile(ref)
            if not ok:
                recon.append(f"小计 {ref}：金额 {_dec(total)}，分项合计 {_dec(computed)}，对不上")
            if value != running:
                recon.append(f"小计 {ref}：金额 {_dec(value)}，走势到此的累计数 {_dec(running)}，对不上")
            if value == 0:
                problems.append(f"小计 {ref} 金额为 0，零值柱不画")
                continue
            bars.append(Bar(ref, "subtotal", Decimal(0), value))
    ok, total, computed = facts.reconcile(end)
    if not ok:
        recon.append(f"终点 {end}：金额 {_dec(total)}，分项合计 {_dec(computed)}，对不上")
    if total != running:
        recon.append(f"终点 {end}：金额 {_dec(total)}，走势累计 {_dec(running)}，对不上")
    if recon:
        raise ReconciliationError(f"{view.view_id}：瀑布图对不上账，不出图（请核对事实表的金额与 components）", recon)
    if total == 0:
        problems.append(f"终点 {end} 金额为 0，零值柱不画")
    if problems:
        raise SceneError(f"{view.view_id}：瀑布图排不出走势", problems)
    bars.append(Bar(end, "end", Decimal(0), total))
    return bars


# ---------------------------------------------------------------------------
# 排版意图
# ---------------------------------------------------------------------------

def _parse_intent(intent: Any, facts: Facts, view: View) -> dict:
    if intent is None:
        return {}
    if not isinstance(intent, Mapping):
        raise IntentError(f"{view.view_id}：排版意图必须是 JSON 对象")
    reject_free_text(intent, facts)
    problems = []
    extra = sorted(k for k in intent if k not in INTENT_KEYS)
    if extra:
        problems.append(f"不认识的键 {extra}（瀑布图只接受 {', '.join(INTENT_KEYS)}）")
    if "view_id" in intent and intent["view_id"] != view.view_id:
        problems.append(f"view_id={intent['view_id']!r} 与选图清单 {view.view_id} 不符")
    if "type" in intent and intent["type"] != TYPE:
        problems.append(f"type={intent['type']!r}，本模块只排 {TYPE}")
    if "schema" in intent and intent["schema"] != INTENT_SCHEMA:
        problems.append(f"schema={intent['schema']!r}，应为 {INTENT_SCHEMA}")
    if "end" in intent and (not isinstance(intent["end"], str) or intent["end"] not in view.record_ids):
        problems.append(f"end={intent['end']!r} 必须是选图清单 record_ids 里的记录编号")
    emph = intent.get("emphasis", [])
    if not isinstance(emph, (list, tuple)) or any(not isinstance(e, str) or e not in view.record_ids for e in emph):
        problems.append("emphasis 必须是 record_ids 里的记录编号列表")
    if problems:
        raise IntentError(f"{view.view_id}：瀑布图的排版意图不合格", problems)
    return dict(intent)


# ---------------------------------------------------------------------------
# 排版
# ---------------------------------------------------------------------------

def _ceil4(v: float) -> float:
    return float(math.ceil(v / 4.0) * 4)


def _balanced(m: Metrics, content: str, width: float, size: float, weight: int, max_lines: int | None,
              keep_together: Sequence[str] = ()) -> float:
    """不增行数的前提下尽量窄的宽度：多行文字各行长短均匀，不在末行只剩一两个字。"""
    n = len(m.wrap(content, width, size, max_lines, weight, keep_together=keep_together))
    if n <= 1:
        return width
    lo, hi = width / n, width
    for _ in range(24):
        mid = (lo + hi) / 2
        try:
            ok = len(m.wrap(content, mid, size, max_lines, weight, keep_together=keep_together)) == n
        except Overflow:
            ok = False
        if ok:
            hi = mid
        else:
            lo = mid
    return min(width, hi + 0.01)


def value_ref(rid: str) -> str:
    return f"{rid}.detail.value|money"


def layout(facts: Facts, view: View, intent: Any, style, metrics: Metrics | None = None) -> Scene:
    """瀑布图排版。返回未收尾的场景（标题、图例由 legend.finalize 统一加）。"""
    m = metrics or default_metrics()
    if view.type != TYPE:
        raise SceneError(f"{view.view_id} 的图型是 {view.type}，不是 {TYPE}")
    if view.audience in ("judge", "client"):
        bad = [r for r in view.record_ids if r in facts and facts.is_restricted_external(r)]
        if bad:
            raise SceneError(f"{view.view_id}：瀑布图柱高按金额比例绘制，不得将受限/保密记录 {', '.join(bad)} 画入对外版（{view.audience}）")
    it = _parse_intent(intent, facts, view)
    bars = plan(facts, view, it.get("end"))
    emph = set(view.emphasis) | set(it.get("emphasis", ()))

    margin, pad, gap = style.spacing("margin"), style.spacing("pad"), style.spacing("gap")
    lh = style.line_height
    s_val, s_cat = style.size("label"), style.size("label")
    s_kind, s_tag, s_unit = style.size("tick"), style.size("tag"), style.size("tick")
    smin = style.min_size

    def weight(b: Bar) -> int:
        return 600 if b.kind in TOTAL_KINDS or b.rid in emph else 400

    val_w = max(m.width(compose(facts, (value_ref(b.rid),)), s_val, weight(b)) for b in bars)
    bar_w = max(MIN_BAR_W, _ceil4(val_w + 2 * pad))
    pitch = max(MIN_PITCH, bar_w + 2 * gap)

    def labels_fit(p: float, lines: int = 3) -> bool:
        return all(m.fits(compose(facts, (f"{b.rid}.label",)), p - pad, s_cat, lines, 600 if b.rid in emph else 400,
                          keep_together=facts.keep_terms)
                   for b in bars)

    def tags_fit(p: float) -> bool:
        return all(m.fits(compose(facts, (), chrome_key=status_tag_key(facts, b.rid, style)), p - pad, s_tag, 2,
                          keep_together=LEGAL_TERMS)
                   for b in bars if status_tag_key(facts, b.rid, style) is not None)

    while not labels_fit(pitch) and pitch < MAX_PITCH:   # 放不下先加宽，不缩字号、不截断
        pitch = min(MAX_PITCH, pitch + 8)
    n = len(bars)
    width = 2 * margin + n * pitch
    cat_max = 3
    if view.audience in ("judge", "client"):
        from ..render_html import FIT_SAFETY_W_PX, page_content_px   # 延迟导入：只取 A4 可印宽
        a4_w = page_content_px("landscape")[0] - FIT_SAFETY_W_PX
        if width > a4_w:
            # 取放得下 A4 的最宽柱距（类目名折行最少）；柱间至少留 2×COMPACT_GAP
            c_pitch = math.floor((a4_w - 2 * margin) / n / 4) * 4
            if (bar_w + 2 * COMPACT_GAP <= c_pitch < pitch
                    and labels_fit(c_pitch, COMPACT_CAT_LINES) and tags_fit(c_pitch)):
                pitch, cat_max, width = c_pitch, COMPACT_CAT_LINES, 2 * margin + n * c_pitch
    slot_w = pitch - pad

    unit_h = lh * s_unit
    val_h = lh * s_val
    hi_dom = max([Decimal(0)] + [b.hi for b in bars])
    lo_dom = min([Decimal(0)] + [b.lo for b in bars])
    k = PLOT_H / float(hi_dom - lo_dom)
    plot_top = margin + unit_h + gap + val_h + LABEL_GAP

    def yl(level: Decimal) -> float:
        return plot_top + k * float(hi_dom - level)

    y0 = yl(Decimal(0))
    plot_bottom = plot_top + PLOT_H
    below_room = (val_h + 2 * LABEL_GAP) if lo_dom < 0 else 0.0

    # 下方各行：柱型标注、类目、状态标注
    kind_h = lh * s_kind

    def cat_weight(b: Bar) -> int:
        return 600 if b.rid in emph else 400

    cat_lines = max(len(m.wrap(compose(facts, (f"{b.rid}.label",)), slot_w, s_cat, cat_max, cat_weight(b),
                               keep_together=facts.keep_terms)) for b in bars)
    cat_h = cat_lines * lh * s_cat
    tagged = [b for b in bars if status_tag_key(facts, b.rid, style) is not None]
    tag_lines = max([len(m.wrap(compose(facts, (), chrome_key=status_tag_key(facts, b.rid, style)), slot_w, s_tag, 2,
                                keep_together=LEGAL_TERMS))
                     for b in tagged] or [0])
    tag_h = tag_lines * lh * s_tag
    y_kind = plot_bottom + below_room + gap
    y_cat = y_kind + kind_h + LABEL_GAP
    y_tag = y_cat + cat_h + LABEL_GAP
    height = (y_tag + tag_h if tagged else y_cat + cat_h) + margin

    prims: list = []
    prims.append(chrome_slot("unit.unit_yuan", Box(margin, margin, width - 2 * margin, unit_h), s_unit, 400, "start",
                             1, m, id="wf-unit", role="axis", line_height=lh, min_size=smin))
    prims.append(Line(id="wf-base", role="axis", layer="background", x1=margin, y1=y0, x2=width - margin, y2=y0,
                      data=(("wf-kind", "baseline"),)))

    rects: list[Rect] = []
    groups: list[Group] = []
    for i, b in enumerate(bars):
        rid = b.rid
        cx = margin + pitch * (i + 0.5)
        st = facts.status(rid)
        rect = Rect(id=f"wf-bar-{rid}", role=KIND_ROLE[b.kind], status=st, refs=(rid,),
                    x=cx - bar_w / 2, y=yl(b.hi), w=bar_w, h=k * float(b.hi - b.lo), rx=0,
                    emphasis=rid in emph,
                    data=(("wf-kind", b.kind), ("value", _dec(facts.amount(rid))),
                          ("level-from", _dec(b.frm)), ("level-to", _dec(b.to))))
        rects.append(rect)
        # 金额标注：合计柱与增加柱在柱顶之上，减少柱在柱底之下（下方没地方时改到柱顶之上）
        above = True
        if b.kind == "down":
            room = (y0 if b.lo >= 0 else plot_bottom + below_room) - rect.y - rect.h
            above = room < val_h + 2 * LABEL_GAP
        elif b.kind in ("subtotal", "end") and b.to < 0:
            above = False
        ly = rect.y - LABEL_GAP - val_h if above else rect.y + rect.h + LABEL_GAP
        children: list = [rect]
        children.append(fill_slot(facts, value_ref(rid), Box(rect.x, ly, bar_w, val_h), s_val, weight(b), "middle",
                                  1, m, id=f"wf-val-{rid}", role="label", line_height=lh, min_size=smin))
        children.append(chrome_slot(KIND_CHROME[b.kind], Box(cx - slot_w / 2, y_kind, slot_w, kind_h), s_kind, 400,
                                    "middle", 1, m, id=f"wf-kind-{rid}", role="tag", line_height=lh,
                                    about=(rid,), min_size=smin))
        cw = _balanced(m, compose(facts, (f"{rid}.label",)), slot_w, s_cat, cat_weight(b), cat_max, facts.keep_terms)
        children.append(fill_slot(facts, f"{rid}.label", Box(cx - cw / 2, y_cat, cw, cat_h), s_cat,
                                  cat_weight(b), "middle", cat_max, m, id=f"wf-cat-{rid}", role="label",
                                  line_height=lh, valign="top", min_size=smin))
        if status_tag_key(facts, rid, style) is not None:
            children.append(status_tag(facts, rid, Box(cx - slot_w / 2, y_tag, slot_w, tag_h), style, s_tag,
                                       "middle", m, id=f"wf-tag-{rid}", max_lines=2, valign="top"))
        groups.append(Group(id=f"g-{rid}", role=facts.role_key(rid), status=st, refs=(rid,),
                            children=tuple(children)))

    # 结转线：把柱 i 之后的累计数，从柱 i 右沿平移到柱 i+1 左沿
    for i in range(n - 1):
        level = bars[i].to
        y = yl(level)
        prims.append(Line(id=f"wf-carry-{i + 1}", role="carry", layer="connector",
                          x1=rects[i].x + rects[i].w, y1=y, x2=rects[i + 1].x, y2=y,
                          src=rects[i].id, dst=rects[i + 1].id,
                          data=(("wf-kind", "carry"), ("carry", _dec(level)))))
    prims.extend(groups)
    return Scene(view.view_id, TYPE, width, height, tuple(prims),
                 meta=(("wf-end", bars[-1].rid), ("wf-scale", "proportional")))


# ---------------------------------------------------------------------------
# 比例检查（从事实表重算，与几何比对）
# ---------------------------------------------------------------------------

def _expected_signs(facts: Facts, end: str, drawn_subtotals: set[str]) -> dict[str, str]:
    return {ref: sign for ref, sign in _steps(flatten(facts, end, drawn_subtotals))}


@register_proportion(TYPE)
def check_proportion(ctx: Ctx) -> list[Finding]:
    f = ctx.facts
    out: list[Finding] = []
    bars = sorted((p for p in ctx.leaves if isinstance(p, Rect) and p.data_get("wf-kind") in BAR_KINDS),
                  key=lambda p: (p.x, p.id))
    if not bars:
        return [ctx.finding("proportion.waterfall_empty", "瀑布图上没有柱")]
    base = [p for p in ctx.leaves if isinstance(p, Line) and p.data_get("wf-kind") == "baseline"]
    if len(base) != 1 or abs(base[0].y1 - base[0].y2) > 1e-6:
        return [ctx.finding("proportion.waterfall_baseline", "瀑布图必须有且只有一条水平基线（零水平）")]
    y0 = base[0].y1

    seq: list[tuple[Rect, str, str]] = []
    for b in bars:
        rid = ctx.primary(b)
        if rid is None or f.get(rid).kind != "amount":
            out.append(ctx.finding("proportion.waterfall_value", f"柱 {b.id} 没有关联金额记录", (b.id,)))
            continue
        declared = b.data_get("value")
        try:
            ok = declared is not None and Decimal(declared) == f.amount(rid)
        except ArithmeticError:
            ok = False
        if not ok:
            out.append(ctx.finding("proportion.waterfall_value",
                                   f"柱 {b.id} 标的金额 {declared}，事实表 {rid} 是 {_dec(f.amount(rid))}", (b.id,), (rid,)))
        seq.append((b, rid, b.data_get("wf-kind")))
    if not seq:
        return out
    kinds = [k for _, _, k in seq]
    if kinds[0] != "start" or kinds[-1] != "end" or kinds.count("end") != 1 or kinds.count("start") != 1:
        out.append(ctx.finding("proportion.waterfall_order", f"柱序必须以起点开头、终点结尾，现为 {kinds}"))
        return out
    end_rid = seq[-1][1]
    try:
        ok, total, computed = f.reconcile(end_rid)
    except LV4Error as exc:
        return out + [ctx.finding("proportion.waterfall_unreconciled", f"终点 {end_rid} 无从对账：{exc.message}")]
    if not ok:
        out.append(ctx.finding("proportion.waterfall_unreconciled",
                               f"终点 {end_rid} 金额 {_dec(total)}，分项合计 {_dec(computed)}，对不上", refs=(end_rid,)))
    subtotals = {rid for _, rid, k in seq if k == "subtotal"}
    signs = _expected_signs(f, end_rid, subtotals)

    running = Decimal(0)
    levels: list[tuple[Rect, str, str, Decimal, Decimal]] = []
    bridges: list[str] = []
    for b, rid, kind in seq:
        if kind in ("start", "up", "down"):
            sign = signs.get(rid)
            if sign is None:
                out.append(ctx.finding("proportion.waterfall_order", f"{rid} 不是终点 {end_rid} 的分项，却画成了过桥柱",
                                       (b.id,), (rid,)))
                continue
            bridges.append(rid)
            v = f.amount(rid)
            delta = v if sign == "+" else -v
            expect = "start" if not levels else ("up" if delta > 0 else "down")
            if kind != expect:
                out.append(ctx.finding("proportion.waterfall_order", f"{rid} 应画成 {expect}，实为 {kind}", (b.id,), (rid,)))
            frm, to = running, running + delta
            running = to
        elif kind == "subtotal":
            v = f.amount(rid)
            if v != running:
                out.append(ctx.finding("proportion.waterfall_conservation",
                                       f"小计 {rid} 金额 {_dec(v)}，走势到此累计 {_dec(running)}，对不上", (b.id,), (rid,)))
            try:
                ok_s, t_s, c_s = f.reconcile(rid)
                if not ok_s:
                    out.append(ctx.finding("proportion.waterfall_unreconciled",
                                           f"小计 {rid} 金额 {_dec(t_s)}，分项合计 {_dec(c_s)}，对不上", (b.id,), (rid,)))
            except LV4Error:
                out.append(ctx.finding("proportion.waterfall_unreconciled", f"小计 {rid} 没有 components，无从对账",
                                       (b.id,), (rid,)))
            frm, to = Decimal(0), v
        else:
            if total != running:
                out.append(ctx.finding("proportion.waterfall_conservation",
                                       f"终点 {rid} 金额 {_dec(total)}，走势累计 {_dec(running)}，对不上", (b.id,), (rid,)))
            frm, to = Decimal(0), total
        levels.append((b, rid, kind, frm, to))
    missing = sorted(set(signs) - set(bridges))
    dup = sorted({r for r in bridges if bridges.count(r) > 1})
    if missing or dup:
        out.append(ctx.finding("proportion.waterfall_order",
                               f"终点 {end_rid} 的分项{'缺 ' + ', '.join(missing) if missing else ''}"
                               f"{'重复 ' + ', '.join(dup) if dup else ''}", refs=tuple(missing + dup)))
    if not levels:
        return out

    pairs = [(abs(to - frm), b.h) for b, _, _, frm, to in levels]
    out += ctx.check_linear(pairs, [b.id for b, *_ in levels], "proportion.waterfall_height", "瀑布柱高")
    den = sum(float(v) ** 2 for v, _ in pairs)
    k = sum(float(v) * h for v, h in pairs) / den if den else 0.0
    for b, rid, kind, frm, to in levels:
        top, bottom = y0 - k * float(max(frm, to)), y0 - k * float(min(frm, to))
        if abs(b.y - top) > TOL or abs(b.y + b.h - bottom) > TOL:
            out.append(ctx.finding("proportion.waterfall_level",
                                   f"柱 {b.id} 上下沿 {b.y:.2f}/{b.y + b.h:.2f}，按水平 {_dec(frm)}→{_dec(to)} 应为 "
                                   f"{top:.2f}/{bottom:.2f}", (b.id,), (rid,)))
    carries = [p for p in ctx.leaves if isinstance(p, Line) and p.data_get("wf-kind") == "carry"]
    for i in range(len(levels) - 1):
        left, right = levels[i][0], levels[i + 1][0]
        level = levels[i][4]
        y = y0 - k * float(level)
        hit = [c for c in carries
               if abs(min(c.x1, c.x2) - (left.x + left.w)) <= TOL and abs(max(c.x1, c.x2) - right.x) <= TOL]
        if not hit:
            out.append(ctx.finding("proportion.waterfall_carry", f"{left.id} 与 {right.id} 之间缺结转线", (left.id, right.id)))
            continue
        c = hit[0]
        if abs(c.y1 - y) > TOL or abs(c.y2 - y) > TOL:
            out.append(ctx.finding("proportion.waterfall_carry",
                                   f"结转线 {c.id} 高 {c.y1:.2f}，累计数 {_dec(level)} 应在 {y:.2f}", (c.id,)))
        declared = c.data_get("carry")
        if declared is None or Decimal(declared) != level:
            out.append(ctx.finding("proportion.waterfall_carry",
                                   f"结转线 {c.id} 标的累计数 {declared}，重算为 {_dec(level)}", (c.id,)))
    texts = list(ctx.texts)
    for b, rid, kind, frm, to in levels:
        ok_label = False
        for t in texts:
            if not any(parse_ref(r).id == rid and parse_ref(r).path[:2] == ("detail", "value") for r in t.refs):
                continue
            blk = ctx.block(t) or text_block(t, ctx.metrics)
            cx = blk.x + blk.w / 2
            near = (abs(blk.bottom - b.y) <= 2 * LABEL_GAP + 1) or (abs(blk.y - (b.y + b.h)) <= 2 * LABEL_GAP + 1)
            if b.x - TOL <= cx <= b.x + b.w + TOL and near:
                ok_label = True
                break
        if not ok_label:
            out.append(ctx.finding("proportion.waterfall_label", f"柱 {b.id} 旁边没有它自己的金额标注（{rid}）",
                                   (b.id,), (rid,)))
    return out
