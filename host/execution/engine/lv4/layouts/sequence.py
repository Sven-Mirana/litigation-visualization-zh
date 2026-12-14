"""时序图（sequence，规则型）：参与方为列（生命线），往来事件按日期先后自上而下为行。

适用：法院、申请执行人、被执行人、公安、检察院之间的移送、通知、立案、起诉等往来文书。
画法（参照 diagram-design 2.6.192 references/type-sequence.md，MIT，Copyright (c) 2025 Cathryn Lavery，经改写吸收，未复制代码）：
- 参与方（P 记录）一列一个，顶上是主体框（颜色按主体角色），往下是生命线；
- 每个日期已知的事件一行，行序严格按日期先后（同日按选图清单顺序或意图 order），行距等距——时序图只表达先后，不按比例；
- 实施主体（actor）与对象（target）都是参与方：从 actor 生命线画箭头到 target 生命线（语义 message），
  事件名写在箭头上方、靠发出方一侧，下面写往来文书名（src:<文书>.title），非“文书支持”时再写状态标注词；
  二者相同画自返回环；只有一方是参与方：在该方生命线上画注记框；
- 左侧日期栏写该行日期（<E>.detail.date|date），自上而下即先后；
- 日期未知的事件不排进时序（不画箭头），放在下方“日期未知的事项（不排先后）”区；
- 箭头颜色按发出方的角色，线型按事件的事实状态（文字＋线型双重标注），永不向上指（不画逆时序）。

排版意图：
  {"schema": "lv4.intent/v0.1", "view_id": "judge-03", "type": "sequence",
   "participants": ["P004", "P005", "P006", "P002"],   # 可省：列序，缺省按选图清单里主体的顺序
   "order": ["E014", "E015"],                         # 可省：只用来定同日事件的先后，不得与日期矛盾
   "show_doc": true, "emphasis": [], "label_field": "label", "color_by": "actor", "width": 1000}

比例检查：@register_proportion("sequence") 从事实表重算每个箭头该从哪条生命线到哪条（actor → target，
端点 x 与主体框中心相差不超过 0.5px，箭头水平），注记框是否在该在的生命线上，行序是否与日期先后一致（早的不得在晚的下面）。
"""
from __future__ import annotations

import math
from typing import Any

from ..checks import Ctx, Finding, register_proportion
from ..errors import Overflow
from ..fill import fill_slot, reject_free_text
from ..measure import Metrics, default_metrics
from ..model import Facts, View
from ..scene import Box, Line, Polyline, Rect, Scene, text_block
from . import _timebase as tb

TYPE = "sequence"
INTENT_KEYS = ("participants", "order", "show_doc", "emphasis", "label_field", "color_by", "width")
LOOP_W = 28.0
LOOP_H = 18.0
ARROW_GAP = 6.0     # 文字块下沿到箭头
ROW_GAP = 16.0      # 箭头到下一行
COL_TARGET = 210.0  # 缺省列宽


def _parse(intent: Any, facts: Facts, view: View) -> dict:
    where = view.view_id
    spec = tb.read_intent(intent, INTENT_KEYS, TYPE, view)
    return {
        "participants": tb.rid_list(spec, "participants", where, facts=facts, kinds=("party",)),
        "order": tb.rid_list(spec, "order", where, facts=facts, within=view.record_ids, kinds=("event",)),
        "show_doc": tb.boolean(spec, "show_doc", True, where),
        "emphasis": tb.emphasis_set(spec, view, facts, where),
        "label_field": tb.choice(spec, "label_field", ("label", "short_label"), "label", where),
        "color_by": tb.choice(spec, "color_by", ("actor", "kind"), "actor", where),
        "width": None if spec.get("width") is None else tb.number(spec, "width", 640, 2400, 1000, where),
    }


