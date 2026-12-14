"""HTML 产物检查：render_html 的交付件（法官版、客户版）和律师作战板都要先过这里才交出去；
也可单独用于“美化”前后的复核。

scan_external(markup)
    零外链。按解析树查：<link>、<base>、<iframe>/<frame>/<object>/<embed>、<img>/<picture>/<source>/<video>/<audio>/<track>、
    SVG 的 <image>/<feImage>、<script src>、<meta http-equiv=refresh>、表单 action；href/src/srcset/xlink:href/poster 等
    指向页外的属性；CSS（<style> 与 style 属性）里的 @import、@font-face、image-set()、指向页外的 url()；内联脚本里的联网接口。
    同文档锚点（#xxx、url(#xxx)）允许；SVG 的 xmlns 命名空间声明不算外链；data: 也不允许（交付件不内嵌任何资源，
    内嵌图片可能带着不受核验的文字）。
scan_script_safety(html)
    作战板的内联脚本：不得用 innerHTML/outerHTML/insertAdjacentHTML/document.write 拼 HTML，不得 eval，不得联网、不得存储；
    不得写 on* 事件属性和 javascript: 链接。
check_html_text(html, facts, style=None)
    页面上每一处文字（含隐藏的出处面板、SVG 文字、<title>、CSS content 生成的页眉页脚）都必须来自事实表或固定用语表，
    并逐字一致：
      data-fill="引用 引用…"（+ data-joiner）  事实表字段引用，与 fill.compose 同一规则
      data-chrome="分组.名称"                  固定用语表
      data-meta="matter_label|case_id|version.label|version.as_of"  事实表顶层字段
    另查：不得有 title/alt/aria-label 等属性文字；不得用 <ol>/<q>（生成序号、引号）；CSS 不得截断（text-overflow、line-clamp）；
    字号不低于风格下限、行高不低于 1.5；字体只能是风格令牌里的系统字体栈；页面语言 zh-CN。
visible_text(html, include_hidden=False, include_generated=True) / visible_text_hash(...) / compare_visible_text(a, b)
    美化前后可见文字比对（哈希不计空白：改缩进换行不算改字）。比核心层 checks.html_visible_text 多两样：
    CSS content 生成的文字（页眉页脚里的“审阅稿”等）和可选的隐藏面板。
check_deliverable_html(html, facts, style) / check_board_html(html, facts, style)
    两类页面的全套检查，返回 Finding 列表。
"""
from __future__ import annotations

import base64
import hashlib
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Callable, Iterator, Mapping

from .checks import Finding, check_derived_key_bounds, fact_date_bounds
from .errors import LV4Error, ProvenanceError
from .fill import chrome_table, compose, derived_text
from .model import Facts, parse_ref

# ---------------------------------------------------------------------------
# 解析树
# ---------------------------------------------------------------------------

VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())


@dataclass(eq=False)
class Node:
    tag: str
    attrs: dict[str, str | None]
    parent: "Node | None"
    line: int
    children: list["Node | str"] = field(default_factory=list)

    def get(self, key: str, default: str | None = None) -> str | None:
        """属性值；没有该属性或属性没写值（如 hidden）时返回 default。判断有无请用 has()。"""
        v = self.attrs.get(key)
        return default if v is None else v

    def has(self, key: str) -> bool:
        return key in self.attrs

    def ancestors(self) -> Iterator["Node"]:
        n = self.parent
        while n is not None:
            yield n
            n = n.parent

    def iter(self) -> Iterator["Node"]:
        """深度优先遍历本节点及全部后代元素（不含文字）。"""
        yield self
        for c in self.children:
            if isinstance(c, Node):
                yield from c.iter()

    def texts(self) -> Iterator[tuple[str, "Node"]]:
        """全部后代文字节点：(文字, 所在元素)。"""
        for c in self.children:
            if isinstance(c, Node):
                yield from c.texts()
            else:
                yield c, self

    def in_tag(self, *tags: str) -> bool:
        return self.tag in tags or any(a.tag in tags for a in self.ancestors())

    def where(self) -> str:
        ident = self.get("id")
        return f"<{self.tag}{' id=' + ident if ident else ''}>（第 {self.line} 行）"


class _Builder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#document", {}, None, 0)
        self.cur = self.root
        self.problems: list[str] = []
        self.comments: list[str] = []

    def _attrs(self, tag: str, attrs) -> dict[str, str | None]:
        out: dict[str, str | None] = {}
        for k, v in attrs:
            if k in out:
                self.problems.append(f"<{tag}> 的属性 {k} 重复（第 {self.getpos()[0]} 行）")
                continue
            out[k] = v
        return out

    def handle_starttag(self, tag, attrs):
        node = Node(tag, self._attrs(tag, attrs), self.cur, self.getpos()[0])
        self.cur.children.append(node)
        if tag not in VOID:
            self.cur = node

    def handle_startendtag(self, tag, attrs):
        self.cur.children.append(Node(tag, self._attrs(tag, attrs), self.cur, self.getpos()[0]))

    def handle_endtag(self, tag):
        n = self.cur
        while n is not self.root and n.tag != tag:
            n = n.parent
        if n is self.root:
            if tag not in VOID:
                self.problems.append(f"多余的结束标签 </{tag}>（第 {self.getpos()[0]} 行）")
            return
        self.cur = n.parent

    def handle_data(self, data):
        if data:
            self.cur.children.append(data)

    def handle_comment(self, data):
        self.comments.append(data)


