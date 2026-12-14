"""把律师选中的材料转成带页码标记的文字稿（rc.4）。纯标准库，不联网、不解析链接或嵌入对象。

- DOCX：只读 word/document.xml 一个成员（成员数、大小、嵌套深度、元素数都有上限，拒 DTD 与 altChunk），
  跳过删除、移出、图片和域代码；按 Word 的分页（显式分页符、段前分页、Word 记下的排版分页点）切页，
  没有任何分页信息就全文算第 1 页。表格一行写成一行，单元格之间用“｜”。
- TXT、MD：UTF-8（可带 BOM）。原文里已有 <!-- page: N --> 标记就照用，没有就全文算第 1 页。
- 其他格式（PDF、图片、旧版 DOC……）不在这里抽：由调用方要求 --text 给整理好的文字稿。
"""
from __future__ import annotations

import io
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib

PAGE_RE = re.compile(r"<!--\s*page:\s*(\d+)\s*-->")
_MAX_BODY = 8 * 1024 * 1024
_MAX_PACKAGE = 64 * 1024 * 1024
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_CONTAINERS = {_W + k for k in ("sdt", "sdtContent", "customXml", "ins", "moveTo", "smartTag", "hyperlink", "fldSimple")}
_SKIP = {_W + k for k in ("del", "moveFrom", "drawing", "object", "pict", "instrText", "delText", "footnoteReference",
                          "endnoteReference", "commentReference")}
_BAD = "无法读取这份 DOCX（格式或内容有问题）。可以另存为 TXT 后用 --text 提供文字稿。"


class TextError(ValueError):
    pass


class _Builder(ET.TreeBuilder):
    def __init__(self):
        super().__init__()
        self.depth = 0
        self.elements = 0

    def doctype(self, name, pubid, system):  # noqa: D401 - 拒 DTD
        raise TextError(_BAD)

    def start(self, tag, attrs):
        self.depth += 1
        self.elements += 1
        if self.depth > 120 or self.elements > 400000 or tag == _W + "altChunk":
            raise TextError(_BAD)
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)


class _Pages:
    def __init__(self):
        self.pages = [[]]          # 每页若干行
        self.line = []             # 当前行的片段

    def text(self, s):
        self.line.append(s)

    def newline(self):
        self.pages[-1].append("".join(self.line))
        self.line = []

    def page_break(self):
        if self.line:
            self.newline()
        if any(x.strip() for x in self.pages[-1]):
            self.pages.append([])


def _run_items(node, pg: _Pages):
    """按文档顺序走一个段落里的显示文字，遇分页点就换页。"""
    for child in node:
        tag = child.tag
        if tag in _SKIP:
            continue
        if tag == _W + "t":
            pg.text(child.text or "")
        elif tag == _W + "tab":
            pg.text("\t")
        elif tag in (_W + "cr",):
            pg.newline()
        elif tag == _W + "br":
            if child.get(_W + "type") == "page":
                pg.page_break()
            else:
                pg.newline()
        elif tag == _W + "lastRenderedPageBreak":
            pg.page_break()
        elif tag == _W + "pPr":
            continue
        else:
            _run_items(child, pg)


def _blocks(parent):
    for child in parent:
        if child.tag in _CONTAINERS:
            yield from _blocks(child)
        else:
            yield child


def _cell_text(cell) -> str:
    parts = []
    for block in _blocks(cell):
        if block.tag == _W + "p":
            pg = _Pages()
            _run_items(block, pg)
            pg.newline()
            parts.append(" ".join(x for page in pg.pages for x in page if x.strip()))
        elif block.tag == _W + "tbl":
            parts.append(" ".join(_row_texts(block)))
    return " ".join(p for p in parts if p.strip())


def _row_texts(tbl):
    for row in _blocks(tbl):
        if row.tag == _W + "tr":
            cells = [_cell_text(c) for c in _blocks(row) if c.tag == _W + "tc"]
            if any(c.strip() for c in cells):
                yield "｜".join(cells)


def _walk(body, pg: _Pages):
    for block in _blocks(body):
        if block.tag == _W + "p":
            ppr = block.find(_W + "pPr")
            if ppr is not None and ppr.find(_W + "pageBreakBefore") is not None:
                pg.page_break()
            _run_items(block, pg)
            pg.newline()
        elif block.tag == _W + "tbl":
            for row in _row_texts(block):
                pg.text(row)
                pg.newline()


