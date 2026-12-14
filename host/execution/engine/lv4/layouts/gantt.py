"""甘特图（gantt，规则型）：期间（T）按起止日精确画成横条，事件（E）画成里程碑。

画法（参照 diagram-design 2.6.192 references/type-gantt.md，MIT，Copyright (c) 2025 Cathryn Lavery，经改写吸收，未复制代码）：
- 左栏每行写名称（<T>.label）、起止日（<T>.detail.start|date 至 <T>.detail.end|date）和非“文书支持”时的状态标注词；
  不另印日历刻度（刻度数字不在事实表里，不得由代码编造），日期一律写在左栏；
- 条长严格按天数：主体条覆盖“确定在期间内”的日子 [起点末日, 终点首日]，长 = 天数 × k；
- 起止只到月、只到年的：主体条两端各加一段区间须线，表示起点（终点）落在这一整月（整年）里的某一天；
  起点末日晚于终点首日时不画主体条，只画一段覆盖全部可能范围的须线；
- 起止未知的画成虚边：终点（起点）未知时，从已知部分画一条带箭头的开口线伸到时间轴尽头，开口线一律用“未知”的点线
  （记录本身是别的状态时，这条线不挂 refs、只在 data 记记录编号，检查器会给一条 status.unbacked 提醒），左栏写“日期未知”；
  记录本身是“未知”状态时整条按点线画（线型由事实状态决定，颜色不承载状态）；起止都未知的放进“日期未知的事项”区；
- 参照线（意图 as_of）：画在该日正中，上端写该日日期；as_of 只能引用事实表里精确到日、文书支持的日期字段
  （如 E019.detail.date、src:D012.doc_date）——日期文字同样只能来自事实表。

排版意图：
  {"schema": "lv4.intent/v0.1", "view_id": "client-01", "type": "gantt",
   "rows": ["T001", "T003", "T002"],   # 可省：行序，缺省按起点先后
   "group_by": "none",                  # 或 "case"（按 case_ref 分组，组头写案号）
   "as_of": "E019.detail.date",         # 可省：参照线
   "emphasis": [], "width": 1000, "label_width": 220}

比例检查：@register_proportion("gantt") 从事实表的起止日重算每一段（主体条、区间须线、开口线、里程碑、参照线）
该在的横向位置，核条长 = 天数 × k（并核全部主体条同一比例），核每条记录该有的段一段不少，容差 0.5px。
"""
from __future__ import annotations

import math
from typing import Any

from ..checks import Ctx, Finding, register_proportion
from ..errors import LV4Error, Overflow
from ..fill import chrome, chrome_slot, compose, fill_slot, reject_free_text
from ..measure import Metrics, default_metrics
from ..model import DateVal, Facts, View, parse_ref
from ..scene import Box, Diamond, Line, Path, Rect, Scene, path_d, translate
from . import _timebase as tb

TYPE = "gantt"
INTENT_KEYS = ("rows", "group_by", "as_of", "emphasis", "width", "label_width", "ticks")
BAR_H = 20.0
MS = 14.0           # 里程碑菱形边长
MS_RANGE_H = 10.0   # 只到月/年的里程碑：区间条高
CAP = 5.0           # 须线端头半高
BRACKET_H = 6.0     # 区间括号半高
BRACKET_HOOK = 4.0  # 区间括号折耳宽
OPEN_MIN = 28.0     # 开口线最短（px）
ROW_PAD = 8.0


def _bounds(facts: Facts, rid: str) -> tuple[str, tuple | None, tuple | None, tuple | None]:
    """返回 (kind, sb, eb, iv)：exact 日期在 sb/eb，区间日期（not_before/not_after）在 iv。"""
    r = facts.get(rid)
    if r.kind == "period":
        sb, eb = tb.anchor(facts, rid, "start"), tb.anchor(facts, rid, "end")
        if sb is None and eb is None:
            s_iv = tb.interval_anchor(facts, rid, "start")
            e_iv = tb.interval_anchor(facts, rid, "end")
            if s_iv and s_iv[0] == "after":
                return "period", None, None, s_iv
            if e_iv and e_iv[0] == "before":
                return "period", None, None, e_iv
            if s_iv and e_iv and s_iv[1] and e_iv[2]:
                return "period", None, None, ("between", s_iv[1], e_iv[2])
            if s_iv:
                return "period", None, None, s_iv
            if e_iv:
                return "period", None, None, e_iv
        return "period", sb, eb, None
    a = tb.anchor(facts, rid)
    if a is not None:
        return "event", a, a, None
    return "event", None, None, tb.interval_anchor(facts, rid)


