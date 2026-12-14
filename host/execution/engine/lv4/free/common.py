"""自由型图（relation 关系、venn 维恩、flowchart 流程、state 状态、swimlane 泳道）的共用部分。

- 记录之间的关联：哪些记录可以给某个元素提供文字（linked_records），泳道归属（lane_owner），
  维恩集合成员（set_members），分组归属（belongs）。这些都只按事实表的结构化字段推，不猜。
- 几何的解析结果（GNode / GEdge / GRegion / Geometry），validate 与 fallback 共用。
- 文字竖排（副标、主文字、状态标注词依次排在一个槽位里）：stack_texts / measure_stack。

本模块不画图、不校验；校验在 validate.py，兜底排版在 fallback.py。
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from ..errors import Overflow
from ..fill import chrome, chrome_slot, compose, fill_slot, status_tag_key
from ..measure import LEGAL_TERMS, Metrics
from ..model import RID_RE, STATUS_WEAKNESS, Facts, parse_ref
from ..scene import Box, Text

FREE_TYPES = ("relation", "venn", "flowchart", "state", "swimlane")
GEOMETRY_SCHEMA = "lv4.geometry/v0.1"
SCHEMA_PATH = Path(__file__).resolve().parent / "geometry.schema.json"

# 对称关系：没有方向，画线不带箭头，几何里起止两端可以互换
SYMMETRIC_VERBS = frozenset({"配偶", "共同被执行"})
# 可作维恩集合的记录类别（成员见 set_members）
SET_KINDS = ("case", "element", "evidence", "stage")
# 可作分组（有记录的矩形分区）的记录类别（成员见 belongs）
GROUP_KINDS = ("case", "party", "stage", "element", "asset")
RECORD_SHAPES = ("rect", "round", "ellipse", "circle", "diamond")
PSEUDO_SHAPES = ("start", "end")
# 图上文字只取“显示字段”：label、short_label、detail.*；来源文书只取标题、案号、法院
TEXT_FIELDS = ("label", "short_label", "detail")
SOURCE_TEXT_FIELDS = ("title", "case_no", "court")
# 日期未知事项的分隔带只能用这个固定用语作标签
UNKNOWN_BAND_KEY = "date.unknown_group"
BAND_CHROME_KEYS = (UNKNOWN_BAND_KEY,)

# 文字排版令牌（字号取风格令牌里的名字；行高取风格令牌 line_height）
NODE_LABEL = ("node", 400, "label")        # (字号令牌, 字重, 文字角色)
NODE_SUB = ("small", 400, "tick")
EDGE_LABEL = ("label", 400, "label")
REGION_LABEL = ("label", 600, "lane_label")
SET_LABEL = ("node", 600, "label")
TAG_SIZE = "tag"
LABEL_GAP = 6.0          # 连线文字与线之间的空隙（diagram-design：6–10px）
ENDPOINT_TOL = 4.0       # 连线端点离节点边框的容差（与 checks 的接线检查一致）


# ---------------------------------------------------------------------------
# 几何 schema
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def geometry_schema() -> Mapping[str, Any]:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def schema_problems(instance: Any) -> list[str]:
    from jsonschema import Draft202012Validator

    validator = Draft202012Validator(geometry_schema())
    out = []
    for err in sorted(validator.iter_errors(instance), key=lambda e: [str(p) for p in e.absolute_path]):
        where = "/".join(str(p) for p in err.absolute_path) or "(根)"
        out.append(f"{where}：{err.message}")
    return out


# ---------------------------------------------------------------------------
# 记录之间的关联
# ---------------------------------------------------------------------------

def _rid(v: Any, facts: Facts) -> str | None:
    return v if isinstance(v, str) and RID_RE.match(v) and v in facts else None


def linked_records(facts: Facts, rid: str) -> tuple[str, ...]:
    """与 rid 直接关联的记录（按结构化字段，不猜）。给元素配文字时，只许用本记录或这些记录的字段。"""
    r = facts.get(rid)
    d = r.detail
    out: list[str] = []

    def add(v: Any) -> None:
        x = _rid(v, facts)
        if x and x != rid and x not in out:
            out.append(x)

    if r.kind in ("relation", "flow"):
        add(d.get("from"))
        add(d.get("to"))
        if r.kind == "flow":
            add(d.get("amount_ref"))
    elif r.kind == "event":
        add(d.get("actor"))
        add(d.get("target"))
    elif r.kind == "case":
        for p in d.get("parties") or ():
            add(p)
        add(d.get("court"))
    elif r.kind == "document":
        add(d.get("case_ref"))
    elif r.kind == "evidence":
        for q in d.get("proves") or ():
            add(q)
    elif r.kind == "proposition":
        add(d.get("element_ref"))
    elif r.kind == "period":
        add(d.get("legal_rule_ref"))
    elif r.kind == "amount":
        for c in d.get("components") or ():
            add(c.get("ref"))
    elif r.kind == "element":
        for x in d.get("legal_rule_refs") or ():
            add(x)
    elif r.kind == "gap":
        for x in r.get("context_refs") or ():
            add(x)
    add(r.get("case_ref"))
    for x in r.get("support_refs") or ():
        add(x)
    return tuple(out)


def linked_docs(facts: Facts, rid: str) -> frozenset[str]:
    """rid 的来源文书编号（sources 里的 doc_id 与 detail.doc_ref）。"""
    r = facts.get(rid)
    docs = {s["doc_id"] for s in r.sources}
    dr = r.detail.get("doc_ref")
    if isinstance(dr, str):
        docs.add(dr)
    return frozenset(docs)


# 关联记录只许借“名称”：主体名称、案号（案件的 label）、标的物名称。别的记录的 label 是另一条事实的整句陈述，
# 借过来会装进本元素的线型里（红队：恢复执行的实线框里写进了律师陈述的原文，框旁没有任何标注）。
NAME_KINDS = ("party", "case", "asset")


def text_ref_problem(facts: Facts, ref: str, owner: str | None) -> str | None:
    """元素 owner（记录编号；无记录的元素为 None）能不能用引用 ref 作文字。返回问题说明或 None。

    - 本记录：显示字段 label、short_label、detail.*；
    - 直接关联的记录（linked_records）：主体、案件可借名称（label/short_label）和 detail.*，其余记录只许借 detail.*
      （日期、动作、金额这类结构字段），不许借它的 label；而且它的事实状态不能比本元素的主记录弱
      （弱状态的内容装进强状态的线型里，旁边又没有它的标注词）；
    - 来源文书：只许本记录出处文书的 title、case_no、court。"""
    try:
        p = parse_ref(ref)
    except Exception as exc:  # RefError
        return str(exc)
    if not p.path:
        return f"{ref} 是裸编号，不能取字（要写到字段，如 {ref}.label）"
    if owner is None:
        return f"没有记录的元素不能用事实表文字 {ref}"
    if p.kind == "source":
        if p.id not in linked_docs(facts, owner):
            return f"来源文书 {p.id} 不是 {owner} 的出处，不能给它配文字"
        if len(p.path) != 1 or p.path[0] not in SOURCE_TEXT_FIELDS:
            return f"来源文书只能取 {'、'.join(SOURCE_TEXT_FIELDS)}，不能取 {'.'.join(p.path)}"
    else:
        if p.id != owner:
            if p.id not in linked_records(facts, owner):
                return f"{p.id} 与 {owner} 没有直接关联，不能给它配文字（只能用本记录或与之直接关联的记录）"
            other = facts.get(p.id)
            if p.path[0] in ("label", "short_label") and other.kind not in NAME_KINDS:
                return (f"{p.id} 是{other.kind}：关联记录只能借主体名称、案号或 detail 里的结构字段，"
                        f"不能借它的 {p.path[0]}（那是另一条事实的陈述）")
            ws, wo = STATUS_WEAKNESS[facts.status(p.id)], STATUS_WEAKNESS[facts.status(owner)]
            if ws > wo:
                return (f"{p.id} 的事实状态是 {facts.status(p.id)}，比 {owner}（{facts.status(owner)}）弱，"
                        f"不能把它的字装进 {owner} 的线型里（那条记录要单独画、单独标注）")
            if facts.is_computed(p.id) and facts.status(owner) == "confirmed" and not facts.is_computed(owner):
                return (f"{p.id} 是计算所得（可复算），不能借给不带计算标注的纯文书支持记录 {owner}")
        if p.path[0] not in TEXT_FIELDS:
            return f"字段 {p.path[0]} 不能上图（只允许 {'、'.join(TEXT_FIELDS)}.*）"
    try:
        facts.text(ref)
    except Exception as exc:  # RefError：取不到或不是文字
        return getattr(exc, "message", str(exc))
    return None


# 有方向含义的连接词（“至”“—”）：只许连接同一记录的起止两项，或关系／流向的起点→终点主体名称（红队：
# 资金流向乙某→丁某，几何把文字拼成“丁某至乙某至48,000.00”，与事实相反）
DIRECTIONAL_JOINERS = ("sep.to", "sep.dash")
RANGE_PAIRS = (("detail.start", "detail.end"), ("detail.since", "detail.until"),
               ("detail.period.start", "detail.period.end"))


def composition_problem(facts: Facts, owner: str | None, refs: Sequence[str], joiner: str | None) -> str | None:
    """多个引用拼成一段文字时，只许固定的组合：有方向的连接词只用于同一记录的起止、或 from→to 的主体名称；
    无方向的连接词里出现关系／流向两端的主体名称时，先后也要与 from→to 一致。返回问题说明或 None。"""
    if len(refs) < 2:
        return None
    try:
        parsed = [parse_ref(r) for r in refs]
    except Exception as exc:  # RefError
        return str(exc)

    def path_of(x) -> str:
        return ".".join(x.path).split("|")[0]

    rec = facts.get(owner) if owner and owner in facts else None
    ends = (rec.detail.get("from"), rec.detail.get("to")) if rec is not None and rec.kind in ("relation", "flow") else None

    def is_name(x) -> bool:
        return x.kind == "record" and x.path and x.path[0] in ("label", "short_label")

    if joiner in DIRECTIONAL_JOINERS:
        if len(parsed) == 2:
            a, b = parsed
            if a.kind == b.kind == "record" and a.id == b.id and (path_of(a), path_of(b)) in RANGE_PAIRS:
                return None
            if ends is not None and is_name(a) and is_name(b) and (a.id, b.id) == ends:
                return None
        return ("有方向的连接词（至、—）只能连接同一条记录的起止两项（start→end、since→until），"
                "或关系／资金流向起点→终点的主体名称（次序与 from→to 一致）")
    if ends is not None:
        names = [x.id for x in parsed if is_name(x) and x.id in ends]
        if ends[0] in names and ends[1] in names and names.index(ends[0]) > names.index(ends[1]):
            return f"文字里主体名称的先后（{'、'.join(names)}）与 {owner} 的方向 {ends[0]}→{ends[1]} 相反"
    return None


def lane_owner(facts: Facts, rid: str) -> str | None:
    """泳道归属：事件归执行主体（actor），关系、资金流向归起点主体。其余没有泳道。"""
    r = facts.get(rid)
    if r.kind == "event":
        v = _rid(r.detail.get("actor"), facts)
    elif r.kind in ("relation", "flow"):
        v = _rid(r.detail.get("from"), facts)
    else:
        v = None
    return v if v and facts.get(v).kind == "party" else None


def set_members(facts: Facts, set_rid: str) -> frozenset[str]:
    """维恩集合的成员：案件 -> 当事人（含以记录编号写的法院）；要件 -> 挂在其下的事实命题；
    证据 -> 它证明的命题；阶段 -> stage_key 相同的事件。"""
    r = facts.get(set_rid)
    d = r.detail
    out: set[str] = set()
    if r.kind == "case":
        for p in d.get("parties") or ():
            if _rid(p, facts):
                out.add(p)
        if _rid(d.get("court"), facts):
            out.add(d["court"])
    elif r.kind == "element":
        out = {q.id for q in facts.by_kind("proposition") if q.detail.get("element_ref") == set_rid}
    elif r.kind == "evidence":
        out = {q for q in d.get("proves") or () if _rid(q, facts)}
    elif r.kind == "stage":
        key = d.get("stage_key")
        out = {e.id for e in facts.by_kind("event") if key and e.get("stage_key") == key}
    return frozenset(out)


def belongs(facts: Facts, rid: str, group_rid: str) -> bool:
    """rid 是否属于分组 group_rid（矩形分区，有记录）。"""
    g = facts.get(group_rid)
    r = facts.get(rid)
    if g.kind == "case":
        if rid in set_members(facts, group_rid):
            return True
        return r.get("case_ref") == group_rid or r.detail.get("case_ref") == group_rid
    if g.kind == "party":
        return lane_owner(facts, rid) == group_rid
    if g.kind in ("stage", "element"):
        return rid in set_members(facts, group_rid)
    return False


def event_stage(facts: Facts, rid: str) -> str | None:
    """事件所属的执行主线阶段键（记录上的 stage_key）。"""
    v = facts.get(rid).get("stage_key")
    return v if isinstance(v, str) and v else None


def stage_key(facts: Facts, rid: str) -> str | None:
    v = facts.get(rid).detail.get("stage_key")
    return v if isinstance(v, str) and v else None


def known_bounds(facts: Facts, rid: str) -> tuple[int, int] | None:
    """记录主日期覆盖的首末日序号；日期未知或没有主日期返回 None。"""
    d = facts.date(rid)
    if d is None or not d.known:
        return None
    return d.ordinal_bounds()


def strictly_before(facts: Facts, a: str, b: str) -> bool | None:
    """a 是否严格早于 b（a 的末日 < b 的首日）。任一日期未知返回 None。"""
    ba, bb = known_bounds(facts, a), known_bounds(facts, b)
    if ba is None or bb is None:
        return None
    return ba[1] < bb[0]


# ---------------------------------------------------------------------------
# 连线规则：连线的语义、箭头、角色全部由代码按记录与端点推出，几何里不许写
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EdgeRule:
    kind: str          # relation / flow / transition / order / time / pseudo
    semantic: str      # scene 连线语义
    arrow_end: bool
    role: str          # 风格角色键


def edge_role(facts: Facts, ref: str | None) -> str:
    return facts.role_key(ref) if ref else "connector"


# ---------------------------------------------------------------------------
# 解析后的几何
# ---------------------------------------------------------------------------

def _refs(v: Any) -> tuple[str, ...]:
    if v is None:
        return ()
    if isinstance(v, str):
        return (v,)
    return tuple(v)


def _box(v: Any) -> Box | None:
    return None if v is None else Box(float(v[0]), float(v[1]), float(v[2]), float(v[3]))


@dataclass(frozen=True)
class GNode:
    id: str
    ref: str | None
    shape: str
    x: float
    y: float
    w: float
    h: float
    role: str | None
    label: tuple[str, ...]
    joiner: str | None
    sub: str | None
    label_box: Box | None

    @property
    def box(self) -> Box:
        return Box(self.x, self.y, self.w, self.h)

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2

    @property
    def pseudo(self) -> bool:
        return self.shape in PSEUDO_SHAPES


@dataclass(frozen=True)
class GEdge:
    id: str
    ref: str | None
    src: str
    dst: str
    points: tuple[tuple[float, float], ...] | None
    role: str | None
    label: tuple[str, ...]
    joiner: str | None
    label_box: Box | None


@dataclass(frozen=True)
class GRegion:
    id: str
    ref: str | None
    shape: str
    x: float
    y: float
    w: float
    h: float
    role: str | None
    label: tuple[str, ...]
    chrome_key: str | None
    joiner: str | None
    label_box: Box | None

    @property
    def box(self) -> Box:
        return Box(self.x, self.y, self.w, self.h)

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2


@dataclass(frozen=True)
class Geometry:
    view_id: str
    type: str
    width: float
    height: float
    nodes: tuple[GNode, ...]
    edges: tuple[GEdge, ...]
    regions: tuple[GRegion, ...]

    def node(self, nid: str) -> GNode | None:
        for n in self.nodes:
            if n.id == nid:
                return n
        return None


def parse_geometry(g: Mapping[str, Any]) -> Geometry:
    """把（已过 schema 的）几何 JSON 转成不可变对象。"""
    nodes = []
    for n in g.get("nodes") or ():
        nodes.append(GNode(
            id=n["id"], ref=n.get("ref"), shape=n["shape"], x=float(n["x"]), y=float(n["y"]),
            w=float(n["w"]), h=float(n["h"]), role=n.get("role"), label=_refs(n.get("label_ref")),
            joiner=n.get("joiner"), sub=n.get("sublabel_ref"), label_box=_box(n.get("label_box"))))
    edges = []
    for e in g.get("edges") or ():
        pts = e.get("points")
        edges.append(GEdge(
            id=e["id"], ref=e.get("ref"), src=e["from"], dst=e["to"],
            points=None if pts is None else tuple((float(p[0]), float(p[1])) for p in pts),
            role=e.get("role"), label=_refs(e.get("label_ref")), joiner=e.get("joiner"),
            label_box=_box(e.get("label_box"))))
    regions = []
    for r in g.get("regions") or ():
        refs = _refs(r.get("label_ref"))
        chrome_key = None
        if len(refs) == 1 and refs[0].startswith("chrome:"):
            chrome_key, refs = refs[0][len("chrome:"):], ()
        regions.append(GRegion(
            id=r["id"], ref=r.get("ref"), shape=r.get("shape", "rect"), x=float(r["x"]), y=float(r["y"]),
            w=float(r["w"]), h=float(r["h"]), role=r.get("role"), label=refs, chrome_key=chrome_key,
            joiner=r.get("joiner"), label_box=_box(r.get("label_box"))))
    return Geometry(g["view_id"], g["type"], float(g["canvas"]["w"]), float(g["canvas"]["h"]),
                    tuple(nodes), tuple(edges), tuple(regions))


# ---------------------------------------------------------------------------
# 形状几何
# ---------------------------------------------------------------------------

def round_rx(style, h: float) -> float:
    return min(h / 2, 2 * style.radius("node"))


def inner_box(shape: str, box: Box, style) -> Box:
    """形状里放文字的内接框。"""
    pad = style.spacing("pad")
    if shape == "rect":
        return box.inset(pad, pad)
    if shape == "round":
        rx = round_rx(style, box.h)
        return box.inset(pad + rx * 0.3, pad)
    if shape in ("ellipse", "circle"):
        hw, hh = box.w / 2 / math.sqrt(2), box.h / 2 / math.sqrt(2)
        return Box(box.cx - hw, box.cy - hh, 2 * hw, 2 * hh).inset(2, 2)
    if shape == "diamond":
        return Box(box.cx - box.w / 4, box.cy - box.h / 4, box.w / 2, box.h / 2).inset(2, 2)
    raise ValueError(f"形状 {shape} 没有内接框")


def ellipse_inside(cx: float, cy: float, rx: float, ry: float, b: Box, margin: float = 0.0) -> bool:
    """矩形 b 是否整个落在椭圆内（四角都在内，且留 margin）。"""
    for x, y in ((b.x, b.y), (b.right, b.y), (b.x, b.bottom), (b.right, b.bottom)):
        if ((x - cx) / max(rx - margin, 1e-9)) ** 2 + ((y - cy) / max(ry - margin, 1e-9)) ** 2 > 1.0:
            return False
    return True


def ellipse_outside(cx: float, cy: float, rx: float, ry: float, b: Box, margin: float = 0.0) -> bool:
    """矩形 b 是否整个落在椭圆外（取矩形上离椭圆中心最近的点判断；按放大 margin 的椭圆算）。"""
    px = min(max(cx, b.x), b.right)
    py = min(max(cy, b.y), b.bottom)
    if b.contains_point(cx, cy):
        return False
    # 最近点在放大椭圆之外即可（对圆是精确判断；对椭圆，再沿四边取样核一遍）
    if ((px - cx) / (rx + margin)) ** 2 + ((py - cy) / (ry + margin)) ** 2 <= 1.0:
        return False
    for (x0, y0), (x1, y1) in (((b.x, b.y), (b.right, b.y)), ((b.right, b.y), (b.right, b.bottom)),
                               ((b.right, b.bottom), (b.x, b.bottom)), ((b.x, b.bottom), (b.x, b.y))):
        for k in range(33):
            t = k / 32
            x, y = x0 + (x1 - x0) * t, y0 + (y1 - y0) * t
            if ((x - cx) / (rx + margin)) ** 2 + ((y - cy) / (ry + margin)) ** 2 <= 1.0:
                return False
    return True


# ---------------------------------------------------------------------------
# 文字竖排
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TextItem:
    """槽位里的一段文字：refs（事实表引用）或 chrome（固定用语键）；tag_for 非空时是该记录的状态标注词。"""

    id: str
    size: float
    weight: int
    role: str
    refs: tuple[str, ...] = ()
    joiner: str | None = None
    chrome_key: str | None = None
    tag_for: str | None = None
    max_lines: int | None = None

    def content(self, facts: Facts) -> str:
        if self.tag_for is not None or self.chrome_key is not None:
            return chrome(self.chrome_key)
        return compose(facts, self.refs, self.joiner)


def measure_items(facts: Facts, items: Sequence[TextItem], width: float, metrics: Metrics,
                  line_height: float, *, use_keep: bool = True) -> list[tuple[tuple[str, ...], float, float]]:
    """各段文字在宽 width 下换行的结果：[(行, 最宽一行的宽, 高)]。放不下抛 Overflow。"""
    out = []
    for it in items:
        keep = (LEGAL_TERMS if it.chrome_key is not None else facts.keep_terms) if use_keep else ()
        lines = metrics.wrap(it.content(facts), width, it.size, it.max_lines, it.weight, keep_together=keep)
        w = max(metrics.width(line, it.size, it.weight) for line in lines)
        out.append((lines, w, len(lines) * line_height * it.size))
    return out


def stack_size(facts: Facts, items: Sequence[TextItem], max_width: float, metrics: Metrics,
               line_height: float) -> tuple[float, float]:
    """在不超过 max_width 的前提下，各段文字竖排所需的 (宽, 高)。"""
    if not items:
        return 0.0, 0.0
    m = measure_items(facts, items, max_width, metrics, line_height)
    return max(w for _, w, _ in m), sum(h for _, _, h in m)


def stack_texts(facts: Facts, items: Sequence[TextItem], box: Box, style, metrics: Metrics, *,
                align: str = "middle") -> list[Text]:
    """把各段文字依次竖排进槽位 box（整体垂直居中）。软整体导致超高时自动回退常规断行，不新增拒收；
    常规断行仍放不下抛 Overflow，绝不截断。"""
    if not items:
        return []
    lh = style.line_height
    use_keep = True
    measured = measure_items(facts, items, box.w, metrics, lh, use_keep=True)
    total = sum(h for _, _, h in measured)
    if total > box.h + 1e-6:
        fallback = measure_items(facts, items, box.w, metrics, lh, use_keep=False)
        fb_total = sum(h for _, _, h in fallback)
        if fb_total <= box.h + 1e-6:
            measured, total, use_keep = fallback, fb_total, False
        else:
            content = "／".join(it.content(facts) for it in items)
            raise Overflow(f"“{content}”竖排需要高 {fb_total:.1f}px，槽位只有 {box.h:.1f}px",
                           text=content, width=box.w, size=items[0].size, needed=fb_total)
    top = box.y + (box.h - total) / 2
    out: list[Text] = []
    for it, (_, _, h) in zip(items, measured):
        slot = Box(box.x, top, box.w, h)
        kt = None if use_keep else ()
        if it.chrome_key is not None:
            # 状态标注词与固定用语：about 记下所标注的记录（检查器据此核“文字＋线型”双重标注）
            about = (it.tag_for,) if it.tag_for is not None else ()
            t = chrome_slot(it.chrome_key, slot, it.size, it.weight, align, None, metrics, id=it.id, role=it.role,
                            line_height=lh, about=about, min_size=style.min_size, keep_together=kt)
        else:
            t = fill_slot(facts, it.refs, slot, it.size, it.weight, align, None, metrics, id=it.id, role=it.role,
                          line_height=lh, joiner=it.joiner, min_size=style.min_size, keep_together=kt)
        out.append(t)
        top += h
    return out


def tag_item(facts: Facts, rid: str | None, eid: str, style) -> TextItem | None:
    """非 confirmed（或可复算计算所得）记录的状态/计算标注词（固定用语，about=该记录）。无标注返回 None。"""
    if rid is None:
        return None
    key = status_tag_key(facts, rid, style)
    if key is None:
        return None
    return TextItem(id=f"{eid}.tag", size=style.size(TAG_SIZE), weight=400, role="tag", chrome_key=key,
                    tag_for=rid)


def label_item(eid: str, refs: Sequence[str], joiner: str | None, spec: tuple[str, int, str], style,
               suffix: str = "label") -> TextItem:
    size_name, weight, role = spec
    return TextItem(id=f"{eid}.{suffix}", size=style.size(size_name), weight=weight, role=role, refs=tuple(refs),
                    joiner=joiner)


def chrome_item(eid: str, key: str, spec: tuple[str, int, str], style) -> TextItem:
    size_name, weight, role = spec
    return TextItem(id=f"{eid}.label", size=style.size(size_name), weight=weight, role=role, chrome_key=key)


def node_items(facts: Facts, n: GNode, style, *, external: bool = False) -> list[TextItem]:
    """节点里依次竖排的文字：副标（小字）、主文字、状态标注词。对外版保密记录只显示固定用语。"""
    items: list[TextItem] = []
    if external and n.ref is not None and facts.is_confidential(n.ref):
        size_name, weight, role = NODE_LABEL
        items.append(TextItem(id=f"{n.id}.label", size=style.size(size_name), weight=weight, role=role,
                              chrome_key="review.court_obtained", tag_for=n.ref))
        tag = tag_item(facts, n.ref, n.id, style)
        if tag:
            items.append(tag)
        return items
    if n.sub:
        items.append(label_item(n.id, (n.sub,), None, NODE_SUB, style, suffix="sub"))
    if n.label:
        items.append(label_item(n.id, n.label, n.joiner, NODE_LABEL, style))
    tag = tag_item(facts, n.ref, n.id, style)
    if tag:
        items.append(tag)
    return items


def edge_items(facts: Facts, e: GEdge, style, *, external: bool = False) -> list[TextItem]:
    items: list[TextItem] = []
    if external and e.ref is not None and facts.is_confidential(e.ref):
        size_name, weight, role = EDGE_LABEL
        items.append(TextItem(id=f"{e.id}.label", size=style.size(size_name), weight=weight, role=role,
                              chrome_key="review.court_obtained", tag_for=e.ref))
        tag = tag_item(facts, e.ref, e.id, style)
        if tag:
            items.append(tag)
        return items
    if e.label:
        items.append(label_item(e.id, e.label, e.joiner, EDGE_LABEL, style))
    tag = tag_item(facts, e.ref, e.id, style)
    if tag:
        items.append(tag)
    return items


def region_items(facts: Facts, r: GRegion, style, spec: tuple[str, int, str] = REGION_LABEL, *,
                 external: bool = False) -> list[TextItem]:
    items: list[TextItem] = []
    if external and r.ref is not None and facts.is_confidential(r.ref):
        size_name, weight, role = spec
        items.append(TextItem(id=f"{r.id}.label", size=style.size(size_name), weight=weight, role=role,
                              chrome_key="review.court_obtained", tag_for=r.ref))
        tag = tag_item(facts, r.ref, r.id, style)
        if tag:
            items.append(tag)
        return items
    if r.chrome_key:
        items.append(chrome_item(r.id, r.chrome_key, spec, style))
    elif r.label:
        items.append(label_item(r.id, r.label, r.joiner, spec, style))
    tag = tag_item(facts, r.ref, r.id, style)
    if tag:
        items.append(tag)
    return items


def ceil_to(v: float, step: float) -> float:
    return math.ceil(v / step - 1e-9) * step


def r2(v: float) -> float:
    """几何 JSON 里的坐标统一保留两位小数（与渲染器的数字格式一致，保证确定性）。"""
    out = round(float(v) + 0.0, 2)
    return 0.0 if out == 0 else out


def iter_points(points: Iterable[tuple[float, float]]) -> list[list[float]]:
    return [[r2(x), r2(y)] for x, y in points]
