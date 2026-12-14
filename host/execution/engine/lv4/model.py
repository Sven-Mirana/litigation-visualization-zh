"""事实表与选图清单的载入、校验和取字。

事实表（facts.json）是整条链唯一的事实来源。本模块负责：
1. schema 校验（schema/fact-table.schema.json）；
2. 记录模型说明里的规则校验（编号与 kind 对应、引用不断链、受控词表、状态规则、标记规则）；
3. 显示文字与来源原文的一致性（记录模型说明第四节第 1 条：案号、日期、金额、名称要能在 quote 里找到，
   做不到的必须有相应标记）；
4. 可选：quote 是否逐字出现在来源文字稿的该页（verify_sources，需要案卷根目录）；
5. 按引用取字：Facts.text("E012.label") 等，图上所有文字只能经由这里取出。

载入后的事实表是只读的（深度冻结），排版代码改不动它。
"""
from __future__ import annotations

import calendar
import datetime as _dt
import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import MappingProxyType
from typing import Any, Iterable, Iterator, Mapping

from .errors import FactsError, LV4Error, RefError, SelectionError

SCHEMA_DIR = Path(__file__).resolve().parent.parent / "schema"
FACT_SCHEMA = SCHEMA_DIR / "fact-table.schema.json"
SELECTION_SCHEMA = SCHEMA_DIR / "selection.schema.json"

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

KIND_BY_PREFIX = {
    "P": "party", "C": "case", "D": "document", "E": "event", "R": "relation", "M": "amount",
    "F": "flow", "T": "period", "K": "element", "Q": "proposition", "V": "evidence", "S": "stage",
    "L": "legal_rule", "G": "gap", "A": "asset",
}
PREFIX_BY_KIND = {v: k for k, v in KIND_BY_PREFIX.items()}

# 主体角色（detail.role）-> 风格角色键（styles/*.json 的 roles 里用 "party.<键>"）
PARTY_ROLE_KEYS = {
    "申请执行人": "applicant",
    "被执行人": "respondent",
    "执行法院": "court_enforce",
    "审判法院": "court_trial",
    "公安机关": "police",
    "检察院": "procuratorate",
    "案外人": "third_party",
    "代理律师": "lawyer",
    "银行": "bank",
    "其他": "other",
}
PARTY_TYPES = ("自然人", "法人", "机关")

# 图上的事实状态（视觉状态）。颜色不承载这些状态，只用文字＋线型。
VISUAL_STATUSES = ("confirmed", "party_claim", "statement", "unknown", "disputed", "inference", "gap")

# 需要 confirm_note 的标记（记录模型说明第四节第 2 条）
FLAGS_NEED_NOTE = ("ocr_corrected", "short_form", "lawyer_statement", "date_approx",
                   "needs_confirmation", "derived_value")
ADJUDICATED = ("party_admission", "procedurally_disputed", "judicially_determined")
PLACEHOLDER_ASSERTERS = {
    "未知", "不详", "某人", "本人", "律师", "有人", "无", "-", "—", "null", "none", "unknown",
    "代理律师", "我方律师", "对方律师", "本案律师", "律师本人", "律师本人陈述",
    "委托代理人", "诉讼代理人", "当事人", "原告", "被告", "我方", "对方",
}

RID_RE = re.compile(r"^[A-Z]\d{3}$")
DOC_ID_RE = re.compile(r"^D\d{3}$")
_FIELD = r"[A-Za-z_][A-Za-z0-9_]*"
REF_RE = re.compile(
    rf"^(?:src:(?P<src>D\d{{3}})|(?P<rid>[A-Z]\d{{3}}))"
    rf"(?:\.(?P<path>{_FIELD}(?:\.(?:{_FIELD}|\d+))*))?"
    rf"(?:\|(?P<fmt>[a-z_]+))?$"
)
DECIMAL_RE = re.compile(r"^-?\d+(\.\d{1,4})?$")
# C0/C1 控制字符、行/段分隔符。另外 Unicode 格式字符（Cf：双向控制符 U+202A–202E、U+2066–2069、U+200E/200F，
# 零宽字符 U+200B–200D、U+FEFF、软连字符 U+00AD 等）一律拒收：它们让“存储的字序/字形”与“显示的”不同，
# 逐字核对按存储的字比，读者看到的却是显示的字（红队：U+202E 让“执行通知”显示成“知通行执”）。见 control_problem。
CONTROL_RE = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def control_problem(s: str) -> str | None:
    """文字里有没有不许上图的字符：控制字符、行/段分隔符、Unicode 格式字符（Cf）。返回问题说明或 None。"""
    m = CONTROL_RE.search(s)
    if m:
        return f"含换行或控制字符 U+{ord(m.group()):04X}"
    for ch in s:
        if unicodedata.category(ch) == "Cf":
            return (f"含不可见的格式字符 U+{ord(ch):04X}（双向控制符、零宽字符等会让显示的字序或字形与存储的不同，"
                    "逐字核对就失效了）")
    return None


def spacing_problem(s: str) -> str | None:
    """显示文字的空白：不许首尾空白、不许连续空白（SVG/HTML 会折叠、PPTX 原样保留，两种产物显示的字就不一样）。"""
    if s != s.strip():
        return "首尾有空白"
    if re.search(r"\s{2,}", s):
        return "含连续空白"
    return None


# ---------------------------------------------------------------------------
# 只读化
# ---------------------------------------------------------------------------

def _freeze(obj: Any) -> Any:
    if isinstance(obj, dict):
        return MappingProxyType({k: _freeze(v) for k, v in obj.items()})
    if isinstance(obj, list):
        return tuple(_freeze(v) for v in obj)
    return obj


def thaw(obj: Any) -> Any:
    """把冻结的结构还原成普通 dict/list（用于写 JSON、嵌入作战板）。"""
    if isinstance(obj, Mapping):
        return {k: thaw(v) for k, v in obj.items()}
    if isinstance(obj, tuple):
        return [thaw(v) for v in obj]
    return obj


# ---------------------------------------------------------------------------
# 日期
# ---------------------------------------------------------------------------

def parse_bound_date(value: str) -> tuple[str, tuple[int, int | None, int | None], tuple[_dt.date, _dt.date]]:
    """解析区间界限日期字符串（YYYY / YYYY-MM / YYYY-MM-DD）-> (精度, (年,月,日), (首日, 末日))。非法抛 ValueError。"""
    if not isinstance(value, str):
        raise ValueError("日期界限必须是字符串")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        y, m, d = (int(b) for b in value.split("-"))
        day = _dt.date(y, m, d)
        return "day", (y, m, d), (day, day)
    if re.fullmatch(r"\d{4}-\d{2}", value):
        y, m = (int(b) for b in value.split("-"))
        if not 1 <= m <= 12:
            raise ValueError("月份超界")
        return "month", (y, m, None), (_dt.date(y, m, 1), _dt.date(y, m, calendar.monthrange(y, m)[1]))
    if re.fullmatch(r"\d{4}", value):
        y = int(value)
        return "year", (y, None, None), (_dt.date(y, 1, 1), _dt.date(y, 12, 31))
    raise ValueError(f"日期界限格式不合规：{value!r}")


def _format_bound_cn(value: str) -> str:
    prec, (y, m, d), _ = parse_bound_date(value)
    if prec == "day":
        return f"{y}年{m}月{d}日"
    if prec == "month":
        return f"{y}年{m}月"
    return f"{y}年"


@dataclass(frozen=True)
class DateVal:
    """事实表里的日期对象 {value, precision[, not_before, not_after]}。"""

    value: str | None
    precision: str
    not_before: str | None = None
    not_after: str | None = None

    @classmethod
    def from_obj(cls, obj: Any) -> "DateVal | None":
        if obj is None:
            return None
        if not isinstance(obj, Mapping) or "precision" not in obj:
            raise ValueError("日期必须是 {value, precision} 对象")
        return cls(obj.get("value"), obj["precision"], obj.get("not_before"), obj.get("not_after"))

    @property
    def known(self) -> bool:
        return self.precision != "unknown" and bool(self.value)

    @property
    def has_interval(self) -> bool:
        """精确日期未知，但有 not_before / not_after 区间界限（如“2024年12月以后”）。"""
        return not self.known and bool(self.not_before or self.not_after)

    def parts(self) -> tuple[int | None, int | None, int | None]:
        if not self.known:
            return (None, None, None)
        bits = [int(b) for b in str(self.value).split("-")]
        bits += [None] * (3 - len(bits))
        return (bits[0], bits[1], bits[2])

    def bounds(self) -> tuple[_dt.date, _dt.date] | None:
        """该日期所覆盖的首日和末日（按精度）。未知返回 None。"""
        if not self.known:
            return None
        y, m, d = self.parts()
        if self.precision == "day":
            day = _dt.date(y, m, d)
            return day, day
        if self.precision == "month":
            return _dt.date(y, m, 1), _dt.date(y, m, calendar.monthrange(y, m)[1])
        return _dt.date(y, 1, 1), _dt.date(y, 12, 31)

    def ordinal_bounds(self) -> tuple[int, int] | None:
        b = self.bounds()
        return None if b is None else (b[0].toordinal(), b[1].toordinal())

    def interval_date_bounds(self) -> tuple[tuple[_dt.date, _dt.date] | None, tuple[_dt.date, _dt.date] | None] | None:
        """区间界限的公历首末日：(not_before_bounds, not_after_bounds)；无区间界限时返回 None。"""
        if not self.has_interval:
            return None
        nb = parse_bound_date(self.not_before)[2] if self.not_before else None
        na = parse_bound_date(self.not_after)[2] if self.not_after else None
        return nb, na

    def interval_ordinal_bounds(self) -> tuple[tuple[int, int] | None, tuple[int, int] | None] | None:
        ib = self.interval_date_bounds()
        if ib is None:
            return None
        nb, na = ib
        return (None if nb is None else (nb[0].toordinal(), nb[1].toordinal()),
                None if na is None else (na[0].toordinal(), na[1].toordinal()))


def _date_problem(obj: Any) -> str | None:
    """日期对象的值与精度是否一致、是否真实存在，以及可选的 not_before / not_after 是否合法。返回问题说明或 None。"""
    if not isinstance(obj, Mapping):
        return "日期必须是 {value, precision} 对象"
    value, precision = obj.get("value"), obj.get("precision")
    nb, na = obj.get("not_before"), obj.get("not_after")
    if precision == "unknown":
        if value is not None:
            return "precision=unknown 时 value 必须为 null"
        nb_b = na_b = None
        if nb is not None:
            try:
                _, _, nb_b = parse_bound_date(nb)
            except ValueError:
                return f"not_before={nb!r} 不是真实日期"
        if na is not None:
            try:
                _, _, na_b = parse_bound_date(na)
            except ValueError:
                return f"not_after={na!r} 不是真实日期"
        if nb_b is not None and na_b is not None and nb_b[0] > na_b[1]:
            return f"not_before={nb} 晚于 not_after={na}"
        return None
    if nb is not None or na is not None:
        return f"precision={precision} 已有确定日期时，不得同时写 not_before / not_after"
    if not isinstance(value, str):
        return f"precision={precision} 时 value 不能为空"
    expect = {"day": r"^\d{4}-\d{2}-\d{2}$", "month": r"^\d{4}-\d{2}$", "year": r"^\d{4}$"}.get(precision)
    if expect is None:
        return f"未知精度 {precision}"
    if not re.match(expect, value):
        return f"value={value} 与精度 {precision} 不符"
    bits = [int(b) for b in value.split("-")]
    try:
        if len(bits) >= 2 and not 1 <= bits[1] <= 12:
            raise ValueError
        if len(bits) == 3:
            _dt.date(bits[0], bits[1], bits[2])
    except ValueError:
        return f"value={value} 不是真实日期"
    return None