def parse_html(markup: str) -> tuple[Node, list[str]]:
    """解析成简单的元素树（不做 HTML5 的自动补全）。返回 (根, 结构问题)。"""
    b = _Builder()
    b.feed(markup)
    b.close()
    if b.cur is not b.root:
        b.problems.append(f"元素 <{b.cur.tag}> 没有闭合（第 {b.cur.line} 行起）")
    return b.root, b.problems


# ---------------------------------------------------------------------------
# CSS 小工具
# ---------------------------------------------------------------------------

_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_CSS_STRING = re.compile(r'"((?:\\.|[^"\\])*)"|\'((?:\\.|[^\'\\])*)\'', re.S)
_CSS_ESCAPE = re.compile(r"\\([0-9A-Fa-f]{1,6})[ \t\n\r\f]?|\\(.)", re.S)
_GENERIC_FAMILIES = {"sans-serif", "serif", "monospace", "system-ui", "cursive", "fantasy"}


def _strip_css_comments(css: str) -> str:
    """去掉 CSS 注释（字符串里的 /* 不当注释）。"""
    out, pos = [], 0
    while pos < len(css):
        m_str = _CSS_STRING.search(css, pos)
        m_com = _CSS_COMMENT.search(css, pos)
        if m_com and (not m_str or m_com.start() < m_str.start()):
            out.append(css[pos:m_com.start()])
            out.append(" ")
            pos = m_com.end()
        elif m_str:
            out.append(css[pos:m_str.end()])
            pos = m_str.end()
        else:
            out.append(css[pos:])
            break
    return "".join(out)


def css_unescape(s: str) -> str:
    def rep(m: re.Match) -> str:
        if m.group(1):
            cp = int(m.group(1), 16)
            return chr(cp) if 0 < cp <= 0x10FFFF and not 0xD800 <= cp <= 0xDFFF else "\ufffd"
        ch = m.group(2)
        return "" if ch in "\r\n\f" else ch
    return _CSS_ESCAPE.sub(rep, s)


def css_string(s: str) -> str:
    """把一段文字写成 CSS 字符串字面量（双引号）。< 和 > 写成转义，避免提前闭合 <style>。"""
    out = []
    for ch in s:
        if ch in '"\\<>' or ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append("\\%X " % ord(ch))
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _declarations(css: str, prop: str) -> list[str]:
    """取出某个属性的全部声明值（不分选择器；字符串里的 ; } 不算结束）。"""
    css = _strip_css_comments(css)
    out = []
    rx = re.compile(r"(?<![-\w])" + re.escape(prop) + r"\s*:", re.I)
    pos = 0
    while True:
        m = rx.search(css, pos)
        if not m:
            break
        i = m.end()
        buf = []
        while i < len(css):
            ch = css[i]
            if ch in "\"'":
                sm = _CSS_STRING.match(css, i)
                if sm:
                    buf.append(sm.group(0))
                    i = sm.end()
                    continue
            if ch in ";}":
                break
            buf.append(ch)
            i += 1
        out.append("".join(buf).strip())
        pos = i
    return out


def css_content_parts(css: str) -> list[tuple[str, str]]:
    """CSS content 声明里的各个成分：("string", 文字) / ("counter", 名) / ("other", 原文)。"""
    parts: list[tuple[str, str]] = []
    for value in _declarations(css, "content"):
        pos = 0
        while pos < len(value):
            ch = value[pos]
            if ch.isspace():
                pos += 1
                continue
            sm = _CSS_STRING.match(value, pos)
            if sm:
                raw = sm.group(1) if sm.group(1) is not None else sm.group(2)
                parts.append(("string", css_unescape(raw)))
                pos = sm.end()
                continue
            cm = re.match(r"counter\(\s*([A-Za-z_-]+)\s*\)", value[pos:])
            if cm:
                parts.append(("counter", cm.group(1)))
                pos += cm.end()
                continue
            om = re.match(r"[^\s\"']+", value[pos:])
            token = om.group(0) if om else value[pos]
            parts.append(("other", token))
            pos += len(token)
    return parts


def css_generated_strings(css: str) -> list[str]:
    """CSS content 生成的文字（按出现顺序）。"""
    return [v for k, v in css_content_parts(css) if k == "string"]


def _font_families(value: str) -> list[str]:
    names, buf, quote = [], [], None
    for ch in value:
        if quote:
            if ch == quote:
                quote = None
            else:
                buf.append(ch)
        elif ch in "\"'":
            quote = ch
        elif ch == ",":
            names.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    names.append("".join(buf).strip())
    return [n for n in names if n]


# ---------------------------------------------------------------------------
# 零外链
# ---------------------------------------------------------------------------

RESOURCE_TAGS = {
    "link": "<link> 外链", "base": "<base>", "iframe": "<iframe>", "frame": "<frame>", "frameset": "<frameset>",
    "object": "<object>", "embed": "<embed>", "applet": "<applet>", "portal": "<portal>",
    "fencedframe": "<fencedframe>", "img": "<img> 图片", "image": "SVG <image> 图片", "feimage": "SVG <feImage>",
    "picture": "<picture>", "source": "<source>", "video": "<video>", "audio": "<audio>", "track": "<track>",
}
URL_ATTRS = ("href", "src", "srcset", "imagesrcset", "xlink:href", "action", "formaction", "poster", "background",
             "cite", "longdesc", "manifest", "ping", "codebase", "archive", "usemap", "icon", "lowsrc", "dynsrc",
             "profile", "srcdoc")