def _date_displayable(facts: Facts, rid: str, field: str) -> bool:
    d = facts.date(rid, field)
    return bool(d is not None and (d.known or d.has_interval))


def _parse(intent: Any, facts: Facts, view: View) -> dict:
    where = view.view_id
    spec = tb.read_intent(intent, INTENT_KEYS, TYPE, view)
    out = {
        "rows": tb.rid_list(spec, "rows", where, facts=facts, within=view.record_ids, kinds=("period", "event")),
        "group_by": tb.choice(spec, "group_by", ("none", "case"), "none", where),
        "emphasis": tb.emphasis_set(spec, view, facts, where),
        "width": tb.number(spec, "width", 640, 2400, 1000, where),
        "label_width": tb.number(spec, "label_width", 120, 480, 220, where),
        "as_of": None,
        "ticks": tb.boolean(spec, "ticks", True, where),
    }
    if "as_of" in spec:
        out["as_of"] = _as_of(facts, view, spec["as_of"])
    return out


def _as_of(facts: Facts, view: View, ref: Any) -> tuple[str, int]:
    """参照线：必须引用事实表里精确到日的日期字段；引用的是记录时，该记录须可上图且为文书支持。"""
    where = view.view_id
    if not isinstance(ref, str):
        raise tb.IntentError(f"{where}：as_of 必须是日期字段的引用（如 E019.detail.date）")
    try:
        p = parse_ref(ref)
    except LV4Error as exc:
        raise tb.IntentError(f"{where}：as_of={ref!r} 不是引用（{exc.message}）") from None
    if p.fmt is not None or not p.path:
        raise tb.IntentError(f"{where}：as_of={ref} 要写到日期字段本身（如 E019.detail.date），不带格式化器")
    try:
        d = DateVal.from_obj(facts.resolve(p))
    except (LV4Error, ValueError, TypeError) as exc:
        raise tb.IntentError(f"{where}：as_of={ref} 不是事实表里的日期字段（{exc}）") from None
    if d is None or not d.known or d.precision != "day":
        raise tb.IntentError(f"{where}：as_of={ref} 的日期未知或不到日，画不了参照线")
    facts.text(ref + "|date")  # 参照线上端的日期文字也只能从这里取
    if p.kind == "record":
        tb.usable_record(facts, view, p.id, "参照线引用的记录")
        if facts.status(p.id) != "confirmed":
            raise tb.IntentError(f"{where}：参照线引用的 {p.id} 不是文书支持的事实（{facts.status(p.id)}），不能作参照")
    return ref, d.ordinal_bounds()[0]


# ---------------------------------------------------------------------------
# 条的各段（排版用；比例检查另有一套独立的算式 _expect_all）
# ---------------------------------------------------------------------------

def _bar_parts(kind: str, sb, eb, sc: tb.DayScale, iv=None) -> list[tuple[str, float, float, int | None]]:
    """[(段名, 左 x, 右 x, 主体条天数)]。"""
    X = sc.x
    if iv is not None and sb is None and eb is None:
        ikind, nb, na = iv
        if ikind == "after":
            return [("interval-after", X(nb[0]), sc.x_end, None)]
        if ikind == "before":
            return [("interval-before", sc.x0, X(na[1] + 1), None)]
        return [("interval-between", X(nb[0]), X(na[1] + 1), None)]
    if kind == "event":
        if sb[0] == sb[1]:
            c = X(sb[0] + 0.5)
            return [("milestone", c, c, None)]
        return [("milestone-range", X(sb[0]), X(sb[1] + 1), None)]
    out: list = []
    if sb and eb:
        if sb[1] <= eb[0]:
            if sb[0] < sb[1]:
                out.append(("start-range", X(sb[0]), X(sb[1]), None))
            out.append(("core", X(sb[1]), X(eb[0] + 1), eb[0] - sb[1] + 1))
            if eb[0] < eb[1]:
                out.append(("end-range", X(eb[0] + 1), X(eb[1] + 1), None))
        else:
            out.append(("range", X(sb[0]), X(eb[1] + 1), None))
    elif sb:
        if sb[0] == sb[1]:
            out.append(("core", X(sb[0]), X(sb[0] + 1), 1))
            frm = X(sb[0] + 1)
        else:
            out.append(("start-range", X(sb[0]), X(sb[1] + 1), None))
            frm = X(sb[1] + 1)
        out.append(("open-end", frm, sc.x_end, None))
    else:
        if eb[0] == eb[1]:
            out.append(("core", X(eb[0]), X(eb[0] + 1), 1))
        else:
            out.append(("end-range", X(eb[0]), X(eb[1] + 1), None))
        out.insert(0, ("open-start", sc.x0, X(eb[0]), None))
    return out