def format_date_cn(obj: Any) -> str:
    """{value, precision[, not_before, not_after]} -> “2099年1月5日”/“2099年1月”/“2099年”/“2099年12月以后”/“2099年1月以前”。
    完全未知日期（无 value 且无区间界限）不格式化（抛 RefError）。"""
    d = DateVal.from_obj(obj)
    if d is None:
        raise RefError("日期未知，不能格式化为文字；请改用固定用语 date.unknown")
    if d.known:
        y, m, day = d.parts()
        if d.precision == "day":
            return f"{y}年{m}月{day}日"
        if d.precision == "month":
            return f"{y}年{m}月"
        return f"{y}年"
    if d.has_interval:
        if d.not_before and d.not_after:
            return f"{_format_bound_cn(d.not_before)}至{_format_bound_cn(d.not_after)}"
        if d.not_before:
            return f"{_format_bound_cn(d.not_before)}以后"
        return f"{_format_bound_cn(d.not_after)}以前"
    raise RefError("日期未知，不能格式化为文字；请改用固定用语 date.unknown")


def format_money(value: Any) -> str:
    """十进制字符串加千分位：“1257720.10” -> “1,257,720.10”。不加单位、不改小数位。"""
    if not isinstance(value, str) or not DECIMAL_RE.match(value):
        raise RefError(f"金额 {value!r} 不是十进制字符串")
    sign = "-" if value.startswith("-") else ""
    body = value.lstrip("-")
    whole, _, frac = body.partition(".")
    groups = []
    while len(whole) > 3:
        groups.insert(0, whole[-3:])
        whole = whole[:-3]
    groups.insert(0, whole)
    return sign + ",".join(groups) + (("." + frac) if frac else "")


def _format_int(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, int):
        raise RefError(f"{value!r} 不是整数")
    return str(value)


def _format_list(value: Any) -> str:
    if not isinstance(value, tuple) or not value:
        raise RefError(f"{value!r} 不是非空列表")
    out = []
    for v in value:
        if isinstance(v, bool) or not isinstance(v, (str, int)):
            raise RefError(f"列表元素 {v!r} 不是文字或整数")
        out.append(str(v))
    return "、".join(out)


# 格式化器是封闭集合，只做不改变事实的显示换算；模型不能新增。
FORMATTERS = {
    "money": format_money,
    "date": format_date_cn,
    "int": _format_int,
    "list": _format_list,
}


# ---------------------------------------------------------------------------
# 引用
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Ref:
    """解析后的引用。kind = record | source。"""

    raw: str
    kind: str
    id: str
    path: tuple[str, ...]
    fmt: str | None

    @property
    def record_id(self) -> str | None:
        return self.id if self.kind == "record" else None


def parse_ref(ref: str) -> Ref:
    """引用语法：
      E012.label、E012.short_label、M003.detail.value、C001.detail.parties.0（记录字段）
      src:D001.title（来源文书字段）
      可选格式化器后缀：M003.detail.value|money、E001.detail.date|date、V001.detail.pages|list
    裸编号（E012）只用作关联（data-ref），不能取字。
    """
    if not isinstance(ref, str):
        raise RefError(f"引用必须是字符串：{ref!r}")
    m = REF_RE.match(ref)
    if not m:
        raise RefError(f"引用格式不对：{ref!r}")
    fmt = m.group("fmt")
    if fmt is not None and fmt not in FORMATTERS:
        raise RefError(f"不认识的格式化器 |{fmt}（只允许 {', '.join(sorted(FORMATTERS))}）")
    path = tuple(m.group("path").split(".")) if m.group("path") else ()
    if m.group("src"):
        return Ref(ref, "source", m.group("src"), path, fmt)
    return Ref(ref, "record", m.group("rid"), path, fmt)


def ref_record_ids(refs: Iterable[str]) -> tuple[str, ...]:
    """从一组引用（字段引用或裸编号）里取出记录编号，去重、保持首次出现顺序。来源文书引用不计。"""
    out: list[str] = []
    for r in refs:
        p = parse_ref(r)
        if p.kind == "record" and p.id not in out:
            out.append(p.id)
    return tuple(out)


# ---------------------------------------------------------------------------
# 记录
# ---------------------------------------------------------------------------