_URL_FN = re.compile(r"url\(\s*(?:\"((?:\\.|[^\"\\])*)\"|'((?:\\.|[^'\\])*)'|([^)]*?))\s*\)", re.I | re.S)
_FRAGMENT = re.compile(r"^#[^\s\"'()<>#]+$")
_NET_JS = [
    (re.compile(r"\bfetch\s*\("), "fetch()"),
    (re.compile(r"\bXMLHttpRequest\b"), "XMLHttpRequest"),
    (re.compile(r"\bWebSocket\b"), "WebSocket"),
    (re.compile(r"\bEventSource\b"), "EventSource"),
    (re.compile(r"\bsendBeacon\b"), "navigator.sendBeacon"),
    (re.compile(r"\bimport\s*\("), "动态 import()"),
    (re.compile(r"^\s*import\b|[;{}]\s*import\s+[\w{*]", re.M), "import 语句"),
    (re.compile(r"\bimportScripts\b"), "importScripts"),
    (re.compile(r"\b(?:Shared)?Worker\s*\("), "Worker"),
    (re.compile(r"\bserviceWorker\b"), "serviceWorker"),
    (re.compile(r"\bwindow\.open\s*\("), "window.open"),
    (re.compile(r"\blocation\s*\.\s*(?:href|assign|replace)\b|\blocation\s*="), "页面跳转"),
    (re.compile(r"https?://|//[A-Za-z0-9][\w.-]*\.[A-Za-z]{2,}"), "脚本里的网址"),
]


def _url_problems(value: str, where: str) -> list[str]:
    out = []
    for m in _URL_FN.finditer(value):
        target = next(g for g in m.groups() if g is not None).strip()
        if not _FRAGMENT.match(target):
            out.append(f"{where}：url({target[:60]}) 指向页外资源（只允许同文档 #锚点）")
    return out


def _css_external_problems(css: str, where: str, *, urls: bool = True) -> list[str]:
    s = _strip_css_comments(css)
    out = _url_problems(s, where) if urls else []
    for rx, what in ((r"@import\b", "CSS @import"), (r"@font-face\b", "CSS @font-face（字体只许写系统字体栈）"),
                     (r"(?:-webkit-)?image-set\s*\(", "CSS image-set()")):
        if re.search(rx, s, re.I):
            out.append(f"{where}：{what}")
    return out


def _f(code: str, message: str, severity: str = "error") -> Finding:
    return Finding(code, severity, message)


def scan_external(markup: str) -> list[Finding]:
    """零外链扫描（见模块说明）。返回 Finding 列表，空表示通过。"""
    root, problems = parse_html(markup)
    out = [_f("output.structure", p, "warn") for p in problems]
    for n in root.iter():
        if n is root:
            continue
        if n.tag in RESOURCE_TAGS:
            out.append(_f("output.external", f"{n.where()}：交付件不得含 {RESOURCE_TAGS[n.tag]}"))
        if n.tag == "script" and n.has("src"):
            out.append(_f("output.external", f"{n.where()}：<script src> 外部脚本"))
        if n.tag == "meta" and (n.get("http-equiv") or "").lower() == "refresh":
            out.append(_f("output.external", f"{n.where()}：<meta http-equiv=refresh> 跳转"))
        for k, v in n.attrs.items():
            if k in URL_ATTRS:
                val = (v or "").strip()
                if k in ("href", "xlink:href") and _FRAGMENT.match(val):
                    continue
                out.append(_f("output.external", f"{n.where()}：{k}={val[:60]!r} 指向页外资源（只允许同文档 #锚点）"))
            elif v and "url(" in v.lower():
                out.extend(_f("output.external", p) for p in _url_problems(v, f"{n.where()} 的 {k}"))
        style_attr = n.get("style")
        if style_attr:  # style 属性里的 url() 已在上面按属性查过，这里只查 @import 等
            out.extend(_f("output.external", p)
                       for p in _css_external_problems(style_attr, f"{n.where()} 的 style", urls=False))
        if n.tag == "style":
            css = "".join(c for c in n.children if isinstance(c, str))
            out.extend(_f("output.external", p) for p in _css_external_problems(css, n.where()))
        if n.tag == "script" and not n.has("src"):
            js = "".join(c for c in n.children if isinstance(c, str))
            for rx, what in _NET_JS:
                if rx.search(js):
                    out.append(_f("output.external", f"{n.where()}：脚本里有联网或跳转接口 {what}"))
    return out


# ---------------------------------------------------------------------------
# 脚本
# ---------------------------------------------------------------------------

_UNSAFE_JS = [
    (re.compile(r"\binnerHTML\b"), "innerHTML"),
    (re.compile(r"\bouterHTML\b"), "outerHTML"),
    (re.compile(r"\binsertAdjacentHTML\b"), "insertAdjacentHTML"),
    (re.compile(r"\bdocument\s*\.\s*write(?:ln)?\b"), "document.write"),
    (re.compile(r"\bcreateContextualFragment\b"), "createContextualFragment"),
    (re.compile(r"\bDOMParser\b"), "DOMParser"),
    (re.compile(r"\bsrcdoc\b"), "srcdoc"),
    (re.compile(r"\beval\s*\("), "eval"),
    (re.compile(r"\bnew\s+Function\b|\bFunction\s*\("), "Function 构造"),
    (re.compile(r"\bset(?:Timeout|Interval)\s*\(\s*['\"`]"), "字符串形式的定时器"),
    (re.compile(r"\b(?:local|session)Storage\b|\bindexedDB\b|\bdocument\s*\.\s*cookie\b"), "存储接口"),
    (re.compile(r"createElement\s*\(\s*['\"](?:script|iframe|img|link|object|embed)['\"]"), "动态创建外链元素"),
    (re.compile(r"\bpostMessage\b"), "postMessage"),
]


