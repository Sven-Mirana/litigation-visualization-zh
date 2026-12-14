"""量字与换行。

字宽用本机真实字体量出的保守字宽表（lv4/data/char_widths.json，由 tools/build_char_widths.py 生成）：
  - 每个码位取黑体组、宋体组各字体前进宽的最大值（常规/粗体两列）；表外码位一律按 1.0em。
  - 运行时再加余量（覆盖 Windows 上 PowerPoint/WPS 常用的微软雅黑，本机没有，无法实测）：
      窄字（表里宽度 < 1em 的字母、数字、半角标点）× NARROW_FACTOR；
      汉字与字母数字相邻处 + AUTOSPACE_EM（浏览器 text-autospace 可能自动加的间距）；
      每行 + LINE_SLACK_EM（亚像素定位、hinting 取整等）。
换行守中文避头尾，案号、日期、金额、时间、百分数、连续字母数字是不可拆的整体；
放不下一律抛 Overflow（不截断、不缩写、不缩字号）。
"""
from __future__ import annotations

import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Sequence

from .errors import Overflow

TABLE_PATH = Path(__file__).resolve().parent / "data" / "char_widths.json"

NARROW_FACTOR = 1.05
AUTOSPACE_EM = 0.125
LINE_SLACK_EM = 0.25
EPS = 1e-6

# 避头（不得出现在行首）
NO_START = frozenset(
    "、。，．・：；？！）〕］｝〉》」』】〙〗〟’”｠»ヽヾーァィゥェォッャュョヮヵヶぁぃぅぇぉっゃゅょゎゕゖ々〻‐゠–〜～"
    "‼⁇⁈⁉…‥,.:;?!)]}>%％‰℃°′″·"
)
# 避尾（不得出现在行尾）
NO_END = frozenset("（〔［｛〈《「『【〘〖〝‘“｟«([{<¥￥$£€＃#")

# 不可拆的整体（按优先级；finditer 取最左的匹配）
_ATOM_PATTERNS = [
    # 案号：括号认（）()〔〕【】[]，“之一/之二”分号后缀与案号是一个整体（“…执0001号”与“…执0001号之一”是两份文书）
    r"[（(〔【\[]\d{4}[）)〕】\]][^\s（）()〔〕【】\[\]，,。；;、：:]{1,40}?号(?:之[一二三四五六七八九十百]+)?",
    r"[一-鿿]{1,4}〔\d{4}〕\d+号",                                       # 文号（法释〔2016〕21号）
    r"[〇○零一二三四五六七八九]{4}年[一二三四五六七八九十]{1,3}月(?:[一二三四五六七八九十]{1,3}日)?",  # 汉字日期
    r"\d{4}年\d{1,2}月\d{1,2}日|\d{4}年\d{1,2}月|\d{4}年",                     # 日期
    r"\d{4}-\d{1,2}-\d{1,2}|\d{4}\.\d{1,2}\.\d{1,2}|\d{4}/\d{1,2}/\d{1,2}",
    r"\d{1,2}时\d{1,2}分(?:\d{1,2}秒)?|\d{1,2}:\d{2}(?::\d{2})?",               # 时间
    # 金额（千分位、带单位；逗号和小数点认全角，\d 本身认全角数字）
    r"(?:人民币)?[+\-−]?[¥￥]?\d{1,3}(?:[,，]\d{3})+(?:[.．]\d+)?(?:万元|亿元|元)?",
    r"(?:人民币)?[+\-−]?[¥￥]?\d+(?:[.．]\d+)?(?:万元|亿元|元)",
    # 汉字金额（大写“壹拾贰万叁仟肆佰伍拾陆元整”、小写“三万元”）
    r"(?:人民币)?[零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿一二两三四五六七八九十百千]+[元圆]"
    r"(?:[零壹贰叁肆伍陆柒捌玖一二两三四五六七八九]角)?(?:[零壹贰叁肆伍陆柒捌玖一二两三四五六七八九]分)?整?",
    r"[+\-−]?\d+(?:[.．]\d+)?[%％‰]",                                          # 百分数
    r"……|——|⋯⋯",                                                               # 成对标点
    # 中国机动车号牌（含掩码 ×）：避免省简称与字母数字拆成两行（如“示A00000”）
    r"[京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤青藏川宁琼][A-Z][A-Z0-9×]{4,6}",
    r"[+\-−]?[A-Za-z0-9][A-Za-z0-9.,:/_\-+]*[A-Za-z0-9]|[A-Za-z0-9]",          # 连续字母数字
]
ATOM_RE = re.compile("|".join(f"(?:{p})" for p in _ATOM_PATTERNS))
CONTROL_RE = re.compile("[\x00-\x1f\x7f-\x9f  ]")

