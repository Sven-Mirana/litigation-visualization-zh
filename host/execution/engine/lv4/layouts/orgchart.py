"""组织结构图（规则型）：主体层级或案件层级，上下分层，连线走直角折线。

两种模式（排版意图 mode）：
- party（主体层级，默认）：节点 = 选图清单里的主体（P），连线 = 选图清单里的关系（R，detail.from → to）。
  分层（tiering）：
    relation（默认）：按关系方向取最长路径分层（from 在上，to 在下），成环即拒画；
    role：按主体角色分层——法院、公安、检察 / 申请执行人、代理律师 / 被执行人 / 案外人、银行、其他；
    也可以在意图里直接给 tiers（每层的主体编号列表）。同一层两个主体之间的关系：标签框挂在这两个主体下方的通道层，
    两个主体各引一条线下来接到标签框上。
- case（案件层级）：节点 = 选图清单里的案件（C），连线 = 意图 links 里的 [上级案件, 下级案件, 依据记录]，
  依据关系须指明双方，或由事件所属案及引文中的另一案号共同证明。仅有上下文支持的唯一候选只画推断虚线；
  图上连线的线型和标注都按依据记录（文书支持的实线，推断的长划线加“推断”……）。
  上下级不信意图：按事实表的案件类型（detail.case_type）推——审判（民初→民终→民再）在上，执行（执）其次，
  执行中派生的（执异、执恢、执复、执监）再次，由执行移送的刑事案（刑初→刑终）最下；links 与之矛盾、或两案的
  上下级推不出来（类型不在表里、同级），一律拒画（红队：把执异案画在最上、民初案画在最下，检查器拿意图当期望，零错误）。

每条关系（或依据记录）画成一个小标签框，夹在两层之间：上层节点 → 标签框 → 下层节点，两段直角折线；
关系跨多层时，中间各层留出通道（虚拟节点），连线不穿过任何节点框。
主体模式箭头指向关系的 to 一方（关系有方向，如“持股”）；案件模式箭头指向下级案件。

文字全部来自事实表：节点名 = <P|C>.label，主体角色 = <P>.detail.role，案件类型 = <C>.detail.case_type，
关系 = <R>.label（意图 edge_text="verb" 时用 <R>.detail.verb），依据 = <记录>.label。

排版意图：
  {"schema": "lv4.intent/v0.1", "view_id": "client-04", "type": "orgchart",
   "mode": "party", "tiering": "relation", "edge_text": "label",
   "tiers": [["P002"], ["P003", "P008"]],          # 可省
   "links": [["C001", "C002", "E003"]],             # case 模式必填
   "order": ["P003", "P008"],                       # 可省：初始顺序与并列时的先后
   "emphasis": ["P002"]}

结构检查：@register_proportion("orgchart") 从事实表重算每条连线该连哪两个节点（关系的 from/to，或依据记录的 case_ref），
核标签框两侧的连线确实接在这两个节点上、箭头方向、上下层次（案件模式按案件类型重算上下级，不看意图），
以及不同记录的连线没有共线重叠。

画法参考 diagram-design 2.6.192 references/type-org-chart.md、type-tree.md（MIT，Copyright (c) 2025 Cathryn Lavery）：
自上而下分层、直角连线不画斜线、同一层节点等宽、缺口与推断用虚线样式而不隐藏。经改写吸收，未复制代码。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from ..checks import Ctx, Finding, register_proportion
from ..errors import IntentError, Overflow, SceneError
from ..fill import chrome, chrome_slot, compose, fill_slot, reject_free_text, status_tag, status_tag_key
from ..measure import LEGAL_TERMS, Metrics, default_metrics, segments
from ..model import Facts, View, case_base, extract_case_nos, normalize_text
from ..scene import Box, Group, Polyline, Rect, Scene, connector_segments
from . import INTENT_SCHEMA

TYPE = "orgchart"
INTENT_KEYS = ("schema", "view_id", "type", "mode", "tiering", "tiers", "links", "order", "edge_text", "emphasis")
MODES = ("party", "case", "asset")
TIERINGS = ("relation", "role")
EDGE_TEXTS = ("label", "verb", "minimal")
ROLE_TIER = {"执行法院": 0, "审判法院": 0, "公安机关": 0, "检察院": 0, "申请执行人": 1, "代理律师": 1,
             "被执行人": 2, "案外人": 3, "银行": 3, "其他": 3}
H_GAP = 24.0        # 同层相邻框的间距
V_SLOT = 12.0       # 虚拟节点（穿层通道）与相邻框的最小间距
CH = 8.0            # 折线通道间距
MIN_VGAP = 28.0
ARROW_ROOM = 14.0
NODE_W_MIN, NODE_W_MAX = 120.0, 240.0
NODE_W_ABS = 360.0  # 为放下案号等不可拆整体最多加宽到
PILL_W_MIN, PILL_W_MAX = 96.0, 176.0
PILL_W_ABS = 280.0  # 关系文字放不进 4 行时最多加宽到
IPAD = 6.0
MAX_NODES = 16
ROUNDS = 24
TOL = 0.75


# ---------------------------------------------------------------------------
# 结构
# ---------------------------------------------------------------------------

@dataclass
class Edge:
    rid: str      # 承载记录：关系 R，或案件模式的依据记录
    upper: str
    lower: str    # 同层关系时 upper、lower 只是两方，不分上下
    to: str       # 箭头所指的节点
    level: bool = False   # 两方在同一层
    inferred: bool = False   # 案件之间的关联为推断，事件本身仍保留其原始状态


@dataclass
class OrgPlan:
    mode: str
    nodes: list[str]
    tier: dict[str, int]
    edges: list[Edge]
    edge_text: str = "label"


def _parse_intent(intent: Any, facts: Facts, view: View) -> dict:
    if intent is None:
        return {}
    if not isinstance(intent, Mapping):
        raise IntentError(f"{view.view_id}：排版意图必须是 JSON 对象")
    reject_free_text(intent, facts)
    problems = []
    extra = sorted(k for k in intent if k not in INTENT_KEYS)
    if extra:
        problems.append(f"不认识的键 {extra}（组织结构图只接受 {', '.join(INTENT_KEYS)}）")
    if "view_id" in intent and intent["view_id"] != view.view_id:
        problems.append(f"view_id={intent['view_id']!r} 与选图清单 {view.view_id} 不符")
    if "type" in intent and intent["type"] != TYPE:
        problems.append(f"type={intent['type']!r}，本模块只排 {TYPE}")
    if "schema" in intent and intent["schema"] != INTENT_SCHEMA:
        problems.append(f"schema={intent['schema']!r}，应为 {INTENT_SCHEMA}")
    for key, allowed in (("mode", MODES), ("tiering", TIERINGS), ("edge_text", EDGE_TEXTS)):
        if key in intent and intent[key] not in allowed:
            problems.append(f"{key}={intent[key]!r} 只能是 {', '.join(allowed)}")
    tiers = intent.get("tiers")
    if tiers is not None and (not isinstance(tiers, (list, tuple)) or any(
            not isinstance(t, (list, tuple)) or any(not isinstance(x, str) for x in t) for t in tiers)):
        problems.append("tiers 必须是“记录编号列表”的列表")
    links = intent.get("links")
    if links is not None and (not isinstance(links, (list, tuple)) or any(
            not isinstance(l, (list, tuple)) or len(l) != 3 or any(not isinstance(x, str) for x in l) for l in links)):
        problems.append("links 必须是 [上级案件, 下级案件, 依据记录] 三元组的列表")
    for key in ("order", "emphasis"):
        v = intent.get(key, [])
        if not isinstance(v, (list, tuple)) or any(not isinstance(x, str) or x not in view.record_ids for x in v):
            problems.append(f"{key} 必须是 record_ids 里的记录编号列表")
    if problems:
        raise IntentError(f"{view.view_id}：组织结构图的排版意图不合格", problems)
    return dict(intent)


def _longest_path(nodes: Sequence[str], arcs: Sequence[tuple[str, str]]) -> dict[str, int] | None:
    indeg = {n: 0 for n in nodes}
    for _, b in arcs:
        indeg[b] += 1
    ready = [n for n in nodes if indeg[n] == 0]
    tier = {n: 0 for n in nodes}
    done = 0
    while ready:
        n = ready.pop(0)
        done += 1
        for a, b in arcs:
            if a == n:
                tier[b] = max(tier[b], tier[n] + 1)
                indeg[b] -= 1
                if indeg[b] == 0:
                    ready.append(b)
    return tier if done == len(nodes) else None


# 案件层级：按案件类型推上下级（数字小的在上）。不在表里的类型、同级的两案，推不出上下级。
CASE_TYPE_RANK = {
    "民初": 0, "商初": 0, "行初": 0, "知民初": 0,
    "民终": 1, "商终": 1, "行终": 1,
    "民再": 2, "民申": 2, "行再": 2,
    "执": 10, "执保": 10,
    "执异": 20, "执恢": 20, "执监": 20,
    "执复": 21,
    "刑初": 30,
    "刑终": 31,
}


def case_rank(facts: Facts, rid: str) -> int | None:
    """案件在层级里的级次（事实表 detail.case_type）；推不出返回 None。"""
    if rid not in facts or facts.get(rid).kind != "case":
        return None
    return CASE_TYPE_RANK.get(facts.get(rid).detail.get("case_type"))


def case_direction_problem(facts: Facts, parent: str, child: str) -> str | None:
    """[上级, 下级] 与事实表推出的上下级是否一致。"""
    rp, rc = case_rank(facts, parent), case_rank(facts, child)
    tp = facts.get(parent).detail.get("case_type") if parent in facts else None
    tc = facts.get(child).detail.get("case_type") if child in facts else None
    if rp is None or rc is None:
        return (f"{parent}（{tp}）与 {child}（{tc}）的上下级推不出来：案件类型不在层级表里"
                f"（{'、'.join(CASE_TYPE_RANK)}）")
    if rp == rc:
        return f"{parent}（{tp}）与 {child}（{tc}）同级，推不出谁是上级"
    if rp > rc:
        return f"{parent}（{tp}）按案件类型应在 {child}（{tc}）之下，links 把上下级画反了"
    return None


def _case_of(facts: Facts, rid: str) -> set[str]:
    rec = facts.get(rid)
    out = set()
    if rec.get("case_ref"):
        out.add(rec.get("case_ref"))
    if rec.kind == "document" and rec.detail.get("case_ref"):
        out.add(rec.detail.get("case_ref"))
    return out


def _case_support(facts: Facts, parent: str, child: str, via: str) -> str | None:
    """独立于选图范围复核两端。实线必须有双端依据，案种顺序本身不产生关系。"""
    rec = facts.get(via)
    if rec.lifecycle != "current" or not rec.sources:
        return None
    if rec.kind == "relation":
        if (rec.detail["from"], rec.detail["to"]) == (parent, child):
            return "bound"
        return None
    if rec.kind not in ("event", "document"):
        return None
    own = _case_of(facts, via)
    if len(own) != 1 or not own.intersection((parent, child)):
        return None
    left, right = facts.get(parent), facts.get(child)
    other = left if child in own else right
    own_case = right if child in own else left
    doc = rec.detail.get("doc_ref")
    # “之一”“之二”是同一案号下的文书（如终本裁定），两边都按本案号比（与来源核对的 case_base 口径一致）。
    if not doc or (case_base(normalize_text(facts.source(doc).get("case_no") or ""))
                   != case_base(normalize_text(own_case.detail["case_no"]))):
        return None
    # 双端必须出自同一文书，不能把其他引文里顺带出现的案号当作该事件的关联。
    quotes = [normalize_text(s["quote"]) for s in rec.sources if s["doc_id"] == doc]
    numbers = {case_base(cn) for q in quotes for cn in extract_case_nos(q)}
    if case_base(normalize_text(other.detail["case_no"])) in numbers:
        return "bound"
    # 兼容旧的事件表。不能仅凭案种、共同当事人或选图清单推断。
    if rec.kind != "event" or rec.status != "confirmed" or numbers:
        return None
    candidates = [r for r in facts.by_kind("case") if r.lifecycle == "current" and r.status == "confirmed"]
    action = rec.detail["action"]
    if action == "立案执行" and child in own and right.detail["case_type"] == "执":
        parties = set(right.detail.get("parties") or ())
        target = rec.detail.get("target")
        if len(parties) < 2 or target not in parties or not any("立案执行" in q for q in quotes):
            return None
        # 只有一份同院、同一组当事人且主文载明该义务人的基础裁判时，允许标示推断。
        matches = [r.id for r in candidates if r.detail["case_type"] in ("民初", "民终", "民再", "商初", "商终")
                   and r.detail["court"] == right.detail["court"]
                   and set(r.detail.get("parties") or ()) == parties
                   and facts.get(target).label in (r.detail.get("result") or "")
                   and any(r.detail["result"] in s["quote"] for s in r.sources)]
        if matches == [parent]:
            return "inferred"
    if action == "移送公安" and parent in own and left.detail["case_type"] in ("执", "执恢"):
        if not any("移送" in q and "拒不执行" in q for q in quotes):
            return None
        # 移送与判决的关联并非移送文书自身认定，故只允许显示为推断。
        parties = set(left.detail.get("parties") or ())
        matches = []
        for r in candidates:
            if r.detail["case_type"] != "刑初":
                continue
            shared = parties.intersection(r.detail.get("parties") or ())
            if any(facts.get(pid).label in s["quote"] and "拒不执行" in s["quote"]
                   for pid in shared for s in r.sources):
                matches.append(r.id)
        if matches == [child]:
            return "inferred"
    return None


def _auto_asset_tiers(facts: Facts, nodes: Sequence[str], rels: Sequence[str]) -> dict[str, int]:
    """标的物模式默认分层：
    - 单个标的物且所有连线均直连该标的物（纯星型）时，标的物居中放第 1 层，相关节点均分放第 0 层与第 2 层；
    - 其余（多标的物或含案件间/主体间连线）：主标的物放第 0 层，案件按案件层级表分置中间各层，其他节点/次要标的物顺延放置。"""
    assets = [n for n in nodes if facts.get(n).kind == "asset"]
    others = [n for n in nodes if n not in assets]
    arcs = [(facts.get(r).detail["from"], facts.get(r).detail["to"]) for r in rels]
    non_asset_arcs = [(a, b) for a, b in arcs if a not in assets and b not in assets]
    if len(assets) == 1 and len(others) >= 2 and not non_asset_arcs:
        hub = assets[0]
        split = len(others) // 2
        tier = {hub: 1}
        for n in others[:split]:
            tier[n] = 0
        for n in others[split:]:
            tier[n] = 2
        return tier
    tier: dict[str, int] = {}
    if assets:
        primary = max(assets, key=lambda a: (sum(1 for u, v in arcs if a in (u, v)), -nodes.index(a)))
        tier[primary] = 0
    # 案件按类型级次映射为紧凑分层（从 1 起），其余节点按关系或放末层
    case_ranks: dict[str, int] = {}
    for n in others:
        if facts.get(n).kind == "case":
            cr = case_rank(facts, n)
            if cr is not None:
                case_ranks[n] = cr
    rank_levels = sorted(set(case_ranks.values()))
    for n, cr in case_ranks.items():
        tier[n] = 1 + rank_levels.index(cr)
    max_t = max(tier.values(), default=0)
    for n in nodes:
        if n in tier:
            continue
        if facts.get(n).kind == "asset":
            tier[n] = max_t + 1
        elif facts.get(n).kind == "party":
            tier[n] = 1 if max_t == 0 else max_t
        else:
            tier[n] = max_t + 1
    # 归一化层号从 0 开始连续
    used_levels = sorted(set(tier.values()))
    return {n: used_levels.index(t) for n, t in tier.items()}


def plan(facts: Facts, view: View, intent: Mapping | None = None) -> OrgPlan:
    it = dict(intent or {})
    ids = list(view.record_ids)
    kinds = {r: facts.get(r).kind for r in ids}
    mode = it.get("mode")
    if mode is None:
        if any(k == "asset" for k in kinds.values()):
            mode = "asset"
        elif any(k == "case" for k in kinds.values()) and not any(k == "party" for k in kinds.values()):
            mode = "case"
        else:
            mode = "party"
    problems: list[str] = []
    edges: list[Edge] = []
    if mode == "party":
        nodes = [r for r in ids if kinds[r] == "party"]
        rels = [r for r in ids if kinds[r] == "relation"]
        problems += [f"{r}（{kinds[r]}）不是主体或关系，主体层级图里没有它的位置" for r in ids
                     if kinds[r] not in ("party", "relation")]
        if it.get("links"):
            problems.append("links 只用于 case 模式")
        arcs = []
        for r in rels:
            d = facts.get(r).detail
            for end in (d["from"], d["to"]):
                if end not in nodes:
                    problems.append(f"关系 {r} 的一方 {end} 不在选图清单 record_ids 里")
            arcs.append((d["from"], d["to"]))
        if problems:
            raise SceneError(f"{view.view_id}：组织结构图的选图清单不合格", problems)
        if it.get("tiers"):
            tier = {x: i for i, t in enumerate(it["tiers"]) for x in t}
            flat = [x for t in it["tiers"] for x in t]
            if sorted(flat) != sorted(nodes) or len(flat) != len(set(flat)):
                raise IntentError(f"{view.view_id}：排版意图 tiers 必须把每个主体正好列一次",
                                 [f"应有 {', '.join(nodes)}，实为 {', '.join(flat)}"])
        elif it.get("tiering") == "role":
            raw = {n: ROLE_TIER.get(facts.get(n).detail.get("role"), 3) for n in nodes}
            levels = sorted(set(raw.values()))
            tier = {n: levels.index(raw[n]) for n in nodes}
        else:
            tier = _longest_path(nodes, arcs)
            if tier is None:
                raise SceneError(f"{view.view_id}：关系成环，分不出上下层（请在意图里给 tiers，或改用关系图）")
        for r in rels:
            d = facts.get(r).detail
            a, b = d["from"], d["to"]
            if tier[a] == tier[b]:
                edges.append(Edge(r, a, b, b, level=True))
                continue
            up, low = (a, b) if tier[a] < tier[b] else (b, a)
            edges.append(Edge(r, up, low, b))
    elif mode == "asset":
        nodes = [r for r in ids if kinds[r] in ("asset", "case", "party")]
        rels = [r for r in ids if kinds[r] == "relation"]
        problems += [f"{r}（{kinds[r]}）不是标的物、案件、主体或关系，标的物关联图里没有它的位置" for r in ids
                     if kinds[r] not in ("asset", "case", "party", "relation")]
        if not any(kinds[n] == "asset" for n in nodes):
            problems.append("asset 模式必须至少包含一条标的物（A）记录")
        if it.get("links"):
            problems.append("links 只用于 case 模式（asset 模式用事实表关系 R 记录连线）")
        for r in rels:
            d = facts.get(r).detail
            for end in (d["from"], d["to"]):
                if end not in nodes:
                    problems.append(f"关系 {r} 的一方 {end} 不在选图清单 record_ids 里")
        if problems:
            raise SceneError(f"{view.view_id}：标的物关联图的选图清单不合格", problems)
        if it.get("tiers"):
            tier = {x: i for i, t in enumerate(it["tiers"]) for x in t}
            flat = [x for t in it["tiers"] for x in t]
            if sorted(flat) != sorted(nodes) or len(flat) != len(set(flat)):
                raise IntentError(f"{view.view_id}：排版意图 tiers 必须把每个节点正好列一次",
                                 [f"应有 {', '.join(nodes)}，实为 {', '.join(flat)}"])
        else:
            tier = _auto_asset_tiers(facts, nodes, rels)
        for r in rels:
            d = facts.get(r).detail
            a, b = d["from"], d["to"]
            if tier[a] == tier[b]:
                edges.append(Edge(r, a, b, b, level=True))
                continue
            up, low = (a, b) if tier[a] < tier[b] else (b, a)
            edges.append(Edge(r, up, low, b))
    else:
        nodes = [r for r in ids if kinds[r] == "case"]
        links = [tuple(l) for l in it.get("links") or ()]
        if not links and len(nodes) > 1:
            problems.append("case 模式必须在排版意图里给 links：[上级案件, 下级案件, 依据记录]")
        used: list[str] = []
        arcs = []
        for parent, child, via in links:
            for c in (parent, child):
                if c not in nodes:
                    problems.append(f"links 里的 {c} 不是选图清单里的案件记录")
            if via not in ids or kinds.get(via) == "case":
                problems.append(f"依据记录 {via} 必须在选图清单 record_ids 里，且不能是案件")
            elif parent in nodes and child in nodes and not _case_support(facts, parent, child, via):
                problems.append(f"依据记录 {via} 的 case_ref 和来源不足以支持 {parent} → {child}，请补双案关联依据"
                                "（该记录的 case_ref 须是两案之一，detail.doc_ref 须指向该案的文书，"
                                "且这份文书的引文里写着另一案的案号；“之一”“之二”视同本案号）")
            if via in used:
                problems.append(f"依据记录 {via} 用了两次")
            if parent in nodes and child in nodes:
                prob = case_direction_problem(facts, parent, child)
                if prob:
                    problems.append(prob)
            used.append(via)
            arcs.append((parent, child))
        for r in ids:
            if kinds[r] != "case" and r not in used:
                problems.append(f"{r}（{kinds[r]}）既不是案件，也不是 links 里的依据记录，案件层级图里没有它的位置")
        if problems:
            raise SceneError(f"{view.view_id}：案件层级图不合格", problems)
        if it.get("tiers"):
            tier = {x: i for i, t in enumerate(it["tiers"]) for x in t}
            if sorted(tier) != sorted(nodes):
                raise IntentError(f"{view.view_id}：排版意图 tiers 必须把每个案件正好列一次")
        else:
            tier = _longest_path(nodes, arcs)
            if tier is None:
                raise SceneError(f"{view.view_id}：links 成环，分不出上下级")
        for parent, child, via in links:
            if tier[parent] >= tier[child]:
                problems.append(f"{parent} 应在 {child} 的上层（tiers 与 links 矛盾）")
                continue
            edges.append(Edge(via, parent, child, child,
                              inferred=_case_support(facts, parent, child, via) == "inferred"))
    if len(nodes) > MAX_NODES:
        problems.append(f"节点 {len(nodes)} 个，超过上限 {MAX_NODES}；请拆成总览图加分图")
    if not nodes:
        problems.append("选图清单里没有可画的节点")
    if it.get("edge_text") == "minimal" and mode != "asset":
        raise IntentError(f"{view.view_id}：edge_text='minimal' 仅用于 asset 模式")
    if problems:
        raise SceneError(f"{view.view_id}：组织结构图排不出来", problems)
    return OrgPlan(mode, nodes, tier, edges, it.get("edge_text", "label"))


# ---------------------------------------------------------------------------
# 分层排版
# ---------------------------------------------------------------------------

def _pava_place(widths: Sequence[float], desired: Sequence[float], seps: Sequence[float]) -> list[float]:
    """保持次序、相邻中心距不小于 seps[i] 的前提下，让各中心尽量靠近 desired（最小二乘，保序回归）。"""
    off = [0.0]
    for s in seps:
        off.append(off[-1] + s)
    e = [d - o for d, o in zip(desired, off)]
    blocks: list[list[float]] = []
    for v in e:
        blocks.append([v, 1.0])
        while len(blocks) > 1 and blocks[-2][0] / blocks[-2][1] > blocks[-1][0] / blocks[-1][1]:
            s, c = blocks.pop()
            blocks[-1][0] += s
            blocks[-1][1] += c
    vals: list[float] = []
    for tot, cnt in blocks:
        vals += [tot / cnt] * int(cnt)
    return [v + o for v, o in zip(vals, off)]


def _balanced(m: Metrics, content: str, width: float, size: float, weight: int, max_lines: int | None,
              keep_together: Sequence[str] = ()) -> float:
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


def _crossings(layers: list[list[str]], items: dict, li: int) -> int:
    """第 li 层与第 li+1 层之间连线的交叉数。"""
    if li < 0 or li + 1 >= len(layers):
        return 0
    up = {k: i for i, k in enumerate(layers[li])}
    low = {k: i for i, k in enumerate(layers[li + 1])}
    arcs = [(up[k], low[x]) for k in layers[li] for x in items[k].down if x in low]
    return sum(1 for i, (a, b) in enumerate(arcs) for c, d in arcs[i + 1:] if (a - c) * (b - d) < 0)


def _transpose(layers: list[list[str]], items: dict, pri: dict[str, int], rounds: int = 8) -> None:
    """相邻对换：能减少交叉就换（意图 order 里排定先后的两个节点不换）。"""
    for _ in range(rounds):
        improved = False
        for li, lay in enumerate(layers):
            for i in range(len(lay) - 1):
                a, b = items[lay[i]], items[lay[i + 1]]
                if a.kind == b.kind == "node" and a.rid in pri and b.rid in pri:
                    continue
                before = _crossings(layers, items, li - 1) + _crossings(layers, items, li)
                lay[i], lay[i + 1] = lay[i + 1], lay[i]
                after = _crossings(layers, items, li - 1) + _crossings(layers, items, li)
                if after < before:
                    improved = True
                else:
                    lay[i], lay[i + 1] = lay[i + 1], lay[i]
        if not improved:
            return


def _pack_components(layers: list[list[str]], items: dict, h_gap: float = H_GAP) -> None:
    """互不相连的几组节点各自保持内部排布，整体左移到不与已放好的组在同一层相碰为止（收窄画布）。"""
    comp: dict[str, int] = {}
    groups: list[list[str]] = []
    for lay in layers:
        for k in lay:
            if k in comp:
                continue
            todo, members = [k], []
            comp[k] = len(groups)
            while todo:
                x = todo.pop()
                members.append(x)
                for y in items[x].up + items[x].down + items[x].side:
                    if y not in comp:
                        comp[y] = len(groups)
                        todo.append(y)
            groups.append(members)
    if len(groups) < 2:
        return
    order = sorted(range(len(groups)), key=lambda g: (-len(groups[g]), g))
    placed: dict[int, list[tuple[float, float]]] = {}
    for g in order:
        members = groups[g]
        left = min(items[k].cx - items[k].w / 2 for k in members)
        spans = [(items[k].layer, items[k].cx - items[k].w / 2 - left, items[k].cx + items[k].w / 2 - left)
                 for k in members]
        cands = {0.0}
        for layer, a, b in spans:
            for c, d in placed.get(layer, []):
                cands.add(d + h_gap - a)
        for dx in sorted(cands):
            if dx < 0:
                continue
            if all(b + dx + h_gap <= c or a + dx >= d + h_gap for layer, a, b in spans
                   for c, d in placed.get(layer, [])):
                break
        for k in members:
            items[k].cx = items[k].cx - left + dx
        for layer, a, b in spans:
            placed.setdefault(layer, []).append((a + dx, b + dx))


@dataclass
class _Item:
    key: str           # 节点：记录编号；标签框：e:<记录>；虚拟：v:<记录>:<层>
    kind: str          # node / pill / virtual
    layer: int
    w: float
    rid: str | None = None
    cx: float = 0.0
    up: list[str] = field(default_factory=list)     # 上层相连的条目
    down: list[str] = field(default_factory=list)   # 下层相连的条目
    side: list[str] = field(default_factory=list)   # 同层直连的条目（asset minimal）


def layout(facts: Facts, view: View, intent: Any, style, metrics: Metrics | None = None) -> Scene:
    """组织结构图排版。返回未收尾的场景（标题、图例由 legend.finalize 统一加）。"""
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
    margin, pad = style.spacing("margin"), style.spacing("pad")
    lh, smin = style.line_height, style.min_size
    s_name, s_sub, s_edge, s_tag = style.size("node"), style.size("small"), style.size("label"), style.size("tag")
    pos_in_view = {r: i for i, r in enumerate(view.record_ids)}
    ord_src = it.get("order") or ([x for t in it.get("tiers", []) for x in t] if pl.mode == "asset" else [])
    pri = {r: i for i, r in enumerate(ord_src)}

    def is_conf(rid: str) -> bool:
        return external and facts.is_confidential(rid)

    # 节点与标签框的文字和尺寸
    def sub_ref(n: str) -> str:
        k = facts.get(n).kind
        if k == "party":
            return f"{n}.detail.role"
        if k == "asset":
            return f"{n}.detail.asset_type"
        return f"{n}.detail.case_type"

    def node_label_text(n: str) -> str:
        return chrome("review.court_obtained") if is_conf(n) else facts.text(f"{n}.label")

    def node_sub_text(n: str) -> str | None:
        return None if is_conf(n) else facts.text(sub_ref(n))

    def nw(n: str) -> int:
        return 600 if (n in emph or facts.get(n).kind == "asset") else 400

    edge_ref = (lambda e: f"{e.rid}.detail.verb") if pl.edge_text in ("verb", "minimal") and pl.mode in ("party", "asset") \
        else (lambda e: f"{e.rid}.label")

    # asset + minimal：文书支持的“涉及标的物”默认关系改由图例统一说明（legend.asset_link），图上省去重复标签框，
    # 非 confirmed、保密或不同关系词（如“以他人名义购置”“执行依据”）一律保留标签框。
    direct_eids: set[str] = set()
    if pl.mode == "asset" and pl.edge_text == "minimal":
        for e in pl.edges:
            if (not is_conf(e.rid)
                    and facts.status(e.rid) == "confirmed"
                    and not facts.is_computed(e.rid)
                    and facts.get(e.rid).detail.get("verb") == "涉及标的物"):
                direct_eids.add(e.rid)

    def edge_label_text(e: Edge) -> str:
        return chrome("review.court_obtained") if is_conf(e.rid) else facts.text(edge_ref(e))

    inferred = {e.rid for e in pl.edges if e.inferred}

    def tag_lines(rid: str, width: float) -> int:
        key = "status.inference" if rid in inferred else status_tag_key(facts, rid, style)
        return len(m.wrap(chrome(key), width, s_tag, 2, keep_together=LEGAL_TERMS)) if key else 0

    compact_asset = pl.mode == "asset" and len(pl.nodes) >= 10
    h_gap = 8.0 if compact_asset else H_GAP
    min_vgap = 14.0 if compact_asset else MIN_VGAP
    if pl.mode == "asset":
        cap = 156.0 if compact_asset else NODE_W_MAX
        node_w_of: dict[str, float] = {}
        for n in pl.nodes:
            need = max(m.width(node_label_text(n), s_name, nw(n)),
                       m.width(node_sub_text(n), s_sub) if node_sub_text(n) else 0.0) + 2 * pad
            wn = float(min(cap, max(92.0 if compact_asset else NODE_W_MIN, math.ceil(need / 4) * 4)))
            an = max(m.width(seg, s_name, nw(n)) for seg in segments(node_label_text(n))) + 2 * pad
            if an > wn:
                wn = float(math.ceil(an / 4) * 4)
            kt = LEGAL_TERMS if is_conf(n) else facts.keep_terms
            while wn < NODE_W_ABS and not m.fits(node_label_text(n), wn - 2 * pad, s_name, 3, nw(n), keep_together=kt):
                wn = min(NODE_W_ABS, wn + 8.0)
            if wn > NODE_W_ABS:
                raise Overflow(f"{view.view_id}：节点名里有不可拆的整体宽 {an - 2 * pad:.1f}px，节点框最宽 {NODE_W_ABS:.0f}px",
                               width=NODE_W_ABS - 2 * pad, size=s_name)
            node_w_of[n] = wn
    else:
        nw_need = max(max(m.width(node_label_text(n), s_name, nw(n)),
                          m.width(node_sub_text(n), s_sub) if node_sub_text(n) else 0.0)
                      for n in pl.nodes) + 2 * pad
        node_w = float(min(NODE_W_MAX, max(NODE_W_MIN, math.ceil(nw_need / 4) * 4)))
        # 案号等不可拆的整体比框宽时，把框加宽到放得下（不拆、不缩字号）；再宽就报错
        atom_need = max(max(m.width(seg, s_name, nw(n)) for seg in segments(node_label_text(n)))
                        for n in pl.nodes) + 2 * pad
        if atom_need > node_w:
            node_w = float(math.ceil(atom_need / 4) * 4)
        if node_w > NODE_W_ABS:
            raise Overflow(f"{view.view_id}：节点名里有不可拆的整体宽 {atom_need - 2 * pad:.1f}px，节点框最宽 {NODE_W_ABS:.0f}px",
                           width=NODE_W_ABS - 2 * pad, size=s_name)
        node_w_of = {n: node_w for n in pl.nodes}
    ntext_w_of = {n: node_w_of[n] - 2 * pad for n in pl.nodes}
    node_lines = {n: len(m.wrap(node_label_text(n), ntext_w_of[n], s_name, 3, nw(n),
                                keep_together=LEGAL_TERMS if is_conf(n) else facts.keep_terms))
                  for n in pl.nodes}
    node_h = {n: 2 * pad + node_lines[n] * lh * s_name + (lh * s_sub if node_sub_text(n) else 0.0)
              + tag_lines(n, ntext_w_of[n]) * lh * s_tag
              for n in pl.nodes}
    def ew(e: Edge) -> int:
        return 600 if e.rid in emph else 400

    pill_edges = [e for e in pl.edges if e.rid not in direct_eids]
    if pill_edges:
        pw_need = max(m.width(edge_label_text(e), s_edge, ew(e)) for e in pill_edges) + 2 * IPAD
        pill_w = float(min(PILL_W_MAX, max(PILL_W_MIN, math.ceil(pw_need / 4) * 4)))
        while pill_w < PILL_W_ABS and not all(m.fits(edge_label_text(e), pill_w - 2 * IPAD, s_edge, 4, ew(e),
                                                     keep_together=LEGAL_TERMS if is_conf(e.rid) else facts.keep_terms)
                                              for e in pill_edges):
            pill_w = min(PILL_W_ABS, pill_w + 8)   # 放不下先加宽
    else:
        pill_w = PILL_W_MIN
    ptext_w = pill_w - 2 * IPAD
    pill_text_w = {e.rid: _balanced(m, edge_label_text(e), ptext_w, s_edge, ew(e), 4,
                                    LEGAL_TERMS if is_conf(e.rid) else facts.keep_terms)
                   for e in pill_edges}
    pill_lines = {e.rid: len(m.wrap(edge_label_text(e), pill_text_w[e.rid], s_edge, 4, ew(e),
                                    keep_together=LEGAL_TERMS if is_conf(e.rid) else facts.keep_terms))
                  for e in pill_edges}
    pill_h = {e.rid: 2 * IPAD + pill_lines[e.rid] * lh * s_edge + tag_lines(e.rid, ptext_w) * lh * s_tag
              for e in pill_edges}

    # 分层：常规模式节点在偶数层、标签框在奇数层；含直连边（asset minimal）时仅在确实有标签框的层间插标签层
    max_tier = max(pl.tier.values())
    if direct_eids:
        tier_layer: dict[int, int] = {}
        pill_layer: dict[int, int] = {}
        cur_layer = 0
        for t in range(max_tier + 1):
            tier_layer[t] = cur_layer
            cur_layer += 1
            if any((e.rid not in direct_eids)
                   and ((e.level and pl.tier[e.upper] == t) or (not e.level and pl.tier[e.lower] - 1 == t))
                   for e in pl.edges):
                pill_layer[t] = cur_layer
                cur_layer += 1
    else:
        tier_layer = {t: 2 * t for t in set(pl.tier.values())}
        pill_layer = {t: 2 * t + 1 for t in range(max_tier + 1)}

    items: dict[str, _Item] = {}
    for n in pl.nodes:
        items[n] = _Item(n, "node", tier_layer[pl.tier[n]], node_w_of[n], n)
    halves: dict[str, list[list[str]]] = {}   # 标签框边两段：自上而下的条目链
    direct_chains: dict[str, list[str]] = {}  # 跨层直连边：单段自上而下条目链
    same_tier_direct: list[Edge] = []         # 同层直连边
    for e in pl.edges:
        if e.rid in direct_eids:
            if e.level:
                same_tier_direct.append(e)
                items[e.upper].side.append(e.lower)
                items[e.lower].side.append(e.upper)
            else:
                la, lb = tier_layer[pl.tier[e.upper]], tier_layer[pl.tier[e.lower]]
                chain = [e.upper]
                for layer in range(la + 1, lb):
                    key = f"v:{e.rid}:{layer}"
                    items[key] = _Item(key, "virtual", layer, 0.0, e.rid)
                    chain.append(key)
                chain.append(e.lower)
                direct_chains[e.rid] = chain
                for u, v in zip(chain, chain[1:]):
                    items[u].down.append(v)
                    items[v].up.append(u)
            continue
        pkey = f"e:{e.rid}"
        a, b = pl.tier[e.upper], pl.tier[e.lower]
        if e.level:
            items[pkey] = _Item(pkey, "pill", pill_layer[a], pill_w, e.rid)
            halves[e.rid] = [[e.upper, pkey], [e.lower, pkey]]
        else:
            la, lp = tier_layer[a], pill_layer[b - 1]
            chain = [e.upper]
            for layer in range(la + 1, lp):
                key = f"v:{e.rid}:{layer}"
                items[key] = _Item(key, "virtual", layer, 0.0, e.rid)
                chain.append(key)
            items[pkey] = _Item(pkey, "pill", lp, pill_w, e.rid)
            chain.append(pkey)
            halves[e.rid] = [chain, [pkey, e.lower]]
        for chain in halves[e.rid]:
            for u, v in zip(chain, chain[1:]):
                items[u].down.append(v)
                items[v].up.append(u)
    nlayers = max(i.layer for i in items.values()) + 1
    # 连通分量编号（asset 模式下防止不同标的物分量在同层交叉穿插、拉宽画布）
    comp_id: dict[str, int] = {}
    if pl.mode == "asset":
        comps: list[list[str]] = []
        for k0 in sorted(items, key=lambda k: (pri.get(items[k].rid or "", 10 ** 6),
                                               pos_in_view.get(items[k].rid or "", 10 ** 6), k)):
            if k0 in comp_id:
                continue
            todo, mem = [k0], []
            cid = len(comps)
            comp_id[k0] = cid
            while todo:
                x = todo.pop()
                mem.append(x)
                for y in items[x].up + items[x].down + items[x].side:
                    if y not in comp_id:
                        comp_id[y] = cid
                        todo.append(y)
            comps.append(mem)
        # 最大分量在左（0），其余分量按大小降序靠右
        rank = {cid: idx for idx, cid in enumerate(sorted(range(len(comps)), key=lambda c: (-len(comps[c]), c)))}
        comp_id = {k: rank[c] for k, c in comp_id.items()}

    layers: list[list[str]] = [[] for _ in range(nlayers)]
    for key in sorted(items, key=lambda k: (comp_id.get(k, 0), pri.get(items[k].rid or "", 10 ** 6),
                                            pos_in_view.get(items[k].rid or "", 10 ** 6), k)):
        layers[items[key].layer].append(key)

    # 排序：上下来回按重心排，减少交叉；asset+minimal 若意图显式给了 tiers 语义分组序，则固定同层节点顺序，只排通道与标签
    lock_tier_nodes = bool(direct_eids and it.get("tiers"))

    def reorder(li: int, use_up: bool) -> None:
        index = {k: i for lay in layers for i, k in enumerate(lay)}
        if lock_tier_nodes and all(items[k].kind == "node" for k in layers[li]):
            return

        def key(k: str):
            nb = items[k].up if use_up else items[k].down
            bc = sum(index[x] for x in nb) / len(nb) if nb else (float(index[k]) if compact_asset else math.inf)
            return (comp_id.get(k, 0), bc, pri.get(items[k].rid or "", 10 ** 6),
                    pos_in_view.get(items[k].rid or "", 10 ** 6), k)
        if lock_tier_nodes:
            # 该层同时有节点与虚拟通道/标签框时，只重排非节点或把节点保持原相对顺序
            nodes_in_lay = [k for k in layers[li] if items[k].kind == "node"]
            if nodes_in_lay:
                layers[li].sort(key=lambda k: (comp_id.get(k, 0),
                                               float(index[k]) if items[k].kind == "node" else key(k)[1],
                                               pri.get(items[k].rid or "", 10 ** 6),
                                               pos_in_view.get(items[k].rid or "", 10 ** 6), k))
                return
        layers[li].sort(key=key)

    for _ in range(3):
        for li in range(1, nlayers):
            reorder(li, True)
        for li in range(nlayers - 2, -1, -1):
            reorder(li, False)
    _transpose(layers, items, pri)

    horiz_edges: list[Edge] = []
    horiz_pairs: set[tuple[str, str]] = set()
    under_tier_direct: list[Edge] = []
    for e in same_tier_direct:
        li = items[e.upper].layer
        lay = layers[li]
        i1, i2 = lay.index(e.upper), lay.index(e.lower)
        if abs(i1 - i2) == 1:
            horiz_edges.append(e)
            a, b = (e.upper, e.lower) if i1 < i2 else (e.lower, e.upper)
            horiz_pairs.add((a, b))
        else:
            under_tier_direct.append(e)

    # 横向位置：先紧排，再上下来回向邻居重心靠拢（保序、保间距）
    def seps(lay: list[str]) -> list[float]:
        out = []
        for a, b in zip(lay, lay[1:]):
            ia, ib = items[a], items[b]
            if (a, b) in horiz_pairs or (b, a) in horiz_pairs:
                g = max(h_gap, 28.0)
            elif "virtual" in (ia.kind, ib.kind):
                g = V_SLOT
            else:
                g = h_gap
            out.append((ia.w + ib.w) / 2 + g)
        return out

    for lay in layers:
        x = 0.0
        for i, k in enumerate(lay):
            if i:
                x += seps(lay)[i - 1]
            items[k].cx = x
    level_peer: dict[str, str] = {}
    if compact_asset:
        for e in pl.edges:
            if e.level and e.rid not in direct_eids:
                # 叶节点（仅连一条同层边）向同层核心靠拢，避免被外侧标签框拉出大片留白
                if len(items[e.upper].up) + len(items[e.upper].down) == 1:
                    level_peer[e.upper] = e.lower
                if len(items[e.lower].up) + len(items[e.lower].down) == 1:
                    level_peer[e.lower] = e.upper
    for e in horiz_edges:
        if not items[e.upper].up and not items[e.upper].down and len(items[e.upper].side) == 1:
            level_peer[e.upper] = e.lower
        if not items[e.lower].up and not items[e.lower].down and len(items[e.lower].side) == 1:
            level_peer[e.lower] = e.upper
    for _ in range(ROUNDS):
        for direction in ("down", "up"):
            rng = range(1, nlayers) if direction == "down" else range(nlayers - 2, -1, -1)
            for li in rng:
                lay = layers[li]
                if not lay:
                    continue
                desired = []
                for k in lay:
                    nb = items[k].up if direction == "down" else items[k].down
                    if k in level_peer:
                        desired.append(items[level_peer[k]].cx)
                    else:
                        desired.append(sum(items[x].cx for x in nb) / len(nb) if nb else items[k].cx)
                for k, c in zip(lay, _pava_place([items[k].w for k in lay], desired, seps(lay))):
                    items[k].cx = c
    if compact_asset and len(set(comp_id.values())) >= 2:
        # 多分量紧凑模式：主分量若在次分量所占层上有左侧余白，先将该层左靠以让出右侧空间
        sec_layers = {items[k].layer for k, c in comp_id.items() if c > 0}
        main_keys = [k for k, c in comp_id.items() if c == 0]
        if main_keys:
            main_left = min(items[k].cx - items[k].w / 2 for k in main_keys)
            for li in sec_layers:
                row = [k for k in layers[li] if comp_id.get(k, 0) == 0]
                if not row:
                    continue
                row_left = min(items[k].cx - items[k].w / 2 for k in row)
                if row_left > main_left + 1.0:
                    shift = row_left - main_left
                    for k in row:
                        items[k].cx -= shift
    _pack_components(layers, items, h_gap=h_gap)
    left = min(i.cx - i.w / 2 for i in items.values())
    for i in items.values():
        i.cx = round(i.cx - left + margin, 2)
    width = max(i.cx + i.w / 2 for i in items.values()) + margin

    # 连线的出发点、到达点（节点上多条连线沿边均分）
    under_ports: dict[str, list[tuple[str, float]]] = {}
    for e in under_tier_direct:
        under_ports.setdefault(e.upper, []).append((f"u:{e.rid}", items[e.lower].cx))
        under_ports.setdefault(e.lower, []).append((f"u:{e.rid}", items[e.upper].cx))
    dep: dict[tuple[str, str], float] = {}
    arr: dict[tuple[str, str], float] = {}
    for k, i in items.items():
        if i.kind == "virtual":
            for x in i.down:
                dep[(k, x)] = i.cx
            for x in i.up:
                arr[(x, k)] = i.cx
            continue
        outs = [(x, items[x].cx) for x in i.down] + under_ports.get(k, [])
        outs.sort(key=lambda t: (t[1], t[0]))
        for j, (x, _) in enumerate(outs):
            dep[(k, x)] = i.cx - i.w / 2 + i.w * (j + 1) / (len(outs) + 1)
        ins = sorted(i.up, key=lambda x: (items[x].cx, x))
        for j, x in enumerate(ins):
            arr[(x, k)] = i.cx - i.w / 2 + i.w * (j + 1) / (len(ins) + 1)

    # 每个层间空隙里的直角折线：横段分配通道，避免共线重叠
    conns_by_gap: dict[int, list[tuple[str, str]]] = {li: [] for li in range(nlayers - 1)}
    for hs in halves.values():
        for chain in hs:
            for u, v in zip(chain, chain[1:]):
                conns_by_gap[items[u].layer].append((u, v))
    for chain in direct_chains.values():
        for u, v in zip(chain, chain[1:]):
            conns_by_gap[items[u].layer].append((u, v))
    for li, conns in conns_by_gap.items():
        for u, v in conns:  # 避开“出发竖段与另一条线的到达竖段同一 x”这种共线
            for u2, v2 in conns:
                if (u2, v2) != (u, v) and abs(dep[(u, v)] - arr[(u2, v2)]) < 1.0:
                    if items[u].kind != "virtual":
                        dep[(u, v)] += 3.0
                    elif items[v2].kind != "virtual":
                        arr[(u2, v2)] += 3.0
    channel: dict[tuple[str, str], int] = {}
    n_ch: dict[int, int] = {}
    taken_by_gap: dict[int, list[list[tuple[float, float]]]] = {}
    for li, conns in conns_by_gap.items():
        # 通道 0 最靠上。右行的线按出发点从右到左、左行的线按出发点从左到右依次取最靠上的空通道：
        # 越靠外出发的线走越靠上的通道，同向的线不交叉；横段区间重叠的线绝不同一通道（不共线）。
        bends = sorted((c for c in conns if abs(dep[c] - arr[c]) >= 0.5),
                       key=lambda c: (0, -dep[c], c) if arr[c] > dep[c] else (1, dep[c], c))
        taken: list[list[tuple[float, float]]] = []
        for c in bends:
            lo_x, hi_x = min(dep[c], arr[c]), max(dep[c], arr[c])
            for idx, spans in enumerate(taken):
                if all(hi_x < a - 1.0 or lo_x > b + 1.0 for a, b in spans):
                    spans.append((lo_x, hi_x))
                    channel[c] = idx
                    break
            else:
                taken.append([(lo_x, hi_x)])
                channel[c] = len(taken) - 1
        taken_by_gap[li] = taken
        n_ch[li] = len(taken)
    under_ch: dict[str, int] = {}
    for e in under_tier_direct:
        li = items[e.upper].layer
        taken = taken_by_gap.setdefault(li, [])
        x1, x2 = dep[(e.upper, f"u:{e.rid}")], dep[(e.lower, f"u:{e.rid}")]
        lo_x, hi_x = min(x1, x2), max(x1, x2)
        for idx, spans in enumerate(taken):
            if all(hi_x < a - 1.0 or lo_x > b + 1.0 for a, b in spans):
                spans.append((lo_x, hi_x))
                under_ch[e.rid] = idx
                break
        else:
            taken.append([(lo_x, hi_x)])
            under_ch[e.rid] = len(taken) - 1
        n_ch[li] = len(taken)

    # 纵向位置
    layer_h = []
    for li, lay in enumerate(layers):
        hs = [node_h[items[k].rid] if items[k].kind == "node" else pill_h[items[k].rid] if items[k].kind == "pill"
              else 0.0 for k in lay]
        layer_h.append(max(hs) if hs else 0.0)
    layer_y = []
    y = margin
    for li in range(nlayers):
        layer_y.append(y)
        y += layer_h[li]
        if li < nlayers - 1:
            y += max(min_vgap, CH * (n_ch.get(li, 0) + 1) + ARROW_ROOM)
        elif n_ch.get(li, 0) > 0:
            y += CH * (n_ch[li] + 1) + ARROW_ROOM
    height = y + margin

    # 形状
    rect_id = {}
    shapes: dict[str, Rect] = {}
    for k, i in items.items():
        if i.kind == "virtual":
            continue
        top = layer_y[i.layer]
        if i.kind == "node":
            h = layer_h[i.layer]
            rid = i.rid
            shapes[k] = Rect(id=f"org-node-{rid}", role=facts.role_key(rid), status=facts.status(rid), refs=(rid,),
                             x=i.cx - i.w / 2, y=top, w=i.w, h=h, rx=style.radius("node"), emphasis=rid in emph,
                             data=(("org", "node"),))
        else:
            h = layer_h[i.layer]
            rid = i.rid
            shapes[k] = Rect(id=f"org-edge-{rid}", role=facts.role_key(rid), status=facts.status(rid), refs=(rid,),
                             x=i.cx - i.w / 2, y=top, w=i.w, h=h, rx=style.radius("tag"), emphasis=rid in emph,
                             data=(("org", "edge"),))
        rect_id[k] = shapes[k].id

    def bottom(k: str) -> float:
        i = items[k]
        return layer_y[i.layer] + layer_h[i.layer]

    def top(k: str) -> float:
        return layer_y[items[k].layer]

    def route(chain: list[str]) -> tuple[tuple[float, float], ...]:
        pts: list[tuple[float, float]] = []
        for u, v in zip(chain, chain[1:]):
            x1, x2 = dep[(u, v)], arr[(u, v)]
            ya, yb = bottom(u), top(v)
            if items[u].kind == "virtual":
                pts.append((x1, top(u)))
            pts.append((x1, ya))
            if abs(x1 - x2) >= 0.5:
                ych = ya + CH * (channel[(u, v)] + 1)
                pts += [(x1, ych), (x2, ych)]
            pts.append((x2, yb))
        out: list[tuple[float, float]] = []
        for p in pts:
            p = (round(p[0], 2), round(p[1], 2))
            if not out or out[-1] != p:
                out.append(p)
        # 去掉共线的中间点
        clean: list[tuple[float, float]] = []
        for p in out:
            if len(clean) >= 2:
                a, b = clean[-2], clean[-1]
                if (a[0] == b[0] == p[0]) or (a[1] == b[1] == p[1]):
                    clean[-1] = p
                    continue
            clean.append(p)
        return tuple(clean)

    semantic = "relation" if pl.mode in ("party", "asset") else "hierarchy"
    horiz_rids = {e.rid for e in horiz_edges}
    under_rids = {e.rid for e in under_tier_direct}
    edge_groups: list[Group] = []
    for e in pl.edges:
        st = facts.status(e.rid)
        if e.rid in direct_chains:
            chain = direct_chains[e.rid]
            head, tail = chain[0], chain[-1]
            pl_prim = Polyline(id=f"org-d-{e.rid}", role=facts.role_key(e.rid), status=st,
                               refs=(e.rid,), pts=route(chain), src=rect_id[head], dst=rect_id[tail],
                               semantic=semantic, arrow_start=(head == e.to), arrow_end=(tail == e.to),
                               emphasis=e.rid in emph, data=(("org", "direct-edge"),))
            edge_groups.append(Group(id=f"g-{e.rid}", role=facts.role_key(e.rid), status=st, refs=(e.rid,),
                                     children=(pl_prim,)))
            continue
        if e.rid in horiz_rids:
            li = items[e.upper].layer
            lay = layers[li]
            left_k, right_k = (e.upper, e.lower) if lay.index(e.upper) < lay.index(e.lower) else (e.lower, e.upper)
            lb, rb = shapes[left_k], shapes[right_k]
            ym = round(layer_y[li] + layer_h[li] / 2, 2)
            pts = ((round(lb.x + lb.w, 2), ym), (round(rb.x, 2), ym))
            pl_prim = Polyline(id=f"org-d-{e.rid}", role=facts.role_key(e.rid), status=st,
                               refs=(e.rid,), pts=pts, src=rect_id[left_k], dst=rect_id[right_k],
                               semantic=semantic, arrow_start=(left_k == e.to), arrow_end=(right_k == e.to),
                               emphasis=e.rid in emph, data=(("org", "direct-edge"),))
            edge_groups.append(Group(id=f"g-{e.rid}", role=facts.role_key(e.rid), status=st, refs=(e.rid,),
                                     children=(pl_prim,)))
            continue
        if e.rid in under_rids:
            ya = bottom(e.upper)
            ych = round(ya + CH * (under_ch[e.rid] + 1), 2)
            x1 = round(dep[(e.upper, f"u:{e.rid}")], 2)
            x2 = round(dep[(e.lower, f"u:{e.rid}")], 2)
            ya_r = round(ya, 2)
            pts = ((x1, ya_r), (x1, ych), (x2, ych), (x2, ya_r))
            pl_prim = Polyline(id=f"org-d-{e.rid}", role=facts.role_key(e.rid), status=st,
                               refs=(e.rid,), pts=pts, src=rect_id[e.upper], dst=rect_id[e.lower],
                               semantic=semantic, arrow_start=(e.upper == e.to), arrow_end=(e.lower == e.to),
                               emphasis=e.rid in emph, data=(("org", "direct-edge"),))
            edge_groups.append(Group(id=f"g-{e.rid}", role=facts.role_key(e.rid), status=st, refs=(e.rid,),
                                     children=(pl_prim,)))
            continue
        pkey = f"e:{e.rid}"
        lines_ = []
        for n_half, chain in enumerate(halves[e.rid]):
            head, tail = chain[0], chain[-1]   # 自上而下：head 在上
            lines_.append(Polyline(id=f"org-{'ab'[n_half]}-{e.rid}", role=facts.role_key(e.rid),
                                   status="inference" if e.inferred else st,
                                   refs=() if e.inferred else (e.rid,),
                                   data=(("case-via", e.rid),) if e.inferred else (),
                                   pts=route(chain), src=rect_id[head], dst=rect_id[tail],
                                   semantic=semantic, arrow_start=(head == e.to), arrow_end=(tail == e.to),
                                   emphasis=e.rid in emph))
        upper, lower = lines_
        box = shapes[pkey]
        tw = pill_text_w[e.rid]
        lines_h = pill_lines[e.rid] * lh * s_edge
        tags = tag_lines(e.rid, ptext_w) * lh * s_tag
        block = lines_h + tags
        ty = box.y + (box.h - block) / 2
        if is_conf(e.rid):
            etxt = chrome_slot("review.court_obtained", Box(box.x + box.w / 2 - tw / 2, ty, tw, lines_h), s_edge,
                               ew(e), "middle", 4, m, id=f"org-edge-t-{e.rid}", role="label", line_height=lh,
                               valign="top", about=(e.rid,), min_size=smin)
        else:
            etxt = fill_slot(facts, edge_ref(e), Box(box.x + box.w / 2 - tw / 2, ty, tw, lines_h), s_edge,
                             ew(e), "middle", 4, m, id=f"org-edge-t-{e.rid}",
                             role="label", line_height=lh, valign="top", min_size=smin)
        kids: list = [upper, lower, box, etxt]
        if e.inferred:
            kids.append(chrome_slot("status.inference", Box(box.x + IPAD, ty + lines_h, ptext_w, tags),
                                    s_tag, 400, "middle", 2, m, id=f"tag-{e.rid}", role="tag",
                                    line_height=lh, valign="top", min_size=smin))
        elif tags:
            kids.append(status_tag(facts, e.rid, Box(box.x + IPAD, ty + lines_h, ptext_w, tags), style, s_tag,
                                   "middle", m, id=f"tag-{e.rid}", max_lines=2, valign="top"))
        edge_groups.append(Group(id=f"g-{e.rid}", role=facts.role_key(e.rid), status=st, refs=(e.rid,),
                                 children=tuple(kids)))

    node_groups: list[Group] = []
    for n in pl.nodes:
        box = shapes[n]
        ntw = ntext_w_of[n]
        name_h = node_lines[n] * lh * s_name
        sub_h = lh * s_sub if node_sub_text(n) else 0.0
        tags = tag_lines(n, ntw) * lh * s_tag
        block = name_h + sub_h + tags
        ty = box.y + (box.h - block) / 2
        nwid = _balanced(m, node_label_text(n), ntw, s_name, nw(n), 3,
                         LEGAL_TERMS if is_conf(n) else facts.keep_terms)
        if is_conf(n):
            kids = [box,
                    chrome_slot("review.court_obtained", Box(box.x + box.w / 2 - nwid / 2, ty, nwid, name_h),
                                s_name, nw(n), "middle", 3, m, id=f"org-name-{n}", role="label", line_height=lh,
                                valign="top", about=(n,), min_size=smin)]
        else:
            kids = [box,
                    fill_slot(facts, f"{n}.label", Box(box.x + box.w / 2 - nwid / 2, ty, nwid, name_h), s_name, nw(n),
                              "middle", 3, m, id=f"org-name-{n}", role="label", line_height=lh, valign="top",
                              min_size=smin),
                    fill_slot(facts, sub_ref(n), Box(box.x + pad, ty + name_h, ntw, lh * s_sub), s_sub, 400,
                              "middle", 1, m, id=f"org-sub-{n}", role="tag", line_height=lh, min_size=smin)]
        if tags:
            kids.append(status_tag(facts, n, Box(box.x + pad, ty + name_h + sub_h, ntw, tags), style,
                                   s_tag, "middle", m, id=f"tag-{n}", max_lines=2, valign="top"))
        node_groups.append(Group(id=f"g-{n}", role=facts.role_key(n), status=facts.status(n), refs=(n,),
                                 children=tuple(kids)))
    scene = Scene(view.view_id, TYPE, width, height, tuple(edge_groups + node_groups),
                  meta=(("org-mode", pl.mode), ("org-edge-text", pl.edge_text)))
    overlaps = edge_overlaps(scene)
    if overlaps:
        raise SceneError(f"{view.view_id}：不同记录的连线共线重叠，读者分不清（请在意图里调整 order 或 tiers）",
                         [f"{a} 与 {b}" for a, b in overlaps])
    return scene


# ---------------------------------------------------------------------------
# 结构检查
# ---------------------------------------------------------------------------

def edge_overlaps(scene: Scene) -> list[tuple[str, str]]:
    """不同记录的连线是否有共线重叠的线段（横段同 y 且 x 区间重叠，或竖段同 x 且 y 区间重叠）。"""
    conns = [p for p in scene.leaves() if isinstance(p, Polyline)]
    segs = []
    for c in conns:
        rid = c.record_ids()[0] if c.record_ids() else c.id
        for (x1, y1), (x2, y2) in connector_segments(c):
            segs.append((rid, c.id, x1, y1, x2, y2))
    out: list[tuple[str, str]] = []
    for i, (ra, ia, ax1, ay1, ax2, ay2) in enumerate(segs):
        for rb, ib, bx1, by1, bx2, by2 in segs[i + 1:]:
            if ra == rb:
                continue
            if abs(ay1 - ay2) < 0.5 and abs(by1 - by2) < 0.5 and abs(ay1 - by1) < 0.5:
                lo, hi = max(min(ax1, ax2), min(bx1, bx2)), min(max(ax1, ax2), max(bx1, bx2))
            elif abs(ax1 - ax2) < 0.5 and abs(bx1 - bx2) < 0.5 and abs(ax1 - bx1) < 0.5:
                lo, hi = max(min(ay1, ay2), min(by1, by2)), min(max(ay1, ay2), max(by1, by2))
            else:
                continue
            if hi - lo > 1.0 and (ia, ib) not in out:
                out.append((ia, ib))
    return out


@register_proportion(TYPE)
def check_structure(ctx: Ctx) -> list[Finding]:
    f = ctx.facts
    out: list[Finding] = []
    mode = ctx.scene.meta_get("org-mode") or "party"
    rects = [p for p in ctx.leaves if isinstance(p, Rect)]
    nodes = {p.id: ctx.primary(p) for p in rects if p.data_get("org") == "node"}
    pills = {p.id: p for p in rects if p.data_get("org") == "edge"}
    if not nodes:
        return [ctx.finding("structure.org_empty", "组织结构图上没有节点")]
    conns = [p for p in ctx.leaves if isinstance(p, Polyline)]
    for pid, pill in pills.items():
        rid = ctx.primary(pill)
        if rid is None:
            out.append(ctx.finding("structure.org_edge", f"标签框 {pid} 没有关联记录", (pid,)))
            continue
        rec = f.get(rid)
        if mode in ("party", "asset"):
            if rec.kind != "relation":
                out.append(ctx.finding("structure.org_edge", f"{mode} 模式的标签框 {pid} 关联的 {rid} 不是关系记录", (pid,)))
                continue
            expected = {rec.detail["from"], rec.detail["to"]}
            arrow_to = rec.detail["to"]
        else:
            # 案件模式：不拿意图当期望——两端是哪两案看接线，谁是下级按事实表的案件类型重算（见下）
            expected, arrow_to = None, None
        mine = [c for c in conns if ctx.primary(c) == rid or
                (mode == "case" and c.data_get("case-via") == rid)]
        ends = []
        for c in mine:
            if pid not in (c.src, c.dst):
                out.append(ctx.finding("structure.org_edge", f"连线 {c.id} 没有接在 {rid} 的标签框上", (c.id,)))
                continue
            other = c.dst if c.src == pid else c.src
            ends.append((c, other, nodes.get(other)))
        connected = {r for _, _, r in ends}
        if len(mine) != 2 or len(connected) != 2 or None in connected:
            out.append(ctx.finding("structure.org_edge", f"{rid} 的标签框两侧应各有一条连线接到两个节点", (pid,), (rid,)))
            continue
        if expected is not None and connected != expected:
            out.append(ctx.finding("structure.org_edge",
                                   f"{rid} 应连接 {', '.join(sorted(expected))}，图上连的是 {', '.join(sorted(connected))}",
                                   (pid,), (rid,)))
        if mode == "case":
            a, b = sorted(connected)
            ra, rb = case_rank(f, a), case_rank(f, b)
            if ra is None or rb is None or ra == rb:
                out.append(ctx.finding("structure.org_direction",
                                       f"{a} 与 {b} 的上下级按事实表推不出来（案件类型不在层级表里或同级），不能画成上下级",
                                       (pid,), (rid, a, b)))
                continue
            arrow_to = b if rb > ra else a
            parent = a if arrow_to == b else b
            support = _case_support(f, parent, arrow_to, rid)
            if not support:
                out.append(ctx.finding("structure.org_via", f"{rid} 缺少两案关联依据", (pid,), (rid,)))
            elif support == "inferred":
                tag = ctx.by_id.get(f"tag-{rid}")
                if (any(c.status != "inference" or c.data_get("case-via") != rid for c in mine)
                        or getattr(tag, "chrome_key", None) != "status.inference"):
                    out.append(ctx.finding("structure.org_via", f"{rid} 推断关系必须用虚线并标明推断", (pid,), (rid,)))
            elif any(ctx.primary(c) != rid for c in mine):
                out.append(ctx.finding("structure.org_via", f"{rid} 关联线缺少依据记录", (pid,), (rid,)))
        # 层次：标签框在两节点之间；箭头指向应指的一方
        ys = {}
        for c, other, r in ends:
            shape = next(p for p in rects if p.id == other)
            ys[r] = shape
            pointing = (c.arrow_end and c.dst == other) or (c.arrow_start and c.src == other)
            if arrow_to is not None and pointing != (r == arrow_to):
                out.append(ctx.finding("structure.org_direction",
                                       f"{rid} 的箭头应指向 {arrow_to}", (c.id,), (rid,)))
        if mode == "case" and arrow_to is not None:
            other = next(r for r in ys if r != arrow_to)
            if ys[arrow_to].y <= ys[other].y + TOL:
                out.append(ctx.finding("structure.org_tier",
                                       f"{arrow_to} 按案件类型是 {other} 的下级，应画在它下面的层", (pid,), (rid,)))
        a, b = list(ys.values())
        upper, lower = (a, b) if a.y < b.y else (b, a)
        if abs(a.y - b.y) <= TOL:   # 同层关系：标签框挂在两方下方
            if pill.y < max(a.y + a.h, b.y + b.h) - TOL:
                out.append(ctx.finding("structure.org_tier", f"{rid} 的两方同层，标签框应挂在它们下方", (pid,), (rid,)))
        elif not (upper.y + upper.h <= pill.y + TOL and pill.y + pill.h <= lower.y + TOL):
            out.append(ctx.finding("structure.org_tier", f"{rid} 的标签框不在两个节点之间的层里", (pid,), (rid,)))
    for c in conns:
        if c.data_get("org") != "direct-edge":
            continue
        rid = ctx.primary(c)
        if rid is None or rid not in f or f.get(rid).kind != "relation":
            out.append(ctx.finding("structure.org_edge", f"直连线 {c.id} 必须关联关系记录", (c.id,)))
            continue
        rec = f.get(rid)
        expected = {rec.detail["from"], rec.detail["to"]}
        arrow_to = rec.detail["to"]
        ns, nd = nodes.get(c.src or ""), nodes.get(c.dst or "")
        if ns is None or nd is None or {ns, nd} != expected:
            out.append(ctx.finding("structure.org_edge",
                                   f"直连线 {rid} 应连接 {', '.join(sorted(expected))}，图上连的是 {ns}—{nd}",
                                   (c.id,), (rid,)))
            continue
        pointed = nd if (c.arrow_end and not c.arrow_start) else ns if (c.arrow_start and not c.arrow_end) else None
        if pointed != arrow_to:
            out.append(ctx.finding("structure.org_direction",
                                   f"直连线 {rid} 的箭头应指向 {arrow_to}", (c.id,), (rid,)))
    for a, b in edge_overlaps(ctx.scene):
        out.append(ctx.finding("structure.org_overlap", f"连线 {a} 与 {b} 共线重叠，分不清", (a, b)))
    return out