def scan_script_safety(html: str) -> list[Finding]:
    """作战板脚本安全：只许用 hidden/classList/textContent 一类操作已有元素，不拼 HTML、不 eval、不联网、不存储。"""
    root, _ = parse_html(html)
    out = []
    for n in root.iter():
        for k, v in n.attrs.items():
            if k.startswith("on"):
                out.append(_f("output.script", f"{n.where()}：事件处理属性 {k}=（只许 addEventListener）"))
            if v and re.search(r"^\s*javascript:", v, re.I):
                out.append(_f("output.script", f"{n.where()}：javascript: 链接"))
        if n.tag == "script":
            js = "".join(c for c in n.children if isinstance(c, str))
            for rx, what in _UNSAFE_JS:
                if rx.search(js):
                    out.append(_f("output.script_unsafe", f"{n.where()}：脚本用了 {what}（案件文字只能在静态 HTML 里，"
                                                          "脚本不得拼接 HTML 字符串）"))
    return out


def check_zero_script(html: str) -> list[Finding]:
    """法官版、客户版零脚本：没有 <script>（任何 type）、没有 on* 属性、没有 javascript: 链接。"""
    root, _ = parse_html(html)
    out = []
    for n in root.iter():
        if n.tag == "script":
            out.append(_f("output.script", f"{n.where()}：交付件不得含 <script>"))
        for k, v in n.attrs.items():
            if k.startswith("on"):
                out.append(_f("output.script", f"{n.where()}：交付件不得含事件处理属性 {k}="))
            if v and re.search(r"^\s*javascript:", v, re.I):
                out.append(_f("output.script", f"{n.where()}：交付件不得含 javascript: 链接"))
    return out


# ---------------------------------------------------------------------------
# 文字来源
# ---------------------------------------------------------------------------

SRC_ATTRS = ("data-fill", "data-chrome", "data-meta", "data-derived")
META_FIELDS: Mapping[str, Callable[[Facts], str]] = {
    "matter_label": lambda f: f.matter_label,
    "case_id": lambda f: f.case_id,
    "version.label": lambda f: f.version_label,
    "version.as_of": lambda f: f.version["as_of"],
}
TEXT_ATTRS = ("title", "alt", "placeholder", "aria-label", "aria-description", "aria-roledescription",
              "aria-valuetext", "label")
NON_TEXT = ("script", "style", "template")
_WS = re.compile(r"\s+")


def _norm(s: str) -> str:
    return _WS.sub(" ", s).strip()


def meta_text(facts: Facts, key: str) -> str:
    fn = META_FIELDS.get(key)
    if fn is None:
        raise ProvenanceError(f"data-meta={key!r} 不是事实表顶层字段（只允许 {', '.join(META_FIELDS)}）")
    v = fn(facts)
    if not isinstance(v, str) or not v.strip():
        raise ProvenanceError(f"事实表顶层字段 {key} 为空")
    return v


def expected_text(node: Node, facts: Facts) -> str:
    """元素上的来源属性 -> 应有的文字。来源写法不对抛 LV4Error。"""
    present = [a for a in SRC_ATTRS if node.has(a)]
    if len(present) != 1:
        raise ProvenanceError(f"来源属性必须正好一个（现为 {present or '无'}）")
    joiner = node.get("data-joiner")
    if present[0] == "data-fill":
        refs = tuple((node.get("data-fill") or "").split())
        if not refs:
            raise ProvenanceError("data-fill 为空")
        return compose(facts, refs, joiner)
    if joiner is not None:
        raise ProvenanceError("data-joiner 只能和 data-fill 一起用")
    if present[0] == "data-chrome":
        return compose(facts, (), None, node.get("data-chrome") or "")
    if present[0] == "data-derived":
        if not (node.tag == "text" and node.in_tag("svg")):
            raise ProvenanceError("data-derived 只允许用于图内时间轴刻度（SVG <text>），不得用于 HTML 正文或其他元素")
        return derived_text(node.get("data-derived") or "")
    return meta_text(facts, node.get("data-meta") or "")


def _actual_text(node: Node) -> str:
    """元素显示的文字（完整收集所有后代文本节点，含 SVG <text> 中 <tspan> 之外的任何裸文字，防止夹带绕过）。"""
    return "".join(t for t, _ in node.texts())


def _source_owner(el: Node) -> Node | None:
    for n in (el, *el.ancestors()):
        if any(n.has(a) for a in SRC_ATTRS):
            return n
    return None


def _svg_title_expected(title_el: Node) -> str | None:
    svg = next((a for a in title_el.ancestors() if a.tag == "svg"), None)
    if svg is None:
        return None
    for n in svg.iter():
        if n.tag == "text" and n.get("data-role") == "title":
            return _actual_text(n)
    return None


def _allowed_generated(facts: Facts) -> set[str]:
    allowed = {v for v in chrome_table().values()}
    for key in META_FIELDS:
        try:
            allowed.add(meta_text(facts, key))
        except LV4Error:
            pass
    allowed.add("")
    return allowed


# 交付件的 CSS 由代码按固定模板生成，字符串外从不出现反斜杠转义；不许按来源、状态属性选元素改样式
# （红队：经风格令牌往 CSS 里注入 c\6f ntent、[data-chrome='status.statement']{display:none}、list-style 字符串，
# 在法官版顶部印出“已全额履行（法院已认定）”、藏掉标注、把虚线改实线，检查全过）
_CSS_SOURCE_SELECTOR = re.compile(r"\[\s*data-(?:status|chrome|fill|meta|derived|joiner|role|rec)\b", re.I)


def _outside_strings(css: str) -> str:
    """去掉注释和字符串字面量，只留 CSS 的“代码”部分。"""
    return _CSS_STRING.sub('""', _strip_css_comments(css))


