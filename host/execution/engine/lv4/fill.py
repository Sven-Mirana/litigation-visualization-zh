"""填字：图上每一处文字都经由这里，从事实表（引用）或固定用语表（chrome 键）取出，再按槽位换行定位。

- fill_slot / fill_point：事实表文字；chrome_slot / chrome_point：固定用语。
- compose(facts, refs, joiner, chrome_key)：一段文字“应有的内容”，检查器用它逐字复核。
- reject_free_text(obj, facts)：扫描模型给的排版意图或几何（JSON），里面一旦夹带自由文字（汉字、空格句子等）
  就拒收——模型只能写引用编号、固定用语键和英文标识符。
"""
from __future__ import annotations

import calendar
import datetime as _dt
import json
import math
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .errors import ChromeError, Overflow, ProvenanceError, RefError, SceneError
from .measure import LEGAL_TERMS, Metrics, default_metrics
from .model import CASE_NO_RE, REF_RE, RID_RE, Facts, control_problem, parse_ref
from .scene import ASCENT_EM, Box, CHROME_KEY_RE, DERIVED_KEY_RE, Text, first_baseline

CHROME_PATH = Path(__file__).resolve().parent / "styles" / "chrome.json"
JOINER_GROUP = "sep."
ALIGN = {"start": "start", "left": "start", "middle": "middle", "center": "middle", "end": "end", "right": "end"}
VALIGN = ("top", "middle", "bottom")


# ---------------------------------------------------------------------------
# 固定用语表
# ---------------------------------------------------------------------------

def _flatten(prefix: str, obj: Any, out: dict[str, str]) -> None:
    for k, v in obj.items():
        key = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            _flatten(key, v, out)
        else:
            out[key] = v


# 固定用语按分组白名单（键名的第一段）；连接词只许现有九个值（红队：两个字的“已付”也能当连接词混进图里）
CHROME_GROUPS = ("status", "legend", "review", "date", "unit", "axis", "sep", "role", "kind", "matrix", "waterfall",
                 "sankey", "source", "board", "title", "audience", "flag", "flow")
SEP_VALUES = frozenset({"", " ", "至", "：", "，", "、", "／", "·", "—"})
# 固定用语里不许有结论用语（“已全额履行”“认定”“成立”……：结论要有出处，只能来自事实表）
CHROME_CONCLUSION_WORDS = ("已", "认定", "成立", "有罪", "无罪", "完毕", "结清", "全额", "履行")
# 精确白名单：获批含单个汉字序数/通用词的固定用语（其余一切汉字数字与大写数字照禁）
CHROME_NEXT_STEP_KEYS = frozenset({"matrix.next_step", "board.next_step"})
CHROME_SPLIT_TITLE_VALUES = {
    "title.refusal_elements_trace_1": "拒执罪要件与证据对照（一）",
    "title.refusal_elements_trace_2": "拒执罪要件与证据对照（二）",
}


def _chrome_value_problems(key: str, value: Any) -> list[str]:
    out = []
    if not isinstance(value, str):
        return [f"chrome {key} 的值必须是文字"]
    group = key.split(".", 1)[0]
    if group not in CHROME_GROUPS:
        out.append(f"chrome 键 {key!r} 的分组 {group} 不在白名单里（{'、'.join(CHROME_GROUPS)}）")
    if key.startswith(JOINER_GROUP):
        if value not in SEP_VALUES:
            out.append(f"chrome {key}={value!r}：连接词只许 {'、'.join(repr(v) for v in sorted(SEP_VALUES))} 这九个")
    elif not value.strip():
        out.append(f"chrome {key}：值不能为空")
    if re.search(r"[0-9０-９]", value):
        out.append(f"chrome {key}={value!r}：固定用语里不得有阿拉伯数字（数字一律来自事实表）")
    if not (
        (key in CHROME_NEXT_STEP_KEYS and value == "下一步")
        or CHROME_SPLIT_TITLE_VALUES.get(key) == value
    ):
        if re.search(r"[〇○零一二两三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟]", value):
            out.append(f"chrome {key}={value!r}：固定用语里不得有汉字数字或大写数字")
    if CASE_NO_RE.search(value):
        out.append(f"chrome {key}={value!r}：固定用语里不得有案号")
    hits = [w for w in CHROME_CONCLUSION_WORDS if w in value]
    if hits:
        out.append(f"chrome {key}={value!r}：固定用语里不得有“{'、'.join(hits)}”一类结论用语（结论要有出处）")
    prob = control_problem(value)
    if prob:
        out.append(f"chrome {key}：{prob}")
    if len(value) > 40:
        out.append(f"chrome {key}：超过 40 字，固定用语应是短词")
    if not CHROME_KEY_RE.match(key):
        out.append(f"chrome 键 {key!r} 不合规（应为 分组.名称，小写字母数字下划线）")
    return out