def _part_prims(facts: Facts, rid: str, parts: list, cy: float, role: str, emphasis: bool, *,
                style=None, m: Metrics | None = None) -> list:
    st = facts.status(rid)
    out = []
    for name, x0, x1, days in parts:
        data = (("gantt-part", name), ("gantt-record", rid))
        if name == "core":
            out.append(Rect(id=f"bar-{rid}", role=role, status=st, refs=(rid,), x=x0, y=cy - BAR_H / 2, w=x1 - x0,
                            h=BAR_H, rx=3, emphasis=emphasis, data=data + (("days", str(days)),)))
        elif name in ("start-range", "end-range", "range"):
            d = path_d([("M", (x0, cy - CAP)), ("L", (x0, cy + CAP)), ("M", (x0, cy)), ("L", (x1, cy)),
                        ("M", (x1, cy - CAP)), ("L", (x1, cy + CAP))])
            out.append(Path(id=f"{name}-{rid}", role=role, status=st, refs=(rid,), d=d, emphasis=emphasis, data=data))
        elif name in ("interval-after", "interval-before", "interval-between"):
            hk = min(BRACKET_HOOK, max(1.5, (x1 - x0) / 4))
            if name == "interval-after":
                d = path_d([("M", (x0 + hk, cy - BRACKET_H)), ("L", (x0, cy - BRACKET_H)),
                            ("L", (x0, cy + BRACKET_H)), ("L", (x0 + hk, cy + BRACKET_H)),
                            ("M", (x0, cy)), ("L", (x1, cy))])
            elif name == "interval-before":
                d = path_d([("M", (x0, cy)), ("L", (x1, cy)),
                            ("M", (x1 - hk, cy - BRACKET_H)), ("L", (x1, cy - BRACKET_H)),
                            ("L", (x1, cy + BRACKET_H)), ("L", (x1 - hk, cy + BRACKET_H))])
            else:
                d = path_d([("M", (x0 + hk, cy - BRACKET_H)), ("L", (x0, cy - BRACKET_H)),
                            ("L", (x0, cy + BRACKET_H)), ("L", (x0 + hk, cy + BRACKET_H)),
                            ("M", (x0, cy)), ("L", (x1, cy)),
                            ("M", (x1 - hk, cy - BRACKET_H)), ("L", (x1, cy - BRACKET_H)),
                            ("L", (x1, cy + BRACKET_H)), ("L", (x1 - hk, cy + BRACKET_H))])
            out.append(Path(id=f"{name}-{rid}", role=role, status=st, refs=(rid,), d=d,
                            arrow_end=(name == "interval-after"), arrow_start=(name == "interval-before"),
                            semantic="pointer" if name != "interval-between" else None,
                            emphasis=emphasis, data=data))
            if style is not None and m is not None and name in ("interval-after", "interval-before"):
                ckey = "date.after" if name == "interval-after" else "date.before"
                tsize, lh = style.size("tick"), style.line_height
                tw = m.width(chrome(ckey), tsize)
                th = lh * tsize
                tx = (x1 + 4.0) if name == "interval-after" else (x0 - tw - 4.0)
                out.append(chrome_slot(ckey, Box(tx, cy - th / 2, tw, th), tsize, 400, "start", 1, m,
                                       id=f"ivlab-{rid}", role="tick", line_height=lh, about=(rid,),
                                       min_size=style.min_size))
        elif name in ("open-end", "open-start"):
            # 起止未知的一端画成虚边：开口线一律用“未知”的点线。记录本身是“未知”时照常关联记录；
            # 记录是别的状态时（线型须与主记录一致）不挂 refs，只在 data 里记下记录编号，整组仍按记录显隐。
            refs = (rid,) if st == "unknown" else ()
            out.append(Line(id=f"{name}-{rid}", role=role, status="unknown", refs=refs, x1=x0, y1=cy, x2=x1, y2=cy,
                            arrow_end=name == "open-end", arrow_start=name == "open-start", semantic="pointer",
                            emphasis=emphasis, data=data))
        elif name == "milestone":
            out.append(Diamond(id=f"ms-{rid}", role=role, status=st, refs=(rid,), cx=x0, cy=cy, w=MS, h=MS,
                               emphasis=emphasis, data=data))
        else:  # milestone-range
            out.append(Rect(id=f"ms-{rid}", role=role, status=st, refs=(rid,), x=x0, y=cy - MS_RANGE_H / 2,
                            w=x1 - x0, h=MS_RANGE_H, rx=MS_RANGE_H / 2, emphasis=emphasis, data=data))
    return out


