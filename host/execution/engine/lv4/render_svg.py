"""场景 -> SVG 字符串（确定性：同样输入逐字节一致）。

- 不写时间戳、随机数；属性顺序固定；数字统一保留至多两位小数、去尾零；颜色统一大写 #RRGGBB。
- 每个图元带 data-ref（逗号分隔的记录编号）、class（lv-r-<角色> lv-s-<状态> lv-l-<层>）、data-status、data-role。
- 文字带来源属性：data-fill（字段引用，空格分隔）+ data-joiner，或 data-chrome（固定用语键）。
  checks.check_svg_text 据此在渲染产物上再逐字复核一次。
- 零外链：不引用外部字体、图片、脚本、样式；箭头用内联 marker。
- 元素 id 一律加视图前缀（<view_id>--<图元编号>），多张图内联进同一 HTML 也不冲突。
- 多行文字：各 <tspan> 之间不留任何空白（空白会被浏览器画成一个空格：居中、右对齐的行会偏，检索也搜不到折行的字）。
- 箭头 marker 一律 orient="auto"，起点箭头另建一个反向的 marker（不用 SVG2 的 auto-start-reverse，Word/WPS
  和旧渲染器不认）。先后箭头（semantic=time_order）画细线、空心箭头，与关系、流向的实线实心箭头分开
  （时间先后不是因果，也不是流程）。
"""
from __future__ import annotations

from html import escape

from . import __version__
from .scene import (Diamond, Ellipse, Group, Line, Path, Polyline, Prim, Rect, Scene, Text)


def fmt(v: float) -> str:
    """固定数字格式：四舍五入到两位小数，去掉尾零；-0 写成 0。"""
    s = f"{float(v):.2f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "", "-") else s


def _attr(name: str, value) -> str:
    return f' {name}="{escape(str(value), quote=True)}"'


def _css_token(s: str) -> str:
    return "".join(c if c.isalnum() or c == "-" else "-" for c in s)