@lru_cache(maxsize=4)
def _load_chrome(path: str) -> Mapping[str, str]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("schema") != "lv4.chrome/v0.1":
        raise ChromeError(f"{path}：schema 应为 lv4.chrome/v0.1")
    flat: dict[str, str] = {}
    _flatten("", {k: v for k, v in data.items() if k not in ("schema", "note")}, flat)
    problems = [p for k, v in flat.items() for p in _chrome_value_problems(k, v)]
    if problems:
        raise ChromeError("固定用语表不合格", problems)
    return flat


def chrome_table(path: str | Path | None = None) -> Mapping[str, str]:
    return _load_chrome(str(Path(path or CHROME_PATH).resolve()))


def chrome(key: str) -> str:
    """固定用语表取词。键不存在抛 ChromeError。"""
    table = chrome_table()
    try:
        return table[key]
    except KeyError:
        raise ChromeError(f"固定用语表里没有 {key!r}") from None


def chrome_leaks(facts: Facts, keys: Iterable[str] | None = None) -> list[str]:
    """固定用语里是否混进了本案事实：当事人名称、简称、案号（两字以上）出现在某个词条里即报。"""
    table = chrome_table()
    names = set()
    for r in facts:
        if r.kind == "party":
            names.add(r.label)
            if r.short_label:
                names.add(r.short_label)
        if r.kind == "case" and isinstance(r.detail.get("case_no"), str):
            names.add(r.detail["case_no"])
    names = {n for n in names if len(n) >= 2}
    out = []
    for k in (keys if keys is not None else table):
        v = table.get(k, "")
        for n in sorted(names):
            if n in v:
                out.append(f"固定用语 {k}={v!r} 含本案事实“{n}”")
    return out


# ---------------------------------------------------------------------------
# 派生用语（纯由事实表日期范围算出的时间轴刻度，不含任何事实断言）
# ---------------------------------------------------------------------------

def parse_derived_key(key: str) -> tuple[str, int, int | None]:
    """解析 derived_key：返回 ("year", YYYY, None) 或 ("ym", YYYY, M)。格式不合规抛 ProvenanceError。"""
    if not isinstance(key, str):
        raise ProvenanceError(f"derived_key 必须是字符串：{key!r}")
    m = DERIVED_KEY_RE.match(key)
    if not m:
        raise ProvenanceError(f"derived_key={key!r} 不在白名单格式内（只允许 axis.year:YYYY 或 axis.ym:YYYY-MM）")
    if m.group("y") is not None:
        y = int(m.group("y"))
        if not 1900 <= y <= 2999:
            raise ProvenanceError(f"derived_key 年份 {y} 超出合理范围（1900–2999）")
        return "year", y, None
    y, mo = int(m.group("ym_y")), int(m.group("ym_m"))
    if not 1900 <= y <= 2999:
        raise ProvenanceError(f"derived_key 年份 {y} 超出合理范围（1900–2999）")
    return "ym", y, mo


def derived_text(key: str) -> str:
    """派生刻度文字：只生成“YYYY年”或“YYYY年M月”。"""
    kind, y, mo = parse_derived_key(key)
    return f"{y}年" if kind == "year" else f"{y}年{mo}月"