# ---------------------------------------------------------------------------
# 左栏文字
# ---------------------------------------------------------------------------

def _label_column(facts: Facts, rid: str, kind: str, sb, eb, x: float, y: float, width: float, style,
                  m: Metrics, *, emphasized: bool = False) -> tuple[list, float]:
    """名称 + 起止日 + 状态标注词，自上而下。返回 (文字, 高)。"""
    lh = style.line_height
    tsize = style.size("tick")
    texts: list = []
    cy = y

    def put(pieces, what):
        nonlocal cy
        st = tb.fit_stack(facts, pieces, m, lh, min_w=width, max_w=width, what=what)
        texts.extend(tb.place_stack(facts, st, x, cy, style, m, owner=rid))
        cy += st.height + tb.PIECE_GAP

    put([tb.ref_piece(tb.label_ref(facts, rid), size=style.size("node"), name="lab",
                      weight=600 if emphasized else 400, max_lines=3)],
        f"{rid} 的名称")
    if kind == "event":
        put([tb.ref_piece(f"{rid}.detail.date|date", size=tsize, name="date", role="tick", max_lines=1)],
            f"{rid} 的日期")
    elif _date_displayable(facts, rid, "start") and _date_displayable(facts, rid, "end"):
        put([tb.ref_piece((f"{rid}.detail.start|date", f"{rid}.detail.end|date"), joiner="sep.to", size=tsize,
                          name="date", role="tick", max_lines=2)], f"{rid} 的起止日")
    else:
        s_ok = _date_displayable(facts, rid, "start")
        e_ok = _date_displayable(facts, rid, "end")
        parts = [("ref", f"{rid}.detail.start|date") if s_ok else ("chrome", "date.unknown"), ("chrome", "sep.to"),
                 ("ref", f"{rid}.detail.end|date") if e_ok else ("chrome", "date.unknown")]
        contents = [facts.text(v) if k == "ref" else chrome(v) for k, v in parts]
        ws = [m.width(c, tsize) for c in contents]
        # 起点独占一行，“至”与终点同一行：并排的只有汉字片段，保守字宽与实排相差很小，不会留出大空隙
        if ws[0] <= width + tb.EPS and ws[1] + ws[2] <= width + tb.EPS:
            lines = [[0], [1, 2]]
        else:
            raise Overflow(f"{rid} 的起止日在 {width:.0f}px 宽的左栏里放不下", text="".join(contents), width=width,
                           size=tsize)
        line_h = lh * tsize
        for li, idxs in enumerate(lines):
            cx = x
            for k in idxs:
                box = Box(cx, cy + li * line_h, ws[k], line_h)
                kind_k, val = parts[k]
                tid = f"d{k + 1}-{rid}"
                if kind_k == "ref":
                    t = fill_slot(facts, val, box, tsize, 400, "start", 1, m, id=tid, role="tick", line_height=lh,
                                  valign="top", min_size=style.min_size)
                else:
                    t = chrome_slot(val, box, tsize, 400, "start", 1, m, id=tid, role="tick", line_height=lh,
                                    valign="top", about=(rid,), min_size=style.min_size)
                texts.append(t)
                cx += ws[k]
        cy += len(lines) * line_h + tb.PIECE_GAP
    tag = tb.tag_piece(facts, rid, style)
    if tag is not None:
        put([tag], f"{rid} 的状态标注")
    return texts, cy - tb.PIECE_GAP - y