# 固定法律术语表（纯通用词，不含任何案件事实）：换行时一行放得下尽量不拆；放不下或超出可用行数时回退常规断行。
LEGAL_TERMS: tuple[str, ...] = tuple(sorted({
    "申请执行人", "被执行人", "共同被执行人", "法定代表人", "实际控制人", "委托代理人", "诉讼代理人",
    "第三人", "案外人", "被告人", "公诉机关", "执行法院", "审判法院", "人民法院", "人民检察院", "公安机关",
    "仲裁委员会", "公证处",
    "拒不执行判决、裁定罪", "终结本次执行程序", "终结本次执行", "执行通知书", "执行裁定书", "民事判决书",
    "刑事判决书", "财产报告令", "限制消费令", "立案侦查", "审查起诉", "提起公诉", "刑事拘留", "取保候审",
    "监视居住", "缓刑考验期", "有期徒刑", "司法拘留", "恢复执行", "立案执行", "追加被执行人", "执行异议",
    "执行复议", "执行异议之诉", "财产保全", "诉前保全", "先予执行", "失信被执行人", "限制高消费", "调查令",
    "移送公安", "强制执行", "和解协议", "执行和解", "代位权", "撤销权", "优先受偿权", "迟延履行", "债务利息",
    "案件受理费", "连带责任", "补充赔偿责任", "法定期间", "申请执行时效", "冻结期限", "查封期限", "授权委托书",
    "执行依据", "执行标的", "送达回证", "讯问笔录", "调查笔录", "对账函", "银行流水", "账户交易明细",
}, key=lambda s: (-len(s), s)))


def _soft_segments(text: str, base_segs: list[str], terms: Sequence[str], width_fn, max_width: float) -> list[str]:
    """在一行放得下时不拆主名称/机构名/法律术语：把命中词表的连续片段合并为软整体；单段放不下自动放弃。"""
    if not terms or len(base_segs) <= 1:
        return base_segs
    ordered = sorted({t for t in terms if isinstance(t, str) and len(t) >= 2 and t in text},
                     key=lambda s: (-len(s), s))
    if not ordered:
        return base_segs
    bounds: list[tuple[int, int]] = []
    pos = 0
    for seg in base_segs:
        bounds.append((pos, pos + len(seg)))
        pos += len(seg)
    # 从左到右最左最长非重叠匹配
    spans: list[tuple[int, int]] = []
    i = 0
    n = len(text)
    while i < n:
        hit = None
        for t in ordered:
            if text.startswith(t, i):
                hit = len(t)
                break
        if hit is not None:
            spans.append((i, i + hit))
            i += hit
        else:
            i += 1
    if not spans:
        return base_segs
    # 映射到 base_segs 的连续切片，只合并自身宽度 <= max_width 的软整体
    merges: list[tuple[int, int]] = []
    last_end = -1
    for s, e in spans:
        i0 = next(idx for idx, (a, b) in enumerate(bounds) if a <= s < b)
        i1 = next(idx for idx, (a, b) in enumerate(bounds) if a < e <= b)
        if i0 == i1 or i0 <= last_end:
            continue
        cand = "".join(base_segs[i0:i1 + 1])
        if width_fn(cand) <= max_width + EPS:
            merges.append((i0, i1))
            last_end = i1
    if not merges:
        return base_segs
    out: list[str] = []
    cur = 0
    for i0, i1 in merges:
        out.extend(base_segs[cur:i0])
        out.append("".join(base_segs[i0:i1 + 1]))
        cur = i1 + 1
    out.extend(base_segs[cur:])
    return out


# 微软雅黑（Windows 上 PowerPoint、WPS 的默认中文字体）比本机字体宽的字：字宽下限表（em，[常规, 粗体]），
# 由 tools/build_width_floors.py 只读量雅黑生成。运行时 char_em = max(字宽表 × 余量, 下限)。
# 删掉这份文件就回到只按本机字体估计（是否保留由 root 定）。
FLOORS_PATH = Path(__file__).resolve().parent / "data" / "width_floors.json"


def _is_ideograph(ch: str) -> bool:
    cp = ord(ch)
    return (0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF or 0xF900 <= cp <= 0xFAFF
            or 0x20000 <= cp <= 0x3FFFF or 0x3040 <= cp <= 0x30FF)


def _is_alnum_ascii(ch: str) -> bool:
    return ch.isascii() and ch.isalnum()


