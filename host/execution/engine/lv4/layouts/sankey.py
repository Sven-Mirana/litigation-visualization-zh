"""桑基图（规则型）：款项从哪来、经谁手、到哪去。节点高度和带宽严格按金额。

数据：选图清单里的资金流向记录（F，detail.from / to / amount_ref 或 value）、流向两端的记录（一般是主体 P）、
金额记录（M：流向的金额，或某节点一侧多笔流向的合计，其 components 正好是这些流向的金额记录）。

硬规矩（代码强制）：
- 先核账再画：中间节点流入合计必须精确等于流出合计；选图清单里带 components 的金额记录必须对得上账。
  任何一项对不上都抛 ReconciliationError(suggestion="relation")，不出图——请改用标金额的箭头图（关系图）；
- 同一比例 k（像素/元）：节点高 = k × 节点金额（流入、流出合计中较大者），带宽 = k × 流向金额，
  一个节点上各条带子首尾相接、不重叠，合起来正好等于节点高；
- 带子是闭合的三次贝塞尔路径：两端各有一段水平“带尾”（金额标注就写在目标端的带尾里），
  中间一段曲线的两个控制点都放在水平中点、各取所属一端的高度，带子水平地插进节点，不斜接；
- 列序：每条流向只跨一列（不许跨列，跨列请改关系图）；最多 4 列；
- 文字全部来自事实表或固定用语表：节点名 = <P>.label，金额 = <M>.detail.value|money
  （无 amount_ref 时 <F>.detail.value|money），列头 = sankey.source / via / target。
  节点合计只在事实表里有对应金额记录时才印，代码不算新数字。

排版意图（模型只给结构）：
  {"schema": "lv4.intent/v0.1", "view_id": "client-03", "type": "sankey",
   "columns": [["P003"], ["P002"], ["P007", "P008"]],   # 可省：按流向自动分列、自动排序
   "order": ["P007", "P008"],                            # 可省：列内先后（未列出的按自动顺序排在后面）
   "emphasis": ["F002"]}                                 # 可省

比例检查：@register_proportion("sankey") 从事实表重算每条带子与每个节点的金额，核同一比例、守恒、对账、
带子接在两端节点上且不重叠、控制点在中点（水平插入）、金额标注在自己的带尾里。

画法参考 diagram-design 2.6.192 references/type-sankey.md（MIT，Copyright (c) 2025 Cathryn Lavery）：
单一比例、带宽守恒、两端水平进出、带子不画箭头、列内排序减少交叉。经改写吸收，未复制代码；
与原规则不同处：不按 4px 网格取整（比例必须精确），金额标注放带尾而非节点下方（节点合计未必有事实表记录）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Mapping, Sequence

from ..checks import Ctx, Finding, register_proportion
from ..errors import IntentError, LV4Error, Overflow, ReconciliationError, SceneError
from ..fill import compose, chrome_slot, fill_slot, reject_free_text, status_tag, status_tag_key
from ..measure import LEGAL_TERMS, Metrics, default_metrics
from ..model import Facts, View, parse_ref
from ..scene import Box, Group, Path, Rect, Scene, path_d, text_block
from . import INTENT_SCHEMA

TYPE = "sankey"
INTENT_KEYS = ("schema", "view_id", "type", "columns", "order", "emphasis")
NODE_W = 12.0          # 节点柱宽
BEZ_MIN = 120.0        # 带子曲线段最小水平跨度
MIN_TAIL = 16.0        # 带尾最短
BASE_PLOT_H = 320.0    # 最高一列的金额对应的基础高度
MAX_PLOT_H = 800.0     # 为放下最细带子的金额标注最多放大到的高度
MAX_COLS = 4
MAX_NODES = 12
MAX_FLOWS = 16
NODE_GAP = 24.0        # 同列节点间距
LABEL_GAP = 8.0        # 节点名与柱的间距
MID_GAP = 6.0          # 中间列节点名与柱顶的间距
SIDE_LABEL_MAX = 168.0
SIDE_LABEL_ABS = 240.0   # 节点名放不进 3 行时最多加宽到
TOL = 0.75
HEADERS = {2: ("source", "target"), 3: ("source", "via", "target"), 4: ("source", "via", "via", "target")}


def _dec(d: Decimal) -> str:
    return format(d, "f")


# ---------------------------------------------------------------------------
# 结构与核账
# ---------------------------------------------------------------------------

@dataclass
class Plan:
    columns: list[list[str]]                       # 每列的节点（自上而下）
    flows: list[str]                               # 流向记录（选图清单顺序）
    src: dict[str, str] = field(default_factory=dict)
    dst: dict[str, str] = field(default_factory=dict)
    value: dict[str, Decimal] = field(default_factory=dict)       # 流向金额
    amount_text: dict[str, str] = field(default_factory=dict)     # 流向金额的引用
    node_value: dict[str, Decimal] = field(default_factory=dict)
    node_total: dict[str, str] = field(default_factory=dict)      # 节点合计的金额记录
    col_of: dict[str, int] = field(default_factory=dict)

    def ins(self, n: str) -> list[str]:
        return [f for f in self.flows if self.dst[f] == n]

    def outs(self, n: str) -> list[str]:
        return [f for f in self.flows if self.src[f] == n]


def _parse_intent(intent: Any, facts: Facts, view: View) -> dict:
    if intent is None:
        return {}
    if not isinstance(intent, Mapping):
        raise IntentError(f"{view.view_id}：排版意图必须是 JSON 对象")
    reject_free_text(intent, facts)
    problems = []
    extra = sorted(k for k in intent if k not in INTENT_KEYS)
    if extra:
        problems.append(f"不认识的键 {extra}（桑基图只接受 {', '.join(INTENT_KEYS)}）")
    if "view_id" in intent and intent["view_id"] != view.view_id:
        problems.append(f"view_id={intent['view_id']!r} 与选图清单 {view.view_id} 不符")
    if "type" in intent and intent["type"] != TYPE:
        problems.append(f"type={intent['type']!r}，本模块只排 {TYPE}")
    if "schema" in intent and intent["schema"] != INTENT_SCHEMA:
        problems.append(f"schema={intent['schema']!r}，应为 {INTENT_SCHEMA}")
    cols = intent.get("columns")
    if cols is not None and (not isinstance(cols, (list, tuple)) or any(
            not isinstance(c, (list, tuple)) or any(not isinstance(x, str) for x in c) for c in cols)):
        problems.append("columns 必须是“记录编号列表”的列表")
    for key in ("order", "emphasis"):
        v = intent.get(key, [])
        if not isinstance(v, (list, tuple)) or any(not isinstance(x, str) or x not in view.record_ids for x in v):
            problems.append(f"{key} 必须是 record_ids 里的记录编号列表")
    if problems:
        raise IntentError(f"{view.view_id}：桑基图的排版意图不合格", problems)
    return dict(intent)


def _topo(nodes: list[str], flows: list[str], src: dict, dst: dict) -> list[str] | None:
    indeg = {n: 0 for n in nodes}
    for f in flows:
        indeg[dst[f]] += 1
    ready = [n for n in nodes if indeg[n] == 0]
    out = []
    while ready:
        n = ready.pop(0)
        out.append(n)
        for f in flows:
            if src[f] == n:
                indeg[dst[f]] -= 1
                if indeg[dst[f]] == 0:
                    ready.append(dst[f])
    return out if len(out) == len(nodes) else None


def plan(facts: Facts, view: View, intent: Mapping | None = None) -> Plan:
    """核账、分列、排序（不涉几何）。对不上账抛 ReconciliationError，结构不合格抛 SceneError。"""
    it = dict(intent or {})
    ids = list(view.record_ids)
    in_view = set(ids)
    problems: list[str] = []
    flows = [r for r in ids if facts.get(r).kind == "flow"]
    amounts = [r for r in ids if facts.get(r).kind == "amount"]
    if not flows:
        raise SceneError(f"{view.view_id}：桑基图的选图清单里没有资金流向（F）记录")
    p = Plan(columns=[], flows=flows)
    nodes: list[str] = []
    for f in flows:
        d = facts.get(f).detail
        p.src[f], p.dst[f] = d["from"], d["to"]
        for end in (d["from"], d["to"]):
            if end not in in_view:
                problems.append(f"流向 {f} 的端点 {end} 不在选图清单 record_ids 里")
            if end in view.excluded_ids:
                problems.append(f"流向 {f} 的端点 {end} 在选图清单里被排除")
            if end not in nodes:
                nodes.append(end)
        if d["from"] == d["to"]:
            problems.append(f"流向 {f} 的来源与去向是同一个 {d['from']}")
        v = facts.flow_value(f)
        if v <= 0:
            problems.append(f"流向 {f} 的金额 {_dec(v)} 不为正，桑基图画不了")
        p.value[f] = v
        aref = d.get("amount_ref")
        if aref:
            if aref not in in_view:
                problems.append(f"流向 {f} 的金额记录 {aref} 不在选图清单 record_ids 里（请补进去）")
            p.amount_text[f] = f"{aref}.detail.value|money"
        else:
            p.amount_text[f] = f"{f}.detail.value|money"
    nodes = [n for n in ids if n in nodes] + [n for n in nodes if n not in in_view]
    for r in ids:
        kind = facts.get(r).kind
        if r not in nodes and kind not in ("flow", "amount"):
            problems.append(f"{r}（{kind}）不是任何流向的端点，桑基图里没有它的位置")
    if len(nodes) > MAX_NODES or len(flows) > MAX_FLOWS:
        problems.append(f"节点 {len(nodes)} 个、流向 {len(flows)} 条，超过上限（{MAX_NODES} / {MAX_FLOWS}）；请拆图")
    if problems:
        raise SceneError(f"{view.view_id}：桑基图的选图清单不合格", problems)

    order = _topo(nodes, flows, p.src, p.dst)
    if order is None:
        raise SceneError(f"{view.view_id}：资金流向成环，桑基图画不了（请改用关系图）")

    # 核账：中间节点流入＝流出；带 components 的金额记录对得上
    recon: list[str] = []
    for n in nodes:
        ins, outs = p.ins(n), p.outs(n)
        s_in = sum((p.value[f] for f in ins), Decimal(0))
        s_out = sum((p.value[f] for f in outs), Decimal(0))
        if ins and outs and s_in != s_out:
            recon.append(f"{n}：流入合计 {_dec(s_in)}（{'、'.join(ins)}），流出合计 {_dec(s_out)}（{'、'.join(outs)}），不守恒")
        p.node_value[n] = max(s_in, s_out)
    for a in amounts:
        if facts.get(a).detail.get("components"):
            ok, total, computed = facts.reconcile(a)
            if not ok:
                recon.append(f"{a}：金额 {_dec(total)}，分项合计 {_dec(computed)}，对不上")
    if recon:
        raise ReconciliationError(f"{view.view_id}：桑基图对不上账，不出图；建议改用标金额的箭头图（关系图）", recon,
                                  suggestion="relation")

    # 金额记录的位置：流向金额，或某节点一侧多笔流向的合计
    placed = {parse_ref(t).id for t in p.amount_text.values()}
    for n in nodes:
        for side in (p.ins(n), p.outs(n)):
            if len(side) < 2:
                continue
            want = sorted(facts.get(f).detail.get("amount_ref") or "" for f in side)
            if "" in want:
                continue
            for a in amounts:
                comps = facts.get(a).detail.get("components") or ()
                if comps and all(c["sign"] == "+" for c in comps) and sorted(c["ref"] for c in comps) == want:
                    p.node_total.setdefault(n, a)
                    placed.add(a)
                    break
    for a in amounts:
        if a not in placed:
            problems.append(f"{a} 既不是哪条流向的金额，也不是哪个节点一侧流向的合计，桑基图里没有它的位置")
    if problems:
        raise SceneError(f"{view.view_id}：桑基图排不下", problems)

    # 分列
    cols_intent = it.get("columns")
    if cols_intent:
        seen = [x for c in cols_intent for x in c]
        if sorted(seen) != sorted(nodes) or len(seen) != len(set(seen)):
            raise IntentError(f"{view.view_id}：排版意图 columns 必须把每个节点正好列一次",
                             [f"应有 {', '.join(nodes)}，实为 {', '.join(seen)}"])
        for c, col in enumerate(cols_intent):
            for x in col:
                p.col_of[x] = c
    else:
        for n in order:
            preds = [p.col_of[p.src[f]] for f in p.ins(n)]
            p.col_of[n] = max(preds) + 1 if preds else 0
        for n in nodes:  # 只出不进的节点尽量右移，减少跨列
            if not p.ins(n) and p.outs(n):
                p.col_of[n] = min(p.col_of[p.dst[f]] for f in p.outs(n)) - 1
    ncols = max(p.col_of.values()) + 1
    span = [f"{f}：{p.src[f]}（第 {p.col_of[p.src[f]] + 1} 列）→ {p.dst[f]}（第 {p.col_of[p.dst[f]] + 1} 列）"
            for f in flows if p.col_of[p.dst[f]] != p.col_of[p.src[f]] + 1]
    if span:
        raise SceneError(f"{view.view_id}：桑基图每条流向只能跨一列，以下流向不合（请调整 columns 或改用关系图）", span)
    if not 2 <= ncols <= MAX_COLS:
        raise SceneError(f"{view.view_id}：桑基图要 2～{MAX_COLS} 列，现为 {ncols} 列；请拆图")

    # 列内排序
    pos_in_view = {n: i for i, n in enumerate(ids)}
    pri = {n: i for i, n in enumerate(it.get("order", []))}
    cols = [[n for n in nodes if p.col_of[n] == c] for c in range(ncols)]
    if cols_intent:
        cols = [list(c) for c in cols_intent]
    else:
        def sort_col(c: int, neighbor_pos: dict[str, float]) -> None:
            def key(n: str):
                if n in pri:
                    return (0, pri[n], 0.0, 0)
                return (1, 0, neighbor_pos.get(n, math.inf), pos_in_view.get(n, 10 ** 6))
            cols[c].sort(key=key)

        def bary(n: str, flows_: list[str], other: dict[str, str]) -> float:
            if not flows_:
                return math.inf
            w = sum(float(p.value[f]) for f in flows_)
            return sum(float(p.value[f]) * where[other[f]] for f in flows_) / w

        cols[0].sort(key=lambda n: (pri.get(n, 10 ** 6), -p.node_value[n], pos_in_view.get(n, 10 ** 6)))
        for _ in range(2):
            where = {n: i for col in cols for i, n in enumerate(col)}
            for c in range(1, ncols):
                where = {n: i for col in cols for i, n in enumerate(col)}
                sort_col(c, {n: bary(n, p.ins(n), p.src) for n in cols[c]})
            for c in range(ncols - 2, -1, -1):
                where = {n: i for col in cols for i, n in enumerate(col)}
                sort_col(c, {n: bary(n, p.outs(n), p.dst) for n in cols[c]})
    p.columns = cols
    return p


# ---------------------------------------------------------------------------
# 排版
# ---------------------------------------------------------------------------

def _balanced(m: Metrics, content: str, width: float, size: float, weight: int, max_lines: int,
              keep_together: Sequence[str] = ()) -> float:
    """不增行数的前提下尽量窄的宽度（避免末行只剩一两个字）。"""
    n = len(m.wrap(content, width, size, max_lines, weight, keep_together=keep_together))
    if n <= 1:
        return width
    lo, hi = width / n, width
    for _ in range(24):
        mid = (lo + hi) / 2
        try:
            ok = len(m.wrap(content, mid, size, max_lines, weight, keep_together=keep_together)) == n
        except Overflow:  # 太窄
            ok = False
        if ok:
            hi = mid
        else:
            lo = mid
    return min(width, hi + 0.01)


def layout(facts: Facts, view: View, intent: Any, style, metrics: Metrics | None = None) -> Scene:
    """桑基图排版。返回未收尾的场景（标题、图例由 legend.finalize 统一加）。"""
    m = metrics or default_metrics()
    if view.type != TYPE:
        raise SceneError(f"{view.view_id} 的图型是 {view.type}，不是 {TYPE}")
    if view.audience in ("judge", "client"):
        bad = [r for r in view.record_ids if r in facts and facts.is_restricted_external(r)]
        if bad:
            raise SceneError(f"{view.view_id}：桑基图带宽按金额比例绘制，不得将受限/保密记录 {', '.join(bad)} 画入对外版（{view.audience}）")
    it = _parse_intent(intent, facts, view)
    p = plan(facts, view, it)
    emph = set(view.emphasis) | set(it.get("emphasis", ()))

    margin, pad, gap = style.spacing("margin"), style.spacing("pad"), style.spacing("gap")
    lh, smin = style.line_height, style.min_size
    s_name, s_amt, s_tag, s_head = style.size("node"), style.size("label"), style.size("tag"), style.size("tick")
    w_name = 600
    ncols = len(p.columns)
    last = ncols - 1
    amt_h, tag_h, name_lh = lh * s_amt, lh * s_tag, lh * s_name

    def tag_key(rid: str) -> str | None:
        return status_tag_key(facts, rid, style)

    # 带尾长度：目标端放金额，来源端放状态标注词
    in_tail = [0.0] * ncols
    out_tail = [MIN_TAIL] * ncols
    for f in p.flows:
        c_dst, c_src = p.col_of[p.dst[f]], p.col_of[p.src[f]]
        in_tail[c_dst] = max(in_tail[c_dst],
                             m.width(compose(facts, (p.amount_text[f],)), s_amt, 600 if f in emph else 400) + 2 * pad)
        key = tag_key(f)
        if key:
            out_tail[c_src] = max(out_tail[c_src], m.width(compose(facts, (), chrome_key=key), s_tag) + 2 * pad)
    for c in range(1, last):
        half = max(in_tail[c], out_tail[c])
        # 中间列的节点名写在柱顶上方、横跨两侧带尾：名称放不进 3 行时两侧带尾一起加长
        while half < SIDE_LABEL_ABS / 2 and not all(
                m.fits(facts.text(f"{n}.label"), 2 * half + NODE_W - 2 * MID_GAP, s_name, 3, w_name,
                       keep_together=facts.keep_terms)
                for n in p.columns[c]):
            half += 4
        in_tail[c] = out_tail[c] = half

    # 节点标注块：名称（≤3 行）＋合计（若事实表有）＋状态标注
    def label_width(c: int) -> float:
        if 0 < c < last:
            return in_tail[c] + NODE_W + out_tail[c] - 2 * MID_GAP
        widths = []
        for n in p.columns[c]:
            widths.append(m.width(facts.text(f"{n}.label"), s_name, w_name))
            if n in p.node_total:
                widths.append(m.width(compose(facts, (f"{p.node_total[n]}.detail.value|money",)), s_amt))
                if tag_key(p.node_total[n]):
                    widths.append(m.width(compose(facts, (), chrome_key=tag_key(p.node_total[n])), s_tag))
            if tag_key(n):
                widths.append(m.width(compose(facts, (), chrome_key=tag_key(n)), s_tag))
        w = min(SIDE_LABEL_MAX, max(widths))
        while w < SIDE_LABEL_ABS and not all(m.fits(facts.text(f"{n}.label"), w, s_name, 3, w_name,
                                                    keep_together=facts.keep_terms)
                                             for n in p.columns[c]):
            w = min(SIDE_LABEL_ABS, w + 8)   # 放不下先加宽
        return w

    lw = [label_width(c) for c in range(ncols)]
    blocks: dict[str, tuple[float, float, float, float, float]] = {}  # 节点 -> (名称行宽, 名称高, 合计高, 合计标注高, 节点标注高)
    for c, col in enumerate(p.columns):
        for n in col:
            name = facts.text(f"{n}.label")
            nw = _balanced(m, name, lw[c], s_name, w_name, 3, facts.keep_terms)
            nh = len(m.wrap(name, nw, s_name, 3, w_name, keep_together=facts.keep_terms)) * name_lh
            th = amt_h if n in p.node_total else 0.0
            nt_key = tag_key(p.node_total[n]) if n in p.node_total else None
            nth = (len(m.wrap(compose(facts, (), chrome_key=nt_key), lw[c], s_tag, 2, keep_together=LEGAL_TERMS))
                   * tag_h) if nt_key else 0.0
            sh = (len(m.wrap(compose(facts, (), chrome_key=tag_key(n)), lw[c], s_tag, 2, keep_together=LEGAL_TERMS))
                  * tag_h) if tag_key(n) else 0.0
            blocks[n] = (nw, nh, th, nth, sh)

    def block_h(n: str) -> float:
        _, nh, th, nth, sh = blocks[n]
        return nh + th + nth + sh

    # 比例 k：基础高度，必要时放大到最细带子也放得下金额标注（及状态标注词）
    col_total = [sum((p.node_value[n] for n in col), Decimal(0)) for col in p.columns]
    k = BASE_PLOT_H / float(max(col_total))
    for f in p.flows:
        need = amt_h + 4
        if tag_key(f):
            need = max(need, tag_h + 4)
        k = max(k, need / float(p.value[f]))

    def col_height(c: int) -> float:
        hs = []
        for i, n in enumerate(p.columns[c]):
            nh = k * float(p.node_value[n])
            if 0 < c < last:
                hs.append(block_h(n) + MID_GAP + (NODE_GAP if i else 0.0) + nh)
            else:
                hs.append(max(nh, block_h(n)) + (NODE_GAP if i else 0.0))
        return sum(hs)

    plot_h = max(col_height(c) for c in range(ncols))
    if plot_h > MAX_PLOT_H:
        raise SceneError(f"{view.view_id}：最细的带子要放下金额标注，图高需 {plot_h:.0f}px，超过上限 {MAX_PLOT_H:.0f}px",
                         ["金额相差太悬殊，桑基图看不清小额流向；请改用标金额的箭头图（关系图），或把小额流向拆到另一张图"])

    # 横向位置
    head_h = lh * s_head
    bar_x = [0.0] * ncols
    bar_x[0] = margin + lw[0] + LABEL_GAP
    for c in range(ncols - 1):
        bar_x[c + 1] = bar_x[c] + NODE_W + out_tail[c] + BEZ_MIN + in_tail[c + 1]
    width = bar_x[last] + NODE_W + LABEL_GAP + lw[last] + margin
    plot_top = margin + head_h + gap

    # 纵向位置
    rect_of: dict[str, Rect] = {}
    label_top: dict[str, float] = {}
    for c, col in enumerate(p.columns):
        y = plot_top + (plot_h - col_height(c)) / 2
        for i, n in enumerate(col):
            nh = k * float(p.node_value[n])
            if i:
                y += NODE_GAP
            if 0 < c < last:
                label_top[n] = y
                y += block_h(n) + MID_GAP
                top = y
                y += nh
            else:
                slot = max(nh, block_h(n))
                top = y + (slot - nh) / 2
                label_top[n] = y + (slot - block_h(n)) / 2
                y += slot
            rect_of[n] = Rect(id=f"sk-node-{n}", role=facts.role_key(n), status=facts.status(n), refs=(n,),
                              x=bar_x[c], y=top, w=NODE_W, h=nh, rx=0, emphasis=n in emph,
                              data=(("sankey", "node"), ("value", _dec(p.node_value[n]))))
    height = plot_top + plot_h + margin

    # 带子：来源端按去向节点的上下顺序叠放，目标端按来源节点的上下顺序叠放
    def cy(n: str) -> float:
        r = rect_of[n]
        return r.y + r.h / 2

    off_out = {n: rect_of[n].y for n in rect_of}
    off_in = {n: rect_of[n].y for n in rect_of}
    ends: dict[str, tuple[float, float]] = {}
    for n in rect_of:
        for f in sorted(p.outs(n), key=lambda f: (cy(p.dst[f]), p.flows.index(f))):
            ends.setdefault(f, (0.0, 0.0))
            ends[f] = (off_out[n], ends[f][1])
            off_out[n] += k * float(p.value[f])
        for f in sorted(p.ins(n), key=lambda f: (cy(p.src[f]), p.flows.index(f))):
            ends.setdefault(f, (0.0, 0.0))
            ends[f] = (ends[f][0], off_in[n])
            off_in[n] += k * float(p.value[f])

    flow_groups: list[Group] = []
    for f in p.flows:
        s_n, t_n = p.src[f], p.dst[f]
        c_s, c_t = p.col_of[s_n], p.col_of[t_n]
        t = k * float(p.value[f])
        xs = rect_of[s_n].x + NODE_W
        xt = rect_of[t_n].x
        a, b = xs + out_tail[c_s], xt - in_tail[c_t]
        mx = (a + b) / 2
        ys0, yt0 = ends[f]
        ys1, yt1 = ys0 + t, yt0 + t
        d = path_d([("M", (xs, ys0)), ("L", (a, ys0)), ("C", (mx, ys0, mx, yt0, b, yt0)), ("L", (xt, yt0)),
                    ("L", (xt, yt1)), ("L", (b, yt1)), ("C", (mx, yt1, mx, ys1, a, ys1)), ("L", (xs, ys1)),
                    ("Z", ())])
        st = facts.status(f)
        ribbon = Path(id=f"sk-flow-{f}", role=facts.role_key(f), status=st, refs=(f,), d=d, filled=True,
                      semantic="flow", src=rect_of[s_n].id, dst=rect_of[t_n].id, emphasis=f in emph,
                      data=(("sankey", "flow"), ("value", _dec(p.value[f]))))
        kids: list = [ribbon]
        kids.append(fill_slot(facts, p.amount_text[f], Box(b + pad, yt0 + 2, in_tail[c_t] - 2 * pad, t - 4), s_amt,
                              600 if f in emph else 400, "middle", 1, m, id=f"sk-amt-{f}", role="label",
                              line_height=lh, min_size=smin))
        if tag_key(f):
            kids.append(status_tag(facts, f, Box(xs + pad, ys0 + 2, out_tail[c_s] - 2 * pad, t - 4), style, s_tag,
                                   "middle", m, id=f"sk-tag-{f}"))
        flow_groups.append(Group(id=f"g-{f}", role=facts.role_key(f), status=st, refs=(f,), children=tuple(kids)))

    node_groups: list[Group] = []
    for c, col in enumerate(p.columns):
        for n in col:
            r = rect_of[n]
            nw, nh, th, nth, sh = blocks[n]
            if c == 0:
                bx, bw, align = margin, lw[0], "end"
                bx = bx + bw - nw
            elif c == last:
                bx, bw, align = r.x + NODE_W + LABEL_GAP, lw[last], "start"
            else:
                bw = lw[c]
                bx, align = r.x + NODE_W / 2 - nw / 2, "middle"
            y = label_top[n]
            kids = [r]
            kids.append(fill_slot(facts, f"{n}.label", Box(bx, y, nw, nh), s_name, w_name, align, 3, m,
                                  id=f"sk-name-{n}", role="label", line_height=lh, valign="top", min_size=smin))
            y += nh
            full_x = margin if c == 0 else (r.x + NODE_W + LABEL_GAP if c == last else r.x + NODE_W / 2 - bw / 2)
            if th:
                kids.append(fill_slot(facts, f"{p.node_total[n]}.detail.value|money", Box(full_x, y, bw, th), s_amt,
                                      400, align, 1, m, id=f"sk-total-{n}", role="label", line_height=lh,
                                      min_size=smin, about=(n,)))
                y += th
            if nth:
                kids.append(status_tag(facts, p.node_total[n], Box(full_x, y, bw, nth), style, s_tag, align, m,
                                       id=f"sk-total-tag-{n}", max_lines=2, valign="top"))
                y += nth
            if sh:
                kids.append(status_tag(facts, n, Box(full_x, y, bw, sh), style, s_tag, align, m, id=f"sk-tag-{n}",
                                       max_lines=2, valign="top"))
            node_groups.append(Group(id=f"g-{n}", role=facts.role_key(n), status=facts.status(n), refs=(n,),
                                     children=tuple(kids)))

    heads = []
    keys = HEADERS[ncols]
    for c in range(ncols):
        key = "sankey." + keys[c]
        hw = m.width(compose(facts, (), chrome_key=key), s_head, 600) + 2 * pad
        hx = min(max(margin, bar_x[c] + NODE_W / 2 - hw / 2), width - margin - hw)
        heads.append(chrome_slot(key, Box(hx, margin, hw, head_h), s_head, 600, "middle", 1, m, id=f"sk-head-{c + 1}",
                                 role="axis", line_height=lh, min_size=smin))
    return Scene(view.view_id, TYPE, width, height, tuple(heads + flow_groups + node_groups),
                 meta=(("sankey-columns", str(ncols)), ("sankey-scale", "proportional")))


# ---------------------------------------------------------------------------
# 比例检查
# ---------------------------------------------------------------------------

def _ribbon_geometry(path: Path) -> tuple[float, float, list[float], list[float], list[tuple]] | None:
    """带子几何：来源端 x、目标端 x、来源端两个 y、目标端两个 y、各段曲线的参数。"""
    cmds = path.commands()
    pts = [(a[-2], a[-1]) for cmd, a in cmds if cmd != "Z"]
    if not pts:
        return None
    xs, xt = min(x for x, _ in pts), max(x for x, _ in pts)
    ys = sorted({round(y, 4) for x, y in pts if abs(x - xs) < 1e-6})
    yt = sorted({round(y, 4) for x, y in pts if abs(x - xt) < 1e-6})
    curves = []
    prev = None
    for cmd, a in cmds:
        if cmd == "C" and prev is not None:
            curves.append((prev, a))
        if cmd != "Z":
            prev = (a[-2], a[-1])
    return xs, xt, ys, yt, curves


@register_proportion(TYPE)
def check_proportion(ctx: Ctx) -> list[Finding]:
    f = ctx.facts
    out: list[Finding] = []
    ribbons = [p for p in ctx.leaves if isinstance(p, Path) and p.filled and p.data_get("sankey") == "flow"]
    nodes = [p for p in ctx.leaves if isinstance(p, Rect) and p.data_get("sankey") == "node"]
    if not ribbons or not nodes:
        return [ctx.finding("proportion.sankey_empty", "桑基图上没有带子或节点")]
    node_of: dict[str, Rect] = {}
    for n in nodes:
        rid = ctx.primary(n)
        if rid is None:
            out.append(ctx.finding("proportion.sankey_node", f"节点 {n.id} 没有关联记录", (n.id,)))
            continue
        node_of[rid] = n
    pairs: list[tuple[Decimal, float]] = []
    pids: list[str] = []
    flows: dict[str, tuple[Path, Decimal, str, str]] = {}
    for r in ribbons:
        rid = ctx.primary(r)
        if rid is None or f.get(rid).kind != "flow":
            out.append(ctx.finding("proportion.sankey_flow", f"带子 {r.id} 的主记录不是资金流向", (r.id,)))
            continue
        v = f.flow_value(rid)
        d = f.get(rid).detail
        flows[rid] = (r, v, d["from"], d["to"])
        declared = r.data_get("value")
        if declared is None or Decimal(declared) != v:
            out.append(ctx.finding("proportion.sankey_value", f"带子 {r.id} 标的金额 {declared}，事实表是 {_dec(v)}",
                                   (r.id,), (rid,)))
        geo = _ribbon_geometry(r)
        if geo is None or len(geo[2]) != 2 or len(geo[3]) != 2:
            out.append(ctx.finding("proportion.sankey_shape", f"带子 {r.id} 不是两端各一条竖边的闭合带", (r.id,)))
            continue
        xs, xt, ys, yt, curves = geo
        pairs += [(v, ys[1] - ys[0]), (v, yt[1] - yt[0])]
        pids += [r.id, r.id]
        for (x0, y0), a in curves:  # 两个控制点都在水平中点、各取所属一端的高度：带子水平进出
            if abs(a[0] - a[2]) > TOL or abs(a[0] - (x0 + a[4]) / 2) > TOL or abs(a[1] - y0) > TOL \
                    or abs(a[3] - a[5]) > TOL:
                out.append(ctx.finding("proportion.sankey_slant", f"带子 {r.id} 的曲线控制点不在中点水平位置，会斜接", (r.id,)))
                break
        src, dst = node_of.get(d["from"]), node_of.get(d["to"])
        if src is None or dst is None:
            out.append(ctx.finding("proportion.sankey_detached", f"带子 {r.id} 的两端节点没画全", (r.id,), (rid,)))
            continue
        if abs(xs - (src.x + src.w)) > TOL or abs(xt - dst.x) > TOL \
                or ys[0] < src.y - TOL or ys[1] > src.y + src.h + TOL \
                or yt[0] < dst.y - TOL or yt[1] > dst.y + dst.h + TOL:
            out.append(ctx.finding("proportion.sankey_detached", f"带子 {r.id} 没有接在 {d['from']} 与 {d['to']} 的柱上",
                                   (r.id, src.id, dst.id), (rid,)))
    # 节点金额 = 流入、流出合计中较大者；中间节点必须守恒
    for rid, n in node_of.items():
        ins = [v for (_, v, s, t) in flows.values() if t == rid]
        outs = [v for (_, v, s, t) in flows.values() if s == rid]
        s_in, s_out = sum(ins, Decimal(0)), sum(outs, Decimal(0))
        if ins and outs and s_in != s_out:
            out.append(ctx.finding("proportion.sankey_unbalanced",
                                   f"{rid} 流入 {_dec(s_in)}，流出 {_dec(s_out)}，不守恒", (n.id,), (rid,)))
        pairs.append((max(s_in, s_out), n.h))
        pids.append(n.id)
        # 同一侧的带子首尾相接、不重叠
        for side, idx in (("out", 2), ("in", 3)):
            spans = []
            for fid, (r, v, s, t) in flows.items():
                if (side == "out" and s == rid) or (side == "in" and t == rid):
                    geo = _ribbon_geometry(r)
                    if geo and len(geo[idx]) == 2:
                        spans.append((geo[idx][0], geo[idx][1], r.id))
            spans.sort()
            for (a0, a1, ia), (b0, b1, ib) in zip(spans, spans[1:]):
                if b0 < a1 - TOL:
                    out.append(ctx.finding("proportion.sankey_overlap", f"{rid} 上的带子 {ia} 与 {ib} 叠在一起",
                                           (ia, ib), (rid,)))
    out += ctx.check_linear(pairs, pids, "proportion.sankey_width", "桑基带宽与节点高")
    # 带 components 的金额记录（图上用到的）必须对得上账
    used_amounts = sorted({parse_ref(r).id for t in ctx.texts for r in t.refs
                           if parse_ref(r).kind == "record" and f.get(parse_ref(r).id).kind == "amount"})
    for a in used_amounts:
        if f.get(a).detail.get("components"):
            ok, total, computed = f.reconcile(a)
            if not ok:
                out.append(ctx.finding("proportion.sankey_unreconciled",
                                       f"{a} 金额 {_dec(total)}，分项合计 {_dec(computed)}，对不上", refs=(a,)))
    # 每条带子的金额标注在它自己的目标端带尾里
    for rid, (r, v, s, t) in flows.items():
        geo = _ribbon_geometry(r)
        if geo is None or len(geo[3]) != 2:
            continue
        xt, yt, curves = geo[1], geo[3], geo[4]
        tail_start = max((a[4] for _, a in curves), default=xt)   # 目标端带尾起点：靠目标一侧那段曲线的终点
        amount_ids = {rid}
        aref = f.get(rid).detail.get("amount_ref")
        if aref:
            amount_ids.add(aref)
        ok_label = False
        for tx in ctx.texts:
            if not any(parse_ref(x).id in amount_ids and parse_ref(x).path[:2] == ("detail", "value") for x in tx.refs):
                continue
            blk = ctx.block(tx) or text_block(tx, ctx.metrics)
            if blk.right <= xt + TOL and blk.x >= tail_start - TOL and blk.y >= yt[0] - TOL \
                    and blk.bottom <= yt[1] + TOL:
                ok_label = True
                break
        if not ok_label:
            out.append(ctx.finding("proportion.sankey_label", f"带子 {r.id} 的目标端带尾里没有它的金额标注", (r.id,), (rid,)))
    return out