# ---------------------------------------------------------------------------
# 排版
# ---------------------------------------------------------------------------

def _scale(rows: list, info: dict, as_of, ax0: float, ax1: float) -> tb.DayScale:
    """时间轴覆盖全部已知日子（含参照线与区间界限）两端各留 2%；有开口线时再往外延，保证开口线不短于 OPEN_MIN。"""
    days: list = []
    for rid in rows:
        _, sb, eb, iv = info[rid]
        for b in (sb, eb):
            if b:
                days += [b[0], b[1] + 1]
        if iv is not None:
            for b in (iv[1], iv[2]):
                if b:
                    days += [b[0], b[1] + 1]
    if as_of is not None:
        days += [as_of[1], as_of[1] + 1]
    t_lo, t_hi = min(days), max(days)
    pd = tb.pad_days(t_hi - t_lo)
    t0, t1 = t_lo - pd, t_hi + pd
    sc = tb.DayScale.build(t0, t1, ax0, ax1)
    for _ in range(8):
        right = left = 0.0
        for rid in rows:
            kind, sb, eb, iv = info[rid]
            if iv is not None and sb is None and eb is None:
                if iv[0] == "after":
                    right = max(right, OPEN_MIN - (sc.x_end - sc.x(iv[1][0])))
                elif iv[0] == "before":
                    left = max(left, OPEN_MIN - (sc.x(iv[2][1] + 1) - sc.x0))
                continue
            if kind != "period":
                continue
            if sb and not eb:
                right = max(right, OPEN_MIN - (sc.x_end - sc.x(sb[1] + 1)))
            if eb and not sb:
                left = max(left, OPEN_MIN - (sc.x(eb[0]) - sc.x0))
        if right <= 0 and left <= 0:
            return sc
        t1 += math.ceil(right / sc.k) + 1 if right > 0 else 0
        t0 -= math.ceil(left / sc.k) + 1 if left > 0 else 0
        sc = tb.DayScale.build(t0, t1, ax0, ax1)
    raise Overflow(f"开口线在 {ax1 - ax0:.0f}px 宽的时间轴上留不出 {OPEN_MIN:g}px（请加宽画布）", width=ax1 - ax0)