def derived_ordinal(key: str) -> int:
    """派生刻度在日历轴上的锚点日序（该年 1 月 1 日或该月 1 日）。"""
    kind, y, mo = parse_derived_key(key)
    return _dt.date(y, 1 if kind == "year" else mo, 1).toordinal()


def derived_date_bounds(key: str) -> tuple[_dt.date, _dt.date]:
    """派生刻度覆盖的公历起止日期。"""
    kind, y, mo = parse_derived_key(key)
    if kind == "year":
        return _dt.date(y, 1, 1), _dt.date(y, 12, 31)
    return _dt.date(y, mo, 1), _dt.date(y, mo, calendar.monthrange(y, mo)[1])


# ---------------------------------------------------------------------------
# 内容组成
# ---------------------------------------------------------------------------

def compose(facts: Facts, refs: Sequence[str] = (), joiner: str | None = None, chrome_key: str | None = None,
            derived_key: str | None = None) -> str:
    """一段文字应有的内容：refs / chrome_key / derived_key 三者必居其一。"""
    n = int(bool(refs)) + int(chrome_key is not None) + int(derived_key is not None)
    if n != 1:
        raise ProvenanceError("文字来源必须三者居一：refs（事实表引用）、chrome_key（固定用语）或 derived_key（派生刻度）")
    if derived_key is not None:
        if joiner is not None:
            raise ProvenanceError("派生刻度文字不得带 joiner（不与事实文字混排）")
        return derived_text(derived_key)
    if chrome_key is not None:
        return chrome(chrome_key)
    if len(refs) > 1:
        if joiner is None:
            raise ProvenanceError("多个引用必须指定 joiner（如 sep.to）")
    if joiner is not None and not joiner.startswith(JOINER_GROUP):
        raise ProvenanceError(f"joiner 只能用 {JOINER_GROUP}* 固定连接词，不能用 {joiner}")
    sep = chrome(joiner) if joiner is not None else ""
    return sep.join(facts.text(r) for r in refs)


def text_content(text: Text, facts: Facts) -> str:
    return compose(facts, text.refs, text.joiner, text.chrome_key, text.derived_key)


# ---------------------------------------------------------------------------
# 放字
# ---------------------------------------------------------------------------

def _auto_id(prefix: str, items: Sequence[str]) -> str:
    raw = prefix + "-" + "+".join(items)
    return re.sub(r"[^A-Za-z0-9_.:\-]", "_", raw)


def _place(content: str, box: Box | tuple, size: float, weight: int, align: str, max_lines: int | None,
           metrics: Metrics | None, line_height: float, valign: str, pad: float, min_size: float,
           keep_together: Sequence[str] = (),
           ) -> tuple[tuple[str, ...], float, float, str, Box]:
    m = metrics or default_metrics()
    box = Box.of(box)
    if size < min_size:
        raise SceneError(f"字号 {size}px 低于下限 {min_size}px（放不下要报错，不许缩字号）")
    if line_height < 1.5:
        raise SceneError(f"行高 {line_height} 低于 1.5")
    anchor = ALIGN.get(align)
    if anchor is None:
        raise SceneError(f"align={align!r} 只能是 start/middle/end（left/center/right）")
    if valign not in VALIGN:
        raise SceneError(f"valign={valign!r} 只能是 top/middle/bottom")
    inner_w = box.w - 2 * pad
    inner_h = box.h - 2 * pad
    height_cap = math.floor((inner_h + 1e-6) / (line_height * size))
    if keep_together and height_cap >= 1:
        soft_max = min(max_lines, height_cap) if max_lines is not None else height_cap
        try:
            lines = m.wrap(content, inner_w, size, soft_max, weight, keep_together=keep_together)
        except Overflow:
            lines = m.wrap(content, inner_w, size, max_lines, weight)
    else:
        lines = m.wrap(content, inner_w, size, max_lines, weight)
    block_h = len(lines) * line_height * size
    if block_h > inner_h + 1e-6:
        raise Overflow(f"“{content}”需要 {len(lines)} 行、高 {block_h:.1f}px，槽位只有 {inner_h:.1f}px",
                       text=content, width=inner_w, size=size, max_lines=max_lines, needed=block_h)
    if valign == "top":
        top = box.y + pad
    elif valign == "bottom":
        top = box.bottom - pad - block_h
    else:
        top = box.y + (box.h - block_h) / 2
    y = first_baseline(top, size, line_height)
    x = {"start": box.x + pad, "middle": box.cx, "end": box.right - pad}[anchor]
    return lines, x, y, anchor, box