def _classify(facts: Facts, view: View, spec: dict, *, external: bool = False) -> tuple[list, list, list]:
    """参与方、行（(记录, 形态, 发出方, 接收方)）、日期未知的事件。"""
    where = view.view_id
    in_view_parties = [r for r in view.record_ids if facts.get(r).kind == "party"]
    participants = list(spec["participants"]) or in_view_parties
    if not participants:
        raise tb.IntentError(f"{where}：时序图没有参与方（P 记录）")
    missing = [p for p in in_view_parties if p not in participants]
    if missing:
        raise tb.IntentError(f"{where}：选图清单里的主体 {missing} 没有排进 participants（会画不到图上）")
    for p in participants:
        tb.usable_record(facts, view, p, "参与方")
    others = [r for r in view.record_ids if facts.get(r).kind not in ("party", "event")]
    if others:
        raise tb.IntentError(f"{where}：时序图只画主体（P）和事件（E）；这些记录没有用处：{others}")
    events = [r for r in view.record_ids if facts.get(r).kind == "event"]
    order = {rid: i for i, rid in enumerate(view.record_ids)}
    rank = {rid: i for i, rid in enumerate(spec["order"])}
    anchors = {r: (None if external and facts.is_confidential(r) else tb.anchor(facts, r)) for r in events}
    rows, unknown, problems = [], [], []
    for rid in events:
        if anchors[rid] is None:
            unknown.append(rid)
            continue
        d = facts.get(rid).detail
        actor, target = d.get("actor"), d.get("target")
        a_in, t_in = actor in participants, target in participants
        if a_in and t_in and actor != target:
            rows.append((rid, "message", actor, target))
        elif a_in and actor == target:
            rows.append((rid, "self", actor, actor))
        elif a_in or t_in:
            who = actor if a_in else target
            rows.append((rid, "note", who, who))
        else:
            problems.append(f"{rid} 的实施主体 {actor} 和对象 {target} 都不在参与方里")
    if problems:
        raise tb.IntentError(f"{where}：有事件放不进任何生命线", problems)
    rows.sort(key=lambda t: (anchors[t[0]], rank.get(t[0], len(rank)), order[t[0]]))
    ranked = [r for r in spec["order"] if anchors.get(r)]
    for a, b in zip(ranked, ranked[1:]):
        if anchors[a][0] > anchors[b][1]:
            raise tb.IntentError(f"{where}：order 里 {a} 排在 {b} 前，但 {a} 的日期晚于 {b}")
    return participants, rows, unknown


# ---------------------------------------------------------------------------
# 排版
# ---------------------------------------------------------------------------

def _subtract(lo: float, hi: float, holes: list) -> list[tuple[float, float]]:
    """[lo, hi] 去掉若干区间后剩下的段（生命线在文字块处断开，免得线从字中间穿过）。"""
    out, cur = [], lo
    for a, b in sorted(holes):
        if b <= cur or a >= hi:
            continue
        if a > cur + 1:
            out.append((cur, a))
        cur = max(cur, b)
    if hi > cur + 1:
        out.append((cur, hi))
    return out