def layout(facts: Facts, view: View, intent: Any, style, metrics: Metrics | None = None) -> Scene:
    """甘特图排版。返回未收尾的场景（标题、图例由 legend.finalize 统一加）。放不下抛 Overflow，意图不合格抛 IntentError。"""
    m = metrics or default_metrics()
    tb.require_view(view, TYPE)
    tb.check_external_privacy(facts, view, view.record_ids)
    external = tb.is_external(view)
    reject_free_text(intent if intent is not None else {}, facts)
    spec = _parse(intent, facts, view)
    where = view.view_id
    order = {rid: i for i, rid in enumerate(view.record_ids)}
    rows_all = [r for r in view.record_ids if facts.get(r).kind in ("period", "event")]
    if not rows_all:
        raise tb.IntentError(f"{where}：甘特图没有期间（T）或事件（E）记录可画")
    info = {rid: _bounds(facts, rid) for rid in rows_all}
    drawable = [r for r in rows_all
                if not (external and facts.is_confidential(r)) and (info[r][1] or info[r][2] or info[r][3])]
    unknown = [r for r in rows_all if r not in drawable]
    if not drawable:
        raise tb.IntentError(f"{where}：没有起止日期已知的期间或事件，甘特图无从排")

    def default_key(r):
        _, sb, eb, iv = info[r]
        if sb or eb:
            return ((sb or eb)[0], (eb or sb)[1], order[r])
        b = iv[1] or iv[2]
        return (b[0], b[1], order[r])

    explicit = [r for r in spec["rows"] if r in drawable]
    ordered = explicit + sorted((r for r in drawable if r not in explicit), key=default_key)
    if spec["group_by"] == "case":
        groups: dict = {}
        for r in ordered:
            groups.setdefault(facts.get(r).get("case_ref"), []).append(r)
        group_list = list(groups.items())
        for k, _ in group_list:
            if k is not None:
                tb.usable_record(facts, view, k, "分组记录")
    else:
        group_list = [(None, ordered)]
    used = set(rows_all) | {k for k, _ in group_list if k}
    leftover = [r for r in view.record_ids if r not in used]
    if leftover:
        raise tb.IntentError(f"{where}：甘特图只画期间（T）和事件（E）；这些记录没有用处：{leftover}")

    width = spec["width"]
    margin, pad, gap = style.spacing("margin"), style.spacing("pad"), style.spacing("gap")
    lh = style.line_height
    tsize = style.size("tick")
    has_after = any(info[r][3] is not None and info[r][3][0] == "after" for r in drawable)
    has_before = any(info[r][3] is not None and info[r][3][0] == "before" for r in drawable)
    right_extra = (m.width(chrome("date.after"), tsize) + 6.0) if has_after else 0.0
    left_extra = (m.width(chrome("date.before"), tsize) + 6.0) if has_before else 0.0
    b0, b1 = margin, width - margin
    col_x, col_w = b0 + pad, spec["label_width"] - 2 * pad
    ax0, ax1 = b0 + spec["label_width"] + gap + left_extra, b1 - pad - 4 - right_extra
    if ax1 - ax0 < 120:
        raise Overflow(f"画布 {width:g}px 减去左栏后，时间轴只剩 {ax1 - ax0:.0f}px（请加宽画布或收窄左栏）", width=ax1 - ax0)
    sc = _scale(drawable, info, spec["as_of"], ax0, ax1)
    prims: list = []
    y = margin
    as_labels: list = []
    if spec["as_of"] is not None:
        ref, day = spec["as_of"]
        xa = sc.x(day + 0.5)
        pre_txt = chrome("date.as_of")
        pre_w = m.width(pre_txt, tsize)
        date_txt = compose(facts, (ref + "|date",))
        date_w = m.width(date_txt, tsize)
        tot_w = pre_w + date_w
        bx = tb.clamp(xa - tot_w / 2, ax0 - gap, b1 - tot_w)
        as_labels.append(chrome_slot("date.as_of", Box(bx, y, pre_w, lh * tsize), tsize, 400, "start", 1, m,
                                     id="asof.prefix", role="axis", line_height=lh, valign="top",
                                     min_size=style.min_size))
        as_labels.append(fill_slot(facts, ref + "|date", Box(bx + pre_w, y, date_w, lh * tsize), tsize, 400,
                                   "start", 1, m, id="asof.label", role="axis", line_height=lh, valign="top",
                                   min_size=style.min_size))
        y += lh * tsize + 4
    tick_prims: list = []
    if spec["ticks"]:
        fact_days: list[int] = []
        for rid in drawable:
            _, sb, eb, iv = info[rid]
            for b in (sb, eb):
                if b:
                    fact_days += [b[0], b[1]]
            if iv is not None:
                for b in (iv[1], iv[2]):
                    if b:
                        fact_days += [b[0], b[1]]
        if spec["as_of"] is not None:
            fact_days.append(spec["as_of"][1])
        y_axis = y + lh * style.size("tick") + tb.TICK_MARK_LEN
        tick_prims, _ = tb.axis_ticks(min(fact_days), max(fact_days), sc, ax0 - gap, b1, y_axis, style, m,
                                      above=True, prefix="tick", draw_axis=False)
    else:
        y_axis = y
    y = y_axis + 6
    rows_top = y
    lane_i = 0
    for gkey, rids in group_list:
        if gkey is not None:
            hs = tb.fit_stack(facts, [tb.ref_piece(f"{gkey}.label", size=style.size("node"), name="grplab", weight=400,
                                                   role="lane_label", max_lines=2)],
                              m, lh, min_w=b1 - b0 - 2 * pad, max_w=b1 - b0 - 2 * pad, what=f"分组 {gkey} 的标题")
            hh = hs.height + 2 * 6
            prims.append(Rect(id=f"grp-{gkey}", role="lane", layer="background", x=b0, y=y, w=b1 - b0, h=hh,
                              fill="paper", refs=(gkey,), status=facts.status(gkey)))
            prims += tb.place_stack(facts, hs, b0 + pad, y + 6, style, m, owner=gkey)
            y += hh
        for rid in rids:
            kind, sb, eb, iv = info[rid]
            emph = rid in spec["emphasis"]
            texts, th = _label_column(facts, rid, kind, sb, eb, col_x, 0.0, col_w, style, m, emphasized=emph)
            row_h = max(th, BAR_H) + 2 * ROW_PAD
            prims.append(Rect(id=f"lane-{rid}", role="lane", layer="background", x=b0, y=y, w=b1 - b0, h=row_h,
                              fill="role" if lane_i % 2 == 0 else "paper"))
            lane_i += 1

            texts = [translate(t, 0, y + ROW_PAD) for t in texts]
            cy = y + row_h / 2
            parts = _part_prims(facts, rid, _bar_parts(kind, sb, eb, sc, iv), cy, facts.role_key(rid), emph,
                                style=style, m=m)
            prims.append(tb.record_group(facts, rid, facts.role_key(rid), (*parts, *texts), gid=f"row-{rid}"))
            y += row_h
    rows_bottom = y
    prims.append(Line(id="axis", role="axis", layer="background", x1=sc.x0, y1=y_axis, x2=sc.x_end, y2=y_axis))
    prims.extend(tick_prims)
    if spec["as_of"] is not None:
        ref, day = spec["as_of"]
        xa = sc.x(day + 0.5)
        prims.append(Line(id="asof", role="axis", layer="background", x1=xa, y1=y_axis, x2=xa, y2=rows_bottom,
                          data=(("gantt-part", "as-of"), ("date-ref", ref))))
        prims.extend(as_labels)
    off_axis_meta = ()
    if unknown:
        zone, y, off_axis_meta = tb.off_axis_zone(facts, style, m, unknown, top=y + gap, x0=b0, x1=b1,
                                  role_of=lambda r: facts.role_key(r), emphasis=spec["emphasis"],
                                  label_field="label", min_card_w=min(200.0, b1 - b0), external=external)
        prims += zone
    return Scene(view.view_id, TYPE, width, y + margin, tuple(prims), (), sc.meta() + off_axis_meta)