def fill_slot(facts: Facts, ref: str | Sequence[str], box: Box | tuple, size: float, weight: int = 400,
              align: str = "start", max_lines: int | None = 1, metrics: Metrics | None = None, *,
              id: str | None = None, role: str = "label", line_height: float = 1.5, valign: str = "middle",
              joiner: str | None = None, about: Sequence[str] = (), family: str = "sans", pad: float = 0.0,
              min_size: float = 12.0, status: str | None = None, data: tuple = (),
              keep_together: Sequence[str] | None = None) -> Text:
    """把事实表文字填进槽位 box（x, y, w, h）。放不下抛 Overflow，绝不截断。

    ref 可以是一个字段引用，或多个引用（此时必须给 joiner，如 "sep.to"）。
    """
    refs = (ref,) if isinstance(ref, str) else tuple(ref)
    if not refs:
        raise ProvenanceError("fill_slot 没有引用：图上不允许没有来源的文字")
    for r in refs:
        p = parse_ref(r)
        if not p.path:
            raise ProvenanceError(f"fill_slot 的引用必须指到字段（如 {r}.label），不能是裸编号 {r}")
    content = compose(facts, refs, joiner)
    terms = facts.keep_terms if keep_together is None else keep_together
    lines, x, y, anchor, b = _place(content, box, size, weight, align, max_lines, metrics, line_height, valign,
                                    pad, min_size, keep_together=terms)
    return Text(id=id or _auto_id("t", refs), role=role, status=status, refs=refs, x=x, y=y, lines=lines,
                anchor=anchor, size=size, weight=weight, joiner=joiner, line_height=line_height, box=b,
                about=tuple(about), family=family, data=data)


def chrome_slot(key: str, box: Box | tuple, size: float, weight: int = 400, align: str = "start",
                max_lines: int | None = 1, metrics: Metrics | None = None, *, id: str | None = None,
                role: str = "label", line_height: float = 1.5, valign: str = "middle", about: Sequence[str] = (),
                family: str = "sans", pad: float = 0.0, min_size: float = 12.0, data: tuple = (),
                keep_together: Sequence[str] | None = None) -> Text:
    """把固定用语填进槽位。"""
    content = chrome(key)
    if not content.strip():
        raise ChromeError(f"固定用语 {key} 是空白，不能单独上图")
    terms = LEGAL_TERMS if keep_together is None else keep_together
    lines, x, y, anchor, b = _place(content, box, size, weight, align, max_lines, metrics, line_height, valign,
                                    pad, min_size, keep_together=terms)
    return Text(id=id or _auto_id("c", (key,)), role=role, chrome_key=key, x=x, y=y, lines=lines, anchor=anchor,
                size=size, weight=weight, line_height=line_height, box=b, about=tuple(about), family=family,
                data=data)


def derived_slot(key: str, box: Box | tuple, size: float, weight: int = 400, align: str = "middle",
                 metrics: Metrics | None = None, *, id: str | None = None, role: str = "tick",
                 line_height: float = 1.5, valign: str = "middle", family: str = "sans", pad: float = 0.0,
                 min_size: float = 12.0, data: tuple = ()) -> Text:
    """把派生刻度文字（只允许 YYYY年 / YYYY年M月）填进单行槽位。"""
    content = derived_text(key)
    lines, x, y, anchor, b = _place(content, box, size, weight, align, 1, metrics, line_height, valign,
                                    pad, min_size)
    return Text(id=id or _auto_id("d", (key,)), role=role, derived_key=key, x=x, y=y, lines=lines, anchor=anchor,
                size=size, weight=weight, line_height=line_height, box=b, family=family, data=data)