class Record:
    """一条事实记录（只读）。字段与 schema 一致，另有 status（视觉状态）。"""

    __slots__ = ("_d",)

    def __init__(self, data: Mapping):
        object.__setattr__(self, "_d", data)

    def __setattr__(self, key, value):  # 只读
        raise AttributeError("Record 是只读的")

    def __getitem__(self, key: str) -> Any:
        return self._d[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self._d.get(key, default)

    @property
    def data(self) -> Mapping:
        return self._d

    id = property(lambda self: self._d["id"])
    kind = property(lambda self: self._d["kind"])
    label = property(lambda self: self._d["label"])
    short_label = property(lambda self: self._d.get("short_label"))
    detail = property(lambda self: self._d.get("detail") or MappingProxyType({}))
    sources = property(lambda self: self._d.get("sources") or ())
    flags = property(lambda self: self._d.get("flags") or ())
    fact_status = property(lambda self: self._d["fact_status"])
    record_type = property(lambda self: self._d["record_type"])
    lifecycle = property(lambda self: self._d["lifecycle"])

    @property
    def status(self) -> str:
        return visual_status(self)

    def __repr__(self) -> str:
        return f"Record({self.id} {self.kind} {self.label!r})"


# 不是文书原文、而是团队自己算的或推的：图上不能画成“文书支持”（红队：团队推算的“尚欠 81,999.21 元”画成了实线）
TEAM_BASES = ("团队分析表", "推算")
PARTY_CLAIM_BASES = ("文书原文", "团队分析表", "法院调取、律师留档")


def is_lawyer_statement(record: Record | Mapping) -> bool:
    """律师本人陈述（记录模型说明第三节）：source_statement + verification_basis=律师本人陈述（+ lawyer_statement 标记，
    载入时已核二者同时出现）。只有它才画成“律师陈述，未见文书”。"""
    return record.get("record_type") == "source_statement" and record.get("verification_basis") == "律师本人陈述"


def _is_direct_doc_amount(rec: Record | Mapping) -> bool:
    """是否为直接由文书原文支持的现行金额记录（不含团队分析表、推算或二次派生）。"""
    get = rec.get
    return (get("kind") == "amount"
            and get("lifecycle") == "current"
            and get("fact_status") == "confirmed"
            and get("record_type") == "fact"
            and get("verification_basis") == "文书原文"
            and "derived_value" not in (get("flags") or ()))


def is_computed_reproducible(record: Record | Mapping, facts: "Facts | None") -> bool:
    """计算所得（可复算）：kind=amount、record_type=fact、lifecycle=current、带 derived_value 标记、
    verification_basis=推算、fact_status=confirmed、有来源记录，且 context_refs（及 components 如有）里的输入记录
    全部是直接文书支持的现行金额，且带 components 时精确对账。
    record_type=inference 或 source_statement 或输入不全为文书支持的，一律不得洗成计算所得（仍按原状态/推断处理）。"""
    if facts is None:
        return False
    get = record.get
    if get("kind") != "amount":
        return False
    if get("record_type") != "fact":
        return False
    if get("lifecycle") != "current":
        return False
    if "derived_value" not in (get("flags") or ()):
        return False
    if get("verification_basis") != "推算":
        return False
    if get("fact_status") != "confirmed":
        return False
    if not get("sources"):
        return False
    ctx = get("context_refs") or ()
    if not ctx:
        return False
    for x in ctx:
        if x not in facts or not _is_direct_doc_amount(facts.get(x)):
            return False
    detail = get("detail") or {}
    comps = detail.get("components") or ()
    if comps:
        val = detail.get("value")
        if not isinstance(val, str) or not DECIMAL_RE.match(val):
            return False
        total = Decimal(0)
        for c in comps:
            ref = c.get("ref")
            sign = c.get("sign")
            if sign not in ("+", "-") or ref not in facts or not _is_direct_doc_amount(facts.get(ref)):
                return False
            v = facts.amount(ref)
            total += v if sign == "+" else -v
        if total != Decimal(val):
            return False
    return True


def visual_status(record: Record | Mapping, facts: "Facts | None" = None) -> str:
    """记录 -> 图上的事实状态（决定线型和标注词）。优先级：
    缺口(gap) > 律师陈述(statement) > 有争议(disputed) > 推断(record_type=inference)
    > 可复算计算所得(record_type=fact 且输入全为直接文书支持金额，按输入定为 confirmed + 附加标注)
    > 未知(unknown) > 当事人主张(party_claim) > 团队推算(inference) > 文书支持(confirmed)。

    - statement 只给律师本人陈述（fact_status 必须为 unknown，无 sources）。
    - 非律师的 source_statement（他方或我方有文书的主张、团队分析表所载口径）允许 fact_status=confirmed，
      显示为第七种状态 party_claim（含义：该主张有文书为证，内容不因此被认定）；若与他人说法冲突仍为 disputed，
      未知仍为 unknown。
    - record_type=inference 永远画成 inference（推断），不可借 derived_value 洗白成实线。
    - record_type=fact 且带 derived_value、verification_basis=推算、输入全部是直接文书支持金额的计算值，
      状态按输入定为 confirmed，并由 fill.status_tag_key 和 checks 强制附加“计算所得（可复算）”标注；
      输入不全是文书支持或对不上账的仍画推断。
    """
    get = record.get
    if get("kind") == "gap":
        return "gap"
    if is_lawyer_statement(record):
        return "statement"
    if get("fact_status") == "disputed":
        return "disputed"
    if get("record_type") == "inference":
        return "inference"
    if is_computed_reproducible(record, facts):
        return "confirmed"
    if get("fact_status") == "unknown":
        return "unknown"
    if get("record_type") == "source_statement":
        return "party_claim"
    if get("kind") != "stage" and (get("verification_basis") in TEAM_BASES
                                   or "derived_value" in (get("flags") or ())):
        return "inference"
    return "confirmed"


# 多条记录合成一个图元时，较弱的状态优先（供排版代码参考；检查器以 refs 第一个记录为准）
STATUS_WEAKNESS = {"gap": 6, "statement": 5, "disputed": 4, "inference": 3, "unknown": 2, "party_claim": 1,
                   "confirmed": 0}


# ---------------------------------------------------------------------------
# 事实表
# ---------------------------------------------------------------------------

class Facts:
    """载入并校验过的事实表（只读）。"""

    def __init__(self, data: Mapping, *, path: Path | None = None, sha256: str | None = None,
                 problems: tuple[str, ...] = ()):
        self._data = data
        self.path = path
        self.sha256 = sha256
        self.problems = problems  # strict=False 时收集到的显示文字问题
        self._records: dict[str, Record] = {r["id"]: Record(r) for r in data["records"]}
        self._sources: dict[str, Mapping] = {s["doc_id"]: s for s in data["sources"]}
        self._keep_terms: tuple[str, ...] | None = None

    # 基本属性 -------------------------------------------------------------
    case_id = property(lambda self: self._data["case_id"])
    matter_label = property(lambda self: self._data["matter_label"])
    version = property(lambda self: self._data["version"])
    vocab = property(lambda self: self._data["vocab"])
    data = property(lambda self: self._data)

    @property
    def version_label(self) -> str:
        return self._data["version"]["label"]

    @property
    def frozen(self) -> bool:
        return bool(self._data["version"]["frozen"])

    @property
    def keep_terms(self) -> tuple[str, ...]:
        """换行时不拆行的软整体词表：固定法律术语 + 本事实表主体与案件的 label / short_label。"""
        if self._keep_terms is None:
            from .measure import LEGAL_TERMS
            terms = set(LEGAL_TERMS)
            for r in self._records.values():
                if r.kind in ("party", "case", "asset"):
                    if len(r.label) >= 2:
                        terms.add(r.label)
                    if r.short_label and len(r.short_label) >= 2:
                        terms.add(r.short_label)
            self._keep_terms = tuple(sorted(terms, key=lambda s: (-len(s), s)))
        return self._keep_terms

    def __contains__(self, rid: str) -> bool:
        return rid in self._records

    def __iter__(self) -> Iterator[Record]:
        return iter(self._records.values())

    def __len__(self) -> int:
        return len(self._records)

    def ids(self) -> tuple[str, ...]:
        return tuple(self._records)

    def get(self, rid: str) -> Record:
        try:
            return self._records[rid]
        except KeyError:
            raise RefError(f"事实表里没有记录 {rid}") from None

    def source(self, doc_id: str) -> Mapping:
        try:
            return self._sources[doc_id]
        except KeyError:
            raise RefError(f"事实表里没有来源文书 {doc_id}") from None

    def sources(self) -> tuple[Mapping, ...]:
        return tuple(self._sources.values())

    def by_kind(self, kind: str) -> tuple[Record, ...]:
        return tuple(r for r in self._records.values() if r.kind == kind)

    # 取字 ---------------------------------------------------------------
    def resolve(self, ref: str | Ref) -> Any:
        """按引用取原始值（不要求是字符串）。"""
        p = ref if isinstance(ref, Ref) else parse_ref(ref)
        root: Any = self.get(p.id).data if p.kind == "record" else self.source(p.id)
        if not p.path:
            raise RefError(f"引用 {p.raw} 没有指到字段（裸编号只能用作关联）")
        cur = root
        for step in p.path:
            if isinstance(cur, Mapping):
                if step not in cur:
                    raise RefError(f"引用 {p.raw}：没有字段 {step}")
                cur = cur[step]
            elif isinstance(cur, tuple):
                if not step.isdigit() or int(step) >= len(cur):
                    raise RefError(f"引用 {p.raw}：列表下标 {step} 越界或不是数字")
                cur = cur[int(step)]
            else:
                raise RefError(f"引用 {p.raw}：{step} 之前的值不是对象或列表")
        return cur

    def text(self, ref: str) -> str:
        """按引用取图上文字（原样取出；只允许封闭集合里的格式化器做显示换算）。"""
        p = parse_ref(ref)
        value = self.resolve(p)
        if p.fmt:
            value = FORMATTERS[p.fmt](value)
        if not isinstance(value, str):
            raise RefError(f"引用 {ref} 的值不是文字（{type(value).__name__}）；可用 |int、|list、|money、|date 格式化")
        if value == "":
            raise RefError(f"引用 {ref} 的值是空字符串")
        prob = control_problem(value)
        if prob:
            raise RefError(f"引用 {ref} 的值{prob}，不能直接上图")
        return value

    def label(self, rid: str, short: bool = False) -> str:
        r = self.get(rid)
        if short and r.short_label:
            return r.short_label
        return r.label

    # 状态、保密与类别 ------------------------------------------------------
    def status(self, rid: str) -> str:
        return visual_status(self.get(rid), self)

    def is_computed(self, rid: str) -> bool:
        return is_computed_reproducible(self.get(rid), self)

    def is_confidential_source(self, doc_id: str) -> bool:
        """来源文书是否标为法院依法调取的保密材料（如微信流水、人行信用报告）。"""
        return bool(self.source(doc_id).get("court_obtained"))

    def is_confidential(self, rid: str) -> bool:
        """记录是否属于法院依法调取的保密材料：对外版（法官版、客户版）不得露出具体内容，只显示固定用语。"""
        r = self.get(rid)
        if "court_obtained" in r.flags or r.get("verification_basis") == "法院调取、律师留档":
            return True
        if any(self.is_confidential_source(s["doc_id"]) for s in r.sources):
            return True
        dr = r.detail.get("doc_ref")
        if isinstance(dr, str) and dr in self._sources and self.is_confidential_source(dr):
            return True
        return False

    def is_privacy_restricted(self, rid: str) -> bool:
        """记录是否含自然人第三人隐私信息（如姓名或私密关系）：仅限作战板折叠保密区，严禁进入对外版。"""
        return "privacy_restricted" in self.get(rid).flags

    def is_restricted_external(self, rid: str) -> bool:
        """是否属于对外版（法官版、客户版）不得暴露原文内容的受限记录（法院调取保密材料或隐私限制记录）。"""
        return self.is_confidential(rid) or self.is_privacy_restricted(rid)

    def ref_is_confidential(self, ref: str | Ref) -> bool:
        p = ref if isinstance(ref, Ref) else parse_ref(ref)
        if p.kind == "source":
            return self.is_confidential_source(p.id)
        return self.is_confidential(p.id)

    def ref_is_restricted_external(self, ref: str | Ref) -> bool:
        p = ref if isinstance(ref, Ref) else parse_ref(ref)
        if p.kind == "source":
            return self.is_confidential_source(p.id)
        return self.is_restricted_external(p.id)

    def role_key(self, rid: str) -> str:
        """该记录在风格令牌里的角色键：主体按角色（party.applicant 等），其余按类别（obj.event 等）。"""
        r = self.get(rid)
        if r.kind == "party":
            return "party." + PARTY_ROLE_KEYS.get(r.detail.get("role"), "other")
        return "obj." + r.kind

    # 日期与金额 -----------------------------------------------------------
    def date(self, rid: str, field_name: str | None = None) -> DateVal | None:
        """记录的主日期：event.date；period.start；relation.since；amount.as_of；其余返回 None。"""
        r = self.get(rid)
        default = {"event": "date", "period": "start", "relation": "since", "amount": "as_of"}.get(r.kind)
        key = field_name or default
        if key is None:
            return None
        return DateVal.from_obj(r.detail.get(key))

    def amount(self, rid: str) -> Decimal:
        r = self.get(rid)
        if r.kind != "amount":
            raise RefError(f"{rid} 不是金额记录")
        return Decimal(r.detail["value"])

    def flow_value(self, rid: str) -> Decimal:
        r = self.get(rid)
        if r.kind != "flow":
            raise RefError(f"{rid} 不是资金流向记录")
        if r.detail.get("amount_ref"):
            return self.amount(r.detail["amount_ref"])
        return Decimal(r.detail["value"])

    def reconcile(self, rid: str) -> tuple[bool, Decimal, Decimal]:
        """金额记录与其 components 是否对得上账：返回 (是否相等, 总数, 分项合计)。精确十进制运算。"""
        r = self.get(rid)
        total = self.amount(rid)
        comps = r.detail.get("components") or ()
        if not comps:
            raise RefError(f"{rid} 没有 components，无从对账")
        computed = Decimal(0)
        for c in comps:
            v = self.amount(c["ref"])
            computed += v if c["sign"] == "+" else -v
        return computed == total, total, computed

    def provenance(self, rid: str) -> list[dict]:
        """作战板“点节点看出处”用：[{doc_id, title, kind, case_no, page, quote}]（普通 dict）。"""
        out = []
        for s in self.get(rid).sources:
            src = self.source(s["doc_id"])
            out.append({
                "doc_id": s["doc_id"], "title": src["title"], "kind": src["kind"],
                "case_no": src.get("case_no"), "page": s.get("page"), "quote": s["quote"],
            })
        return out

    def to_plain(self) -> dict:
        return thaw(self._data)


# ---------------------------------------------------------------------------
# 载入与校验
# ---------------------------------------------------------------------------

def _schema_problems(instance: Any, schema_path: Path) -> list[str]:
    from jsonschema import Draft202012Validator

    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    problems = []
    for err in sorted(validator.iter_errors(instance), key=lambda e: [str(p) for p in e.absolute_path]):
        path = list(err.absolute_path)
        where = "/".join(str(p) for p in path) or "(根)"
        # records/67 这种下标不好找，补上该项自己的编号（E032、D004）
        if (len(path) >= 2 and path[0] in ("records", "sources") and isinstance(path[1], int)
                and isinstance(instance, Mapping) and isinstance(instance.get(path[0]), list)
                and 0 <= path[1] < len(instance[path[0]]) and isinstance(instance[path[0]][path[1]], Mapping)):
            own = instance[path[0]][path[1]].get("id" if path[0] == "records" else "doc_id")
            if isinstance(own, str) and own:
                where += f"（{own}）"
        problems.append(f"schema：{where}：{err.message}")
    return problems


def _is_rid(value: Any, kind: str | None = None) -> bool:
    if not isinstance(value, str) or not RID_RE.match(value):
        return False
    return kind is None or KIND_BY_PREFIX.get(value[0]) == kind


def _check_detail(rec: Mapping, ids: Mapping[str, str], doc_ids: set[str], vocab: Mapping,
                  out: list[str]) -> None:
    rid, kind = rec["id"], rec["kind"]
    d = rec.get("detail")
    if d is None:
        out.append(f"{rid}：kind={kind} 必须有 detail")
        return
    if not isinstance(d, Mapping):
        out.append(f"{rid}：detail 必须是对象")
        return

    def need(*keys: str) -> bool:
        ok = True
        for k in keys:
            if k not in d or d[k] in (None, ""):
                out.append(f"{rid}：detail.{k} 必填")
                ok = False
        return ok

    def ref_ok(key: str, kind_: str | None, nullable: bool = True) -> None:
        v = d.get(key)
        if v is None:
            if not nullable:
                out.append(f"{rid}：detail.{key} 必填")
            return
        if not _is_rid(v, kind_) or v not in ids:
            out.append(f"{rid}：detail.{key}={v!r} 不是已有的{kind_ or ''}记录")

    def refs_ok(key: str, kind_: str | None) -> None:
        v = d.get(key)
        if v is None:
            return
        if not isinstance(v, (list, tuple)):
            out.append(f"{rid}：detail.{key} 必须是列表")
            return
        for x in v:
            if not _is_rid(x, kind_) or x not in ids:
                out.append(f"{rid}：detail.{key} 里的 {x!r} 不是已有的{kind_ or ''}记录")

    def doc_ok(key: str, nullable: bool = True) -> None:
        v = d.get(key)
        if v is None:
            if not nullable:
                out.append(f"{rid}：detail.{key} 必填")
            return
        if not isinstance(v, str) or v not in doc_ids:
            out.append(f"{rid}：detail.{key}={v!r} 不是 sources 里的文书编号")

    def date_ok(key: str, nullable: bool = True) -> None:
        if key not in d or d[key] is None:
            if not nullable:
                out.append(f"{rid}：detail.{key} 必填（未知日期写 {{value:null, precision:unknown}}）")
            return
        prob = _date_problem(d[key])
        if prob:
            out.append(f"{rid}：detail.{key}：{prob}")

    def str_ok(key: str, nullable: bool = True) -> None:
        v = d.get(key)
        if v is None:
            if not nullable:
                out.append(f"{rid}：detail.{key} 必填")
            return
        if not isinstance(v, str) or not v.strip():
            out.append(f"{rid}：detail.{key} 必须是非空文字")
        elif control_problem(v):
            out.append(f"{rid}：detail.{key} {control_problem(v)}")

    def decimal_ok(key: str) -> None:
        v = d.get(key)
        if not isinstance(v, str) or not DECIMAL_RE.match(v):
            out.append(f"{rid}：detail.{key}={v!r} 必须是十进制字符串（如 \"123456.00\"）")

    if kind == "party":
        if need("role", "party_type"):
            if d["role"] not in PARTY_ROLE_KEYS:
                out.append(f"{rid}：detail.role={d['role']!r} 不在主体角色表里（{'、'.join(PARTY_ROLE_KEYS)}）")
            if d["party_type"] not in PARTY_TYPES:
                out.append(f"{rid}：detail.party_type={d['party_type']!r} 只能是 {'、'.join(PARTY_TYPES)}")
    elif kind == "case":
        need("case_no", "court", "case_type")
        str_ok("case_no", False)
        str_ok("case_type", False)
        court = d.get("court")
        if isinstance(court, str) and RID_RE.match(court):
            ref_ok("court", "party")
        else:
            str_ok("court", False)
        refs_ok("parties", "party")
        str_ok("result")
    elif kind == "document":
        doc_ok("doc_ref", nullable=False)
        ref_ok("case_ref", "case")
    elif kind == "event":
        date_ok("date", nullable=False)
        if need("action") and d["action"] not in vocab["event_actions"]:
            out.append(f"{rid}：detail.action={d['action']!r} 不在 vocab.event_actions 里")
        ref_ok("actor", "party")
        ref_ok("target", "party")
        str_ok("object")
        doc_ok("doc_ref")
    elif kind == "relation":
        if need("from", "to", "verb"):
            if d["verb"] not in vocab["relation_verbs"]:
                out.append(f"{rid}：detail.verb={d['verb']!r} 不在 vocab.relation_verbs 里")
        for end_key in ("from", "to"):
            v = d.get(end_key)
            if v is None:
                out.append(f"{rid}：detail.{end_key} 必填")
            elif not _is_rid(v, None) or v not in ids or ids[v] not in ("party", "case", "asset"):
                out.append(f"{rid}：detail.{end_key}={v!r} 不是已有的主体、案件或标的物记录")
        date_ok("since")
        date_ok("until")
    elif kind == "asset":
        need("name", "asset_type")
        str_ok("name", False)
        str_ok("asset_type", False)
        str_ok("model")
        idents = d.get("identifiers")
        if idents is not None:
            if not isinstance(idents, (list, tuple)):
                out.append(f"{rid}：detail.identifiers 必须是列表")
            else:
                for i, item in enumerate(idents):
                    if not isinstance(item, str) or not item.strip():
                        out.append(f"{rid}：detail.identifiers[{i}] 必须是非空文字")
                    elif control_problem(item):
                        out.append(f"{rid}：detail.identifiers[{i}] {control_problem(item)}")
    elif kind == "amount":
        if need("value", "currency"):
            decimal_ok("value")
            if d["currency"] != "CNY":
                out.append(f"{rid}：detail.currency 只能是 CNY")
        str_ok("basis")
        date_ok("as_of")
        comps = d.get("components")
        if comps is not None:
            if not isinstance(comps, (list, tuple)) or not comps:
                out.append(f"{rid}：detail.components 必须是非空列表")
            else:
                for i, c in enumerate(comps):
                    if not isinstance(c, Mapping) or set(c) != {"ref", "sign"}:
                        out.append(f"{rid}：components[{i}] 必须正好有 ref 和 sign")
                        continue
                    if not _is_rid(c["ref"], "amount") or c["ref"] not in ids:
                        out.append(f"{rid}：components[{i}].ref={c['ref']!r} 不是已有的金额记录")
                    if c["sign"] not in ("+", "-"):
                        out.append(f"{rid}：components[{i}].sign 只能是 + 或 -")
                    if c.get("ref") == rid:
                        out.append(f"{rid}：components 不能引用自己")
    elif kind == "flow":
        need("from", "to")
        ref_ok("from", None, nullable=False)
        ref_ok("to", None, nullable=False)
        has_ref, has_val = d.get("amount_ref") is not None, d.get("value") is not None
        if has_ref == has_val:
            out.append(f"{rid}：detail.amount_ref 和 detail.value 必须正好有一个")
        if has_ref:
            ref_ok("amount_ref", "amount")
        if has_val:
            decimal_ok("value")
        per = d.get("period")
        if per is not None:
            if not isinstance(per, Mapping) or set(per) - {"start", "end"}:
                out.append(f"{rid}：detail.period 必须是 {{start, end}}")
            else:
                for k in ("start", "end"):
                    if per.get(k) is not None:
                        prob = _date_problem(per[k])
                        if prob:
                            out.append(f"{rid}：detail.period.{k}：{prob}")
        str_ok("channel")
        cnt = d.get("count")
        if cnt is not None and (isinstance(cnt, bool) or not isinstance(cnt, int) or cnt < 0):
            out.append(f"{rid}：detail.count 必须是非负整数或 null")
    elif kind == "period":
        date_ok("start", nullable=False)
        date_ok("end", nullable=False)
        str_ok("kind")
        ref_ok("legal_rule_ref", "legal_rule")
        if (d.get("start") is not None and d.get("end") is not None
                and _date_problem(d["start"]) is None and _date_problem(d["end"]) is None):
            s, e = DateVal.from_obj(d["start"]), DateVal.from_obj(d["end"])
            if s.known and e.known and s.bounds()[0] > e.bounds()[1]:
                out.append(f"{rid}：期间的 start 晚于 end")
    elif kind == "element":
        str_ok("crime_or_claim", False)
        refs_ok("legal_rule_refs", "legal_rule")
    elif kind == "proposition":
        ref_ok("element_ref", "element", nullable=False)
        str_ok("text", False)
    elif kind == "evidence":
        doc_ok("doc_ref", nullable=False)
        pages = d.get("pages")
        if pages is not None and not (
            isinstance(pages, str) or (isinstance(pages, (list, tuple))
                                       and all(isinstance(p, int) and not isinstance(p, bool) for p in pages))):
            out.append(f"{rid}：detail.pages 必须是页码整数列表或文字")
        if need("proves"):
            refs_ok("proves", "proposition")
    elif kind == "stage":
        need("stage_key", "name", "order")
        str_ok("stage_key", False)
        str_ok("name", False)
        if "order" in d and (isinstance(d["order"], bool) or not isinstance(d["order"], int)):
            out.append(f"{rid}：detail.order 必须是整数")
    elif kind == "legal_rule":
        need("law", "article")
        str_ok("law", False)
        str_ok("article", False)
        str_ok("version_note")
        str_ok("url")
        vo = d.get("verified_on")
        if vo is not None and (not isinstance(vo, str) or not re.match(r"^\d{4}-\d{2}-\d{2}$", vo)):
            out.append(f"{rid}：detail.verified_on 必须是 YYYY-MM-DD")
    elif kind == "gap":
        need("missing", "next_step")
        str_ok("missing", False)
        str_ok("next_step", False)


def freeze_content_sha256(data: Mapping) -> str:
    """计算冻结内容摘要：将 version.freeze_sha256 置为 null 后按规范 JSON 序列化求 sha256（无自指循环）。"""
    plain = thaw(data)
    if isinstance(plain.get("version"), dict):
        plain["version"] = {**plain["version"], "freeze_sha256": None}
    raw = json.dumps(plain, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _check_records(data: Mapping) -> list[str]:
    out: list[str] = []
    records = data["records"]
    vocab = data["vocab"]
    doc_ids: set[str] = set()
    for s in data["sources"]:
        if s["doc_id"] in doc_ids:
            out.append(f"来源文书编号 {s['doc_id']} 重复")
        doc_ids.add(s["doc_id"])
        if s.get("doc_date") is not None:
            prob = _date_problem(s["doc_date"])
            if prob:
                out.append(f"来源 {s['doc_id']}.doc_date：{prob}")
    ids: dict[str, str] = {}
    for r in records:
        if r["id"] in ids:
            out.append(f"记录编号 {r['id']} 重复")
        ids[r["id"]] = r["kind"]
    # 同一本案号只建一条案件记录：“之一”“之二”是该案下的文书编号（0.3.0，案件层级图按本案号匹配后必须有这一条）
    case_by_base: dict[str, str] = {}
    for r in records:
        d = r.get("detail")
        if r.get("kind") != "case" or not isinstance(d, Mapping) or not isinstance(d.get("case_no"), str):
            continue
        base = case_base(normalize_text(d["case_no"]))
        if base in case_by_base:
            out.append(f"{r['id']} 与 {case_by_base[base]} 是同一案号（“之一”“之二”是该案下的文书编号，不另建案件记录）")
        else:
            case_by_base[base] = r["id"]
    frozen = data["version"]["frozen"]
    fsha = data["version"].get("freeze_sha256")
    if frozen and fsha is not None:
        if not isinstance(fsha, str) or not re.fullmatch(r"[0-9a-f]{64}", fsha):
            out.append(f"version.freeze_sha256={fsha!r} 必须是 64 位小写十六进制 sha256")
        else:
            want_sha = freeze_content_sha256(data)
            if fsha != want_sha:
                out.append(f"version.freeze_sha256={fsha[:12]}… 与事实表内容摘要 {want_sha[:12]}… 不符（冻结后被改动）")

    for r in records:
        rid, kind = r["id"], r["kind"]
        flags = set(r.get("flags") or ())
        if KIND_BY_PREFIX.get(rid[0]) != kind:
            out.append(f"{rid}：编号首字母 {rid[0]} 应对应 kind={KIND_BY_PREFIX.get(rid[0])}，实为 {kind}")
        if control_problem(r["label"]):
            out.append(f"{rid}：label {control_problem(r['label'])}")
        if not r["label"].strip():
            out.append(f"{rid}：label 不能是空白")
        # 引用不断链
        for key in ("adjudication_refs", "support_refs", "conflict_refs", "context_refs"):
            for x in r.get(key) or ():
                if x not in ids:
                    out.append(f"{rid}：{key} 里的 {x} 不存在")
                elif x == rid:
                    out.append(f"{rid}：{key} 不能引用自己")
        if r.get("case_ref") is not None and ids.get(r["case_ref"]) != "case":
            out.append(f"{rid}：case_ref={r['case_ref']} 不是已有的案件记录")
        for i, s in enumerate(r.get("sources") or ()):
            if s["doc_id"] not in doc_ids:
                out.append(f"{rid}：sources[{i}].doc_id={s['doc_id']} 不在 sources 里")
        _check_detail(r, ids, doc_ids, vocab, out)

        # 第三节：状态规则
        fs, rt = r["fact_status"], r["record_type"]
        if fs == "confirmed" and not r.get("sources"):
            out.append(f"{rid}：fact_status=confirmed 必须有来源原文（sources 不能为空）")
        if fs == "confirmed" and r["verification_basis"] == "律师本人陈述":
            out.append(f"{rid}：律师本人陈述不能标 confirmed")
        if fs == "disputed" and not r.get("conflict_refs"):
            out.append(f"{rid}：fact_status=disputed 必须有 conflict_refs")
        if fs == "unknown" and not (r.get("gap_reason") or "").strip():
            out.append(f"{rid}：fact_status=unknown 必须写 gap_reason")
        if rt == "source_statement":
            who = (r.get("asserted_by") or "").strip()
            if not who or who.lower() in PLACEHOLDER_ASSERTERS:
                out.append(f"{rid}：source_statement 的 asserted_by 必须写具体是谁（现为 {who!r}）")
        if rt == "inference" and not r.get("context_refs"):
            out.append(f"{rid}：record_type=inference 必须在 context_refs 列出前提")
        if r["adjudication_status"] in ADJUDICATED and not r.get("adjudication_refs"):
            out.append(f"{rid}：adjudication_status={r['adjudication_status']} 必须有 adjudication_refs")
        if (kind == "legal_rule") != (rt == "legal_rule"):
            out.append(f"{rid}：kind=legal_rule 与 record_type=legal_rule 必须同时出现")
        if rt == "legal_rule" and r["verification_basis"] != "法条原文":
            out.append(f"{rid}：法条记录的 verification_basis 必须是 法条原文")
        # 律师陈述的一组规矩
        is_lawyer = r["verification_basis"] == "律师本人陈述"
        if is_lawyer != ("lawyer_statement" in flags):
            out.append(f"{rid}：verification_basis=律师本人陈述 与 flags 含 lawyer_statement 必须同时出现")
        if is_lawyer:
            if fs != "unknown" and fs != "confirmed":
                out.append(f"{rid}：律师本人陈述的 fact_status 只能是 unknown（现为 {fs}）")
            if rt != "source_statement":
                out.append(f"{rid}：律师本人陈述必须是 record_type=source_statement")
            if r.get("sources"):
                # 图上一律标“律师陈述，未见文书”：有文书出处就不是这种情况，标注词会说假话
                out.append(f"{rid}：律师本人陈述不能有 sources（图上要标“律师陈述，未见文书”）；"
                           "有文书的，应按文书原文建记录")
        elif rt == "source_statement" and fs == "confirmed":
            # 非律师的 source_statement 允许 fact_status=confirmed（显示为第七种状态“当事人主张”：有文书证明作出过
            # 该主张，内容不因此被认定）；但必须有 sources（上文已核）且依据只能是文书原文或团队分析表。
            if r["verification_basis"] not in PARTY_CLAIM_BASES:
                out.append(f"{rid}：当事人主张（source_statement + confirmed）的 verification_basis 只能是 "
                           f"{'、'.join(PARTY_CLAIM_BASES)}，不能是 {r['verification_basis']}")
        # 第四节：标记规则
        if r.get("short_label") and "short_form" not in flags:
            out.append(f"{rid}：用了 short_label 就必须带 short_form 标记")
        if flags & set(FLAGS_NEED_NOTE) and not (r.get("confirm_note") or "").strip():
            out.append(f"{rid}：带 {'、'.join(sorted(flags & set(FLAGS_NEED_NOTE)))} 标记必须写 confirm_note")
        if "derived_value" in flags and not r.get("context_refs"):
            out.append(f"{rid}：derived_value 必须在 context_refs 列出参与计算的记录")
        if frozen and flags and not r.get("confirmed_by_root", False):
            out.append(f"{rid}：带标记（{'、'.join(sorted(flags))}）且 confirmed_by_root=false，不得进入冻结版")
        if kind == "gap" and fs == "confirmed":
            out.append(f"{rid}：缺口记录不能标 confirmed")
    out.extend(_check_text_hygiene(data))
    out.extend(_matter_label_problems(data["matter_label"]))
    out.extend(_check_source_meta(data))
    return out


def _strings(obj: Any, where: str) -> Iterator[tuple[str, str]]:
    if isinstance(obj, str):
        yield where, obj
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            yield from _strings(v, f"{where}.{k}")
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            yield from _strings(v, f"{where}[{i}]")


def _check_text_hygiene(data: Mapping) -> list[str]:
    """全表的字符串：不许控制字符和 Unicode 格式字符（双向控制符、零宽字符等）；会上图的显示文字不许首尾空白、
    连续空白（SVG/HTML 折叠空白，PPTX 原样保留，两种产物显示的字会不一样）。quote 是逐字摘录，不核空白。"""
    out: list[str] = []
    for where, s in _strings(data, "$"):
        prob = control_problem(s)
        if prob:
            out.append(f"{where}：{prob}")
    display: list[tuple[str, str]] = [("matter_label", data["matter_label"]), ("version.label", data["version"]["label"])]
    for src in data["sources"]:
        for k in ("title", "case_no", "court"):
            if isinstance(src.get(k), str):
                display.append((f"来源 {src['doc_id']}.{k}", src[k]))
    for r in data["records"]:
        for k in ("label", "short_label", "asserted_by", "gap_reason", "confirm_note"):
            if isinstance(r.get(k), str):
                display.append((f"{r['id']}.{k}", r[k]))
        display.extend(_strings(r.get("detail") or {}, f"{r['id']}.detail"))
    for where, s in display:
        prob = spacing_problem(s)
        if prob:
            out.append(f"{where}={s!r}：显示文字{prob}（SVG/HTML 会折叠空白、PPTX 原样保留，两种产物显示的字会不一样）")
    return out


# 案件名称（matter_label）印在交付件每一页的页眉和标题上，却没有出处可核：只许是不含事实的“案件名称”，
# 不许夹带案号、金额、日期、数字和“已/未”一类结论（红队：写成“…执9999号 执行标的999,999.00元 已全部履行”照样每页都印）
MATTER_CONCLUSION_WORDS = ("已", "未", "认定", "成立", "构成", "有罪", "无罪", "完毕", "结清", "全额")


def _matter_label_problems(s: str) -> list[str]:
    out: list[str] = []
    what = f"matter_label={s!r}"
    if re.search(r"[0-9０-９]", s):
        out.append(f"{what}：案件名称不许含数字（案号、金额、日期一律放进记录、带出处）")
    if re.search(r"[零壹贰叁肆伍陆柒捌玖拾佰仟〇○]", s) or extract_dates(s) or extract_case_nos(s):
        out.append(f"{what}：案件名称不许含案号、日期或大写数字")
    hits = [w for w in MATTER_CONCLUSION_WORDS if w in s]
    if hits:
        out.append(f"{what}：案件名称不许含“{'、'.join(hits)}”一类结论用语（结论要有出处，放进记录）")
    return out


def _check_source_meta(data: Mapping) -> list[str]:
    """来源文书的 title、case_no、court 印在图注和页脚上：标题和 case_no 里的案号必须是事实表里已有的案件
    （之一、之二等分号按本案号核），court 必须是事实表里的主体名称或案件法院。给了案卷根目录时，
    verify_sources 再核这些在文书文字稿里找得到。"""
    out: list[str] = []
    case_nos: set[str] = set()
    courts: set[str] = set()
    for r in data["records"]:
        d = r.get("detail") or {}
        if r["kind"] == "case" and isinstance(d.get("case_no"), str):
            case_nos.add(case_base(normalize_text(d["case_no"])))
            if isinstance(d.get("court"), str) and not RID_RE.match(d["court"]):
                courts.add(d["court"])
        if r["kind"] == "party":
            courts.add(r["label"])
    for src in data["sources"]:
        did = src["doc_id"]
        for k in ("title", "case_no"):
            v = src.get(k)
            if not isinstance(v, str):
                continue
            for cn in extract_case_nos(v):
                if case_base(cn) not in case_nos:
                    out.append(f"来源 {did}.{k} 里的案号 {cn} 不是事实表里已有的案件（先建案件记录，或改正文书信息）")
        court = src.get("court")
        if isinstance(court, str) and court not in courts:
            out.append(f"来源 {did}.court={court!r} 不是事实表里的主体名称或案件法院")
    return out


# --- 显示文字与来源原文 ------------------------------------------------------

_WS_RE = re.compile(r"\s+")
_FW_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")
# 案号：括号认（）()〔〕【】[]；“…号之一/之二”是另一份文书，后缀一并取出核对（只按“…号”核会把之二当成之一）。
# 比对时只做记录模型说明允许的三种规范化：括号写法不同（〔2099〕与（2099））按不同的字处理，核不上就报。
CASE_NO_RE = re.compile(r"[（(〔【\[]\d{4}[）)〕】\]][^\s（）()〔〕【】\[\]，,。；;、：:]{1,40}?号"
                        r"(?:之[一二三四五六七八九十百]+)?")
# 公证书编号（非法院案号）：精准匹配“（YYYY）<公证处简称>证[民/经/执/内/涉/外/内民/内经/涉民/涉经/外民/外经]?字第\d+号”
# 或“<公证处简称>[内/涉/外][民/经]证字第\d+号”；绝不排除任何法院案号（含新旧民初/执/执恢/执监/刑初/行初/证保等）。
_NOTARY_NO_RE = re.compile(
    r"^[（(〔【\[]\d{4}[）)〕】\]][^\s（）()〔〕【】\[\]，,。；;、：:]{1,30}?"
    r"(?:证(?:内民|内经|涉民|涉经|外民|外经|[民经执内涉外])?|(?:内民|内经|涉民|涉经|外民|外经)证)"
    r"字第\d+号$"
)
# 法律法规/司法解释/规范性文件发文字号（如法释〔2024〕13号→〔2024〕13号、高检发释字〔2001〕5号→〔2001〕5号）：
# 括号年份与“号”之间仅含纯数字（或“第+数字”），不含法院代字和案件类型代字，绝非法院案号。
_STATUTE_DOC_NO_RE = re.compile(r"^[（(〔【\[]\d{4}[）)〕】\]]第?\d+号$")
_CASE_SUFFIX_RE = re.compile(r"之[一二三四五六七八九十百]+$")
_DATE_CN_RE = re.compile(r"(\d{4})年(?:(\d{1,2})月(?:(\d{1,2})日)?)?")
_DATE_ISO_RE = re.compile(r"(?<![\d.])(\d{4})-(\d{1,2})(?:-(\d{1,2}))?(?![\d.])"
                          r"|(?<![\d.])(\d{4})([./])(\d{1,2})\5(\d{1,2})(?![\d.])")
_SHORT_YEAR_RE = re.compile(r"(?<![\d〇○零一二三四五六七八九])\d{2}年\d{1,2}月")
_CN_DIGIT = {"〇": 0, "○": 0, "零": 0, "0": 0, "０": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_DATE_HANZI_RE = re.compile(r"([〇○零0０一二三四五六七八九]{4})年([一二三四五六七八九十]{1,3})月(?:([一二三四五六七八九十]{1,3})日)?")
_AMOUNT_RE = re.compile(r"(?<![\d.])(\d{1,3}(?:[,，]\d{3})+|\d+)(?:\.(\d+))?(?!\d|\.\d)(万元|元|万)?")
# 汉字金额（大写“壹拾贰万叁仟肆佰伍拾陆元整”、小写“三万元”）：按数值与 quote 比对
_CN_NUM = {"零": 0, "〇": 0, "○": 0, "一": 1, "壹": 1, "二": 2, "贰": 2, "两": 2, "三": 3, "叁": 3, "四": 4, "肆": 4,
           "五": 5, "伍": 5, "六": 6, "陆": 6, "七": 7, "柒": 7, "八": 8, "捌": 8, "九": 9, "玖": 9}
_CN_UNIT = {"十": 10, "拾": 10, "百": 100, "佰": 100, "千": 1000, "仟": 1000}
_CN_BIG = {"万": 10 ** 4, "亿": 10 ** 8}
_CN_AMOUNT_RE = re.compile(r"([零〇○壹贰叁肆伍陆柒捌玖拾佰仟万亿一二两三四五六七八九十百千]+)[元圆]"
                           r"(?:([零壹贰叁肆伍陆柒捌玖一二两三四五六七八九])角)?(?:([零壹贰叁肆伍陆柒捌玖一二两三四五六七八九])分)?")
# OCR 更正的机读写法：confirm_note 里逐处写 “原样”→“更正”
OCR_PAIR_RE = re.compile(r"“([^“”]+)”\s*→\s*“([^“”]+)”")


def normalize_text(s: str) -> str:
    """记录模型说明第四节允许的规范化：去掉空白、全角数字转半角。"""
    return _WS_RE.sub("", s).translate(_FW_DIGITS)


def extract_case_nos(s: str) -> list[str]:
    """文字里的法院案号（规范化后：去空白、全角数字转半角），含“之一”一类分号后缀；精准排除公证书编号与法规/司法解释发文字号。"""
    return [cn for cn in CASE_NO_RE.findall(normalize_text(s))
            if not _NOTARY_NO_RE.match(cn) and not _STATUTE_DOC_NO_RE.match(cn)]


def case_base(case_no: str) -> str:
    """去掉“之一/之二”分号后缀的本案号。"""
    return _CASE_SUFFIX_RE.sub("", case_no)


def _cn_small(s: str) -> int | None:
    if not s:
        return None
    if s == "十":
        return 10
    if "十" in s:
        a, _, b = s.partition("十")
        tens = _CN_DIGIT.get(a, None) if a else 1
        ones = _CN_DIGIT.get(b, None) if b else 0
        if tens is None or ones is None:
            return None
        return tens * 10 + ones
    if len(s) == 1:
        return _CN_DIGIT.get(s)
    return None


def _cn_int(s: str) -> int | None:
    """汉字数字（含大写）→ 整数：“壹拾贰万叁仟肆佰伍拾陆”→123456，“三万”→30000。写法不对返回 None。"""
    total = section = 0
    num: int | None = None
    for ch in s:
        if ch in _CN_NUM:
            d = _CN_NUM[ch]
            if d == 0:
                num = 0          # “零”只是占位
                continue
            if num not in (None, 0):
                return None      # 两个数字连写（“一二万”）不是金额写法
            num = d
        elif ch in _CN_UNIT:
            section += (1 if num is None else num) * _CN_UNIT[ch]
            num = None
        elif ch in _CN_BIG:
            section += num or 0
            if section == 0:
                return None
            total += section * _CN_BIG[ch]
            section, num = 0, None
        else:
            return None
    return total + section + (num or 0)


def _variants(s: str) -> list[str]:
    """两种规范化写法：空白折叠成一个空格（保留数字之间的分隔）、空白全部去掉（容忍 OCR 拆字）。"""
    t = s.translate(_FW_DIGITS)
    return [_WS_RE.sub(" ", t), _WS_RE.sub("", t)]


def extract_dates(s: str) -> list[tuple[int, int | None, int | None]]:
    """从文字里取出日期（阿拉伯数字、ISO、汉字数字三种写法），返回 (年, 月, 日)，缺的部分为 None。"""
    found: list[tuple[int, int | None, int | None]] = []
    for t in _variants(s):
        for item in _extract_dates_one(t):
            if item not in found:
                found.append(item)
    return found


def _extract_dates_one(t: str, *, keep_invalid: bool = False) -> list[tuple[int, int | None, int | None]]:
    found: list[tuple[int, int | None, int | None]] = []
    for m in _DATE_CN_RE.finditer(t):
        y = int(m.group(1))
        mo = int(m.group(2)) if m.group(2) else None
        d = int(m.group(3)) if m.group(3) else None
        found.append((y, mo, d))
    for m in _DATE_ISO_RE.finditer(t):
        if m.group(1):
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3)) if m.group(3) else None
        else:
            y, mo, d = int(m.group(4)), int(m.group(6)), int(m.group(7))
        if keep_invalid or (1 <= mo <= 12 and (d is None or 1 <= d <= 31)):
            found.append((y, mo, d))
    for m in _DATE_HANZI_RE.finditer(t):
        y = int("".join(str(_CN_DIGIT[c]) for c in m.group(1)))
        mo, d = _cn_small(m.group(2)), _cn_small(m.group(3) or "")
        if mo or keep_invalid:
            found.append((y, mo or 0, d))
    return found


def _real_date(y: int, mo: int | None, d: int | None) -> bool:
    if mo is None:
        return True
    if not 1 <= mo <= 12:
        return False
    if d is None:
        return True
    try:
        _dt.date(y, mo, d)
    except ValueError:
        return False
    return True


def date_text_problems(s: str) -> list[str]:
    """显示文字里的日期写法（不看标记、不看有没有来源，一律核）：日期必须真实存在；不许两位年份（“99年6月15日”
    分不清世纪，也核不了）。"""
    out: list[str] = []
    for t in _variants(s):
        for y, mo, d in _extract_dates_one(t, keep_invalid=True):
            if not _real_date(y, mo, d):
                bad = f"{y}年{mo}月" + (f"{d}日" if d else "")
                if f"不存在的日期 {bad}" not in out:
                    out.append(f"不存在的日期 {bad}")
        m = _SHORT_YEAR_RE.search(t)
        if m and f"两位年份 {m.group(0)}" not in out:
            out.append(f"两位年份 {m.group(0)}（写全四位年份）")
    return out


# 来源侧哪些数字能给金额作证（Codex B1，0.3.0 定稿）：
# - 先把日期（三种写法）、案号、时刻换成占位符“〓”（不算表格分格），再做两种空白写法（保留空白／去掉全部空白），
#   所以“410 000元”“1 2 3 4 5 6 . 0 0元”这类排版空格、OCR 拆字能拼回，日期与相邻列也不会拼进金额；
# - 带“元／万元”的直接认；带“万”、千分位或小数的认（表格、流水常见），但后面接计量词（年、月、日、页、号、笔、次、%…）
#   或前面是账号、编号、电话一类的不认；
# - 光秃秃的整数（没有单位、千分位、小数）只有前面 16 字内有收付类词才认（“余额（元）：53000”）。
# 年份、日期、案号、页码因此一律不能给“××元”作证。
_MONEY_WORDS = re.compile(
    r"人民币|[¥￥]|CNY|金额|余额|本金|利息|货款|欠款|存款|应付|实付|尚欠|收款|还款|付款|支付|垫付|"
    r"转账|转入|转出|扣划|汇入|汇出|到账|到位|执行款|费用|合计|小计|共计|总计", re.I)
_NON_MONEY_SUFFIX = re.compile(r"\s*(?:年|月|日|时|分(?:钟)?|秒|页|号|笔|次|件|份|人(?!民币)|张|台|条|%|％|天|个|期|岁|米|吨|方|层|室|户|项|名|位|辆|套|宗)")
# 数字后紧跟“人民币元”“元人民币”也是带单位
_RMB_UNIT_AFTER = re.compile(r"\s*人民币\s*元")
# 表格里自成一格的整数（流水、对账明细常见）：“| 525000 |”；DOCX 抽出的表格用全角“｜”分格，同样认
_TABLE_CELL_BEFORE = re.compile(r"[|｜]\s*$")
_TABLE_CELL_AFTER = re.compile(r"\s*[|｜]")
_NON_MONEY_PREFIX = re.compile(
    r"(?:账号|帐号|卡号|编号|号码|电话|手机|身份证|证件|代码|尾号|序号|批号|单号|流水号|凭证号|车牌|牌照|型号|编码)"
    r"\s*[：:]?\s*$")
_TIME_RE = re.compile(r"(?<![\d:])\d{1,2}:\d{2}(?::\d{2})?(?![\d:])")
_AMOUNT_STRIP = (CASE_NO_RE, _DATE_CN_RE, _DATE_ISO_RE, _DATE_HANZI_RE, _TIME_RE)


_STRIPPED = "〓"   # 占位符：隔开数字，但不算表格分格（夹在两个日期、案号之间的整数不能当成单独一格的金额）


def _strip_non_amounts(text: str) -> str:
    for pattern in _AMOUNT_STRIP:
        text = pattern.sub(_STRIPPED, text)
    return text


def _source_amount_texts(s: str) -> list[str]:
    folded = _strip_non_amounts(_WS_RE.sub(" ", s.translate(_FW_DIGITS)))
    joined = _strip_non_amounts(_WS_RE.sub("", folded))
    return [folded, joined]


def extract_amounts(s: str, *, require_marker: bool) -> list[Decimal]:
    """取出金额（按数值）。require_marker=True 用于显示文字：只认带“元／万元／万”、千分位或小数点的数字，
    后接百分号、计量词的不算。require_marker=False 用于来源原文，规则见上。汉字金额（大写或小写数字＋元）一律按数值取出。"""
    out: list[Decimal] = []
    folded, joined = _variants(s) if require_marker else _source_amount_texts(s)
    # 保留空白的写法里，只认前后不挨着别的数字的整段数字（“410 000元”不拆成 410 和 0）；拼回的数字由去空白写法取
    for t, isolated in ((folded, True), (joined, False)):
        for v in _extract_amounts_one(t, require_marker, isolated):
            if v not in out:
                out.append(v)
    return out


_DIGIT_BEFORE = re.compile(r"\d\s+$")
_DIGIT_AFTER = re.compile(r"\s+\d")


def _extract_amounts_one(t: str, require_marker: bool, isolated: bool = False) -> list[Decimal]:
    out: list[Decimal] = []
    for m in _AMOUNT_RE.finditer(t):
        whole, frac, unit = m.group(1), m.group(2), m.group(3)
        if isolated and (_DIGIT_BEFORE.search(t, 0, m.start()) or (not unit and _DIGIT_AFTER.match(t, m.end()))):
            continue
        grouped = "," in whole or "，" in whole
        if not unit and _RMB_UNIT_AFTER.match(t, m.end()):
            unit = "元"
        after = _NON_MONEY_SUFFIX.match(t, m.end()) is not None
        if require_marker:
            if not (unit or grouped or frac):
                continue
            if unit not in ("元", "万元") and after:
                continue
        elif unit not in ("元", "万元"):
            if after or _NON_MONEY_PREFIX.search(t[max(0, m.start()-8):m.start()]):
                continue
            if not (unit or grouped or frac) and not _MONEY_WORDS.search(t[max(0, m.start()-16):m.start()]):
                # 年份模样的四位数（1900–2199）单独成格时不认，免得“年度”栏给金额作证
                in_cell = (len(whole) >= 3 and not (len(whole) == 4 and 1900 <= int(whole) <= 2199)
                           and _TABLE_CELL_BEFORE.search(t[:m.start()]) and _TABLE_CELL_AFTER.match(t, m.end()))
                if not in_cell:
                    continue
        try:
            v = Decimal(whole.replace(",", "").replace("，", "") + ("." + frac if frac else ""))
        except InvalidOperation:
            continue
        if unit in ("万元", "万"):
            v *= 10000
        out.append(v)
    for m in _CN_AMOUNT_RE.finditer(t):
        n = _cn_int(m.group(1))
        if n is None:
            continue
        v = Decimal(n)
        if m.group(2):
            v += Decimal(_CN_NUM[m.group(2)]) / 10
        if m.group(3):
            v += Decimal(_CN_NUM[m.group(3)]) / 100
        out.append(v)
    return out


def _date_matches(want: tuple[int, int | None, int | None], have: list[tuple]) -> bool:
    for h in have:
        if all(w is None or w == x for w, x in zip(want, h)) and want[0] == h[0]:
            return True
    return False


def ocr_pairs(note: Any) -> list[tuple[str, str]]:
    """confirm_note 里机读的 OCR 更正：[(原样, 更正)]。"""
    return OCR_PAIR_RE.findall(note) if isinstance(note, str) else []


def _detail_strings(d: Mapping) -> list[str]:
    return [v for v in d.values() if isinstance(v, str) and not DECIMAL_RE.match(v) and not RID_RE.match(v)]


def _structured_dates(d: Mapping) -> list[tuple[str, tuple]]:
    out: list[tuple[str, tuple]] = []

    def collect(prefix: str, v: Any) -> None:
        if not isinstance(v, Mapping):
            return
        if v.get("precision") in ("day", "month", "year") and v.get("value"):
            out.append((prefix, DateVal.from_obj(v).parts()))
        else:
            for bk in ("not_before", "not_after"):
                bv = v.get(bk)
                if isinstance(bv, str) and bv:
                    try:
                        _, parts, _ = parse_bound_date(bv)
                        out.append((f"{prefix}.{bk}", parts))
                    except ValueError:
                        pass

    for k in ("date", "since", "until", "start", "end", "as_of"):
        collect(f"detail.{k}", d.get(k))
    per = d.get("period")
    if isinstance(per, Mapping):
        for k in ("start", "end"):
            collect(f"detail.period.{k}", per.get(k))
    return out


def _components_total(rec: Mapping, recs: Mapping[str, Mapping]) -> Decimal | None:
    comps = (rec.get("detail") or {}).get("components") or ()
    total = Decimal(0)
    for c in comps:
        r = recs.get(c.get("ref")) if isinstance(c, Mapping) else None
        v = (r or {}).get("detail", {}).get("value") if r else None
        if not isinstance(v, str) or not DECIMAL_RE.match(v):
            return None
        total += Decimal(v) if c.get("sign") == "+" else -Decimal(v)
    return total if comps else None


def name_confirmation_key(rec: Mapping, sources: Mapping[str, Mapping], field: str) -> str:
    """把非原文的人名/单位名替代值与记录、字段、原名、页码、原文及来源版本绑定。
    确认说明可包含此标识；审核人确认仍由 confirmed_by_root 单独决定。
    """
    evidence = [(s["doc_id"], sources[s["doc_id"]]["sha256"], s.get("page"), s["quote"])
                for s in rec.get("sources") or ()]
    data = [rec["id"], field, rec.get(field), rec.get("label"), evidence]
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return f"{field}@sha256=" + hashlib.sha256(raw).hexdigest()


def _label_quote_problems(rec: Mapping, sources: Mapping[str, Mapping], recs: Mapping[str, Mapping],
                          case_nos: set[str]) -> list[str]:
    """显示文字（label、short_label、detail 里的文字与日期、金额）与来源原文（quote）是否对得上。

    标记只豁免它所指的那一处（红队：原先一个标记就关掉整条记录的整类核对）：
      ocr_corrected  只放行 confirm_note 里机读写明的“原样”→“更正”替换，其余照核；
      date_approx    只豁免结构化日期字段（被近似的那个），显示文字里的日期仍须在原文里，或等于本记录的结构化日期；
      derived_value  只豁免本记录的金额本身（detail.value）和 components 重算出的合计，其余金额照核；
      lawyer_statement 没有来源可核，但显示文字里的日期必须真实、案号必须是事实表里已有的案件。
    """
    rid = rec["id"]
    flags = set(rec.get("flags") or ())
    d = rec.get("detail") or {}
    shown = [rec["label"]] + ([rec["short_label"]] if rec.get("short_label") else [])
    texts = shown + _detail_strings(d)
    out: list[str] = []
    for s in texts:
        for prob in date_text_problems(s):
            out.append(f"{rid}：显示文字“{s}”里有{prob}")
    srcs = rec.get("sources") or ()
    if rec["record_type"] == "legal_rule":
        return out
    if not srcs:
        for s in texts:
            for cn in extract_case_nos(s):
                if case_base(cn) not in case_nos:
                    out.append(f"{rid}：显示文字里的案号 {cn} 不是事实表里已有的案件（这条记录没有来源原文可核）")
        return out
    quotes_raw = [s["quote"] for s in srcs]
    if "ocr_corrected" in flags:
        pairs = ocr_pairs(rec.get("confirm_note"))
        if not pairs:
            out.append(f"{rid}：带 ocr_corrected 标记，confirm_note 必须逐处写明 “原样”→“更正”（机读，只放行这几处）")
        for a, b in pairs:
            if not any(a in q for q in quotes_raw):
                out.append(f"{rid}：OCR 更正 “{a}”→“{b}” 的原样“{a}”不在来源原文里")
        for a, b in pairs:
            quotes_raw = [q.replace(a, b) for q in quotes_raw]
    quotes = [normalize_text(q) for q in quotes_raw]
    joined_dates = [x for q in quotes_raw for x in extract_dates(q)]
    joined_amounts = [a for q in quotes_raw for a in extract_amounts(q, require_marker=False)]

    # 案号
    for s in texts:
        for cn in extract_case_nos(s):
            if not any(cn in q for q in quotes):
                out.append(f"{rid}：显示文字里的案号 {cn} 在来源原文（quote）里找不到")
    if rec["kind"] == "case" and isinstance(d.get("case_no"), str):
        cn = normalize_text(d["case_no"])
        if not any(cn in q for q in quotes):
            out.append(f"{rid}：detail.case_no {d['case_no']} 在来源原文里找不到")
    # 日期
    approx = "date_approx" in flags
    structured = _structured_dates(d)
    if not approx:
        for where, dt in structured:
            if not _date_matches(dt, joined_dates):
                shown_dt = "-".join(str(x) for x in dt if x is not None)
                out.append(f"{rid}：{where} 的日期 {shown_dt} 在来源原文里找不到（日期只到月/年或系推算的，打 date_approx）")
    own_dates = [dt for _, dt in structured]
    for s in texts:
        for dt in extract_dates(s):
            if _date_matches(dt, joined_dates):
                continue
            if approx and _date_matches(dt, own_dates):
                continue
            shown_dt = "-".join(str(x) for x in dt if x is not None)
            out.append(f"{rid}：显示文字“{s}”里的日期 {shown_dt} 在来源原文里找不到"
                       + ("（date_approx 只豁免被推算的结构化日期）" if approx else "（日期只到月/年或系推算的，打 date_approx）"))
    # 金额
    derived = "derived_value" in flags
    exempt: set[Decimal] = set()
    if derived:
        if isinstance(d.get("value"), str) and DECIMAL_RE.match(d["value"]):
            exempt.add(Decimal(d["value"]))
        total = _components_total(rec, recs)
        if total is not None:
            exempt.add(total)
    wanted_amt: list[tuple[str, Decimal]] = []
    for s in texts:
        for a in extract_amounts(s, require_marker=True):
            wanted_amt.append((f"显示文字“{s}”", a))
    v = d.get("value")
    if isinstance(v, str) and DECIMAL_RE.match(v):
        wanted_amt.append(("detail.value", Decimal(v)))
    for where, a in wanted_amt:
        if a in joined_amounts or (derived and a in exempt):
            continue
        out.append(f"{rid}：{where} 的金额 {a} 在来源原文里找不到"
                   + ("（derived_value 只豁免本记录算出的金额本身）" if derived else "（算出来的金额打 derived_value）"))
    # 名称
    # short_form 只确认 short_label；不得一并豁免主体全称、法院、文书和型号。
    exempt_names = "privacy_minimized" in flags
    if rec["kind"] == "party":
        note = rec.get("confirm_note") or ""
        if not any(normalize_text(rec["label"]) in q for q in quotes):
            if not (exempt_names and rec.get("confirmed_by_root")
                    and name_confirmation_key(rec, sources, "label") in note):
                out.append(f"{rid}：主体名称 {rec['label']} 在来源原文里找不到（全称须独立核实，隐私代称须绑定来源确认）")
        short = rec.get("short_label")
        if short:
            # 旧版明确注明“××”为简称的记录，仅接受从已核全称顺序缩写的值。
            letters = iter(normalize_text(rec["label"]))
            abbreviation = all(ch in letters for ch in normalize_text(short))
            if not ((abbreviation and f"“{short}”" in note) or
                    (rec.get("confirmed_by_root") and name_confirmation_key(rec, sources, "short_label") in note)):
                out.append(f"{rid}：short_label 与简称确认内容不一致，须重新确认")
    if rec["kind"] == "case" and isinstance(d.get("court"), str) and not RID_RE.match(d["court"]) and not exempt_names:
        if not any(normalize_text(d["court"]) in q for q in quotes):
            out.append(f"{rid}：法院名称 {d['court']} 在来源原文里找不到")
    if rec["kind"] == "document" and not exempt_names:
        title = sources.get(d.get("doc_ref"), {}).get("title") if isinstance(d.get("doc_ref"), str) else None
        lab = normalize_text(rec["label"])
        if not any(lab in q for q in quotes) and not (title and normalize_text(title) == lab):
            out.append(f"{rid}：文书名 {rec['label']} 既不在来源原文里，也不等于来源文书标题")
    if rec["kind"] == "asset":
        if isinstance(d.get("model"), str) and not exempt_names:
            if not any(normalize_text(d["model"]) in q for q in quotes):
                out.append(f"{rid}：标的物型号 {d['model']} 在来源原文里找不到")
        for ident in d.get("identifiers") or ():
            if isinstance(ident, str) and "privacy_minimized" not in flags:
                if not any(normalize_text(ident) in q for q in quotes):
                    out.append(f"{rid}：标的物识别码 {ident} 在来源原文里找不到")
    return out


def label_quote_problems(data: Mapping) -> list[str]:
    sources = {s["doc_id"]: s for s in data["sources"]}
    recs = {r["id"]: r for r in data["records"]}
    case_nos = {case_base(normalize_text(r["detail"]["case_no"])) for r in data["records"]
                if r["kind"] == "case" and isinstance((r.get("detail") or {}).get("case_no"), str)}
    out: list[str] = []
    for r in data["records"]:
        out.extend(_label_quote_problems(r, sources, recs, case_nos))
    return out


def load_facts(path: str | Path, *, strict: bool = True, case_root: str | Path | None = None) -> Facts:
    """载入事实表：schema 校验 + 规则校验 + 显示文字与 quote 一致性（+ 给了案卷根目录时核 quote 与文字稿）。

    任何问题都抛 FactsError（列出全部问题）。strict=False 时，显示文字与 quote 的问题不抛错，
    记在 Facts.problems 里（供底稿核对工具出清单用；出图流程一律用 strict=True）。
    """
    path = Path(path)
    raw_bytes = path.read_bytes()
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FactsError(f"事实表 {path} 不是合法的 UTF-8 JSON", [str(exc)]) from None
    problems = _schema_problems(data, FACT_SCHEMA)
    if problems:
        raise FactsError(f"事实表 {path.name} 不符合 schema", problems)
    problems = _check_records(data)
    if problems:
        raise FactsError(f"事实表 {path.name} 不符合记录模型规则", problems)
    lq = label_quote_problems(data)
    if lq and strict:
        raise FactsError(f"事实表 {path.name} 的显示文字与来源原文对不上", lq)
    facts = Facts(_freeze(data), path=path, sha256=hashlib.sha256(raw_bytes).hexdigest(), problems=tuple(lq))
    if case_root is not None:
        sp = verify_sources(facts, case_root)
        if sp:
            raise FactsError(f"事实表 {path.name} 的 quote 与来源文字稿对不上", sp)
    return facts


_PAGE_RE = re.compile(r"<!--\s*page:\s*(\d+)\s*-->")


def split_pages(text: str) -> dict[int, str]:
    """按 <!-- page: N --> 切页。标记之前的文字归第 0 页。"""
    pages: dict[int, str] = {}
    pos, current = 0, 0
    for m in _PAGE_RE.finditer(text):
        pages[current] = pages.get(current, "") + text[pos:m.start()]
        current, pos = int(m.group(1)), m.end()
    pages[current] = pages.get(current, "") + text[pos:]
    return pages


# 来源题名（Codex S6，0.3.0 定稿）：只核法院出具的四类文书（判决书、裁定书、决定书、通知书），其余文种的题名是律师给的
# 说明性名称，不机核，靠参考文档里的写法要求。核三件事：
#   1. 题名里的文种词与登记文种一致（“民事裁定书”不能登记成判决书）；
#   2. 文种连同前面两个字的限定（民事、刑事、执行、撤销……）要在文字稿文首 800 字里出现；题名里没有文种词的（如“限制消费令”），
#      整个名称要在文首出现；
#   3. 括注里的内容要在全文里找得到，但“扫描件、文字版、复印件、合订”一类只说明副本形式的括注不核。
_TITLE_KINDS = {"判决书": ("判决书",), "裁定书": ("裁定书",), "决定书": ("决定书",), "通知书": ("通知书", "告知书")}
_TITLE_TYPE_RE = re.compile(r"判决书|裁定书|决定书|调解书|通知书|告知书")
_COPY_FORM_RE = re.compile(r"^(?:扫描件|文字版|文字稿|复印件|复制件|法院卷内复制件|卷内复制件|翻拍件?|截图|合订本?|原件|节选|"
                           r"部分|空白格式|格式件|电子版|打印件|副本|正本|第[0-9一二三四五六七八九十–\-]+页)$")


def _split_annotations(title: str) -> tuple[str, list[str]]:
    """去掉顶层括注（可嵌套），返回（主体，括注内容列表）。"""
    core, notes, depth, buf = [], [], 0, []
    for ch in title:
        if ch in "（(":
            if depth:
                buf.append(ch)
            depth += 1
        elif ch in "）)" and depth:
            depth -= 1
            if depth:
                buf.append(ch)
            else:
                notes.append("".join(buf))
                buf = []
        elif depth:
            buf.append(ch)
        else:
            core.append(ch)
    return "".join(core), [n for n in notes if n.strip()]


def _source_title_problem(src: Mapping, text: str, facts: Facts) -> str | None:
    """按原文核法院文书的题名（见上）。"""
    kind = src["kind"]
    if kind not in _TITLE_KINDS:
        return None
    title = normalize_text(src["title"])
    core, notes = _split_annotations(CASE_NO_RE.sub("", title))
    core = core.strip(" ·—-：:《》")
    full = normalize_text(text)
    head = full[:800]
    found = list(_TITLE_TYPE_RE.finditer(core))
    if found:
        word = found[-1].group(0)
        if word not in _TITLE_KINDS[kind]:
            return f"题名里的文种“{word}”与登记文种 {kind} 不符"
        end = found[-1].end()
        start = end
        while start > 0 and "\u4e00" <= core[start - 1] <= "\u9fff":
            start -= 1
        phrase = core[start:end]
        short = phrase[-(len(word) + 2):]
        # 先在文首找；OCR 或 docx 段落顺序错乱时标题可能被挤到后面，退到全文找限定加文种
        if phrase not in head and short not in head and short not in full:
            return f"题名里的“{short}”在文字稿里找不到"
    elif len(core) >= 2 and core not in head and core not in full:
        return f"题名“{core}”在文字稿里找不到"
    for note in notes:
        for part in re.split(r"[，,、；;]", note):
            part = part.strip()
            if part and not _COPY_FORM_RE.match(part) and normalize_text(part) not in full:
                return f"题名附注“{part}”在文字稿里找不到"
    return None


def verify_sources(facts: Facts, case_root: str | Path) -> list[str]:
    """核 quote 是否逐字出现在来源文字稿的该页（只去空白比较），并核原件 sha256。"""
    root = Path(case_root)
    out: list[str] = []
    page_cache: dict[str, dict[int, str] | None] = {}
    for src in facts.sources():
        p = root / src["path"]
        if not p.is_file():
            out.append(f"来源 {src['doc_id']}：原件 {src['path']} 不存在")
        else:
            digest = hashlib.sha256(p.read_bytes()).hexdigest()
            if digest != src["sha256"]:
                out.append(f"来源 {src['doc_id']}：原件 sha256 不符（实际 {digest[:12]}…）")
        tp = src.get("text_path")
        if tp:
            tpath = root / tp
            page_cache[src["doc_id"]] = split_pages(tpath.read_text(encoding="utf-8")) if tpath.is_file() else None
            if not tpath.is_file():
                out.append(f"来源 {src['doc_id']}：文字稿 {tp} 不存在")
        else:
            page_cache[src["doc_id"]] = None
    # 来源文书本身的信息（印在图注、页脚上）：标题和 case_no 里的案号、法院、文书日期要在该文书的文字稿里找得到；
    # 扫描 OCR 文书（ocr=true）允许在 note 里写明机读“原样”→“更正”对，仅对原样确实存在于文字稿中的片段放行元数据核对
    # （各记录的 quote 仍逐字核对未替换的原始文字稿，不放宽）。
    for src in facts.sources():
        if src.get("in_scope") is False:
            continue    # 停用的来源不再被引用、不印在图上：只核原件摘要（上面），不再核题名、案号、法院（0.3.0）
        pages = page_cache.get(src["doc_id"])
        if pages is None:
            if src["kind"] in _TITLE_KINDS and src.get("in_scope", True):
                out.append(f"来源 {src['doc_id']} 没有文字稿，无法核对文书题名")
            continue
        raw_text = "".join(pages.values())
        did = src["doc_id"]
        if src.get("ocr") is True and src.get("note"):
            pairs = ocr_pairs(src.get("note"))
            for a, b in pairs:
                if a not in raw_text:
                    out.append(f"来源 {did}：OCR 更正 “{a}”→“{b}” 的原样“{a}”在该文书的文字稿里找不到")
            for a, b in pairs:
                raw_text = raw_text.replace(a, b)
        hay = normalize_text(raw_text)
        title_problem = _source_title_problem(src, raw_text, facts)
        if title_problem:
            out.append(f"来源 {did}.title={src['title']} 的{title_problem}")
        for k in ("title", "case_no"):
            v = src.get(k)
            for cn in (extract_case_nos(v) if isinstance(v, str) else ()):
                if cn not in hay:
                    out.append(f"来源 {did}.{k} 里的案号 {cn} 在该文书的文字稿里找不到")
        court = src.get("court")
        if isinstance(court, str) and normalize_text(court) not in hay:
            out.append(f"来源 {did}.court={court} 在该文书的文字稿里找不到")
        dd = DateVal.from_obj(src.get("doc_date")) if src.get("doc_date") else None
        if dd is not None and dd.known and not _date_matches(dd.parts(), extract_dates(raw_text)):
            out.append(f"来源 {did}.doc_date={dd.value} 在该文书的文字稿里找不到")
    for rec in facts:
        for i, s in enumerate(rec.sources):
            pages = page_cache.get(s["doc_id"])
            if pages is None:
                out.append(f"{rec.id}：sources[{i}] 的文书 {s['doc_id']} 没有文字稿，无法核 quote")
                continue
            q = _WS_RE.sub("", s["quote"])
            if s.get("page") is None:
                hay = _WS_RE.sub("", "".join(pages.values()))
            else:
                if s["page"] not in pages:
                    out.append(f"{rec.id}：sources[{i}] 的第 {s['page']} 页在 {s['doc_id']} 文字稿里不存在")
                    continue
                hay = _WS_RE.sub("", pages[s["page"]])
            if q not in hay:
                out.append(f"{rec.id}：sources[{i}] 的 quote 不在 {s['doc_id']} 第 {s.get('page')} 页文字稿里")
    return out


# ---------------------------------------------------------------------------
# 选图清单
# ---------------------------------------------------------------------------

AUDIENCES = ("judge", "client", "board")


@dataclass(frozen=True)
class Exclusion:
    record_ids: tuple[str, ...]
    reason: str
    note: str | None = None


@dataclass(frozen=True)
class View:
    view_id: str
    type: str
    title_ref: str
    one_sentence_task: str
    barrier: str
    core_element: str
    why_not_text: str
    record_ids: tuple[str, ...]
    emphasis: tuple[str, ...]
    excluded: tuple[Exclusion, ...]
    audience: str

    @property
    def excluded_ids(self) -> frozenset[str]:
        return frozenset(x for e in self.excluded for x in e.record_ids)


@dataclass(frozen=True)
class Audience:
    key: str
    who: str
    task: str
    views: tuple[View, ...]
    text_only: tuple[Mapping, ...]


@dataclass(frozen=True)
class Selection:
    case_id: str
    fact_table_version: str
    audiences: Mapping[str, Audience]
    path: Path | None = field(default=None, compare=False)

    def views(self) -> tuple[View, ...]:
        return tuple(v for a in AUDIENCES for v in self.audiences[a].views)

    def view(self, view_id: str) -> View:
        for v in self.views():
            if v.view_id == view_id:
                return v
        raise SelectionError(f"选图清单里没有 {view_id}")

    def audience(self, key: str) -> Audience:
        if key not in self.audiences:
            raise SelectionError(f"没有受众 {key}（只有 {', '.join(AUDIENCES)}）")
        return self.audiences[key]


def title_text(facts: Facts, title_ref: str) -> str:
    """图标题：记录编号（取 label）、字段引用、或 TITLE:词表键（取固定标题词表）。"""
    from .fill import chrome  # 延迟导入，避免循环

    if title_ref.startswith("TITLE:"):
        return chrome("title." + title_ref[len("TITLE:"):])
    if RID_RE.match(title_ref):
        return facts.text(title_ref + ".label")
    return facts.text(title_ref)


TITLE_REF_RE = re.compile(r"^(?P<rid>[A-Z]\d{3})(?:\.(?P<field>label|short_label))?$")


def title_ref_problem(facts: Facts, view: "View") -> str | None:
    """图标题能取哪些字（红队：title_ref 能取原件路径、OCR 原样、缺口原因，或把律师陈述原文当成整张图的标题）：
    只收 TITLE:固定标题，或本图 record_ids 里、文书支持的记录的 label / short_label（写记录编号即取 label）。
    标题旁没有状态标注词，所以非“文书支持”的记录不能作标题。返回问题说明或 None。"""
    t = view.title_ref
    if t.startswith("TITLE:"):
        try:
            title_text(facts, t)
        except LV4Error as exc:
            return f"title_ref={t} 取不到文字（{exc.message}）"
        return None
    m = TITLE_REF_RE.match(t)
    if not m:
        return (f"title_ref={t} 不合规：只能是 TITLE:固定标题，或本图记录的 label / short_label"
                "（如 C002、C002.label、P003.short_label）")
    rid, field_ = m.group("rid"), m.group("field") or "label"
    if rid not in view.record_ids:
        return f"title_ref={t}：标题引用的记录 {rid} 必须在本图的 record_ids 里"
    if rid not in facts:
        return f"title_ref={t}：事实表里没有记录 {rid}"
    st = facts.status(rid)
    if st != "confirmed":
        return f"title_ref={t}：{rid} 的事实状态是 {st}，不是文书支持；标题旁没有状态标注词，不能拿它作图标题"
    if facts.is_computed(rid):
        return f"title_ref={t}：{rid} 是计算所得（可复算），不是直接文书支持；标题旁没有标注词，不能拿它作图标题"
    if facts.is_confidential(rid) or facts.is_privacy_restricted(rid):
        return (f"title_ref={t}：{rid} 是法院调取材料或第三人隐私记录。图标题不折叠、各受众都看得见，"
                "不能拿它作标题；改用 TITLE: 固定标题")
    if field_ == "short_label" and not facts.get(rid).short_label:
        return f"title_ref={t}：{rid} 没有 short_label"
    return None


def load_selection(path: str | Path, facts: Facts | None = None) -> Selection:
    """载入选图清单：schema 校验；view_id 不重复；给了事实表时核对案件、版本、记录、标题引用。"""
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SelectionError(f"选图清单 {path} 不是合法的 UTF-8 JSON", [str(exc)]) from None
    problems = _schema_problems(data, SELECTION_SCHEMA)
    if problems:
        raise SelectionError(f"选图清单 {path.name} 不符合 schema", problems)
    seen: set[str] = set()
    audiences: dict[str, Audience] = {}
    for key in AUDIENCES:
        a = data["audiences"][key]
        views = []
        for v in a["views"]:
            if v["view_id"] in seen:
                problems.append(f"view_id {v['view_id']} 重复")
            seen.add(v["view_id"])
            excl = tuple(Exclusion(tuple(e["record_ids"]), e["reason"], e.get("note")) for e in v["excluded"])
            views.append(View(
                view_id=v["view_id"], type=v["type"], title_ref=v["title_ref"],
                one_sentence_task=v["one_sentence_task"], barrier=v["barrier"],
                core_element=v["core_element"], why_not_text=v["why_not_text"],
                record_ids=tuple(v["record_ids"]), emphasis=tuple(v.get("emphasis") or ()),
                excluded=excl, audience=key,
            ))
        audiences[key] = Audience(key, a["who"], a["task"], tuple(views), tuple(a["text_only"]))
    sel = Selection(data["case_id"], data["fact_table_version"], MappingProxyType(audiences), path)
    if facts is not None:
        problems.extend(_selection_vs_facts(sel, facts))
    if problems:
        raise SelectionError(f"选图清单 {path.name} 不合格", problems)
    return sel


def _selection_vs_facts(sel: Selection, facts: Facts) -> list[str]:
    out: list[str] = []
    if sel.case_id != facts.case_id:
        out.append(f"选图清单 case_id={sel.case_id} 与事实表 {facts.case_id} 不符")
    if sel.fact_table_version != facts.version_label:
        out.append(f"选图清单基于事实表版本 {sel.fact_table_version}，现事实表是 {facts.version_label}")
    for v in sel.views():
        dup = {x for x in v.record_ids if v.record_ids.count(x) > 1}
        if dup:
            out.append(f"{v.view_id}：record_ids 有重复 {sorted(dup)}")
        for x in v.record_ids:
            if x not in facts:
                out.append(f"{v.view_id}：record_ids 里的 {x} 不在事实表里")
            elif facts.get(x).lifecycle != "current":
                out.append(f"{v.view_id}：{x} 的 lifecycle={facts.get(x).lifecycle}，应列入 excluded")
        for x in v.emphasis:
            if x not in v.record_ids:
                out.append(f"{v.view_id}：emphasis 里的 {x} 不在 record_ids 里")
        for e in v.excluded:
            for x in e.record_ids:
                if x not in facts:
                    out.append(f"{v.view_id}：excluded 里的 {x} 不在事实表里")
                if x in v.record_ids:
                    out.append(f"{v.view_id}：{x} 同时在 record_ids 和 excluded 里")
        prob = title_ref_problem(facts, v)
        if prob:
            out.append(f"{v.view_id}：{prob}")
    return out