# ---------------------------------------------------------------------------
# 比例检查（独立重算，不复用排版里的 _bar_parts）
# ---------------------------------------------------------------------------

def _expect_all(kind: str, sb, eb, sc: tb.DayScale, iv=None) -> dict:
    """按事实表的起止日（及其精度或区间界限）重算每条记录该有哪些段、各段的 [左, 右]。"""
    X = sc.x
    if iv is not None and sb is None and eb is None:
        ikind, nb, na = iv
        if ikind == "after":
            return {"interval-after": (X(nb[0]), sc.x_end)}
        if ikind == "before":
            return {"interval-before": (sc.x0, X(na[1] + 1))}
        return {"interval-between": (X(nb[0]), X(na[1] + 1))}
    if kind == "event":
        if sb is None:
            return {}
        if sb[0] == sb[1]:
            return {"milestone": (X(sb[0] + 0.5), X(sb[0] + 0.5))}
        return {"milestone-range": (X(sb[0]), X(sb[1] + 1))}
    out: dict = {}
    if sb and eb:
        if sb[1] > eb[0]:
            return {"range": (X(sb[0]), X(eb[1] + 1))}
        out["core"] = (X(sb[1]), X(eb[0] + 1))
        if sb[0] < sb[1]:
            out["start-range"] = (X(sb[0]), X(sb[1]))
        if eb[0] < eb[1]:
            out["end-range"] = (X(eb[0] + 1), X(eb[1] + 1))
    elif sb:
        if sb[0] == sb[1]:
            out["core"] = (X(sb[0]), X(sb[0] + 1))
        else:
            out["start-range"] = (X(sb[0]), X(sb[1] + 1))
        out["open-end"] = (X(sb[1] + 1), sc.x_end)
    elif eb:
        if eb[0] == eb[1]:
            out["core"] = (X(eb[0]), X(eb[0] + 1))
        else:
            out["end-range"] = (X(eb[0]), X(eb[1] + 1))
        out["open-start"] = (sc.x0, X(eb[0]))
    return out


