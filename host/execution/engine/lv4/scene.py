"""场景图元：排版（规则型）或几何校验（自由型）的产物，渲染器（SVG/HTML/PPTX）的唯一输入。

坐标单位 px，原点左上，y 向下。所有图元都是不可变的（frozen dataclass）。

公共字段（关键字参数）：
  id      图元编号，同一场景内唯一（[A-Za-z0-9_.:-]+）
  role    风格角色键：主体角色 party.applicant 等、对象类别 obj.event 等、结构件 axis/grid/lane 等；
          颜色只由 role 决定（styles/*.json 的 roles），绝不由事实状态决定
  status  视觉事实状态：confirmed/statement/unknown/disputed/inference/gap，或 None（纯结构件）
  refs    关联的事实记录：形状/连线写记录编号（如 "E012"），第一个是主记录，决定线型；
          Text 写字段引用（如 "E012.label"），即文字内容的来源
  layer   background（泳道、分组底板、网格）/ node（节点框）/ connector（连线、带子）/ label（文字）
  data    额外的有序键值（渲染成 data-* 属性），供比例检查重算，如 (("value","123456.00"),)

Text 的文字来源二者必居其一：refs（事实表字段引用）或 chrome_key（固定用语表键）。
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, replace
from typing import Iterable, Iterator, Union

from .errors import SceneError
from .model import VISUAL_STATUSES, parse_ref, ref_record_ids

ID_RE = re.compile(r"^[A-Za-z0-9_.:\-]+$")
CHROME_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)+$")
DERIVED_KEY_RE = re.compile(r"^axis\.(?:year:(?P<y>\d{4})|ym:(?P<ym_y>\d{4})-(?P<ym_m>0[1-9]|1[0-2]))$")
LAYERS = ("background", "node", "connector", "label")
ANCHORS = ("start", "middle", "end")
# 连线的语义：先后（time_order）、关系（relation，须引用 R 记录）、资金流向（flow，须引用 F 记录）、
# 因果（causal，须引用 R/F 记录，时间先后不得画成因果）、时序消息（message）、状态迁移（transition）、
# 隶属/层级（hierarchy）、指向说明（pointer，如标签引线）
SEMANTICS = ("time_order", "relation", "flow", "causal", "message", "transition", "hierarchy", "pointer")
# data 的保留键：渲染器自己写的 data-* 属性（来源属性 data-fill/data-chrome/data-derived/data-joiner/data-meta 与 data-ref 等）。
# 图元的 data 若用这些键，渲染出来会与来源属性撞名，逐字复核时报错却不好查原因，所以构造时就拒收。
RESERVED_DATA_KEYS = frozenset({"ref", "status", "role", "semantic", "src", "dst", "fill", "joiner", "chrome",
                                "derived", "meta", "view", "type", "engine", "rec"})

# CJK 文字在 em 框中的位置：基线以上 0.88em、以下 0.12em（苹方、微软雅黑、思源黑体的表意字框均如此）
ASCENT_EM = 0.88
DESCENT_EM = 0.12


# ---------------------------------------------------------------------------
# Box
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Box:
    x: float
    y: float
    w: float
    h: float

    def __post_init__(self):
        for k in ("x", "y", "w", "h"):
            v = getattr(self, k)
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v):
                raise SceneError(f"Box.{k}={v!r} 不是有限数")
        if self.w < 0 or self.h < 0:
            raise SceneError(f"Box 宽高不能为负：{self}")

    @classmethod
    def of(cls, b: "Box | tuple") -> "Box":
        return b if isinstance(b, Box) else cls(*b)

    @property
    def right(self) -> float:
        return self.x + self.w

    @property
    def bottom(self) -> float:
        return self.y + self.h

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2

    def inset(self, dx: float, dy: float | None = None) -> "Box":
        dy = dx if dy is None else dy
        return Box(self.x + dx, self.y + dy, max(0.0, self.w - 2 * dx), max(0.0, self.h - 2 * dy))

    def contains(self, other: "Box", tol: float = 0.0) -> bool:
        return (other.x >= self.x - tol and other.y >= self.y - tol
                and other.right <= self.right + tol and other.bottom <= self.bottom + tol)

    def contains_point(self, px: float, py: float, tol: float = 0.0) -> bool:
        return self.x - tol <= px <= self.right + tol and self.y - tol <= py <= self.bottom + tol

    def overlap(self, other: "Box") -> tuple[float, float]:
        dx = min(self.right, other.right) - max(self.x, other.x)
        dy = min(self.bottom, other.bottom) - max(self.y, other.y)
        return max(0.0, dx), max(0.0, dy)

    def union(self, other: "Box") -> "Box":
        x, y = min(self.x, other.x), min(self.y, other.y)
        return Box(x, y, max(self.right, other.right) - x, max(self.bottom, other.bottom) - y)


def _num(name: str, v) -> None:
    if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v):
        raise SceneError(f"{name}={v!r} 不是有限数")


# ---------------------------------------------------------------------------
# 图元
# ---------------------------------------------------------------------------

@dataclass(frozen=True, kw_only=True)
class Prim:
    id: str
    role: str
    status: str | None = None
    refs: tuple[str, ...] = ()
    layer: str = "node"
    data: tuple[tuple[str, str], ...] = ()

    def _validate_common(self) -> None:
        if not isinstance(self.id, str) or not ID_RE.match(self.id):
            raise SceneError(f"图元编号 {self.id!r} 不合规（只允许字母数字和 _.:-）")
        if not isinstance(self.role, str) or not self.role:
            raise SceneError(f"{self.id}：role 不能为空")
        if self.status is not None and self.status not in VISUAL_STATUSES:
            raise SceneError(f"{self.id}：status={self.status!r} 不在 {VISUAL_STATUSES}")
        if not isinstance(self.refs, tuple) or not all(isinstance(r, str) for r in self.refs):
            raise SceneError(f"{self.id}：refs 必须是字符串元组")
        if self.layer not in LAYERS:
            raise SceneError(f"{self.id}：layer={self.layer!r} 不在 {LAYERS}")
        if not isinstance(self.data, tuple) or not all(
                isinstance(kv, tuple) and len(kv) == 2 and all(isinstance(x, str) for x in kv) for kv in self.data):
            raise SceneError(f"{self.id}：data 必须是 ((键, 值), ...) 字符串对")
        seen: set[str] = set()
        for k, _ in self.data:
            if not re.match(r"^[a-z][a-z0-9-]*$", k):
                raise SceneError(f"{self.id}：data 键 {k!r} 只能是小写字母数字和连字符")
            if k in RESERVED_DATA_KEYS:
                raise SceneError(f"{self.id}：data 键 {k!r} 是渲染器的保留键（{', '.join(sorted(RESERVED_DATA_KEYS))}），"
                                 "请换一个名字")
            if k in seen:
                raise SceneError(f"{self.id}：data 键 {k!r} 重复")
            seen.add(k)

    def record_ids(self) -> tuple[str, ...]:
        return ref_record_ids(self.refs)

    def data_get(self, key: str, default: str | None = None) -> str | None:
        for k, v in self.data:
            if k == key:
                return v
        return default


@dataclass(frozen=True, kw_only=True)
class Rect(Prim):
    x: float
    y: float
    w: float
    h: float
    rx: float = 0.0
    emphasis: bool = False
    fill: str = "role"  # role（角色浅色底）/ paper（纸色）/ none（透明）

    def __post_init__(self):
        self._validate_common()
        for k in ("x", "y", "w", "h", "rx"):
            _num(f"{self.id}.{k}", getattr(self, k))
        if self.w <= 0 or self.h <= 0:
            raise SceneError(f"{self.id}：矩形宽高必须为正")
        if self.fill not in ("role", "paper", "none"):
            raise SceneError(f"{self.id}：fill 只能是 role/paper/none")
        for r in self.refs:
            parse_ref(r)

    @property
    def box(self) -> Box:
        return Box(self.x, self.y, self.w, self.h)


@dataclass(frozen=True, kw_only=True)
class Ellipse(Prim):
    cx: float
    cy: float
    rx: float
    ry: float
    emphasis: bool = False
    fill: str = "role"

    def __post_init__(self):
        self._validate_common()
        for k in ("cx", "cy", "rx", "ry"):
            _num(f"{self.id}.{k}", getattr(self, k))
        if self.rx <= 0 or self.ry <= 0:
            raise SceneError(f"{self.id}：椭圆半径必须为正")
        if self.fill not in ("role", "paper", "none"):
            raise SceneError(f"{self.id}：fill 只能是 role/paper/none")
        for r in self.refs:
            parse_ref(r)

    @property
    def box(self) -> Box:
        return Box(self.cx - self.rx, self.cy - self.ry, 2 * self.rx, 2 * self.ry)


@dataclass(frozen=True, kw_only=True)
class Diamond(Prim):
    cx: float
    cy: float
    w: float
    h: float
    emphasis: bool = False
    fill: str = "role"

    def __post_init__(self):
        self._validate_common()
        for k in ("cx", "cy", "w", "h"):
            _num(f"{self.id}.{k}", getattr(self, k))
        if self.w <= 0 or self.h <= 0:
            raise SceneError(f"{self.id}：菱形宽高必须为正")
        if self.fill not in ("role", "paper", "none"):
            raise SceneError(f"{self.id}：fill 只能是 role/paper/none")
        for r in self.refs:
            parse_ref(r)

    @property
    def box(self) -> Box:
        return Box(self.cx - self.w / 2, self.cy - self.h / 2, self.w, self.h)

    def points(self) -> tuple[tuple[float, float], ...]:
        return ((self.cx, self.cy - self.h / 2), (self.cx + self.w / 2, self.cy),
                (self.cx, self.cy + self.h / 2), (self.cx - self.w / 2, self.cy))


@dataclass(frozen=True, kw_only=True)
class _Connector(Prim):
    layer: str = "connector"
    arrow_start: bool = False
    arrow_end: bool = False
    src: str | None = None  # 起点所连图元编号（检查“箭头穿框”时豁免）
    dst: str | None = None
    semantic: str | None = None
    emphasis: bool = False

    def _validate_connector(self) -> None:
        self._validate_common()
        if self.semantic is not None and self.semantic not in SEMANTICS:
            raise SceneError(f"{self.id}：semantic={self.semantic!r} 不在 {SEMANTICS}")
        for r in self.refs:
            parse_ref(r)


@dataclass(frozen=True, kw_only=True)
class Line(_Connector):
    x1: float
    y1: float
    x2: float
    y2: float

    def __post_init__(self):
        self._validate_connector()
        for k in ("x1", "y1", "x2", "y2"):
            _num(f"{self.id}.{k}", getattr(self, k))

    def points(self) -> tuple[tuple[float, float], ...]:
        return ((self.x1, self.y1), (self.x2, self.y2))


@dataclass(frozen=True, kw_only=True)
class Polyline(_Connector):
    pts: tuple[tuple[float, float], ...] = field(default=())

    def __post_init__(self):
        self._validate_connector()
        if len(self.pts) < 2:
            raise SceneError(f"{self.id}：折线至少两个点")
        for i, p in enumerate(self.pts):
            if not isinstance(p, tuple) or len(p) != 2:
                raise SceneError(f"{self.id}：第 {i} 个点不是 (x, y)")
            _num(f"{self.id}.points[{i}].x", p[0])
            _num(f"{self.id}.points[{i}].y", p[1])

    def points(self) -> tuple[tuple[float, float], ...]:
        return self.pts


PATH_TOKEN_RE = re.compile(r"[MLCZ]|-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?|[^\s,]")


def parse_path(d: str) -> list[tuple[str, tuple[float, ...]]]:
    """解析 Path 的 d：只允许绝对坐标的 M/L/C/Z。返回 [(命令, 参数), ...]。"""
    if not isinstance(d, str) or not d.strip():
        raise SceneError("Path.d 不能为空")
    tokens = PATH_TOKEN_RE.findall(d)
    out: list[tuple[str, tuple[float, ...]]] = []
    i = 0
    arity = {"M": 2, "L": 2, "C": 6, "Z": 0}
    while i < len(tokens):
        cmd = tokens[i]
        if cmd not in arity:
            raise SceneError(f"Path.d 含不允许的命令或字符 {cmd!r}（只允许 M/L/C/Z）")
        i += 1
        n = arity[cmd]
        args = tokens[i:i + n]
        if len(args) != n:
            raise SceneError(f"Path.d 命令 {cmd} 参数不足")
        try:
            vals = tuple(float(a) for a in args)
        except ValueError:
            raise SceneError(f"Path.d 命令 {cmd} 的参数不是数字：{args}") from None
        if not all(math.isfinite(v) for v in vals):
            raise SceneError("Path.d 含非有限数")
        out.append((cmd, vals))
        i += n
    if not out or out[0][0] != "M":
        raise SceneError("Path.d 必须以 M 开头")
    return out


def flatten_path(cmds: list[tuple[str, tuple[float, ...]]], steps: int = 16) -> list[list[tuple[float, float]]]:
    """把 M/L/C/Z 拉平成若干条折线（每个子路径一条），曲线按 steps 段取样。"""
    subpaths: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] = []
    start = (0.0, 0.0)
    for cmd, a in cmds:
        if cmd == "M":
            if len(cur) > 1:
                subpaths.append(cur)
            cur = [(a[0], a[1])]
            start = (a[0], a[1])
        elif cmd == "L":
            cur.append((a[0], a[1]))
        elif cmd == "C":
            x0, y0 = cur[-1]
            for k in range(1, steps + 1):
                t = k / steps
                mt = 1 - t
                x = mt ** 3 * x0 + 3 * mt * mt * t * a[0] + 3 * mt * t * t * a[2] + t ** 3 * a[4]
                y = mt ** 3 * y0 + 3 * mt * mt * t * a[1] + 3 * mt * t * t * a[3] + t ** 3 * a[5]
                cur.append((x, y))
        elif cmd == "Z":
            cur.append(start)
    if len(cur) > 1:
        subpaths.append(cur)
    return subpaths


@dataclass(frozen=True, kw_only=True)
class Path(_Connector):
    d: str
    filled: bool = False  # True：带子（桑基图），用角色色半透明填充

    def __post_init__(self):
        self._validate_connector()
        parse_path(self.d)

    def commands(self) -> list[tuple[str, tuple[float, ...]]]:
        return parse_path(self.d)

    def polylines(self, steps: int = 16) -> list[list[tuple[float, float]]]:
        return flatten_path(self.commands(), steps)

    def points(self) -> tuple[tuple[float, float], ...]:
        return tuple(p for sub in self.polylines() for p in sub)


@dataclass(frozen=True, kw_only=True)
class Text(Prim):
    """一段文字（可多行）。x,y 是第一行基线上的锚点；lines 已按避头尾规则换好行。

    refs、chrome_key、derived_key 三者必居其一：
      refs        事实表字段引用（如 "E012.label"）；多个引用时内容 = joiner 对应的固定连接词连起来
      chrome_key  固定用语表键（如 "status.statement"）
      derived_key 派生用语键（如 "axis.year:2099" / "axis.ym:2099-05"，纯由事实日期范围算出的刻度文字，不与事实混排）
    about：本段文字说明的记录编号（只用于 data-ref 关联，例如状态标注词“未知”about=("E020",)）
    box：文字必须放得下的槽位；检查器据此查溢出
    """

    layer: str = "label"
    x: float
    y: float
    lines: tuple[str, ...]
    anchor: str = "start"
    size: float
    weight: int = 400
    chrome_key: str | None = None
    derived_key: str | None = None
    joiner: str | None = None
    line_height: float = 1.5
    box: Box
    about: tuple[str, ...] = ()
    family: str = "sans"

    def __post_init__(self):
        self._validate_common()
        _num(f"{self.id}.x", self.x)
        _num(f"{self.id}.y", self.y)
        _num(f"{self.id}.size", self.size)
        _num(f"{self.id}.line_height", self.line_height)
        if self.size <= 0:
            raise SceneError(f"{self.id}：字号必须为正")
        if not isinstance(self.lines, tuple) or not self.lines or not all(isinstance(s, str) and s for s in self.lines):
            raise SceneError(f"{self.id}：lines 必须是非空字符串元组")
        if self.anchor not in ANCHORS:
            raise SceneError(f"{self.id}：anchor 只能是 {ANCHORS}")
        if self.weight not in (400, 500, 600, 700):
            raise SceneError(f"{self.id}：weight 只能是 400/500/600/700")
        if self.family not in ("sans", "serif"):
            raise SceneError(f"{self.id}：family 只能是 sans/serif")
        if not isinstance(self.box, Box):
            raise SceneError(f"{self.id}：box 必须是 Box")
        has_refs = bool(self.refs)
        has_chrome = self.chrome_key is not None
        has_derived = self.derived_key is not None
        if int(has_refs) + int(has_chrome) + int(has_derived) != 1:
            raise SceneError(f"{self.id}：文字来源必须三者居一——refs（事实表引用）、chrome_key（固定用语）或 "
                             f"derived_key（派生刻度），现为 {int(has_refs) + int(has_chrome) + int(has_derived)} 个")
        if has_refs:
            for r in self.refs:
                p = parse_ref(r)
                if not p.path:
                    raise SceneError(f"{self.id}：Text.refs 必须是字段引用（如 E012.label），不能是裸编号 {r}")
            if len(self.refs) > 1 and self.joiner is None:
                raise SceneError(f"{self.id}：多个引用必须指定 joiner（固定连接词键，如 sep.to）")
        if has_chrome and not CHROME_KEY_RE.match(self.chrome_key):
            raise SceneError(f"{self.id}：chrome_key={self.chrome_key!r} 不合规")
        if has_derived:
            m = DERIVED_KEY_RE.match(self.derived_key) if isinstance(self.derived_key, str) else None
            if not m:
                raise SceneError(f"{self.id}：derived_key={self.derived_key!r} 不在白名单格式（axis.year:YYYY / axis.ym:YYYY-MM）")
            y = int(m.group("y") or m.group("ym_y"))
            if not 1900 <= y <= 2999:
                raise SceneError(f"{self.id}：derived_key 年份 {y} 超出合理范围（1900–2999）")
            if self.joiner is not None or self.about:
                raise SceneError(f"{self.id}：派生刻度文字不得带 joiner 或 about（不与事实文字混排）")
        if self.joiner is not None and not CHROME_KEY_RE.match(self.joiner):
            raise SceneError(f"{self.id}：joiner={self.joiner!r} 不合规（应为固定用语键，如 sep.to）")
        for a in self.about:
            p = parse_ref(a)
            if p.kind != "record" or p.path:
                raise SceneError(f"{self.id}：about 只能写记录编号（如 E012），不能写 {a}")

    def record_ids(self) -> tuple[str, ...]:
        out = list(ref_record_ids(self.refs))
        for a in self.about:
            if a not in out:
                out.append(a)
        return tuple(out)

    @property
    def content(self) -> str:
        return "".join(self.lines)


@dataclass(frozen=True, kw_only=True)
class Group(Prim):
    children: tuple["Primitive", ...] = ()
    layer: str = "node"

    def __post_init__(self):
        self._validate_common()
        if not isinstance(self.children, tuple):
            raise SceneError(f"{self.id}：children 必须是元组")
        for c in self.children:
            if not isinstance(c, Prim):
                raise SceneError(f"{self.id}：children 里有非图元 {c!r}")
        for r in self.refs:
            parse_ref(r)


Primitive = Union[Rect, Ellipse, Diamond, Line, Polyline, Path, Text, Group]
SHAPES = (Rect, Ellipse, Diamond)
CONNECTORS = (Line, Polyline, Path)


@dataclass(frozen=True)
class LegendItem:
    kind: str  # status | role | semantic
    key: str   # 视觉状态名，或风格角色键，或连线语义（time_order）


@dataclass(frozen=True)
class Scene:
    view_id: str
    type: str
    width: float
    height: float
    primitives: tuple[Primitive, ...]
    legend: tuple[LegendItem, ...] = ()
    meta: tuple[tuple[str, str], ...] = ()

    def __post_init__(self):
        _num("Scene.width", self.width)
        _num("Scene.height", self.height)
        if self.width <= 0 or self.height <= 0:
            raise SceneError("场景宽高必须为正")
        if not isinstance(self.primitives, tuple):
            raise SceneError("primitives 必须是元组")
        if not isinstance(self.meta, tuple) or not all(
                isinstance(kv, tuple) and len(kv) == 2 and all(isinstance(x, str) for x in kv) for kv in self.meta):
            raise SceneError("meta 必须是 ((键, 值), ...) 字符串对")

    def meta_get(self, key: str, default: str | None = None) -> str | None:
        for k, v in self.meta:
            if k == key:
                return v
        return default

    def walk(self) -> Iterator[Prim]:
        """深度优先遍历全部图元（含 Group 本身和其子图元），顺序即绘制顺序。"""
        def rec(items: Iterable[Prim]):
            for p in items:
                yield p
                if isinstance(p, Group):
                    yield from rec(p.children)
        return rec(self.primitives)

    def leaves(self) -> Iterator[Prim]:
        return (p for p in self.walk() if not isinstance(p, Group))

    def find(self, pid: str) -> Prim | None:
        for p in self.walk():
            if p.id == pid:
                return p
        return None

    def texts(self) -> Iterator[Text]:
        return (p for p in self.walk() if isinstance(p, Text))

    def record_ids(self) -> tuple[str, ...]:
        """图上用到的全部记录编号（按首次出现的绘制顺序去重）。HTML 交付件“图下列出处”用。"""
        out: list[str] = []
        for p in self.walk():
            for rid in p.record_ids():
                if rid not in out:
                    out.append(rid)
        return tuple(out)


# ---------------------------------------------------------------------------
# 几何工具
# ---------------------------------------------------------------------------

def text_block(text: Text, metrics=None) -> Box:
    """文字块的外框（按保守字宽量）。行框高 = line_height × 字号，基线位于行框内 (L-size)/2 + 0.88em 处。"""
    from .measure import default_metrics

    m = metrics or default_metrics()
    widths = [m.width(line, text.size, weight=text.weight) for line in text.lines]
    w = max(widths)
    if text.anchor == "start":
        x0 = text.x
    elif text.anchor == "middle":
        x0 = text.x - w / 2
    else:
        x0 = text.x - w
    lh = text.line_height * text.size
    top = text.y - (lh - text.size) / 2 - ASCENT_EM * text.size
    return Box(x0, top, w, lh * len(text.lines))


def first_baseline(top: float, size: float, line_height: float) -> float:
    """行框顶 -> 第一行基线 y（与 text_block 互逆）。"""
    return top + (line_height * size - size) / 2 + ASCENT_EM * size


def bbox(p: Prim, metrics=None) -> Box:
    """图元外框（不含线宽）。"""
    if isinstance(p, (Rect, Ellipse, Diamond)):
        return p.box
    if isinstance(p, Text):
        return text_block(p, metrics)
    if isinstance(p, CONNECTORS):
        pts = p.points()
        xs, ys = [q[0] for q in pts], [q[1] for q in pts]
        return Box(min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))
    if isinstance(p, Group):
        boxes = [bbox(c, metrics) for c in p.children]
        if not boxes:
            raise SceneError(f"{p.id}：空组没有外框")
        out = boxes[0]
        for b in boxes[1:]:
            out = out.union(b)
        return out
    raise SceneError(f"不认识的图元 {p!r}")


def _fmt(v: float) -> str:
    s = f"{v:.2f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def translate(p: Prim, dx: float, dy: float) -> Prim:
    """平移图元（返回新图元）。Group 递归平移；Text 的 box 一并平移。"""
    if isinstance(p, Rect):
        return replace(p, x=p.x + dx, y=p.y + dy)
    if isinstance(p, (Ellipse, Diamond)):
        return replace(p, cx=p.cx + dx, cy=p.cy + dy)
    if isinstance(p, Line):
        return replace(p, x1=p.x1 + dx, y1=p.y1 + dy, x2=p.x2 + dx, y2=p.y2 + dy)
    if isinstance(p, Polyline):
        return replace(p, pts=tuple((x + dx, y + dy) for x, y in p.pts))
    if isinstance(p, Path):
        parts = []
        for cmd, a in p.commands():
            moved = [a[i] + (dx if i % 2 == 0 else dy) for i in range(len(a))]
            parts.append(cmd + ("" if not moved else " " + " ".join(_fmt(v) for v in moved)))
        return replace(p, d=" ".join(parts))
    if isinstance(p, Text):
        return replace(p, x=p.x + dx, y=p.y + dy, box=Box(p.box.x + dx, p.box.y + dy, p.box.w, p.box.h))
    if isinstance(p, Group):
        return replace(p, children=tuple(translate(c, dx, dy) for c in p.children))
    raise SceneError(f"不认识的图元 {p!r}")


def path_d(cmds: Iterable[tuple[str, Iterable[float]]]) -> str:
    """由命令序列生成规范的 d 字符串（固定数字格式，保证确定性）。"""
    parts = []
    for cmd, args in cmds:
        if cmd not in ("M", "L", "C", "Z"):
            raise SceneError(f"Path 只允许 M/L/C/Z，不允许 {cmd}")
        vals = list(args)
        parts.append(cmd + ("" if not vals else " " + " ".join(_fmt(v) for v in vals)))
    return " ".join(parts)


def connector_segments(p: Prim) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """连线拆成线段（曲线已拉平）。"""
    if isinstance(p, Line):
        return [((p.x1, p.y1), (p.x2, p.y2))]
    if isinstance(p, Polyline):
        pts = p.pts
        return [(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]
    if isinstance(p, Path):
        segs = []
        for sub in p.polylines():
            segs.extend((sub[i], sub[i + 1]) for i in range(len(sub) - 1))
        return segs
    return []