def layout(facts: Facts, view: View, intent: Any, style, metrics: Metrics | None = None) -> Scene:
    """时序图排版。返回未收尾的场景（标题、图例由 legend.finalize 统一加）。放不下抛 Overflow，意图不合格抛 IntentError。"""
    m = metrics or default_metrics()
    tb.require_view(view, TYPE)
    tb.check_external_privacy(facts, view, view.record_ids)
    external = tb.is_external(view)
    reject_free_text(intent if intent is not None else {}, facts)
    spec = _parse(intent, facts, view)
    where = view.view_id
    participants, rows, unknown = _classify(facts, view, spec, external=external)
    if not rows and not unknown:
        raise tb.IntentError(f"{where}：时序图没有事件（E）记录可画")
    n = len(participants)
    margin, pad = style.spacing("margin"), style.spacing("pad")
    lh = style.line_height
    tsize = style.size("tick")
    date_w = max((m.width(facts.text(f"{r[0]}.detail.date|date"), tsize) for r in rows), default=0.0)
    gutter = max(96.0, date_w + 2 * pad)
    width = spec["width"] or float(math.ceil(tb.clamp(2 * margin + gutter + n * COL_TARGET, 720.0, 1400.0)))
    b0, b1 = margin, width - margin
    xl = b0 + gutter
    col_w = (b1 - xl) / n
    if col_w < 120:
        raise Overflow(f"{where}：{n} 个参与方在 {width:g}px 宽内每列只有 {col_w:.0f}px（请加宽画布或减少参与方）",
                       width=col_w)
    xs = {p: xl + (j + 0.5) * col_w for j, p in enumerate(participants)}
    top = margin

    # 参与方：主体框（同高）+ 名称 + 非“文书支持”时的标注词
    heads = {}
    for p in participants:
        pieces = [tb.ref_piece(tb.label_ref(facts, p, spec["label_field"]), size=style.size("node"), name="hdlab",
                               weight=600 if p in spec["emphasis"] else 400, max_lines=2),
                  tb.tag_piece(facts, p, style)]
        hmax = col_w - 2 * pad - 2 * tb.CARD_PAD_X
        hmin = min(max(80.0, tb.natural_width(facts, pieces, m)), hmax)  # 放得下就排成一行
        heads[p] = tb.fit_stack(facts, pieces, m, lh, min_w=hmin, max_w=hmax, what=f"参与方 {p} 的名称")
    head_h = max(tb.card_size(s)[1] for s in heads.values())

    y = top + head_h + 20
    holes: dict = {p: [] for p in participants}
    groups = []
    for rid, form, a, t in rows:
        emph = rid in spec["emphasis"]
        role = tb.event_role(facts, rid, spec["color_by"])
        st = facts.status(rid)
        pieces = [tb.ref_piece(tb.label_ref(facts, rid, spec["label_field"]), size=style.size("label"), name="lab",
                               weight=600 if emph else 400, max_lines=4)]
        doc = facts.get(rid).detail.get("doc_ref")
        if spec["show_doc"] and doc:
            pieces.append(tb.ref_piece(f"src:{doc}.title", size=style.size("small"), name="doc", role="subtitle",
                                       about=(rid,), max_lines=3))
        pieces.append(tb.tag_piece(facts, rid, style))
        if form == "note":
            xa = xs[a]
            nw = col_w - 2 * pad
            stack = tb.fit_stack(facts, pieces, m, lh, min_w=min(nw, 160.0) - 2 * tb.CARD_PAD_X,
                                 max_w=nw - 2 * tb.CARD_PAD_X, what=f"{rid} 的注记")
            w, h = tb.card_size(stack)
            shape, texts = tb.card(facts, style, m, stack, rid=rid, owner=rid, x=xa - w / 2, y=y, role=role,
                                   emphasis=emph, data=(("seq-note", a),))
            anchor_y, bottom = y + h / 2, y + h + ROW_GAP
        else:
            xa = xs[a]
            if form == "message":
                xt = xs[t]
                x0, x1 = min(xa, xt) + pad, max(xa, xt) - pad
                align = "start" if xt > xa else "end"
            else:  # 自返回环：环朝右，文字放环右侧直到画布边（最后一列则整体镜像朝左）
                side = 1.0 if participants.index(a) + 1 < n else -1.0
                if side > 0:
                    x0, x1, align = xa + LOOP_W + pad, b1 - pad, "start"
                else:
                    x0, x1, align = xl + pad, xa - LOOP_W - pad, "end"
            stack = tb.fit_stack(facts, pieces, m, lh, min_w=x1 - x0, max_w=x1 - x0, what=f"{rid} 的说明")
            texts = tb.place_stack(facts, stack, x0, y, style, m, owner=rid, align=align)
            for tx in texts:  # 生命线只在文字实际压到的地方断开
                blk = text_block(tx, m)
                for p, px in xs.items():
                    if blk.x - 3 <= px <= blk.right + 3:
                        holes[p].append((blk.y - 2, blk.bottom + 2))
            data = (("seq-from", a), ("seq-to", t))
            if form == "message":
                anchor_y = y + stack.height + ARROW_GAP
                shape = Line(id=f"ar-{rid}", role=role, status=st, refs=(rid,), x1=xa, y1=anchor_y, x2=xt, y2=anchor_y,
                             arrow_end=True, semantic="message", emphasis=emph, data=data)
                bottom = anchor_y + ROW_GAP
            else:
                anchor_y = y + 4
                lx = xa + side * LOOP_W
                date_y = anchor_y + LOOP_H / 2  # 日期对齐环的中线
                shape = Polyline(id=f"ar-{rid}", role=role, status=st, refs=(rid,),
                                 pts=((xa, anchor_y), (lx, anchor_y), (lx, anchor_y + LOOP_H), (xa, anchor_y + LOOP_H)),
                                 arrow_end=True, semantic="message", emphasis=emph, data=data)
                bottom = y + max(stack.height, LOOP_H + 8) + ROW_GAP
        if form != "self":
            date_y = anchor_y
        date = fill_slot(facts, f"{rid}.detail.date|date", Box(b0, date_y - lh * tsize / 2, gutter - pad, lh * tsize),
                         tsize, 400, "end", 1, m, id=f"date-{rid}", role="tick", line_height=lh, valign="top",
                         min_size=style.min_size)
        groups.append(tb.record_group(facts, rid, role, (shape, *texts, date), gid=f"msg-{rid}"))
        y = bottom
    life_bottom = y - ROW_GAP + 8

    prims: list = []
    for p in participants:
        s = heads[p]
        hw = tb.card_size(s)[0]
        rect = Rect(id=f"hd-{p}", role=facts.role_key(p), status=facts.status(p), refs=(p,), x=xs[p] - hw / 2, y=top,
                    w=hw, h=head_h, rx=style.radius("node"), data=(("seq-participant", p),))
        texts = tb.place_stack(facts, s, xs[p] - s.width / 2, top + (head_h - s.height) / 2, style, m, owner=p,
                               align="middle")
        lines = [Line(id=f"ll-{p}-{k}", role="axis", layer="background", x1=xs[p], y1=a, x2=xs[p], y2=b)
                 for k, (a, b) in enumerate(_subtract(top + head_h, life_bottom, holes[p]))]
        prims.append(tb.record_group(facts, p, facts.role_key(p), (*lines, rect, *texts), gid=f"pt-{p}"))
    prims += groups
    off_axis_meta = ()
    if unknown:
        zone, y, off_axis_meta = tb.off_axis_zone(facts, style, m, unknown, top=life_bottom + style.spacing("gap"), x0=b0, x1=b1,
                                  role_of=lambda r: tb.event_role(facts, r, spec["color_by"]),
                                  emphasis=spec["emphasis"], label_field=spec["label_field"],
                                  min_card_w=min(200.0, b1 - b0), external=external)
        prims += zone
    else:
        y = life_bottom
    meta = (("seq_participants", " ".join(participants)),)
    return Scene(view.view_id, TYPE, width, y + margin, tuple(prims), (), meta + off_axis_meta)