def _core_days(sb, eb) -> int:
    if sb and eb:
        return eb[0] - sb[1] + 1
    return 1


def _xspan(p) -> tuple[float, float]:
    if isinstance(p, Rect):
        return p.x, p.x + p.w
    if isinstance(p, Diamond):
        return p.cx, p.cx
    if isinstance(p, Line):
        return min(p.x1, p.x2), max(p.x1, p.x2)
    xs = [q[0] for q in p.points()]
    return min(xs), max(xs)


@register_proportion(TYPE)
def check_proportion(ctx: Ctx) -> list[Finding]:
    facts, scene = ctx.facts, ctx.scene
    sc = tb.DayScale.from_meta(scene)
    if sc is None or sc.k <= 0:
        return [ctx.finding("proportion.gantt_meta", "甘特图缺少刻度参数（time_t0/t1/x0/k）")]
    out: list[Finding] = []
    found: dict = {}
    cores: list = []
    for p in ctx.leaves:
        part = p.data_get("gantt-part")
        if part is None:
            continue
        if part == "as-of":
            ref = p.data_get("date-ref")
            try:
                d = DateVal.from_obj(facts.resolve(ref))
            except (LV4Error, ValueError, TypeError):
                d = None
            if d is None or not d.known or not isinstance(p, Line):
                out.append(ctx.finding("proportion.gantt_as_of", f"参照线 {p.id} 的日期 {ref} 取不到", (p.id,)))
                continue
            exp = sc.x(d.ordinal_bounds()[0] + 0.5)
            if abs(p.x1 - exp) > tb.TOL or abs(p.x2 - exp) > tb.TOL:
                out.append(ctx.finding("proportion.gantt_as_of", f"参照线 {p.id} 在 x={p.x1:.2f}，按日期应在 {exp:.2f}",
                                       (p.id,)))
            continue
        rid = ctx.primary(p) or p.data_get("gantt-record")
        if rid is None or rid not in facts:
            out.append(ctx.finding("proportion.gantt_part", f"{p.id} 标了甘特段 {part}，却没有关联记录", (p.id,)))
            continue
        kind, sb, eb, iv = _bounds(facts, rid)
        found.setdefault(rid, set()).add(part)
        exp = _expect_all(kind, sb, eb, sc, iv).get(part)
        if exp is None:
            out.append(ctx.finding("proportion.gantt_part", f"{rid} 不该有 {part} 段（与起止日期及其精度不符）", (p.id,),
                                   (rid,)))
            continue
        got = _xspan(p)
        if abs(got[0] - exp[0]) > tb.TOL or abs(got[1] - exp[1]) > tb.TOL:
            out.append(ctx.finding("proportion.gantt_position",
                                   f"{p.id}（{rid}）横跨 {got[0]:.2f}～{got[1]:.2f}，按日期应为 {exp[0]:.2f}～{exp[1]:.2f}",
                                   (p.id,), (rid,)))
        if part == "core":
            days = _core_days(sb, eb)
            if abs((got[1] - got[0]) - days * sc.k) > tb.TOL:
                out.append(ctx.finding("proportion.gantt_length",
                                       f"{p.id} 长 {got[1] - got[0]:.2f}px，{days} 天按比例应为 {days * sc.k:.2f}px",
                                       (p.id,), (rid,)))
            cores.append((days, got[1] - got[0], p.id))
    for rid, parts in sorted(found.items()):
        kind, sb, eb, iv = _bounds(facts, rid)
        missing = sorted(set(_expect_all(kind, sb, eb, sc, iv)) - parts)
        if missing:
            out.append(ctx.finding("proportion.gantt_part", f"{rid} 少画了 {missing}", refs=(rid,)))
    if len(cores) >= 2:
        out += ctx.check_linear([(d, w) for d, w, _ in cores], [i for _, _, i in cores], "proportion.gantt_length",
                                "甘特条长（按天数）", tol=tb.TOL)
    out += tb.check_axis_ticks(ctx, sc)
    return out