class Metrics:
    """保守字宽表。width/wrap 的结果只依赖本表和上面的余量常数，跨机器一致。"""

    def __init__(self, table_path: str | Path | None = None, *, narrow_factor: float = NARROW_FACTOR,
                 autospace_em: float = AUTOSPACE_EM, line_slack_em: float = LINE_SLACK_EM,
                 floors_path: str | Path | None | bool = None):
        """floors_path：雅黑下限表；None 用出货的 data/width_floors.json（有就用），False 不用下限（生成下限表时用）。"""
        path = Path(table_path) if table_path else TABLE_PATH
        table = json.loads(path.read_text(encoding="utf-8"))
        self.table_path = path
        self.default_em = float(table.get("default_em", 1.0))
        self.faces = tuple(f["postscript"] for f in table.get("faces", ()))
        self._w = {int(k, 16): (float(v[0]), float(v[1])) for k, v in table["widths"].items()}
        self.narrow_factor = narrow_factor
        self.autospace_em = autospace_em
        self.line_slack_em = line_slack_em
        self.floors: dict[str, tuple[float, float]] = {}
        fp = FLOORS_PATH if floors_path is None else (Path(floors_path) if floors_path else None)
        if fp is not None and fp.is_file():
            data = json.loads(fp.read_text(encoding="utf-8"))
            self.floors = {chr(int(k, 16)): (float(v[0]), float(v[1])) for k, v in data["floors"].items()}
        self.floors_path = fp if self.floors else None

    # 单字 ---------------------------------------------------------------
    def char_em(self, ch: str, bold: bool = False) -> float:
        if CONTROL_RE.match(ch) or unicodedata.category(ch) == "Cf":
            raise ValueError(f"控制字符或格式字符 U+{ord(ch):04X} 不能量宽")
        r, b = self._w.get(ord(ch), (self.default_em, self.default_em))
        em = b if bold else r
        if 0 < em < 1.0:
            em *= self.narrow_factor
        floor = self.floors.get(ch)
        if floor is not None:
            em = max(em, floor[1] if bold else floor[0])
        return em

    # 单行 ---------------------------------------------------------------
    def width(self, text: str, size: float, weight: int = 400) -> float:
        """一行文字的保守宽度（px）。空串为 0。"""
        if not text:
            return 0.0
        bold = weight >= 600
        em = sum(self.char_em(c, bold) for c in text)
        em += self.autospace_em * sum(
            1 for a, b in zip(text, text[1:])
            if (_is_ideograph(a) and _is_alnum_ascii(b)) or (_is_alnum_ascii(a) and _is_ideograph(b)))
        em += self.line_slack_em
        return em * size

    @staticmethod
    def block_height(lines: int, size: float, line_height: float = 1.5) -> float:
        return lines * line_height * size

    # 换行 ---------------------------------------------------------------
    def _greedy_wrap(self, text: str, segs: list[str], width: float, size: float, max_lines: int | None,
                     weight: int) -> list[str]:
        lines: list[str] = []
        cur = ""
        for seg in segs:
            cand = cur + seg
            # 按含行尾空格的宽度判断（text_block 量文字块也含行尾空格；渲染出来行尾空格也占位置）
            if self.width(cand, size, weight) <= width + EPS:
                cur = cand
                continue
            if not cur:
                need = self.width(seg, size, weight)
                raise Overflow(f"“{seg}”是不可拆的整体，宽 {need:.1f}px，超过可用宽度 {width:.1f}px",
                               text=text, width=width, size=size, max_lines=max_lines, needed=need)
            lines.append(cur)
            cur = seg
            need = self.width(cur, size, weight)
            if need > width + EPS:
                raise Overflow(f"“{seg}”是不可拆的整体，宽 {need:.1f}px，超过可用宽度 {width:.1f}px",
                               text=text, width=width, size=size, max_lines=max_lines, needed=need)
        if cur:
            lines.append(cur)
        return lines

    def wrap(self, text: str, width: float, size: float, max_lines: int | None = None,
             weight: int = 400, *, keep_together: Sequence[str] = ()) -> tuple[str, ...]:
        """按避头尾和不可拆整体换行。返回的各行首尾相接正好等于原文（一个字都不增删）。

        keep_together：软整体词表（主体名称、机构名、法律术语）：一行放得下时不拆；放不下或会导致超出
        max_lines 时自动回退常规断行，不因此新增拒收。
        放不下（单个不可拆片段比行宽还宽，或行数超过 max_lines）抛 Overflow。
        """
        _validate_text(text)
        if width <= 0:
            raise Overflow(f"可用宽度 {width} 不为正", text=text, width=width, size=size)
        base_segs = segments(text)
        lines: list[str] | None = None
        if keep_together:
            soft = _soft_segments(text, base_segs, keep_together, lambda s: self.width(s, size, weight), width)
            if soft != base_segs:
                try:
                    cand = self._greedy_wrap(text, soft, width, size, max_lines, weight)
                    if max_lines is None or len(cand) <= max_lines:
                        lines = cand
                except Overflow:
                    lines = None
        if lines is None:
            lines = self._greedy_wrap(text, base_segs, width, size, max_lines, weight)
        if max_lines is not None and len(lines) > max_lines:
            raise Overflow(f"“{text}”在宽 {width:.1f}px、字号 {size}px 下需要 {len(lines)} 行，超过上限 {max_lines} 行",
                           text=text, width=width, size=size, max_lines=max_lines, needed=float(len(lines)))
        assert "".join(lines) == text
        return tuple(lines)

    def fits(self, text: str, width: float, size: float, max_lines: int | None = None, weight: int = 400, *,
             keep_together: Sequence[str] = ()) -> bool:
        try:
            self.wrap(text, width, size, max_lines, weight, keep_together=keep_together)
            return True
        except Overflow:
            return False