def _css_lint(css: str, where: str, facts: Facts, style, allowed: set[str]) -> list[Finding]:
    out: list[Finding] = []
    code = _outside_strings(css)
    if "\\" in code:
        out.append(_f("html.css_escape", f"{where}：CSS 在字符串以外用了反斜杠转义（属性名、选择器可借转义躲过检查，一律不许）"))
    if re.search(r"!\s*important", code, re.I):
        out.append(_f("html.css_important", f"{where}：CSS 不许用 !important（不许借优先级改掉文字、标注和线型）"))
    if _CSS_SOURCE_SELECTOR.search(code):
        out.append(_f("html.css_selector", f"{where}：CSS 不许按 data-status / data-chrome / data-fill 等来源、状态属性选元素"
                                           "（会被用来藏标注、改线型）"))
    for prop in ("list-style", "list-style-type"):
        for v in _declarations(css, prop):
            if _CSS_STRING.search(v) or re.search(r"\b(?:counter|counters|symbols|attr)\s*\(", v, re.I) \
                    or (prop == "list-style-type" and v.strip().lower() != "none"):
                out.append(_f("html.generated_text", f"{where}：{prop}: {v[:40]} 会生成没有来源的文字（只许 none）"))
    for kind, val in css_content_parts(css):
        if kind == "string":
            if val not in allowed:
                out.append(_f("html.css_text_unsourced",
                              f"{where}：CSS content 生成的文字“{val}”不在固定用语表里，也不是事实表顶层字段"))
        elif kind == "counter":
            if val not in ("page", "pages"):
                out.append(_f("html.css_text_unsourced", f"{where}：CSS counter({val}) 会生成编号文字（只许页码）"))
        elif val.lower() not in ("none", "normal"):
            out.append(_f("html.css_text_unsourced", f"{where}：CSS content 里的 {val} 无法核对来源（attr()/引号/var() 一律不许）"))
    s = _strip_css_comments(css)
    if re.search(r"text-overflow\s*:\s*(?!clip\b)", s, re.I):
        out.append(_f("html.truncation", f"{where}：text-overflow 会截断文字"))
    if re.search(r"line-clamp\s*:", s, re.I):
        out.append(_f("html.truncation", f"{where}：line-clamp 会截断文字"))
    if re.search(r"(?<![-\w])font\s*:", s, re.I):
        out.append(_f("html.font_shorthand", f"{where}：不许用 font 简写（字号、字体须可核）"))
    if style is not None:
        for v in _declarations(css, "font-size"):
            m = re.fullmatch(r"([\d.]+)\s*(px|pt)\s*(?:!important)?", v.strip(), re.I)
            if m:
                px = float(m.group(1)) * (4 / 3 if m.group(2).lower() == "pt" else 1)
                if px < style.min_size - 1e-6:
                    out.append(_f("html.min_size", f"{where}：font-size {v} 低于下限 {style.min_size:g}px"))
        for v in _declarations(css, "line-height"):
            m = re.fullmatch(r"([\d.]+)\s*(?:!important)?", v.strip())
            if m and float(m.group(1)) < 1.5 - 1e-9:
                out.append(_f("html.line_height", f"{where}：line-height {v} 低于 1.5"))
        fams = set(style.font_list("sans")) | set(style.font_list("serif")) | _GENERIC_FAMILIES
        for v in _declarations(css, "font-family"):
            for name in _font_families(v):
                if name not in fams and name.lower() not in ("inherit", "initial", "unset"):
                    out.append(_f("html.font", f"{where}：字体 {name!r} 不在风格令牌的系统字体栈里"))
    return out