def derived_point(key: str, x: float, y: float, size: float, anchor: str = "middle", weight: int = 400,
                  metrics: Metrics | None = None, *, id: str | None = None, role: str = "tick",
                  line_height: float = 1.5, family: str = "sans", min_size: float = 12.0,
                  max_width: float | None = None, data: tuple = ()) -> Text:
    """单行派生刻度文字放在点 (x, 基线 y)。"""
    m = metrics or default_metrics()
    if size < min_size:
        raise SceneError(f"字号 {size}px 低于下限 {min_size}px")
    anchor = ALIGN.get(anchor, anchor)
    content = derived_text(key)
    if max_width is not None:
        m.wrap(content, max_width, size, 1, weight)
    box = _point_box(m, content, x, y, size, weight, anchor, line_height)
    return Text(id=id or _auto_id("d", (key,)), role=role, derived_key=key, x=x, y=y, lines=(content,),
                anchor=anchor, size=size, weight=weight, line_height=line_height, box=box, family=family, data=data)


def _point_box(m: Metrics, content: str, x: float, y: float, size: float, weight: int, anchor: str,
               line_height: float) -> Box:
    w = m.width(content, size, weight)
    x0 = {"start": x, "middle": x - w / 2, "end": x - w}[anchor]
    top = y - (line_height * size - size) / 2 - ASCENT_EM * size
    return Box(x0, top, w, line_height * size)


def fill_point(facts: Facts, ref: str | Sequence[str], x: float, y: float, size: float, anchor: str = "start",
               weight: int = 400, metrics: Metrics | None = None, *, id: str | None = None, role: str = "label",
               line_height: float = 1.5, joiner: str | None = None, about: Sequence[str] = (),
               family: str = "sans", min_size: float = 12.0, max_width: float | None = None,
               status: str | None = None, data: tuple = ()) -> Text:
    """单行文字放在点 (x, 基线 y)。max_width 给了就按它查宽度，放不下抛 Overflow。"""
    m = metrics or default_metrics()
    refs = (ref,) if isinstance(ref, str) else tuple(ref)
    if not refs:
        raise ProvenanceError("fill_point 没有引用")
    if size < min_size:
        raise SceneError(f"字号 {size}px 低于下限 {min_size}px")
    anchor = ALIGN.get(anchor, anchor)
    content = compose(facts, refs, joiner)
    if max_width is not None:
        m.wrap(content, max_width, size, 1, weight)  # 放不下即抛 Overflow
    box = _point_box(m, content, x, y, size, weight, anchor, line_height)
    return Text(id=id or _auto_id("t", refs), role=role, status=status, refs=refs, x=x, y=y, lines=(content,),
                anchor=anchor, size=size, weight=weight, joiner=joiner, line_height=line_height, box=box,
                about=tuple(about), family=family, data=data)


def chrome_point(key: str, x: float, y: float, size: float, anchor: str = "start", weight: int = 400,
                 metrics: Metrics | None = None, *, id: str | None = None, role: str = "label",
                 line_height: float = 1.5, about: Sequence[str] = (), family: str = "sans",
                 min_size: float = 12.0, max_width: float | None = None, data: tuple = ()) -> Text:
    m = metrics or default_metrics()
    if size < min_size:
        raise SceneError(f"字号 {size}px 低于下限 {min_size}px")
    anchor = ALIGN.get(anchor, anchor)
    content = chrome(key)
    if not content.strip():
        raise ChromeError(f"固定用语 {key} 是空白，不能单独上图")
    if max_width is not None:
        m.wrap(content, max_width, size, 1, weight)
    box = _point_box(m, content, x, y, size, weight, anchor, line_height)
    return Text(id=id or _auto_id("c", (key,)), role=role, chrome_key=key, x=x, y=y, lines=(content,),
                anchor=anchor, size=size, weight=weight, line_height=line_height, box=box,
                about=tuple(about), family=family, data=data)


