"""风格令牌（styles/*.json）的载入、校验和查询。

排版和渲染代码不许写死颜色、字体、字号、线型：一律经由 Style 查询。换一套 JSON 就是另一套风格样张。

硬规矩（载入时校验，不过抛 StyleError；--style 可以指向任意 JSON，所以这里按“对方可能是攻击者”来核）：
  - 蒋勇视觉编码写死，风格只能调粗细长短、不能改含义：
      · 每种事实状态的标注词、图例文字固定为 status.<本状态>（文书支持没有标注词），换不了说法；
      · 文书支持（confirmed）是实线；其余五种都必须是虚线类，相邻两段之间的空隙（扣掉线帽）至少 1.5px；
      · 六种状态两两“看得出不同”：划与点的个数不同，或最长的划、一个周期的长度相差至少 1.6 倍
        （只差一点点、或只靠线宽倍数不同，都算分不清——红队：未知与缺口原先 1:1 打印几乎一样）；
      · 只有缺口（gap）空心，其余用角色浅色底；
      · PPTX 预设线型两两不同、文书支持为 solid，且与 SVG 线型同一类（点线对点线、点划线对点划线）；
  - 事实状态里不得带任何颜色；颜色只区分主体角色或对象类别：每个主体角色的描边色唯一，对象类别、结构件不得借用主体角色的颜色
    （红队：资金流向线与申请执行人同一种蓝）；
  - 键名只许小写字母数字下划线（角色键可带点）：键名会进 CSS 变量名和 SVG class，不许借键名往交付件里注入 CSS；
  - 字体只许系统中文字体白名单与通用族，并以通用族结尾；不得含 url( 或 @import；
  - 最小字号不低于 12px，行高不低于 1.5。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from .errors import StyleError
from .model import VISUAL_STATUSES

STYLES_DIR = Path(__file__).resolve().parent / "styles"
HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
ENGINE_MIN_SIZE = 12.0
ENGINE_MIN_LINE_HEIGHT = 1.5
STATUS_KEYS = {"dash", "linecap", "fill", "tag", "legend", "pptx_dash", "width_factor"}
TOP_KEYS = {"schema", "name", "note", "title_font", "fonts", "pptx_fonts", "sizes", "line_height", "colors", "stroke",
            "spacing", "radius", "arrow", "ribbon_opacity", "status", "roles"}
COLOR_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
ROLE_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)*$")
TOKEN_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
# PowerPoint 预设线型（ECMA-376 ST_PresetLineDashVal），以线宽为单位的“划、空”交替长度
PPTX_PATTERNS: dict[str, tuple[float, ...]] = {
    "solid": (), "dot": (1, 3), "dash": (4, 3), "lgDash": (8, 3), "dashDot": (4, 3, 1, 3),
    "lgDashDot": (8, 3, 1, 3), "lgDashDotDot": (8, 3, 1, 3, 1, 3), "sysDash": (3, 1), "sysDot": (1, 1),
    "sysDashDot": (3, 1, 1, 1), "sysDashDotDot": (3, 1, 1, 1, 1, 1),
}
PPTX_DASHES = set(PPTX_PATTERNS)
GENERIC_FAMILIES = {"sans-serif", "serif", "monospace", "system-ui"}
# 系统字体白名单（交付件零外链、不嵌字体：只能写读者机器上可能有的系统字体）
SYSTEM_FONTS = frozenset({
    "PingFang SC", "PingFang TC", "Hiragino Sans GB", "Heiti SC", "STHeiti", "Microsoft YaHei", "Microsoft YaHei UI",
    "Microsoft JhengHei", "SimHei", "DengXian", "Noto Sans CJK SC", "Noto Sans SC", "Source Han Sans SC",
    "Source Han Sans CN", "WenQuanYi Micro Hei", "Songti SC", "STSong", "SimSun", "NSimSun", "Noto Serif CJK SC",
    "Noto Serif SC", "Source Han Serif SC", "Source Han Serif CN", "FangSong", "STFangsong", "KaiTi", "STKaiti",
    "Kaiti SC", "Arial", "Helvetica", "Helvetica Neue", "Segoe UI", "Times New Roman", "Times",
    "微软雅黑", "黑体", "等线", "宋体", "新宋体", "仿宋", "楷体", "苹方-简", "思源黑体", "思源宋体",
})
# 线型“看得出不同”的判据（见模块说明）
DOT_MAX_W = 2.0        # 有效长度不超过 2 倍线宽的一段算“点”
MIN_GAP_PX = 1.5       # 相邻两段之间的空隙（扣掉线帽）至少 1.5px
DISTINCT_RATIO = 1.6   # 同一类线型，最长的划或周期至少相差 1.6 倍


@dataclass(frozen=True)
class RolePaint:
    stroke: str
    fill: str
    text: str
    legend: bool


@dataclass(frozen=True)
class StatusStyle:
    name: str
    dash: tuple[float, ...]
    linecap: str
    fill: str          # role（角色浅色底）/ hollow（空心：纸色底）
    tag: str | None    # 图上标注词的固定用语键；confirmed 为 None
    legend: str        # 图例文字的固定用语键
    pptx_dash: str
    width_factor: float

    @property
    def signature(self) -> tuple:
        """灰度签名：只含与颜色无关的视觉特征。"""
        return (self.dash, self.linecap, self.fill, round(self.width_factor, 3))

    def profile(self, base_width: float = 1.5) -> "DashProfile | None":
        """SVG 线型的可辨特征（按 base_width × width_factor 的线宽算线帽）；实线返回 None。"""
        return dash_profile(self.dash, self.linecap, base_width * self.width_factor)

    def pptx_profile(self) -> "DashProfile | None":
        return dash_profile(PPTX_PATTERNS.get(self.pptx_dash, ()), "butt", 1.0)

    def svg_dash(self) -> str | None:
        if not self.dash:
            return None
        return " ".join(_fmt(v) for v in self.dash)


def _fmt(v: float) -> str:
    s = f"{v:.2f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


@dataclass(frozen=True)
class DashProfile:
    """虚线的可辨特征：划的个数、点的个数、最长的划（含线帽）、一个周期的长度、最窄的空隙（扣掉线帽）。"""
    dashes: int
    dots: int
    longest: float
    period: float
    min_gap: float

    @property
    def family(self) -> tuple[int, int]:
        return (self.dashes, self.dots)


def dash_profile(dash, linecap: str, width: float) -> DashProfile | None:
    if not dash:
        return None
    cap = width if linecap in ("round", "square") else 0.0
    on = [float(x) + cap for x in dash[0::2]]
    off = [float(x) - cap for x in dash[1::2]]
    dots = sum(1 for e in on if e <= DOT_MAX_W * width + 1e-9)
    return DashProfile(len(on) - dots, dots, max(on), float(sum(dash)), min(off) if off else 0.0)


def distinguishable(a: DashProfile | None, b: DashProfile | None) -> bool:
    """两种线型转灰度、1:1 打印后看不看得出不同：实线对虚线；划与点的个数不同；或最长的划、周期相差至少 1.6 倍。"""
    if a is None or b is None:
        return (a is None) != (b is None)
    if a.family != b.family:
        return True

    def far(x: float, y: float) -> bool:
        lo, hi = sorted((x, y))
        return lo > 0 and hi / lo >= DISTINCT_RATIO - 1e-9

    return (a.dashes > 0 and far(a.longest, b.longest)) or far(a.period, b.period)


class Style:
    def __init__(self, data: Mapping[str, Any], path: Path | None = None):
        self._d = data
        self.path = path
        self.source_sha256: str | None = None
        problems = _validate(data)
        if problems:
            raise StyleError(f"风格令牌 {path.name if path else ''} 不合格", problems)
        self.name: str = data["name"]
        self._status = {k: _status(k, v) for k, v in data["status"].items()}
        self._roles = {k: self._paint(v) for k, v in data["roles"].items()}

    # 颜色 ---------------------------------------------------------------
    def color(self, name_or_hex: str) -> str:
        if HEX_RE.match(name_or_hex):
            return name_or_hex.upper()
        try:
            v = self._d["colors"][name_or_hex]
        except KeyError:
            raise StyleError(f"颜色令牌 {name_or_hex} 不存在") from None
        return v.upper()

    def _paint(self, v: Mapping[str, Any]) -> RolePaint:
        return RolePaint(self.color(v["stroke"]), self.color(v["fill"]), self.color(v.get("text", "ink")),
                         bool(v.get("legend", False)))

    def has_role(self, key: str) -> bool:
        return key in self._roles

    def role(self, key: str) -> RolePaint:
        """角色色。查不到时按前缀回退（party.* -> party.other，obj.* -> obj.event），最后回退 default。"""
        if key in self._roles:
            return self._roles[key]
        if key.startswith("party.") and "party.other" in self._roles:
            return self._roles["party.other"]
        if key.startswith("obj.") and "obj.event" in self._roles:
            return self._roles["obj.event"]
        return self._roles["default"]

    def roles(self) -> tuple[str, ...]:
        return tuple(self._roles)

    # 字体与字号 -----------------------------------------------------------
    @property
    def title_family(self) -> str:
        """标题字体族：sans（缺省）或 serif（编辑风/公文风）。"""
        return str(self._d.get("title_font", "sans"))

    def font_list(self, family: str = "sans") -> tuple[str, ...]:
        return tuple(self._d["fonts"][family])

    def font_stack(self, family: str = "sans") -> str:
        """CSS font-family 写法：具体字体名加双引号，通用族不加。"""
        out = []
        for f in self.font_list(family):
            out.append(f if f in GENERIC_FAMILIES else f'"{f}"')
        return ",".join(out)

    def pptx_font(self, family: str = "sans") -> tuple[str, str]:
        """PPTX 用的（西文字体, 东亚字体）。没有 pptx_fonts 令牌时取字体栈第一项。"""
        f = (self._d.get("pptx_fonts") or {}).get(family)
        if f:
            return f["latin"], f["ea"]
        first = self.font_list(family)[0]
        return first, first

    def size(self, name: str) -> float:
        try:
            return float(self._d["sizes"][name])
        except KeyError:
            raise StyleError(f"字号令牌 {name} 不存在") from None

    @property
    def min_size(self) -> float:
        return float(self._d["sizes"]["min"])

    @property
    def line_height(self) -> float:
        return float(self._d["line_height"])

    # 线、间距、其他 ---------------------------------------------------------
    def stroke(self, name: str) -> float:
        return float(self._d["stroke"][name])

    def spacing(self, name: str) -> float:
        return float(self._d["spacing"][name])

    def radius(self, name: str) -> float:
        return float(self._d["radius"][name])

    def arrow(self, name: str) -> float:
        return float(self._d["arrow"][name])

    @property
    def ribbon_opacity(self) -> float:
        return float(self._d["ribbon_opacity"])

    def status(self, name: str) -> StatusStyle:
        try:
            return self._status[name]
        except KeyError:
            raise StyleError(f"事实状态 {name} 没有线型定义") from None

    def statuses(self) -> tuple[str, ...]:
        return tuple(s for s in VISUAL_STATUSES if s in self._status)

    def distinct(self, a: str, b: str) -> bool:
        """两种事实状态的 SVG 线型是否看得出不同（按默认线宽）。"""
        w = float(self._d["stroke"]["default"])
        return distinguishable(self.status(a).profile(w), self.status(b).profile(w))

    def raw(self) -> Mapping[str, Any]:
        return self._d


def _status(name: str, v: Mapping[str, Any]) -> StatusStyle:
    return StatusStyle(name=name, dash=tuple(float(x) for x in v.get("dash") or ()),
                       linecap=v.get("linecap", "butt"), fill=v.get("fill", "role"), tag=v.get("tag"),
                       legend=v["legend"], pptx_dash=v.get("pptx_dash", "solid"),
                       width_factor=float(v.get("width_factor", 1.0)))


def _num_ok(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _validate(d: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    if not isinstance(d, Mapping):
        return ["风格令牌必须是 JSON 对象"]
    for key in ("schema", "name", "fonts", "sizes", "line_height", "colors", "stroke", "spacing",
                "radius", "arrow", "ribbon_opacity", "status", "roles"):
        if key not in d:
            out.append(f"缺少 {key}")
    if out:
        return out
    extra_top = sorted(str(k) for k in d if k not in TOP_KEYS)
    if extra_top:
        out.append(f"含不认识的键 {extra_top}")
    if d["schema"] != "lv4.style/v0.1":
        out.append(f"schema 应为 lv4.style/v0.1，实为 {d['schema']}")
    if not isinstance(d["name"], str) or not NAME_RE.fullmatch(d["name"]):
        out.append("name 只许字母数字、下划线、连字符（1–40 个）")
    if "title_font" in d and d["title_font"] not in ("sans", "serif"):
        out.append("title_font 只能是 sans 或 serif")
    raw = json.dumps(d, ensure_ascii=False)
    if re.search(r"url\(|@import|https?://|//[A-Za-z0-9]", raw):
        out.append("风格令牌里不得出现 url(、@import 或网址（交付件零外链）")
    for group in ("colors", "sizes", "stroke", "spacing", "radius", "arrow", "fonts", "status", "roles"):
        if not isinstance(d[group], Mapping):
            out.append(f"{group} 必须是对象")
    if out:
        return out
    # 键名会进 CSS 变量名、SVG class 与 data 属性：只许小写字母数字下划线（角色键可带点）
    for group, rx in (("colors", COLOR_KEY_RE), ("sizes", TOKEN_KEY_RE), ("stroke", TOKEN_KEY_RE),
                      ("spacing", TOKEN_KEY_RE), ("radius", TOKEN_KEY_RE), ("arrow", TOKEN_KEY_RE),
                      ("roles", ROLE_KEY_RE)):
        for k in d[group]:
            if not isinstance(k, str) or not rx.match(k):
                out.append(f"{group} 的键 {k!r} 不合规（只许小写字母数字下划线{'，角色键可带点' if group == 'roles' else ''}）")
    for group in ("stroke", "spacing", "radius", "arrow"):
        for k, v in d[group].items():
            if not _num_ok(v) or float(v) < 0:
                out.append(f"{group}.{k}={v!r} 必须是非负数")
    if not _num_ok(d["ribbon_opacity"]) or not 0 < float(d["ribbon_opacity"]) <= 1:
        out.append("ribbon_opacity 必须在 0～1 之间")
    for fam in ("sans", "serif"):
        stack = d["fonts"].get(fam)
        if not isinstance(stack, list) or len(stack) < 2:
            out.append(f"fonts.{fam} 必须是至少两项的字体名列表")
        elif stack[-1] not in GENERIC_FAMILIES:
            out.append(f"fonts.{fam} 必须以通用族（sans-serif/serif）结尾")
        else:
            for f in stack[:-1]:
                if not isinstance(f, str) or f not in SYSTEM_FONTS:
                    out.append(f"fonts.{fam} 里的 {f!r} 不在系统字体白名单里（交付件不嵌字体，只许写系统中文字体）")
    extra_fam = sorted(str(k) for k in d["fonts"] if k not in ("sans", "serif"))
    if extra_fam:
        out.append(f"fonts 只许 sans、serif 两组，多了 {extra_fam}")
    pf = d.get("pptx_fonts")
    if pf is not None:
        if not isinstance(pf, Mapping):
            out.append("pptx_fonts 必须是对象")
        else:
            for fam, v in pf.items():
                if fam not in ("sans", "serif") or not isinstance(v, Mapping) or set(v) != {"latin", "ea"} \
                        or not all(isinstance(x, str) and x in SYSTEM_FONTS for x in v.values()):
                    out.append(f"pptx_fonts.{fam} 必须是 {{latin, ea}} 两个系统字体白名单里的字体名")
    for name, v in d["colors"].items():
        if not isinstance(v, str) or not HEX_RE.match(v):
            out.append(f"colors.{name}={v!r} 必须是 #RRGGBB")
    for need in ("paper", "ink"):
        if need not in d["colors"]:
            out.append(f"colors 缺少 {need}")
    sizes = d["sizes"]
    if "min" not in sizes:
        out.append("sizes 缺少 min")
    else:
        if not _num_ok(sizes["min"]) or float(sizes["min"]) < ENGINE_MIN_SIZE:
            out.append(f"sizes.min 不得低于 {ENGINE_MIN_SIZE}px")
        else:
            for k, v in sizes.items():
                if not _num_ok(v) or float(v) < float(sizes["min"]):
                    out.append(f"sizes.{k}={v} 低于最小字号 {sizes['min']}")
    if not _num_ok(d["line_height"]) or float(d["line_height"]) < ENGINE_MIN_LINE_HEIGHT:
        out.append(f"line_height 不得低于 {ENGINE_MIN_LINE_HEIGHT}")
    colors = d["colors"]

    def color_of(v: Any) -> str | None:
        if isinstance(v, str) and HEX_RE.match(v):
            return v.upper()
        if isinstance(v, str) and isinstance(colors.get(v), str) and HEX_RE.match(colors[v]):
            return colors[v].upper()
        return None

    def color_ok(where: str, v: Any) -> None:
        if color_of(v) is None:
            out.append(f"{where}={v!r} 不是 #RRGGBB 也不是 colors 里的令牌")

    out.extend(_validate_status(d))
    roles = d["roles"]
    if "default" not in roles:
        out.append("roles 缺少 default")
    for k, v in roles.items():
        if not isinstance(v, Mapping):
            out.append(f"roles.{k} 必须是对象")
            continue
        for c in ("stroke", "fill"):
            if c not in v:
                out.append(f"roles.{k} 缺少 {c}")
            else:
                color_ok(f"roles.{k}.{c}", v[c])
        if "text" in v:
            color_ok(f"roles.{k}.text", v["text"])
        if "legend" in v and not isinstance(v["legend"], bool):
            out.append(f"roles.{k}.legend 必须是 true/false")
        extra = set(v) - {"stroke", "fill", "text", "legend"}
        if extra:
            out.append(f"roles.{k} 含不认识的键 {sorted(extra)}")
    # 颜色只区分主体角色或对象类别：每个主体角色的描边色唯一，别的角色不得借用（否则读者会以为与该主体有关）
    party: dict[str, str] = {}
    for k, v in roles.items():
        if isinstance(k, str) and k.startswith("party.") and isinstance(v, Mapping):
            c = color_of(v.get("stroke"))
            if c is None:
                continue
            if c in party:
                out.append(f"roles.{k} 与 roles.{party[c]} 的描边同为 {c}：两个主体角色要用不同颜色")
            party.setdefault(c, k)
    for k, v in roles.items():
        if isinstance(k, str) and not k.startswith("party.") and isinstance(v, Mapping):
            c = color_of(v.get("stroke"))
            if c is not None and c in party:
                out.append(f"roles.{k} 的描边 {c} 与主体角色 {party[c]} 相同：颜色只区分主体角色或对象类别，"
                           "对象类别和结构件不得借用主体角色的颜色")
    return out


def _validate_status(d: Mapping[str, Any]) -> list[str]:
    """事实状态的线型与标注（蒋勇视觉编码，写死）。"""
    out: list[str] = []
    status = d["status"]
    base_w = float(d["stroke"].get("default", 1.5)) if _num_ok(d["stroke"].get("default", 1.5)) else 1.5
    for s in VISUAL_STATUSES:
        if s not in status:
            out.append(f"status 缺少 {s}")
    parsed: dict[str, StatusStyle] = {}
    for s, v in status.items():
        if s not in VISUAL_STATUSES:
            out.append(f"status.{s} 不是已定义的事实状态")
            continue
        if not isinstance(v, Mapping):
            out.append(f"status.{s} 必须是对象")
            continue
        extra = set(v) - STATUS_KEYS
        if extra:
            out.append(f"status.{s} 含不允许的键 {sorted(extra)}（颜色不承载事实状态，状态只能定义线型与标注）")
        want_tag = None if s == "confirmed" else f"status.{s}"
        if want_tag is not None and not v.get("tag"):
            out.append(f"status.{s} 缺少 tag（图上标注词的固定用语键 {want_tag}）——状态必须文字＋线型双重标注")
        elif v.get("tag") != want_tag:
            out.append(f"status.{s}.tag 必须是 {want_tag}（标注词固定，风格不能改说法）")
        if v.get("legend") != f"status.{s}":
            out.append(f"status.{s}.legend 必须是 status.{s}（图例文字固定，风格不能改说法）")
        want_fill = "hollow" if s == "gap" else "role"
        if v.get("fill", "role") != want_fill:
            out.append(f"status.{s}.fill 必须是 {want_fill}（只有缺口空心）")
        if v.get("linecap", "butt") not in ("butt", "round", "square"):
            out.append(f"status.{s}.linecap 只能是 butt/round/square")
        if v.get("pptx_dash", "solid") not in PPTX_DASHES:
            out.append(f"status.{s}.pptx_dash={v.get('pptx_dash')} 不是 PowerPoint 预设线型")
        wf = v.get("width_factor", 1.0)
        if not _num_ok(wf) or not 0.5 <= float(wf) <= 3:
            out.append(f"status.{s}.width_factor={wf!r} 必须在 0.5～3 之间")
            continue
        dash = v.get("dash") or []
        if not isinstance(dash, list) or any(not _num_ok(x) or x < 0 for x in dash) or len(dash) % 2:
            out.append(f"status.{s}.dash 必须是偶数个非负数")
            continue
        if s == "confirmed":
            if dash:
                out.append("status.confirmed 必须是实线（dash 为空）")
        else:
            if not dash:
                out.append(f"status.{s} 必须是虚线类（dash 不能为空）：只有文书支持是实线")
                continue
            prof = dash_profile(dash, v.get("linecap", "butt"), base_w * float(wf))
            if prof.min_gap < MIN_GAP_PX - 1e-9:
                out.append(f"status.{s} 的虚线空隙（扣掉线帽）只有 {prof.min_gap:g}px，至少 {MIN_GAP_PX:g}px，"
                           "否则看起来就是实线")
        parsed[s] = _status(s, v)
    names = [s for s in VISUAL_STATUSES if s in parsed]
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            pa, pb = parsed[a].profile(base_w), parsed[b].profile(base_w)
            if not distinguishable(pa, pb):
                out.append(f"status.{a} 与 status.{b} 的线型看不出不同（划与点的个数相同，最长的划、周期相差不到 "
                           f"{DISTINCT_RATIO:g} 倍；线宽倍数不算区分），转灰度后分不清")
            xa, xb = parsed[a].pptx_profile(), parsed[b].pptx_profile()
            if parsed[a].pptx_dash == parsed[b].pptx_dash or not distinguishable(xa, xb):
                out.append(f"status.{a} 与 status.{b} 的 PPTX 线型（{parsed[a].pptx_dash}、{parsed[b].pptx_dash}）"
                           "分不清")
    for s in names:
        prof, pprof = parsed[s].profile(base_w), parsed[s].pptx_profile()
        if (prof is None) != (pprof is None) or (prof is not None and prof.family != pprof.family):
            out.append(f"status.{s} 的 PPTX 线型 {parsed[s].pptx_dash} 与 SVG 线型不是同一类"
                       "（点线对点线、划线对划线、点划线对点划线），同一状态在两种产物里会长得不一样")
    if "confirmed" in parsed and parsed["confirmed"].pptx_dash != "solid":
        out.append("status.confirmed 在 PPTX 里必须是实线（pptx_dash=solid）")
    return out


@lru_cache(maxsize=16)
def _load(path: Path, raw: bytes) -> Style:
    """解析与摘要使用同一份字节。文件路径不变但内容改变时不能复用旧对象。"""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StyleError(f"读不了风格令牌 {path}", [str(exc)]) from None
    style = Style(data, path)
    style.source_sha256 = hashlib.sha256(raw).hexdigest()
    return style


def load_style(name_or_path: str | Path = "base") -> Style:
    """按内置名或显式 JSON 路径读取风格；每次读取原始字节，仅缓存解析结果。"""
    p = Path(name_or_path)
    if p.suffix != ".json":
        if not NAME_RE.fullmatch(str(name_or_path)):
            raise StyleError("风格必须为内置名或 JSON 文件路径")
        p = STYLES_DIR / f"{name_or_path}.json"
    try:
        p = p.resolve()
        return _load(p, p.read_bytes())
    except OSError as exc:
        raise StyleError(f"读不了风格令牌 {p}", [str(exc)]) from None


def relative_luminance(hex_color: str) -> float:
    """WCAG 相对亮度（0~1），用于灰度可分检查。"""
    h = hex_color.lstrip("#")
    rgb = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]