def check_html_text(html: str, facts: Facts, style=None) -> list[Finding]:
    """页面上每一处文字都要有来源属性且逐字一致；外加属性文字、CSS 生成文字、截断、字号、字体、语言等检查。"""
    root, problems = parse_html(html)
    out: list[Finding] = [_f("html.structure", p) for p in problems]
    allowed = _allowed_generated(facts)

    html_el = next((n for n in root.iter() if n.tag == "html"), None)
    if html_el is None or html_el.get("lang") != "zh-CN":
        out.append(_f("html.lang", "页面语言必须是 <html lang=\"zh-CN\">"))
    gap_mode = html_el.get("data-gap-mode") if html_el is not None else None
    audience = html_el.get("data-audience") if html_el is not None else None
    external = audience in ("judge", "client")
    source_ids = {s["doc_id"] for s in facts.sources()}

    svg_date_cache: dict[int, tuple] = {}
    for n in root.iter():
        if n is root:
            continue
        if external:
            for attr_name in ("data-ref", "data-rec"):
                raw_rids = n.get(attr_name) or ""
                for rid in raw_rids.split(","):
                    rid = rid.strip()
                    if rid and rid in facts and facts.is_privacy_restricted(rid):
                        out.append(_f("html.privacy_leak",
                                      f"{n.where()}：对外版（{audience}）不得包含隐私限制记录 {rid}"))
            doc_id = n.get("data-doc")
            if doc_id and doc_id in source_ids and facts.is_confidential_source(doc_id):
                out.append(_f("html.confidential_leak",
                              f"{n.where()}：对外版（{audience}）出处列表不得列出法院调取保密文书 {doc_id}"))
            if n.tag == "svg" and n.get("data-type") in ("waterfall", "sankey"):
                for ch_el in n.iter():
                    for rid in (ch_el.get("data-ref") or "").split(","):
                        rid = rid.strip()
                        if rid and rid in facts and facts.is_confidential(rid):
                            out.append(_f("html.confidential_leak",
                                          f"{n.where()}：对外版（{audience}）{n.get('data-type')} 图不得包含保密记录 {rid}"))
        # 有来源属性的元素：逐字核
        if any(n.has(a) for a in SRC_ATTRS):
            if any(any(d.has(a) for a in SRC_ATTRS) for d in n.iter() if d is not n):
                out.append(_f("html.nested_source", f"{n.where()}：来源元素里又套了来源元素"))
                continue
            try:
                expected = expected_text(n, facts)
            except LV4Error as exc:
                out.append(_f("html.bad_source", f"{n.where()}：{exc.message}"))
                continue
            actual = _actual_text(n)
            if _norm(actual) != _norm(expected):
                out.append(_f("html.text_mismatch", f"{n.where()}：显示“{_norm(actual)}”，来源是“{_norm(expected)}”"))
            if n.has("data-fill"):
                in_svg = n.in_tag("svg")
                in_cap = n.in_tag("figcaption")
                for ref_str in (n.get("data-fill") or "").split():
                    if external:
                        try:
                            if facts.ref_is_restricted_external(ref_str):
                                out.append(_f("html.confidential_leak",
                                              f"{n.where()}：对外版（{audience}）不得暴露保密或隐私限制字段 {ref_str}"))
                        except LV4Error:
                            pass
                    try:
                        pr = parse_ref(ref_str)
                    except LV4Error:
                        continue
                    if pr.kind != "record" or not pr.path:
                        continue
                    if pr.path[0] == "gap_reason" and (in_svg or gap_mode in ("none", "brief")):
                        out.append(_f("html.gap_reason_leak",
                                      f"{n.where()}：gap_mode={gap_mode or 'svg'} 下不得泄露 {ref_str}"))
                    elif not in_svg and gap_mode in ("none", "brief") and pr.path[:2] in (
                            ("detail", "missing"), ("detail", "next_step")):
                        out.append(_f("html.gap_reason_leak",
                                      f"{n.where()}：gap_mode={gap_mode} 下图注/正文中不得印出 {ref_str}"))
                    elif in_cap and gap_mode == "none" and pr.id in facts and facts.get(pr.id).kind == "gap" \
                            and pr.path == ("label",):
                        out.append(_f("html.gap_reason_leak",
                                      f"{n.where()}：法官版（gap_mode=none）图注缺口只标“缺口”二字，不得印 {ref_str}"))
            if n.has("data-derived") and n.in_tag("svg"):
                if (n.get("data-ref") or "").strip():
                    out.append(_f("derived.mixed_with_fact", f"{n.where()}：派生刻度不得带 data-ref"))
                svg = next((a for a in (n, *n.ancestors()) if a.tag == "svg"), None)
                if svg is not None:
                    sid = id(svg)
                    if sid not in svg_date_cache:
                        rids: list[str] = []
                        drefs: list[str] = []
                        for ch_el in svg.iter():
                            rv = ch_el.get("data-ref") or ""
                            for r in rv.split(","):
                                if r and r not in rids:
                                    rids.append(r)
                            if ch_el.get("data-date-ref"):
                                drefs.append(ch_el.get("data-date-ref"))
                        svg_date_cache[sid] = (svg.get("data-type"), fact_date_bounds(facts, rids, drefs))
                    ctype, drange = svg_date_cache[sid]
                    for code, msg in check_derived_key_bounds(n.get("data-derived") or "", ctype, n.get("data-role"),
                                                              drange):
                        out.append(_f(code, f"{n.where()}：{msg}"))
        # 属性文字（label 属性只在 option/optgroup/track 上显示）
        for k in TEXT_ATTRS:
            v = n.get(k)
            if k == "label" and n.tag not in ("option", "optgroup", "track"):
                continue
            if v is not None and v.strip():
                out.append(_f("html.attr_text", f"{n.where()}：{k}=“{v[:40]}” 是没有来源的文字（不许用属性写字）"))
        if n.tag == "input" and (n.get("type") or "text").lower() not in ("checkbox", "radio", "hidden") \
                and (n.get("value") or "").strip():
            out.append(_f("html.attr_text", f"{n.where()}：输入框/按钮的 value 会显示成没有来源的文字"))
        if n.tag in ("ol", "q"):
            out.append(_f("html.generated_text", f"{n.where()}：<{n.tag}> 会生成序号或引号（不许）"))
        if n.tag == "style":
            css = "".join(c for c in n.children if isinstance(c, str))
            out.extend(_css_lint(css, n.where(), facts, style, allowed))
        sattr = n.get("style")
        if sattr:
            out.extend(_css_lint(sattr, f"{n.where()} 的 style", facts, style, allowed))
        if style is not None:
            fs = n.get("font-size")
            if fs is not None:
                try:
                    if float(fs) < style.min_size - 1e-6:
                        out.append(_f("html.min_size", f"{n.where()}：font-size={fs} 低于下限 {style.min_size:g}px"))
                except ValueError:
                    out.append(_f("html.min_size", f"{n.where()}：font-size={fs} 不是数字"))
            ff = n.get("font-family")
            if ff:
                fams = set(style.font_list("sans")) | set(style.font_list("serif")) | _GENERIC_FAMILIES
                for name in _font_families(ff):
                    if name not in fams:
                        out.append(_f("html.font", f"{n.where()}：字体 {name!r} 不在风格令牌的系统字体栈里"))

    # 每个文字节点都要落在来源元素里
    for text, parent in root.texts():
        if not text.strip() or parent.in_tag(*NON_TEXT):
            continue
        if _source_owner(parent) is not None:
            continue
        if parent.tag == "title" and parent.in_tag("svg"):
            exp = _svg_title_expected(parent)
            if exp is not None and _norm(text) == _norm(exp):
                continue
            out.append(_f("html.text_unsourced", f"{parent.where()}：SVG 标题“{_norm(text)}”与图上标题文字不一致"))
            continue
        out.append(_f("html.text_unsourced", f"{parent.where()}：文字“{_norm(text)[:40]}”没有来源属性"
                                              "（data-fill / data-chrome / data-meta）"))
    return out


