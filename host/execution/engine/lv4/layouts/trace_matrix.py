"""追溯矩阵（规则型）：要件（K）× 事实命题（Q）× 证据（V），缺口（G）单列成行。

表的结构（由代码按事实表排，不由模型画）：
  [法条依据 | 《……》第……条]                        ← 选图清单里的法条（L），每条一行
  [要件 | 事实命题 | 证据]                            ← 表头（固定用语 matrix.*）
  [K001（跨行）| Q001 | V001 （案号）……执行裁定书 / 第 2 页]
               | Q002 | V002 ……
  [K002      | Q003 | V003 ……
               | Q005（推断）| 未见证据]               ← 没有证据的命题：明确写“未见证据”
               | G001（缺口）| 下一步（G001.detail.next_step）]   ← 缺口记录：空心短点线框＋“缺口”

连接关系全部来自事实表：命题挂在哪个要件下 = Q.detail.element_ref；
证据支持哪个命题 = V.detail.proves（或 Q.support_refs 里的 V）；反证 = Q.conflict_refs 里的 V（或 V.conflict_refs 里的 Q）；
缺口挂在哪 = G.context_refs / support_refs 里第一个在图上的要件或命题。

硬规矩：
- 格子里的文字只取事实表或固定用语：证据编号 = V.id，证据名 = V.label，页码 = V.detail.pages|list，
  前后缀“第”“页” = source.page_prefix / page_suffix；表头 = matrix.*；
- 支持 / 反证：固定用语表有 matrix.support / matrix.contra 时逐条标出；没有这两个词条时，
  只有支持证据照常出图，一旦有反证就抛 ChromeError（反证不得混在支持里，请 root 增补词条）；
- 每个代表记录的格子都是内缩一圈的独立框（不与表格线重合），线型按该记录的事实状态，非 confirmed 另加标注词。

排版意图（模型只给顺序与强调）：
  {"schema": "lv4.intent/v0.1", "view_id": "judge-02", "type": "trace_matrix",
   "elements": ["K001", "K002", "K003"],        # 可省：要件行序
   "propositions": ["Q001", "Q002"],            # 可省：命题在各自要件内的先后（未列出的按清单顺序排后）
   "emphasis": ["G001"]}

结构检查：@register_proportion("trace_matrix") 从事实表重算每个格子该在哪一行、哪一组，核：命题在其要件的跨行范围内、
证据在它所支持（或反证）的命题那一行、事实表里成立的每一对“命题—证据”都画了、无证据的命题那一行写了“未见证据”、
缺口在其挂靠的要件范围内。

画法参考 diagram-design 2.6.192 references/type-requirement-traceability.md（MIT，Copyright (c) 2025 Cathryn Lavery）：
一行一条、同行不跨行连线、缺失的关系明确写出而非留空。经改写吸收，未复制代码。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from ..checks import Ctx, Finding, register_proportion
from ..errors import ChromeError, IntentError, Overflow, SceneError
from ..fill import chrome, chrome_point, chrome_slot, chrome_table, compose, fill_point, fill_slot, reject_free_text, \
    status_tag, status_tag_key
from ..measure import LEGAL_TERMS, Metrics, default_metrics
from ..model import Facts, View
from ..scene import Box, Group, Rect, Scene, Text, first_baseline, text_block
from . import INTENT_SCHEMA

TYPE = "trace_matrix"
INTENT_KEYS = ("schema", "view_id", "type", "elements", "propositions", "emphasis", "width")
K_W, Q_W, V_W = 176.0, 296.0, 360.0   # 三列默认宽
INSET = 4.0        # 记录框相对表格线内缩
IPAD = 6.0         # 记录框内边距
ENTRY_GAP = 4.0
SUPPORT_KEY, CONTRA_KEY, NEXT_STEP_KEY = "matrix.support", "matrix.contra", "matrix.next_step"
TOL = 0.75


# ---------------------------------------------------------------------------
# 结构
# ---------------------------------------------------------------------------

@dataclass
class Row:
    kind: str                 # proposition / gap / empty
    rid: str | None           # Q 或 G
    element: str
    support: list[str] = field(default_factory=list)
    contra: list[str] = field(default_factory=list)


@dataclass
class Plan:
    rules: list[str]
    elements: list[str]
    rows: list[Row]


def _uniq(xs) -> list[str]:
    return list(dict.fromkeys(xs))


def links(facts: Facts, q: str, evidence: list[str]) -> tuple[list[str], list[str]]:
    """命题 q 的支持证据、反证（只在给定证据里找；按证据顺序）。"""
    rq = facts.get(q)
    sup = [v for v in evidence if q in (facts.get(v).detail.get("proves") or ())]
    sup += [v for v in (rq.get("support_refs") or ()) if v in evidence]
    con = [v for v in (rq.get("conflict_refs") or ()) if v in evidence]
    con += [v for v in evidence if q in (facts.get(v).get("conflict_refs") or ())]
    return _uniq(sup), _uniq(con)


def _parse_intent(intent: Any, facts: Facts, view: View) -> dict:
    if intent is None:
        return {}
    if not isinstance(intent, Mapping):
        raise IntentError(f"{view.view_id}：排版意图必须是 JSON 对象")
    reject_free_text(intent, facts)
    problems = []
    extra = sorted(k for k in intent if k not in INTENT_KEYS)
    if extra:
        problems.append(f"不认识的键 {extra}（追溯矩阵只接受 {', '.join(INTENT_KEYS)}）")
    if "view_id" in intent and intent["view_id"] != view.view_id:
        problems.append(f"view_id={intent['view_id']!r} 与选图清单 {view.view_id} 不符")
    if "type" in intent and intent["type"] != TYPE:
        problems.append(f"type={intent['type']!r}，本模块只排 {TYPE}")
    if "schema" in intent and intent["schema"] != INTENT_SCHEMA:
        problems.append(f"schema={intent['schema']!r}，应为 {INTENT_SCHEMA}")
    for key in ("elements", "propositions", "emphasis"):
        v = intent.get(key, [])
        if not isinstance(v, (list, tuple)) or any(not isinstance(x, str) or x not in view.record_ids for x in v):
            problems.append(f"{key} 必须是 record_ids 里的记录编号列表")
    if "width" in intent:
        w = intent["width"]
        if isinstance(w, bool) or not isinstance(w, (int, float)) or not (720 <= float(w) <= 2400):
            problems.append("width 必须是 720 到 2400 之间的数字")
    if problems:
        raise IntentError(f"{view.view_id}：追溯矩阵的排版意图不合格", problems)
    return dict(intent)


def plan(facts: Facts, view: View, intent: Mapping | None = None) -> Plan:
    it = dict(intent or {})
    ids = list(view.record_ids)
    by = {k: [r for r in ids if facts.get(r).kind == k] for k in
          ("legal_rule", "element", "proposition", "evidence", "gap")}
    problems = [f"{r} 是 {facts.get(r).kind} 记录，追溯矩阵只画法条、要件、命题、证据、缺口" for r in ids
                if facts.get(r).kind not in by]
    ks, qs, vs, gs = by["element"], by["proposition"], by["evidence"], by["gap"]
    if not ks:
        problems.append("选图清单里没有要件（K）记录")
    if it.get("elements"):
        order = list(it["elements"])
        if sorted(order) != sorted(ks) or len(order) != len(set(order)):
            problems.append(f"排版意图 elements 必须正好列出全部要件 {', '.join(ks)}")
        else:
            ks = order
    qpri = {q: i for i, q in enumerate(it.get("propositions", []))}
    for q in qs:
        k = facts.get(q).detail.get("element_ref")
        if k not in ks:
            problems.append(f"命题 {q} 挂在要件 {k} 下，但 {k} 不在选图清单里")
    linked: set[str] = set()
    rows_by_k: dict[str, list[Row]] = {k: [] for k in ks}
    qrow: dict[str, Row] = {}
    for q in sorted(qs, key=lambda q: (qpri.get(q, len(qpri)), ids.index(q))):
        k = facts.get(q).detail.get("element_ref")
        if k not in rows_by_k:
            continue
        sup, con = links(facts, q, vs)
        both = sorted(set(sup) & set(con))
        if both:
            problems.append(f"{', '.join(both)} 对命题 {q} 既是支持又是反证，事实表自相矛盾")
        linked.update(sup + con)
        row = Row("proposition", q, k, sup, con)
        rows_by_k[k].append(row)
        qrow[q] = row
    for v in vs:
        if v not in linked:
            problems.append(f"证据 {v} 支持或反证的命题都不在图上（proves={list(facts.get(v).detail.get('proves') or ())}）")
    for g in gs:
        rec = facts.get(g)
        anchors = [x for x in list(rec.get("context_refs") or ()) + list(rec.get("support_refs") or ())
                   if x in rows_by_k or x in qrow]
        if not anchors:
            problems.append(f"缺口 {g} 的 context_refs / support_refs 里没有图上的要件或命题，不知挂在哪一行")
            continue
        a = anchors[0]
        row = Row("gap", g, a if a in rows_by_k else qrow[a].element)
        group = rows_by_k[row.element]
        if a in qrow:
            group.insert(group.index(qrow[a]) + 1, row)
        else:
            group.append(row)
    if problems:
        raise SceneError(f"{view.view_id}：追溯矩阵排不出来", problems)
    rows: list[Row] = []
    for k in ks:
        rows.extend(rows_by_k[k] or [Row("empty", None, k)])
    if any(r.contra for r in rows) and CONTRA_KEY not in chrome_table():
        raise ChromeError(f"{view.view_id}：图上有反证，但固定用语表没有 {CONTRA_KEY}（反证）词条；"
                          "反证不能混在支持证据里，请 root 增补 matrix.support（支持）与 matrix.contra（反证）")
    return Plan(by["legal_rule"], ks, rows)


# ---------------------------------------------------------------------------
# 排版
# ---------------------------------------------------------------------------

def _pages_ref(facts: Facts, v: str) -> tuple[str, bool] | None:
    """页码引用与是否需要“第…页”前后缀。没有页码返回 None。"""
    pages = facts.get(v).detail.get("pages")
    if pages is None or pages == () or pages == "":
        return None
    if isinstance(pages, tuple):
        return f"{v}.detail.pages|list", True
    return f"{v}.detail.pages", False


class _Cells:
    """一张表的量字与放字（各列宽固定，行高按内容）。"""

    def __init__(self, facts: Facts, style, m: Metrics, *, external: bool = False, v_w: float = V_W,
                 inset: float = INSET, ipad: float = IPAD):
        self.f, self.style, self.m = facts, style, m
        self.external = external
        self.v_w = v_w
        self.inset = inset
        self.ipad = ipad
        self.lh = style.line_height
        self.s_head, self.s_k, self.s_txt = style.size("label"), style.size("node"), style.size("label")
        self.s_small, self.s_tag = style.size("small"), style.size("tag")
        self.smin = style.min_size
        self.has_support_word = SUPPORT_KEY in chrome_table()
        self.has_next_step_word = NEXT_STEP_KEY in chrome_table()

    def is_conf(self, rid: str) -> bool:
        return self.external and self.f.is_confidential(rid)

    def lines(self, content: str, width: float, size: float, weight: int = 400, max_lines: int | None = None,
              *, keep=None) -> int:
        kt = self.f.keep_terms if keep is None else keep
        return len(self.m.wrap(content, width, size, max_lines, weight, keep_together=kt))

    def tag_h(self, rid: str, width: float) -> float:
        key = status_tag_key(self.f, rid, self.style)
        if key is None:
            return 0.0
        return self.lines(chrome(key), width, self.s_tag, 400, 2, keep=LEGAL_TERMS) * self.lh * self.s_tag

    def entry_text_w(self) -> float:
        return self.v_w - 2 * self.inset - 2 * self.ipad

    def link_word_w(self, link: str) -> float:
        key = CONTRA_KEY if link == "contra" else SUPPORT_KEY
        if link == "support" and not self.has_support_word:
            return 0.0
        return self.m.width(chrome(key), self.s_small) + 4

    def entry_h(self, v: str, link: str) -> float:
        w = self.entry_text_w() - self.link_word_w(link)
        if self.is_conf(v):
            h = self.lines(chrome("review.court_obtained"), w, self.s_txt, keep=LEGAL_TERMS) * self.lh * self.s_txt
            h += self.tag_h(v, self.entry_text_w())
            return h + 2 * self.ipad
        h = self.lines(compose(self.f, (f"{v}.id", f"{v}.label"), "sep.space"), w, self.s_txt) * self.lh * self.s_txt
        pr = _pages_ref(self.f, v)
        if pr:
            ref, wrap = pr
            if wrap:
                h += self.lh * self.s_small
            else:
                h += self.lines(self.f.text(ref), self.entry_text_w(), self.s_small, 400, 2) * self.lh * self.s_small
        h += self.tag_h(v, self.entry_text_w())
        return h + 2 * self.ipad


def layout(facts: Facts, view: View, intent: Any, style, metrics: Metrics | None = None) -> Scene:
    """追溯矩阵排版。返回未收尾的场景（标题、图例由 legend.finalize 统一加）。"""
    m = metrics or default_metrics()
    if view.type != TYPE:
        raise SceneError(f"{view.view_id} 的图型是 {view.type}，不是 {TYPE}")
    external = view.audience in ("judge", "client")
    if external:
        bad_priv = [r for r in view.record_ids if r in facts and facts.is_privacy_restricted(r)]
        if bad_priv:
            raise SceneError(f"{view.view_id}：{', '.join(bad_priv)} 含隐私限制信息，不得进入对外版（{view.audience}）")
    it = _parse_intent(intent, facts, view)
    pl = plan(facts, view, it)
    emph = set(view.emphasis) | set(it.get("emphasis", ()))
    lh, margin, pad = style.line_height, style.spacing("margin"), style.spacing("pad")
    v_margin = margin
    k_w, q_w, v_w = K_W, Q_W, V_W
    inset, ipad, entry_gap = INSET, IPAD, ENTRY_GAP
    if "width" in it:
        tw_target = float(it["width"])
        if tw_target >= 960.0:
            k_w = 148.0
            if len(pl.rules) >= 4:
                inset, ipad, entry_gap, v_margin = 2.0, 3.0, 2.0, 10.0
            else:
                inset, ipad, entry_gap = 3.0, 4.0, 3.0
            rem = tw_target - 2 * margin - k_w
            q_w = round(rem * 0.44, 2)
            v_w = round(rem - q_w, 2)
        else:
            extra = tw_target - (2 * margin + K_W + Q_W + V_W)
            if extra > 0:
                q_w = round(Q_W + extra * 0.45, 2)
                v_w = round(V_W + extra * 0.55, 2)
            elif extra < 0:
                ratio = (tw_target - 2 * margin) / (K_W + Q_W + V_W)
                k_w, q_w, v_w = round(K_W * ratio, 2), round(Q_W * ratio, 2), round(V_W * ratio, 2)
    c = _Cells(facts, style, m, external=external, v_w=v_w, inset=inset, ipad=ipad)
    width = 2 * margin + k_w + q_w + v_w
    x_k, x_q, x_v = margin, margin + k_w, margin + k_w + q_w
    qtext_w = q_w - 2 * inset - 2 * ipad
    ktext_w = k_w - 2 * inset - 2 * ipad
    prims: list = []

    def grid(gid: str, x: float, y: float, w: float, h: float, role: str = "cell") -> Rect:
        return Rect(id=gid, role=role, x=x, y=y, w=w, h=h, layer="background", data=(("tm", "grid"),))

    def record_box(rid: str, x: float, y: float, w: float, h: float, tm: str) -> Rect:
        return Rect(id=f"tm-{tm}-{rid}", role=facts.role_key(rid), status=facts.status(rid), refs=(rid,),
                    x=x + inset, y=y + inset, w=w - 2 * inset, h=h - 2 * inset, rx=style.radius("tag"),
                    emphasis=rid in emph, data=(("tm", tm),))

    def text_in(ref, box: Box, size: float, weight: int = 400, max_lines: int | None = None, *, tid: str,
                joiner: str | None = None, role: str = "label") -> Text:
        return fill_slot(facts, ref, box, size, weight, "start", max_lines, m, id=tid, role=role, line_height=lh,
                         valign="top", joiner=joiner, min_size=c.smin)

    def tag_in(rid: str, box: Box, tid: str):
        return status_tag(facts, rid, box, style, c.s_tag, "start", m, id=tid, max_lines=2, valign="top")

    y = v_margin
    # 法条依据
    rule_label_w = k_w
    for lid in pl.rules:
        tw = q_w + v_w - 2 * inset - 2 * ipad
        th = c.lines(facts.text(f"{lid}.label"), tw, c.s_txt) * lh * c.s_txt + c.tag_h(lid, tw)
        h = max(th, lh * c.s_head) + 2 * ipad + 2 * inset
        prims.append(grid(f"tm-grid-{lid}-l", x_k, y, rule_label_w, h, "header"))
        prims.append(grid(f"tm-grid-{lid}-v", x_q, y, q_w + v_w, h))
        prims.append(chrome_slot("matrix.legal_rule", Box(x_k + pad, y, k_w - 2 * pad, h), c.s_head, 600, "start", 1,
                                 m, id=f"tm-rulehead-{lid}", role="header", line_height=lh, min_size=c.smin))
        box = record_box(lid, x_q, y, q_w + v_w, h, "rule")
        kids = [box, text_in(f"{lid}.label", Box(box.x + ipad, box.y + ipad, tw, th), c.s_txt, tid=f"tm-t-{lid}")]
        tg = tag_in(lid, Box(box.x + ipad, box.y + ipad + th - c.tag_h(lid, tw), tw, c.tag_h(lid, tw)), f"tag-{lid}") \
            if c.tag_h(lid, tw) else None
        if tg:
            kids.append(tg)
        prims.append(Group(id=f"g-{lid}", role=facts.role_key(lid), status=facts.status(lid), refs=(lid,),
                           children=tuple(kids)))
        y += h
    # 表头
    head_h = lh * c.s_head + 2 * (ipad if "width" in it and float(it["width"]) >= 960.0 else pad)
    for i, (key, x, w) in enumerate((("matrix.element", x_k, k_w), ("matrix.proposition", x_q, q_w),
                                     ("matrix.evidence", x_v, v_w))):
        prims.append(grid(f"tm-grid-head-{i + 1}", x, y, w, head_h, "header"))
        prims.append(chrome_slot(key, Box(x + pad, y, w - 2 * pad, head_h), c.s_head, 600, "start", 1, m,
                                 id=f"tm-head-{i + 1}", role="header", line_height=lh, min_size=c.smin))
    y += head_h

    # 各行高度（强调的记录用粗体，量字时按同样字重量）
    def qw(rid: str | None) -> int:
        return 600 if rid in emph else 400

    def q_lines_h(rid: str) -> float:
        if c.is_conf(rid):
            return c.lines(chrome("review.court_obtained"), qtext_w, c.s_txt, qw(rid), keep=LEGAL_TERMS) * lh * c.s_txt
        return c.lines(facts.text(f"{rid}.label"), qtext_w, c.s_txt, qw(rid)) * lh * c.s_txt

    def q_cell_h(row: Row) -> float:
        if row.kind == "empty":
            return lh * c.s_txt + 2 * ipad + 2 * inset
        return q_lines_h(row.rid) + c.tag_h(row.rid, qtext_w) + 2 * ipad + 2 * inset

    def v_cell_h(row: Row) -> float:
        if row.kind == "gap":
            head = lh * c.s_small if c.has_next_step_word else 0.0
            if c.is_conf(row.rid):
                return head + c.lines(chrome("review.court_obtained"), c.entry_text_w(), c.s_txt,
                                      keep=LEGAL_TERMS) * lh * c.s_txt + 2 * ipad + 2 * inset
            return (head + c.lines(facts.text(f"{row.rid}.detail.next_step"), c.entry_text_w(), c.s_txt) * lh * c.s_txt
                    + 2 * ipad + 2 * inset)
        entries = [(v, "support") for v in row.support] + [(v, "contra") for v in row.contra]
        if not entries:
            return lh * c.s_txt + 2 * ipad + 2 * inset
        return sum(c.entry_h(v, link) for v, link in entries) + entry_gap * (len(entries) - 1) + 2 * inset

    heights = [max(q_cell_h(r), v_cell_h(r)) for r in pl.rows]
    # 要件格放得下自己的文字：不够就把该组最后一行加高
    for k in pl.elements:
        kw = 600 if k in emph else 400
        idx = [i for i, r in enumerate(pl.rows) if r.element == k]
        need = (c.lines(facts.text(f"{k}.label"), ktext_w, c.s_k, kw) * lh * c.s_k + c.tag_h(k, ktext_w)
                + 2 * ipad + 2 * inset)
        have = sum(heights[i] for i in idx)
        if need > have:
            heights[idx[-1]] += need - have

    row_y: list[float] = []
    for h in heights:
        row_y.append(y)
        y += h
    height = y + v_margin

    # 要件（跨行）
    for k in pl.elements:
        kw = 600 if k in emph else 400
        idx = [i for i, r in enumerate(pl.rows) if r.element == k]
        top, h = row_y[idx[0]], sum(heights[i] for i in idx)
        prims.append(grid(f"tm-grid-{k}", x_k, top, k_w, h))
        box = record_box(k, x_k, top, k_w, h, "element")
        lines_h = c.lines(facts.text(f"{k}.label"), ktext_w, c.s_k, kw) * lh * c.s_k
        kids = [box, text_in(f"{k}.label", Box(box.x + ipad, box.y + ipad, ktext_w, lines_h), c.s_k, kw,
                             tid=f"tm-t-{k}")]
        th = c.tag_h(k, ktext_w)
        if th:
            kids.append(tag_in(k, Box(box.x + ipad, box.y + ipad + lines_h, ktext_w, th), f"tag-{k}"))
        prims.append(Group(id=f"g-{k}", role=facts.role_key(k), status=facts.status(k), refs=(k,),
                           children=tuple(kids)))

    # 各行
    for row, top, h in zip(pl.rows, row_y, heights):
        key = row.rid or row.element
        prims.append(grid(f"tm-grid-{key}-q", x_q, top, q_w, h))
        prims.append(grid(f"tm-grid-{key}-v", x_v, top, v_w, h))
        if row.kind == "empty":
            prims.append(chrome_slot("matrix.none", Box(x_q + inset + ipad, top + inset + ipad, qtext_w,
                                                        lh * c.s_txt), c.s_txt, 400, "start", 1, m,
                                     id=f"tm-none-{key}", role="tag", line_height=lh, about=(row.element,),
                                     min_size=c.smin, data=(("tm", "none"), ("tm-row", row.element))))
            continue
        rid = row.rid
        tm = "proposition" if row.kind == "proposition" else "gap"
        qbox = record_box(rid, x_q, top, q_w, h, tm)
        lines_h = q_lines_h(rid)
        if c.is_conf(rid):
            qtxt = chrome_slot("review.court_obtained", Box(qbox.x + ipad, qbox.y + ipad, qtext_w, lines_h),
                               c.s_txt, qw(rid), "start", None, m, id=f"tm-t-{rid}", role="label",
                               line_height=lh, valign="top", about=(rid,), min_size=c.smin)
        else:
            qtxt = text_in(f"{rid}.label", Box(qbox.x + ipad, qbox.y + ipad, qtext_w, lines_h), c.s_txt,
                           qw(rid), tid=f"tm-t-{rid}")
        kids = [qbox, qtxt]
        th = c.tag_h(rid, qtext_w)
        if th:
            kids.append(tag_in(rid, Box(qbox.x + ipad, qbox.y + ipad + lines_h, qtext_w, th), f"tag-{rid}"))
        if row.kind == "gap":
            vbox = record_box(rid, x_v, top, v_w, h, "gap-next")
            ny = vbox.y + ipad
            kids.append(vbox)
            if c.has_next_step_word:
                nh_head = lh * c.s_small
                kids.append(chrome_slot(NEXT_STEP_KEY, Box(vbox.x + ipad, ny, c.entry_text_w(), nh_head),
                                        c.s_small, 400, "start", 1, m, id=f"tm-next-head-{rid}", role="tag",
                                        line_height=lh, valign="top", about=(rid,), min_size=c.smin))
                ny += nh_head
            if c.is_conf(rid):
                nh = c.lines(chrome("review.court_obtained"), c.entry_text_w(), c.s_txt, keep=LEGAL_TERMS) * lh * c.s_txt
                kids.append(chrome_slot("review.court_obtained", Box(vbox.x + ipad, ny, c.entry_text_w(), nh),
                                        c.s_txt, 400, "start", None, m, id=f"tm-next-{rid}", role="label",
                                        line_height=lh, valign="top", about=(rid,), min_size=c.smin))
            else:
                nh = c.lines(facts.text(f"{rid}.detail.next_step"), c.entry_text_w(), c.s_txt) * lh * c.s_txt
                kids.append(text_in(f"{rid}.detail.next_step", Box(vbox.x + ipad, ny, c.entry_text_w(), nh),
                                    c.s_txt, tid=f"tm-next-{rid}"))
        prims.append(Group(id=f"g-{rid}", role=facts.role_key(rid), status=facts.status(rid), refs=(rid,),
                           children=tuple(kids)))
        if row.kind == "gap":
            continue
        entries = [(v, "support") for v in row.support] + [(v, "contra") for v in row.contra]
        if not entries:
            prims.append(Rect(id=f"tm-nonebox-{rid}", role="lane", x=x_v + inset, y=top + inset, w=v_w - 2 * inset,
                              h=h - 2 * inset, layer="background", data=(("tm", "none-box"), ("tm-row", rid))))
            prims.append(chrome_slot("matrix.none", Box(x_v + inset + ipad, top + inset + ipad, c.entry_text_w(),
                                                        lh * c.s_txt), c.s_txt, 400, "start", 1, m,
                                     id=f"tm-none-{rid}", role="tag", line_height=lh, about=(rid,),
                                     min_size=c.smin, data=(("tm", "none"), ("tm-row", rid))))
            continue
        ey = top + inset
        for v, link in entries:
            eh = c.entry_h(v, link)
            ebox = Rect(id=f"tm-ev-{rid}-{v}", role=facts.role_key(v), status=facts.status(v), refs=(v,),
                        x=x_v + inset, y=ey, w=v_w - 2 * inset, h=eh, rx=style.radius("tag"), emphasis=v in emph,
                        data=(("tm", "evidence"), ("tm-row", rid), ("tm-link", link)))
            tx, ty = ebox.x + ipad, ebox.y + ipad
            kids = [ebox]
            word_w = c.link_word_w(link)
            if word_w:
                kids.append(chrome_slot(CONTRA_KEY if link == "contra" else SUPPORT_KEY,
                                        Box(tx, ty, word_w, lh * c.s_txt), c.s_small, 400, "start", 1, m,
                                        id=f"tm-link-{rid}-{v}", role="tag", line_height=lh, about=(v,),
                                        min_size=c.smin))
            aw = c.entry_text_w() - word_w
            if c.is_conf(v):
                ah = c.lines(chrome("review.court_obtained"), aw, c.s_txt, keep=LEGAL_TERMS) * lh * c.s_txt
                kids.append(chrome_slot("review.court_obtained", Box(tx + word_w, ty, aw, ah), c.s_txt, 400, "start",
                                        None, m, id=f"tm-ev-t-{rid}-{v}", role="label", line_height=lh, valign="top",
                                        about=(v,), min_size=c.smin))
                ty += ah
            else:
                ah = c.lines(compose(facts, (f"{v}.id", f"{v}.label"), "sep.space"), aw, c.s_txt) * lh * c.s_txt
                kids.append(text_in((f"{v}.id", f"{v}.label"), Box(tx + word_w, ty, aw, ah), c.s_txt, tid=f"tm-ev-t-{rid}-{v}",
                                    joiner="sep.space"))
                ty += ah
                pr = _pages_ref(facts, v)
                if pr:
                    ref, wrap = pr
                    if wrap:
                        base = first_baseline(ty, c.s_small, lh)
                        p1 = chrome_point("source.page_prefix", tx, base, c.s_small, "start", 400, m,
                                          id=f"tm-pg1-{rid}-{v}", role="tag", line_height=lh, about=(v,), min_size=c.smin)
                        x2 = tx + m.width(chrome("source.page_prefix"), c.s_small)
                        p2 = fill_point(facts, ref, x2, base, c.s_small, "start", 400, m, id=f"tm-pg2-{rid}-{v}",
                                        role="tag", line_height=lh, min_size=c.smin)
                        x3 = x2 + m.width(facts.text(ref), c.s_small)
                        p3 = chrome_point("source.page_suffix", x3, base, c.s_small, "start", 400, m,
                                          id=f"tm-pg3-{rid}-{v}", role="tag", line_height=lh, about=(v,), min_size=c.smin)
                        if x3 + m.width(chrome("source.page_suffix"), c.s_small) > tx + c.entry_text_w() + 1e-6:
                            raise Overflow(f"{v} 的页码“{facts.text(ref)}”太长，证据格放不下", text=facts.text(ref),
                                           width=c.entry_text_w(), size=c.s_small)
                        kids += [p1, p2, p3]
                        ty += lh * c.s_small
                    else:
                        ph = c.lines(facts.text(ref), c.entry_text_w(), c.s_small, 400, 2) * lh * c.s_small
                        kids.append(fill_slot(facts, ref, Box(tx, ty, c.entry_text_w(), ph), c.s_small, 400, "start", 2, m,
                                              id=f"tm-pg-{rid}-{v}", role="tag", line_height=lh, valign="top",
                                              min_size=c.smin))
                        ty += ph
            th = c.tag_h(v, c.entry_text_w())
            if th:
                kids.append(tag_in(v, Box(tx, ty, c.entry_text_w(), th), f"tag-{rid}-{v}"))
            prims.append(Group(id=f"g-{rid}-{v}", role=facts.role_key(v), status=facts.status(v), refs=(v,),
                               children=tuple(kids)))
            ey += eh + entry_gap
    return Scene(view.view_id, TYPE, width, height, tuple(prims), meta=(("tm-elements", ",".join(pl.elements)),))


# ---------------------------------------------------------------------------
# 结构检查
# ---------------------------------------------------------------------------

def _span(p) -> tuple[float, float]:
    return p.y, p.y + p.h


@register_proportion(TYPE)
def check_structure(ctx: Ctx) -> list[Finding]:
    f = ctx.facts
    out: list[Finding] = []
    rects = [p for p in ctx.leaves if isinstance(p, Rect)]
    elem = {ctx.primary(p): p for p in rects if p.data_get("tm") == "element" and ctx.primary(p)}
    props = {ctx.primary(p): p for p in rects if p.data_get("tm") == "proposition" and ctx.primary(p)}
    gaps = {ctx.primary(p): p for p in rects if p.data_get("tm") == "gap" and ctx.primary(p)}
    evid = [p for p in rects if p.data_get("tm") == "evidence"]
    nones = {p.data_get("tm-row") for p in ctx.texts if p.data_get("tm") == "none"}
    if not elem:
        return [ctx.finding("structure.trace_empty", "追溯矩阵上没有要件格")]

    def inside(inner, outer) -> bool:
        a0, a1 = _span(inner)
        b0, b1 = _span(outer)
        return a0 >= b0 - TOL and a1 <= b1 + TOL

    for q, box in props.items():
        k = f.get(q).detail.get("element_ref")
        kb = elem.get(k)
        if kb is None or not inside(box, kb) or box.x < kb.x + kb.w - TOL:
            out.append(ctx.finding("structure.trace_group", f"命题 {q} 应在要件 {k} 那一组（跨行范围）的右侧", (box.id,), (q, k)))
    drawn_v = {ctx.primary(p) for p in evid} - {None}
    pairs_drawn: set[tuple[str, str, str]] = set()
    for p in evid:
        v, q, link = ctx.primary(p), p.data_get("tm-row"), p.data_get("tm-link")
        qb = props.get(q)
        if v is None or qb is None:
            out.append(ctx.finding("structure.trace_link", f"证据格 {p.id} 所在的命题行 {q} 不在图上", (p.id,)))
            continue
        sup, con = links(f, q, sorted(drawn_v))
        actual = "support" if v in sup else ("contra" if v in con else None)
        if actual is None:
            out.append(ctx.finding("structure.trace_link", f"事实表里 {v} 与命题 {q} 没有支持或反证关系，却画在同一行",
                                   (p.id,), (v, q)))
        elif actual != link:
            out.append(ctx.finding("structure.trace_link", f"{v} 对 {q} 是 {actual}，图上标成 {link}", (p.id,), (v, q)))
        if not inside(p, qb) or p.x < qb.x + qb.w - TOL:
            out.append(ctx.finding("structure.trace_row", f"证据格 {p.id} 不在命题 {q} 那一行", (p.id, qb.id), (v, q)))
        # 核验证据格内的“支持”/“反证”文字标注与事实关系一致（反证不得冒充支持）
        box_texts = [t for t in ctx.texts if ctx.block(t) is not None and p.box.contains(ctx.block(t), TOL)]
        has_contra_tag = any(t.chrome_key == CONTRA_KEY for t in box_texts)
        has_support_tag = any(t.chrome_key == SUPPORT_KEY for t in box_texts)
        if actual == "contra" and not has_contra_tag:
            out.append(ctx.finding("structure.trace_link",
                                   f"{v} 对 {q} 是反证，但证据格 {p.id} 缺少“反证”（{CONTRA_KEY}）标注",
                                   (p.id,), (v, q)))
        if actual == "support" and has_contra_tag:
            out.append(ctx.finding("structure.trace_link",
                                   f"{v} 对 {q} 是支持证据，但证据格 {p.id} 错标成了“反证”",
                                   (p.id,), (v, q)))
        if actual == "contra" and has_support_tag:
            out.append(ctx.finding("structure.trace_link",
                                   f"{v} 对 {q} 是反证，证据格 {p.id} 不得标成“支持”",
                                   (p.id,), (v, q)))
        pairs_drawn.add((q, v, link))
    for q in props:
        sup, con = links(f, q, sorted(drawn_v))
        need = {(q, v, "support") for v in sup} | {(q, v, "contra") for v in con}
        missing = sorted(need - pairs_drawn)
        if missing:
            out.append(ctx.finding("structure.trace_missing",
                                   f"命题 {q} 的证据没有全画在它那一行：{', '.join(v for _, v, _ in missing)}", refs=(q,)))
        if not need and q not in nones:
            out.append(ctx.finding("structure.trace_gap_unmarked", f"命题 {q} 没有证据，那一行必须写“未见证据”", refs=(q,)))
        if need and q in nones:
            out.append(ctx.finding("structure.trace_gap_unmarked", f"命题 {q} 有证据，却写了“未见证据”", refs=(q,)))
    for g, box in gaps.items():
        rec = f.get(g)
        anchors = [x for x in list(rec.get("context_refs") or ()) + list(rec.get("support_refs") or ())
                   if x in elem or x in props]
        k = None
        if anchors:
            a = anchors[0]
            k = a if a in elem else f.get(a).detail.get("element_ref")
        kb = elem.get(k)
        if kb is None or not inside(box, kb):
            out.append(ctx.finding("structure.trace_group", f"缺口 {g} 应在它挂靠的要件 {k} 那一组里", (box.id,), (g,)))
    return out