class _Renderer:
    def __init__(self, scene: Scene, style):
        self.scene = scene
        self.style = style
        self.vid = scene.view_id
        self.markers: dict[tuple[str, str], str] = {}  # (颜色, 样式) -> marker id；样式 end/start/open-end/open-start

    def pid(self, p: Prim) -> str:
        return f"{self.vid}--{p.id}"

    def common(self, p: Prim) -> str:
        cls = f"lv-r-{_css_token(p.role)} lv-s-{p.status or 'none'} lv-l-{p.layer}"
        out = _attr("id", self.pid(p)) + _attr("class", cls) + _attr("data-ref", ",".join(p.record_ids()))
        out += _attr("data-status", p.status or "") + _attr("data-role", p.role)
        for k, v in p.data:
            out += _attr(f"data-{k}", v)
        return out

    def stroke_attrs(self, p: Prim, base_width: float) -> str:
        width = base_width
        if getattr(p, "emphasis", False):
            width *= self.style.stroke("emphasis_factor")
        out = ""
        if p.status:
            st = self.style.status(p.status)
            width *= st.width_factor
            dash = st.svg_dash()
            if dash:
                out += _attr("stroke-dasharray", dash) + _attr("stroke-linecap", st.linecap)
        return _attr("stroke-width", fmt(width)) + out

    def shape_fill(self, p: Prim) -> str:
        paint = self.style.role(p.role)
        if p.status and self.style.status(p.status).fill == "hollow":
            return self.style.color("paper")
        mode = getattr(p, "fill", "role")
        if mode == "none":
            return "none"
        if mode == "paper":
            return self.style.color("paper")
        return paint.fill

    def base_width(self, p: Prim) -> float:
        if p.layer == "background" or getattr(p, "semantic", None) == "time_order":
            return self.style.stroke("thin")
        return self.style.stroke("default")

    def marker(self, color: str, kind: str) -> str:
        key = (color, kind)
        if key not in self.markers:
            prefix = {"end": "ah", "start": "ahs", "open-end": "aho", "open-start": "ahos"}[kind]
            self.markers[key] = f"{self.vid}--{prefix}-{color.lstrip('#')}"
        return self.markers[key]

    # 各图元 -------------------------------------------------------------
    def emit(self, p: Prim, depth: int) -> list[str]:
        ind = "  " * depth
        if isinstance(p, Group):
            lines = [f"{ind}<g{self.common(p)}>"]
            for c in p.children:
                lines.extend(self.emit(c, depth + 1))
            lines.append(f"{ind}</g>")
            return lines
        if isinstance(p, Rect):
            paint = self.style.role(p.role)
            return [f"{ind}<rect{self.common(p)}{_attr('x', fmt(p.x))}{_attr('y', fmt(p.y))}"
                    f"{_attr('width', fmt(p.w))}{_attr('height', fmt(p.h))}{_attr('rx', fmt(p.rx))}"
                    f"{_attr('fill', self.shape_fill(p))}{_attr('stroke', paint.stroke)}"
                    f"{self.stroke_attrs(p, self.base_width(p))}/>"]
        if isinstance(p, Ellipse):
            paint = self.style.role(p.role)
            return [f"{ind}<ellipse{self.common(p)}{_attr('cx', fmt(p.cx))}{_attr('cy', fmt(p.cy))}"
                    f"{_attr('rx', fmt(p.rx))}{_attr('ry', fmt(p.ry))}{_attr('fill', self.shape_fill(p))}"
                    f"{_attr('stroke', paint.stroke)}{self.stroke_attrs(p, self.base_width(p))}/>"]
        if isinstance(p, Diamond):
            paint = self.style.role(p.role)
            pts = " ".join(f"{fmt(x)},{fmt(y)}" for x, y in p.points())
            return [f"{ind}<polygon{self.common(p)}{_attr('points', pts)}{_attr('fill', self.shape_fill(p))}"
                    f"{_attr('stroke', paint.stroke)}{self.stroke_attrs(p, self.base_width(p))}/>"]
        if isinstance(p, (Line, Polyline, Path)):
            return [ind + self.connector(p)]
        if isinstance(p, Text):
            return self.text(p, ind)
        raise TypeError(f"不认识的图元 {p!r}")

    def connector(self, p: Prim) -> str:
        paint = self.style.role(p.role)
        extra = ""
        if p.semantic:
            extra += _attr("data-semantic", p.semantic)
        if p.src:
            extra += _attr("data-src", f"{self.vid}--{p.src}")
        if p.dst:
            extra += _attr("data-dst", f"{self.vid}--{p.dst}")
        markers = ""
        open_ = "open-" if p.semantic == "time_order" else ""
        if p.arrow_start:
            markers += _attr("marker-start", f"url(#{self.marker(paint.stroke, open_ + 'start')})")
        if p.arrow_end:
            markers += _attr("marker-end", f"url(#{self.marker(paint.stroke, open_ + 'end')})")
        base = self.base_width(p)
        if isinstance(p, Line):
            geo = (_attr("x1", fmt(p.x1)) + _attr("y1", fmt(p.y1)) + _attr("x2", fmt(p.x2)) + _attr("y2", fmt(p.y2)))
            tag, fill = "line", ""
        elif isinstance(p, Polyline):
            geo = _attr("points", " ".join(f"{fmt(x)},{fmt(y)}" for x, y in p.pts))
            tag, fill = "polyline", _attr("fill", "none")
        else:
            geo = _attr("d", p.d)
            tag = "path"
            if p.filled:
                fill = _attr("fill", paint.fill) + _attr("fill-opacity", fmt(self.style.ribbon_opacity))
                base = self.style.stroke("thin")
            else:
                fill = _attr("fill", "none")
        return (f"<{tag}{self.common(p)}{extra}{geo}{fill}{_attr('stroke', paint.stroke)}"
                f"{self.stroke_attrs(p, base)}{markers}/>")

    def text(self, t: Text, ind: str) -> list[str]:
        paint = self.style.role(t.role)
        if t.refs:
            src = _attr("data-fill", " ".join(t.refs))
        elif t.chrome_key is not None:
            src = _attr("data-chrome", t.chrome_key)
        else:
            src = _attr("data-derived", t.derived_key)
        if t.joiner:
            src += _attr("data-joiner", t.joiner)
        fam = _attr("font-family", self.style.font_stack("serif")) if t.family == "serif" else ""
        head = (f"{ind}<text{self.common(t)}{src}{_attr('x', fmt(t.x))}{_attr('y', fmt(t.y))}"
                f"{_attr('font-size', fmt(t.size))}{_attr('font-weight', t.weight)}"
                f"{_attr('text-anchor', t.anchor)}{_attr('fill', paint.text)}{fam}>")
        step = t.line_height * t.size
        spans = "".join(f"<tspan{_attr('x', fmt(t.x))}{_attr('y', fmt(t.y + i * step))}>"
                        f"{escape(line, quote=False)}</tspan>" for i, line in enumerate(t.lines))
        return [f"{head}{spans}</text>"]   # tspan 之间不留空白：空白会被画成空格