# ---------------------------------------------------------------------------
# 位置与先后检查
# ---------------------------------------------------------------------------

@register_proportion(TYPE)
def check_proportion(ctx: Ctx) -> list[Finding]:
    """从事实表重算：箭头两端该接哪条生命线（actor → target）、注记在谁的生命线上、行序是否与日期先后一致。"""
    facts = ctx.facts
    out: list[Finding] = []
    heads = {p.data_get("seq-participant"): p for p in ctx.leaves
             if isinstance(p, Rect) and p.data_get("seq-participant")}
    cx = {pid: r.x + r.w / 2 for pid, r in heads.items()}
    rows = []
    for p in ctx.leaves:
        frm, to, note = p.data_get("seq-from"), p.data_get("seq-to"), p.data_get("seq-note")
        if frm is None and note is None:
            continue
        rid = ctx.primary(p)
        if rid is None:
            out.append(ctx.finding("proportion.sequence_row", f"{p.id} 标了时序行，却没有关联事件", (p.id,)))
            continue
        a = tb.anchor(facts, rid)
        if a is None:
            out.append(ctx.finding("proportion.sequence_unknown_date", f"{rid} 日期未知，不得排进时序", (p.id,), (rid,)))
            continue
        d = facts.get(rid).detail
        actor, target = d.get("actor"), d.get("target")
        if note is not None:
            want = actor if actor in heads else target
            if note != want or note not in cx or not isinstance(p, Rect) or abs(p.x + p.w / 2 - cx[note]) > tb.TOL:
                out.append(ctx.finding("proportion.sequence_endpoint", f"{rid} 的注记应在 {want} 的生命线上", (p.id,),
                                       (rid,)))
                continue
            y = p.y + p.h / 2
        else:
            want_to = target if actor != target else actor
            if frm != actor or to != want_to or actor not in cx or want_to not in cx:
                out.append(ctx.finding("proportion.sequence_endpoint",
                                       f"{rid} 应从 {actor} 指向 {want_to}，图上标的是 {frm}→{to}", (p.id,), (rid,)))
                continue
            pts = p.points()
            (sx, sy), (ex, ey) = pts[0], pts[-1]
            bad = abs(sx - cx[actor]) > tb.TOL or abs(ex - cx[want_to]) > tb.TOL
            if isinstance(p, Line):
                bad = bad or abs(sy - ey) > tb.TOL
            if bad:
                out.append(ctx.finding("proportion.sequence_endpoint",
                                       f"{p.id} 的端点没有接在 {actor}、{want_to} 的生命线上（或不水平）", (p.id,), (rid,)))
            y = sy
        rows.append((y, a, rid, p.id))
    rows.sort(key=lambda r: r[0])
    for (y1, a1, r1, i1), (y2, a2, r2, i2) in zip(rows, rows[1:]):
        if a1[0] > a2[1]:
            out.append(ctx.finding("proportion.sequence_order", f"{r1} 的日期晚于 {r2}，却画在了它上面", (i1, i2),
                                   (r1, r2)))
        if abs(y2 - y1) <= tb.TOL:
            out.append(ctx.finding("proportion.sequence_order", f"{r1} 与 {r2} 挤在同一行", (i1, i2), (r1, r2)))
    return out