def _validate_text(text: str) -> None:
    if not isinstance(text, str) or not text:
        raise ValueError("要换行的文字必须是非空字符串")
    if CONTROL_RE.search(text):
        raise ValueError("文字含换行或控制字符；图上文字的换行只能由 wrap 决定")
    bad = next((c for c in text if unicodedata.category(c) == "Cf"), None)
    if bad is not None:
        raise ValueError(f"文字含不可见的格式字符 U+{ord(bad):04X}（双向控制符、零宽字符等），显示的字与存储的会不同")


def atom_spans(text: str) -> list[tuple[int, int]]:
    """不可拆整体在原文里的 [起, 止) 位置。"""
    return [(m.start(), m.end()) for m in ATOM_RE.finditer(text)]


def _units(text: str) -> list[str]:
    """切成最小单位：不可拆整体各为一个单位，其余每个字一个单位；空格并入前一个单位。"""
    units: list[str] = []
    pos = 0
    for m in ATOM_RE.finditer(text):
        units.extend(text[pos:m.start()])
        units.append(m.group(0))
        pos = m.end()
    units.extend(text[pos:])
    merged: list[str] = []
    for u in units:
        if u.isspace() and merged:
            merged[-1] += u
        else:
            merged.append(u)
    return merged


def segments(text: str) -> list[str]:
    """换行的候选片段：在最小单位上套避头尾——避头字并入前一片段，避尾字并入后一片段。"""
    out: list[str] = []
    carry = ""
    for u in _units(text):
        if carry:
            u = carry + u
            carry = ""
        if u[0] in NO_START and out:
            out[-1] += u
        else:
            out.append(u)
        tail = out[-1].rstrip(" ")
        if tail and tail[-1] in NO_END:
            carry = out.pop()
    if carry:
        if out:
            out[-1] += carry
        else:
            out.append(carry)
    return out


def kinsoku_problems(lines: tuple[str, ...] | list[str]) -> list[str]:
    """检查已换好的行：行首不得是避头字，行尾不得是避尾字，不可拆整体不得跨行。"""
    out: list[str] = []
    for i, line in enumerate(lines):
        if i > 0 and line[0] in NO_START:
            out.append(f"第 {i + 1} 行行首是避头字“{line[0]}”")
        tail = line.rstrip(" ")
        if i < len(lines) - 1 and tail and tail[-1] in NO_END:
            out.append(f"第 {i + 1} 行行尾是避尾字“{tail[-1]}”")
    text = "".join(lines)
    cuts, acc = set(), 0
    for line in lines[:-1]:
        acc += len(line)
        cuts.add(acc)
    for s, e in atom_spans(text):
        for c in cuts:
            if s < c < e:
                out.append(f"不可拆的“{text[s:e]}”被拆到两行")
    return out


@lru_cache(maxsize=1)
def default_metrics() -> Metrics:
    return Metrics()


def width(text: str, size: float, weight: int = 400) -> float:
    return default_metrics().width(text, size, weight)


def wrap(text: str, width_px: float, size: float, max_lines: int | None = None, weight: int = 400, *,
         keep_together: Sequence[str] = ()) -> tuple[str, ...]:
    return default_metrics().wrap(text, width_px, size, max_lines, weight, keep_together=keep_together)