def docx_pages(data: bytes) -> list[str]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            members = package.infolist()
            if len(members) > 1024 or sum(i.file_size for i in members) > _MAX_PACKAGE:
                raise TextError(_BAD)
            parts = [i for i in members if i.filename == "word/document.xml"]
            if len(parts) != 1:
                raise TextError(_BAD)
            part = parts[0]
            if part.file_size > _MAX_BODY or part.flag_bits & 1 or part.compress_type not in (zipfile.ZIP_STORED,
                                                                                               zipfile.ZIP_DEFLATED):
                raise TextError(_BAD)
            with package.open(part) as stream:
                xml = stream.read(_MAX_BODY + 1)
        if len(xml) != part.file_size:
            raise TextError(_BAD)
        root = ET.fromstring(xml, parser=ET.XMLParser(target=_Builder()))
    except TextError:
        raise
    except (OSError, EOFError, UnicodeError, ET.ParseError, zlib.error, struct.error, zipfile.BadZipFile,
            zipfile.LargeZipFile, RuntimeError, LookupError, TypeError, OverflowError):
        raise TextError(_BAD) from None
    body = root.find(_W + "body")
    if root.tag != _W + "document" or body is None:
        raise TextError(_BAD)
    pg = _Pages()
    _walk(body, pg)
    if pg.line:
        pg.newline()
    pages = ["\n".join(lines).strip("\n") for lines in pg.pages]
    while len(pages) > 1 and not pages[-1].strip():
        pages.pop()
    if not any(p.strip() for p in pages):
        raise TextError("这份 DOCX 里没有读到文字。扫描件请用 --text 提供整理好的文字稿。")
    return pages


_SUSPECT = re.compile(r"<!--\s*(?:[Pp][Aa][Gg][Ee]|页|第)\s*[:：]?\s*\d+\s*页?\s*-->")


def text_pages(data: bytes) -> tuple[list[str] | None, str]:
    """UTF-8 文本：返回（按标记切好的页，或 None 表示没有标记），以及解码后的全文。
    像页码标记、写法却不对的（大写 Page、全角冒号、“第 N 页”）一律拒收：引擎认不出这种标记，
    那一页会悄悄并进上一页，引文的页码就核不准了。"""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise TextError("文字稿必须是 UTF-8 编码（Windows 记事本请“另存为”选 UTF-8；GBK/ANSI 编码的文本不收）。") from None
    # rc.6：Windows 写出的 CRLF（及旧式单独 CR）统一成 LF，文字稿在两个系统上逐字节一致；原件仍原样另存
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if "\0" in text:
        raise TextError("文字稿里有空字符，不像文本文件。")
    bad = [m.group(0) for m in _SUSPECT.finditer(text) if not PAGE_RE.fullmatch(m.group(0))]
    if bad:
        raise TextError(f"有 {len(bad)} 处像页码标记、写法却不对（如 {bad[0]}）。页码标记只认 <!-- page: N -->"
                        "（小写 page、半角冒号），改好再登记。")
    return (None if not PAGE_RE.search(text) else []), text


def render(pages: list[str], header: str) -> str:
    """生成文字稿：首行注明来源，然后每页一个 <!-- page: N --> 标记。"""
    out = [header]
    for i, page in enumerate(pages, 1):
        out.append(f"<!-- page: {i} -->")
        out.append(page)
    return "\n".join(out).rstrip("\n") + "\n"


def count_pages(text: str) -> int:
    return len(PAGE_RE.findall(text)) or 1


_PDF_PAGE = re.compile(rb"/Type\s*/Page(?![s\w])")
_PDF_COUNT = re.compile(rb"/Type\s*/Pages\b[^>]*?/Count\s+(\d+)|/Count\s+(\d+)[^>]*?/Type\s*/Pages\b", re.S)


def pdf_page_count(data: bytes) -> int | None:
    """原件 PDF 的大致页数（只作提醒，不解析内容）：取页树根的 /Count，认不出时数 /Type /Page 对象；
    都找不到（压缩、加密的 PDF 常见）返回 None。"""
    counts = [int(a or b) for a, b in _PDF_COUNT.findall(data[:8 * 1024 * 1024])]
    if counts:
        return max(counts)
    return len(_PDF_PAGE.findall(data)) or None