def status_tag_key(facts: Facts, rid: str, style) -> str | None:
    """记录在图上的标注词键：
    - 非 confirmed：一般为 style.status(st).tag；party_claim 按 verification_basis 与来源区分
      “团队分析表所载”（status.team_analysis）、“移送机关意见”（status.transfer_opinion）
      与“当事人主张（有文书）”（status.party_claim）；
    - confirmed 但系可复算的计算所得（facts.is_computed(rid)）：附加标注“计算所得（可复算）”（flag.computed）；
    - 其余 confirmed：None。"""
    st = facts.status(rid)
    if st == "party_claim":
        rec = facts.get(rid)
        if rec.get("verification_basis") == "团队分析表":
            return "status.team_analysis"
        who = (rec.get("asserted_by") or "").strip()
        if "移送" in who or any(
            facts.source(s["doc_id"]).get("kind") == "函" and "移送" in (facts.source(s["doc_id"]).get("title") or "")
            for s in rec.sources
        ):
            return "status.transfer_opinion"
        return style.status(st).tag
    if st == "confirmed":
        return "flag.computed" if facts.is_computed(rid) else None
    return style.status(st).tag


def status_tag(facts: Facts, rid: str, box: Box | tuple, style, size: float | None = None, align: str = "start",
               metrics: Metrics | None = None, *, id: str | None = None, max_lines: int | None = 1,
               valign: str = "middle") -> Text | None:
    """给非纯文书支持的记录放状态/计算标注词，about=该记录。纯文书支持返回 None。"""
    key = status_tag_key(facts, rid, style)
    if key is None:
        return None
    return chrome_slot(key, box, size or style.size("tag"), 400, align, max_lines, metrics,
                       id=id or f"tag-{rid}", role="tag", about=(rid,), valign=valign,
                       min_size=style.min_size)


# ---------------------------------------------------------------------------
# 排版意图 / 几何里的自由文字拦截
# ---------------------------------------------------------------------------

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.:/\-|]*$")
_NUMBER_RE = re.compile(r"^-?\d+(\.\d+)?$")


def _string_problem(s: str, facts: Facts) -> str | None:
    if s == "":
        return None
    if _NUMBER_RE.match(s):
        return None
    if s.startswith("chrome:"):
        key = s[len("chrome:"):]
        return None if key in chrome_table() else f"固定用语键 {key} 不存在"
    if s.startswith("TITLE:"):
        key = "title." + s[len("TITLE:"):]
        return None if key in chrome_table() else f"固定标题 {s} 不存在"
    if not _IDENT_RE.match(s) or len(s) > 80:
        return "不是引用、固定用语键或英文标识符（疑似自由文字）"
    if REF_RE.match(s):
        try:
            p = parse_ref(s)
            if p.path:
                facts.resolve(p)
            elif p.kind == "record":
                facts.get(p.id)
            else:
                facts.source(p.id)
        except RefError as exc:
            return f"引用取不到：{exc.message}"
    return None


def reject_free_text(obj: Any, facts: Facts, where: str = "$") -> None:
    """扫描模型给的 JSON（排版意图或几何）：所有字符串值和键都必须是引用、固定用语键（chrome:xxx、TITLE:xxx）、
    数字或英文标识符；出现汉字、空格、标点句子等自由文字即抛 ProvenanceError（列出 JSON 路径）。"""
    problems: list[str] = []

    def walk(o: Any, path: str) -> None:
        if isinstance(o, Mapping):
            for k, v in o.items():
                if not isinstance(k, str) or (k and not _IDENT_RE.match(k) and not RID_RE.match(k)):
                    problems.append(f"{path}：键 {k!r} 不是英文标识符或记录编号")
                walk(v, f"{path}.{k}")
        elif isinstance(o, (list, tuple)):
            for i, v in enumerate(o):
                walk(v, f"{path}[{i}]")
        elif isinstance(o, str):
            prob = _string_problem(o, facts)
            if prob:
                problems.append(f"{path}={o!r}：{prob}")

    walk(obj, where)
    if problems:
        raise ProvenanceError("排版意图/几何里夹带了自由文字或无效引用（模型只能写引用，文字由代码从事实表取）",
                              problems)