# ---------------------------------------------------------------------------
# 可见文字与哈希
# ---------------------------------------------------------------------------

_SKIP_VISIBLE = {"script", "style", "head", "title", "template", "noscript", "desc", "metadata", "defs"}


def visible_text(html: str, *, include_hidden: bool = False, include_generated: bool = True) -> str:
    """页面可见文字：DOM 文字（去掉 script/style/head/title/desc/defs，默认也去掉 hidden 和 aria-hidden 元素）
    + CSS content 生成的文字（页眉页脚）。空白折叠成一个空格。"""
    root, _ = parse_html(html)
    parts: list[str] = []

    def walk(n: Node) -> None:
        for c in n.children:
            if not include_hidden and n.tag == "details" and not n.has("open"):
                if isinstance(c, str) or c.tag != "summary":
                    continue
            if isinstance(c, str):
                parts.append(c)
                continue
            if c.tag in _SKIP_VISIBLE:
                continue
            if not include_hidden and (c.has("hidden") or c.get("aria-hidden") == "true"):
                continue
            walk(c)

    walk(root)
    if include_generated:
        for n in root.iter():
            if n.tag == "style":
                parts.extend(" " + s + " " for s in css_generated_strings("".join(
                    c for c in n.children if isinstance(c, str))))
    return _WS.sub(" ", "".join(parts)).strip()


def visible_text_hash(html: str, *, include_hidden: bool = False, include_generated: bool = True) -> str:
    """可见文字的 sha256（空白不计）。"""
    t = visible_text(html, include_hidden=include_hidden, include_generated=include_generated)
    return hashlib.sha256(_WS.sub("", t).encode("utf-8")).hexdigest()


def compare_visible_text(before: str, after: str, *, include_hidden: bool = True) -> list[Finding]:
    """美化前后比对：可见文字（默认含隐藏面板和 CSS 生成文字）除空白外必须一字不差。"""
    a = _WS.sub("", visible_text(before, include_hidden=include_hidden))
    b = _WS.sub("", visible_text(after, include_hidden=include_hidden))
    if a == b:
        return []
    i = next((k for k in range(min(len(a), len(b))) if a[k] != b[k]), min(len(a), len(b)))
    return [_f("html.text_changed", f"美化前后可见文字不一致（{len(a)} 字对 {len(b)} 字，第 {i} 字起）："
                                    f"…{a[max(0, i - 20):i + 20]}… ≠ …{b[max(0, i - 20):i + 20]}…")]


# ---------------------------------------------------------------------------
# 全套
# ---------------------------------------------------------------------------

def _has_csp(html: str, *, script: str) -> list[Finding]:
    root, _ = parse_html(html)
    metas = [n for n in root.iter() if n.tag == "meta"
             and (n.get("http-equiv") or "").lower() == "content-security-policy"]
    if not metas:
        return [_f("output.csp", "缺少 Content-Security-Policy（default-src 'none'）")]
    policy = metas[0].get("content") or ""
    out = []
    if "default-src 'none'" not in policy:
        out.append(_f("output.csp", "CSP 必须 default-src 'none'"))
    if script == "none" and "script-src 'none'" not in policy:
        out.append(_f("output.csp", "交付件 CSP 必须 script-src 'none'"))
    if script == "hash":
        allowed = set(re.findall(r"'sha256-([A-Za-z0-9+/=]+)'", policy))
        if not allowed or "unsafe-inline" in policy.split("script-src", 1)[-1].split(";", 1)[0]:
            out.append(_f("output.csp", "作战板 CSP 必须用 script-src 'sha256-…' 只放行自带脚本"))
        for n in root.iter():
            if n.tag == "script" and not n.has("src"):
                js = "".join(c for c in n.children if isinstance(c, str))
                digest = base64.b64encode(hashlib.sha256(js.encode("utf-8")).digest()).decode("ascii")
                if digest not in allowed:
                    out.append(_f("output.csp", f"{n.where()}：内联脚本的 sha256 不在 CSP 里（脚本改过却没更新 CSP，"
                                                "浏览器会拒绝执行）"))
    return out


def check_deliverable_html(html: str, facts: Facts, style=None) -> list[Finding]:
    """法官版、客户版：零外链、零脚本、文字全有来源、每页“审阅稿”（CSS 页眉）；未冻结事实表另核“事实未确认”。"""
    out = scan_external(html) + check_zero_script(html) + check_html_text(html, facts, style) \
        + _has_csp(html, script="none")
    draft = compose(facts, (), None, "review.draft")
    root, _ = parse_html(html)
    css = "".join(c for n in root.iter() if n.tag == "style" for c in n.children if isinstance(c, str))
    gen = css_generated_strings(css)
    if draft not in gen:
        out.append(_f("html.no_draft_mark", f"页眉页脚（@page 页边框）里没有“{draft}”——每页都要标审阅稿"))
    if not facts.frozen:
        unconf = compose(facts, (), None, "review.unconfirmed")
        if unconf not in gen:
            out.append(_f("html.no_unconfirmed_mark",
                          f"事实表未冻结（frozen=false），页眉页脚（@page 页边框）必须标“{unconf}”"))
        if not any(n.get("data-chrome") == "review.unconfirmed" and not n.in_tag("svg") for n in root.iter()):
            out.append(_f("html.no_unconfirmed_mark",
                          f"事实表未冻结（frozen=false），页头必须标“{unconf}”"))
    return out