def render(scene: Scene, style) -> str:
    """场景 -> SVG 文本。"""
    r = _Renderer(scene, style)
    body: list[str] = []
    for p in scene.primitives:
        body.extend(r.emit(p, 1))
    title = next((t for t in scene.texts() if t.role == "title"), None)
    w, h = fmt(scene.width), fmt(scene.height)
    head = (f'<svg xmlns="http://www.w3.org/2000/svg"{_attr("width", w)}{_attr("height", h)}'
            f'{_attr("viewBox", f"0 0 {w} {h}")}{_attr("role", "img")}')
    if title is not None:
        head += _attr("aria-labelledby", f"{r.vid}--svgtitle")
    aud = scene.meta_get("audience")
    aud_attr = _attr("data-audience", aud) if aud else ""
    head += (_attr("font-family", style.font_stack("sans")) + _attr("data-view", scene.view_id)
             + _attr("data-type", scene.type) + aud_attr + _attr("data-engine", f"lv4/{__version__}") + ">")
    out = [head]
    if title is not None:
        out.append(f'  <title{_attr("id", f"{r.vid}--svgtitle")}>{escape(title.content, quote=False)}</title>')
    if r.markers:
        al, aw = style.arrow("length"), style.arrow("width")
        out.append("  <defs>")
        shapes = {
            "end": ("9", '<path d="M 0 0 L 10 5 L 0 10 Z"{fill}/>'),
            "start": ("1", '<path d="M 10 0 L 0 5 L 10 10 Z"{fill}/>'),
            "open-end": ("9", '<path d="M 1 1 L 9.5 5 L 1 9"{stroke}/>'),
            "open-start": ("1", '<path d="M 9 1 L 0.5 5 L 9 9"{stroke}/>'),
        }
        for color, kind in sorted(r.markers):
            ref_x, tip = shapes[kind]
            tip = tip.format(fill=_attr("fill", color),
                             stroke=_attr("fill", "none") + _attr("stroke", color) + ' stroke-width="1.6"'
                             + ' stroke-linejoin="round" stroke-linecap="round"')
            out.append(f'    <marker{_attr("id", r.markers[(color, kind)])} viewBox="0 0 10 10"{_attr("refX", ref_x)}'
                       f' refY="5"{_attr("markerWidth", fmt(al))}{_attr("markerHeight", fmt(aw))}'
                       f' markerUnits="userSpaceOnUse" orient="auto">{tip}</marker>')
        out.append("  </defs>")
    out.append(f'  <rect{_attr("id", f"{r.vid}--bg")} class="lv-bg" data-ref="" x="0" y="0"'
               f'{_attr("width", w)}{_attr("height", h)}{_attr("fill", style.color("paper"))}/>')
    out.extend(body)
    out.append("</svg>")
    return "\n".join(out) + "\n"