def check_board_html(html: str, facts: Facts, style=None) -> list[Finding]:
    """律师作战板：零外链、脚本安全、文字全有来源；未冻结事实表另核“事实未确认”；保密/隐私记录须默认折叠并带标注。"""
    out = scan_external(html) + scan_script_safety(html) + check_html_text(html, facts, style) \
        + _has_csp(html, script="hash")
    root, _ = parse_html(html)
    if not facts.frozen:
        if not any(n.get("data-chrome") == "review.unconfirmed" and not n.in_tag("svg") for n in root.iter()):
            unconf = compose(facts, (), None, "review.unconfirmed")
            out.append(_f("html.no_unconfirmed_mark",
                          f"事实表未冻结（frozen=false），作战板顶部必须标“{unconf}”"))
    # 保密与隐私记录：侧栏面板与作战板自有图都必须装在默认折叠的 <details>（无 open）里并带保密标注
    for n in root.iter():
        # 查实际字段的归属。包括导航、筛选、跨记录详情及始终可见的 summary。
        if n.has("data-fill"):
            for ref in (n.get("data-fill") or "").split():
                try:
                    restricted = facts.ref_is_restricted_external(ref)
                except LV4Error:
                    continue  # check_html_text 已报告无效来源
                if restricted and (n.in_tag("summary") or not any(
                    a.tag == "details" and not a.has("open") for a in n.ancestors()
                )):
                    out.append(_f("html.confidential_unfolded",
                                  f"{n.where()}：作战板受限字段 {ref} 仅可显示在默认折叠的正文中"))
        if n.tag == "section" and n.has("data-rec"):
            rid = n.get("data-rec") or ""
            if rid in facts and not facts.is_restricted_external(rid) and "privacy_minimized" in facts.get(rid).flags:
                # 隐私代称记录：出处原文里是真名，必须装在默认折叠、带“保密：仅限本案”的框里（0.3.0）
                for ch in n.iter():
                    refs = (ch.get("data-fill") or "").split() if ch.has("data-fill") else []
                    if not any((r.startswith(f"{rid}.sources.") and r.endswith(".quote")) or r == f"{rid}.confirm_note"
                               for r in refs):
                        continue
                    det = next((a for a in ch.ancestors() if a.tag == "details"), None)
                    if det is None or det.has("open") or not any(
                            c.get("data-chrome") == "board.privacy"
                            for sm in det.iter() if sm.tag == "summary" for c in sm.iter()):
                        out.append(_f("html.confidential_unfolded",
                                      f"作战板侧栏隐私代称记录 {rid} 的出处原文、核定说明含真名，须装在默认折叠、"
                                      "标“保密：仅限本案”的 <details> 中"))
                        break
                continue
            if rid not in facts or not facts.is_restricted_external(rid):
                continue
            want_banner = "board.confidential" if facts.is_confidential(rid) else "board.privacy"
            dets = [d for d in n.iter() if d.tag == "details"]
            if not dets:
                out.append(_f("html.confidential_unfolded",
                              f"作战板侧栏保密/隐私记录 {rid} 必须装在默认折叠的 <details> 中"))
                continue
            if any(d.has("open") for d in dets):
                out.append(_f("html.confidential_unfolded",
                              f"作战板侧栏保密/隐私记录 {rid} 的 <details> 不得默认展开（open）"))
            has_banner = any(
                ch.get("data-chrome") == want_banner
                for d in dets for s in d.iter() if s.tag == "summary" for ch in s.iter()
            )
            if not has_banner:
                out.append(_f("html.confidential_unmarked",
                              f"作战板侧栏保密/隐私记录 {rid} 的折叠标题缺少 {want_banner} 保密标注"))
            for ch in n.iter():
                if ch.has("data-fill") and not ch.in_tag("details"):
                    refs = (ch.get("data-fill") or "").split()
                    if any(r != f"{rid}.id" for r in refs):
                        out.append(_f("html.confidential_unfolded",
                                      f"作战板侧栏保密/隐私记录 {rid} 的字段 {refs} 不得暴露在 <details> 之外"))
        elif n.tag == "section" and "lv-figbox" in (n.get("class") or "").split():
            svg = next((d for d in n.iter() if d.tag == "svg"), None)
            if svg is None or svg.get("data-audience") in ("judge", "client"):
                continue
            rids = {r.strip() for el in svg.iter() for r in (el.get("data-ref") or "").split(",") if r.strip() in facts}
            has_conf = any(facts.is_confidential(r) for r in rids)
            has_priv = any(facts.is_privacy_restricted(r) for r in rids)
            if not (has_conf or has_priv):
                continue
            want_banner = "board.confidential" if has_conf else "board.privacy"
            det = next((a for a in svg.ancestors() if a.tag == "details"), None)
            if det is None:
                out.append(_f("html.confidential_unfolded",
                              f"作战板图 {n.get('data-view')} 含保密/隐私记录，必须装在默认折叠的 <details> 中"))
            else:
                if det.has("open"):
                    out.append(_f("html.confidential_unfolded",
                                  f"作战板图 {n.get('data-view')} 的保密 <details> 不得默认展开（open）"))
                has_banner = any(
                    ch.get("data-chrome") == want_banner
                    for s in det.iter() if s.tag == "summary" for ch in s.iter()
                )
                if not has_banner:
                    out.append(_f("html.confidential_unmarked",
                                  f"作战板图 {n.get('data-view')} 的保密折叠标题缺少 {want_banner} 标注"))
    return out
