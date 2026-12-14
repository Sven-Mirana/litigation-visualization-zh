"""场景 -> 原生可编辑 PPTX（每张图一页；同样输入两次生成逐字节一致）。

流程约定（与 ENGINE.md 一致）：layout / validate_geometry → legend.finalize → checks.check_scene → 渲染。
本模块只画场景里已有的图元，再加每页页脚；标题和图例由 legend.finalize 画成图元，这里不另画。

    from lv4.render_pptx import render, check_pptx
    render(scenes, style, "out/客户版.pptx", facts=facts)        # facts：页脚列出处、逐字复核（CLI 请传）
    findings = check_pptx("out/客户版.pptx", scenes, facts=facts, style=style)

一、图元 → 原生形状（一一对应；幻灯片里的叠放顺序 = 场景图元顺序）

  场景图元        PPTX
  Rect rx=0       自选图形 rect（矩形）
  Rect rx>0       自选图形 roundRect（圆角矩形），adj = rx ÷ min(宽, 高)
  Ellipse         自选图形 ellipse（椭圆）
  Diamond         自选图形 diamond（菱形）
  Line            直线连接符 p:cxnSp（prstGeom line；终点在起点左/上方时写 flipH/flipV，方向不丢）
  Polyline        自由曲线 custGeom（moveTo/lnTo，fill="none"）
  Path            自由曲线 custGeom（moveTo/lnTo/cubicBezTo/close）；filled=True（桑基带子）用角色色加透明度
  Text            文本框（txBox="1"）：场景给的每一行写成一个段落（显式换行）；bodyPr wrap="none"（关自动换行）
                  + a:noAutofit（关自动缩放）；内边距 0；行距写固定磅值（= 行高 × 字号）；
                  西文 a:latin、中文 a:ea 分别设字体（风格令牌 pptx_fonts），lang="zh-CN"
  Group           组合 p:grpSp（chOff/chExt 与 off/ext 相同，组内不缩放）。例外：组合里有 Polyline/Path 时不建
                  组合，子图元按原顺序直接写出。原因：macOS 快速预览（访达空格、邮件附件）画不出组合里的自由曲线，
                  桑基带子、组织结构图折线会整条消失（实测，python-pptx 自建的组合也一样；iPhone 预览很可能是同一
                  引擎，未实测）。子图元的 descr 里记 group=组合编号，结构仍可追溯
  箭头            a:headEnd（起点）/ a:tailEnd（终点）写进线条 XML，实心三角；先后箭头（time_order）用细线、
                  空心 V 形（type=arrow），与关系、流向分开（时间先后不是因果）；
                  大小按风格令牌 arrow.length / arrow.width 与线宽之比取最近的 sm/med/lg
  线型            事实状态 → 风格令牌 status.<状态>：pptx_dash（预设线型）、线帽、线宽倍数；
                  颜色只由 role 决定，不随事实状态变；gap（缺口）空心：填纸色
  背景            幻灯片背景填纸色（不画背景矩形）

  每个形状的 cNvPr：name = "<view_id>--<图元编号>"（与 SVG 元素 id 相同，PowerPoint“选择窗格”里可见）；
  descr = "lv4:" 开头的出处串（文字：fill=字段引用 或 chrome=固定用语键，另有 joiner、ref；
  形状/连线：ref、role、status、layer、semantic、src、dst、group、data-*）。check_pptx 凭它在产物上逐字复核。
  descr 也是 PowerPoint 的“替代文字”，打开替代文字窗格会看到这串机器出处。

  预览差异（以 PowerPoint/WPS 为准）：macOS 快速预览（访达空格、邮件附件）不画自由曲线上的箭头、
  把三角箭头画成空心、没有微软雅黑时改用别的中文字体；这些只是预览器的限制，文件本身不缺。

二、版式规则（每张图一页；PPTX 一份文件只有一种幻灯片尺寸，所以按整套定）

  1. 场景只放大、不缩小：1 场景 px 至少 = 1 版面 px（= 0.75 pt = 9525 EMU）。字号因此不会低于风格令牌的
     下限（12px = 9pt），排版时按保守字宽算好的换行也仍然成立。
  2. 先算“需要的版面”：宽 = 最宽场景 + 2×页边距；高 = 最高的“场景 + 页脚”+ 2×页边距 + 图与页脚的间距。
  3. 按这个宽高比在 16:9（宽屏）、4:3、3:4（竖版）三种里选对数距离最近的一种；距离相同取靠前的（16:9 优先）。
  4. 在选定比例上取能装下的最小整数倍：16:9 起步 1280×720 px（= PowerPoint 默认宽屏 13.333×7.5 英寸），
     4:3 起步 960×720，3:4 起步 720×960；装不下就按比例放大（宽、高都是整数 px，比例精确）。
     超过 PowerPoint 上限（边长 56 英寸 = 5376 px）即报错，不出半成品。
  5. 每页：场景放在“页边距以内、页脚以上”的区域里，水平居中、顶端对齐（标题都在页顶），缩放系数
     s = min(区域宽 ÷ 场景宽, 区域高 ÷ 场景高, 2)，向下取到 0.01（s ≥ 1）。等比缩放，瀑布柱高、
     桑基带宽、甘特条长等比例关系不变。

三、页脚（每页都有，全部经 lv4.fill 取字：固定用语或事实表引用）

  第一行：带框的“审阅稿”（review.draft）+“仅供审阅，不作证据使用”（review.not_final）；
  给了 facts 时另起：“出处”（source.heading）+ 本页所画记录的来源文书标题（src:Dxxx.title，按首次出现排序，
  用固定连接词“、”连接，放不下自动折行）；本页记录都没有来源文书时写“无来源文书”（source.none）。
  页脚上方一条细线与图分隔。页脚不随场景缩放。

四、确定性（同样输入两次生成逐字节一致）

  - 形状 XML 由本模块按固定顺序逐个写出：属性顺序固定、坐标统一取整到 EMU、cNvPr id 按出现顺序编号；
  - 去掉模板里的缩略图（与本图无关的 JPEG）和打印机设置二进制；
  - docProps/core.xml 的创建、修改时间固定为 2000-01-01T00:00:00Z，作者写 lv4；docProps/app.xml 重写为固定内容；
  - 压缩包：条目按名称排序、时间戳一律 1980-01-01 00:00:00、ZIP_DEFLATED 固定压缩级别 9、
    create_system 固定为 3（Unix）、external_attr 固定为普通文件 0644。
  - 同一台机器、同一套依赖下逐字节一致（测试里另起进程、换哈希种子复核过）；换机器时 zlib 版本不同，
    压缩字节可能不同，解压后的各部件仍一致。

五、检查（check_pptx：用 python-pptx 重新打开产物，只查不改）

  包：条目排序与时间戳固定；没有宏（vbaProject、启用宏的内容类型、ActiveX、OLE、.bin）；没有媒体与图片部件；
      关系没有 External；XML 里没有网址、超链接、r:link/r:embed。
  页：没有图片、OLE、图表、表格、占位符、隐藏形状；所有文字都在文本框（txBox）里且可编辑（无 noTextEdit 锁）；
      文本框关自动换行、关自动缩放、一行一段（无 a:br、无域字段）；每个文字段落都设了西文和东亚字体、语言；
      字号不低于下限；行距是固定磅值且不低于 1.5 倍字号；线型与事实状态的 pptx_dash 一致；每页有“审阅稿”。
  给了 facts：每个文本框按 descr 的出处从事实表重算，逐字比对。
  给了 scenes：幻灯片数、尺寸、每页形状清单（名称、种类、顺序）与场景一一对应，几何位置误差 ≤ 2 EMU，
      文本框各段落 == 场景里的各行。此时 facts 须与出图时相同（有无 facts 决定页脚有没有出处一行）。
  build() / render() 出图后自动跑一遍 check_pptx，有 error 即抛 CheckFailed，不写文件。

六、借鉴与许可

  读懂后自行改写，未复制代码，未运行 vendor 里的任何脚本：
  - FigGenie c136a6a（MIT，Copyright (c) 2026 Sleepy Avacado）：scripts/svg2pptx.py 的图元 → 原生形状映射思路
    （自由曲线用 custGeom 的 moveTo/lnTo/cubicBezTo、箭头写 headEnd/tailEnd、文本框关自动换行与自动缩放、
    东亚字体单设）；scripts/pptx_check.py 的“重新打开核清单”思路。未引入 _texkit.py。
  - r3 litigation-visualization（GPL-3，本项目自有代码）：client_delivery/verify.py 的 OOXML 归一化
    （条目排序、1980-01-01 时间戳、固定压缩、核心属性时间固定）、pptx_writer.py 的中文默认文字样式处理。

  FigGenie 的 MIT 许可全文：

    Permission is hereby granted, free of charge, to any person obtaining a copy
    of this software and associated documentation files (the "Software"), to deal
    in the Software without restriction, including without limitation the rights
    to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
    copies of the Software, and to permit persons to whom the Software is
    furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in all
    copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
    FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
    AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
    LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
    OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
    SOFTWARE.
"""
from __future__ import annotations

import io
import math
import os
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path as FsPath
from typing import Iterator, Sequence
from urllib.parse import quote, unquote

from lxml import etree
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.oxml.ns import qn
from pptx.util import Emu

from . import __version__
from .checks import Finding, check_derived_key_bounds, errors, fact_date_bounds, required_board_badge
from .errors import CheckFailed, LV4Error, ProvenanceError, SceneError, StyleError
from .fill import chrome, chrome_slot, compose, derived_text, fill_slot
from .measure import Metrics, default_metrics
from .model import Facts, parse_ref
from .scene import (Box, Diamond, Ellipse, Group, Line, Path, Polyline, Prim, Rect, Scene, Text, text_block,
                    translate)
from .style import load_style

# ---------------------------------------------------------------------------
# 常数
# ---------------------------------------------------------------------------

EMU_PER_PX = 9525            # 1 px = 1/96 英寸 = 9525 EMU；1 pt = 12700 EMU，故 1 px = 0.75 pt
CPT_PER_PX = 75              # 百分之一磅 / px（字号 sz、行距 spcPts 的单位）
MAX_SLIDE_PX = 5376          # PowerPoint 幻灯片最大边长 56 英寸
MAX_UPSCALE = 2.0            # 小图最多放大到 2 倍
SCALE_STEP = 100             # 缩放系数向下取到 0.01
# (名称, 宽比, 高比, 起步倍数)：起步 = 宽比×倍数 × 高比×倍数 px
LAYOUTS = (("16:9", 16, 9, 80), ("4:3", 4, 3, 240), ("3:4", 3, 4, 240))
ZIP_DATE = (1980, 1, 1, 0, 0, 0)
ZIP_LEVEL = 9
ZIP_CREATE_SYSTEM = 3                  # Unix
ZIP_EXTERNAL_ATTR = 0o100644 << 16     # 普通文件 rw-r--r--
FIXED_TIME = datetime(2000, 1, 1, 0, 0, 0)
AUTHOR = "lv4"
APPLICATION = f"lv4/{__version__}"     # 与 SVG 的 data-engine 一致
DESCR_PREFIX = "lv4:"
DESCR_SAFE = ":.,|_-/+"
ARROW_PRESETS = (("sm", 2.0), ("med", 3.0), ("lg", 5.0))   # PowerPoint 箭头大小约为线宽的 2/3/5 倍
LINE_CAP = {"butt": "flat", "round": "rnd", "square": "sq"}
TEXT_ALIGN = {"start": "l", "middle": "ctr", "end": "r"}
MITER_LIMIT = "400000"       # 与 SVG 默认 stroke-miterlimit=4 一致
GEOMETRY_TOL_EMU = 2
PRESENTATION_CT = "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
SHAPE_KINDS = ("rect", "roundRect", "ellipse", "diamond", "line", "freeform", "text", "group")
FOOTER_PREFIX = "footer."

_SAFE_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False, remove_blank_text=False)
_URL_RE = re.compile(r"(?:https?|ftp|file)://|\bwww\.", re.I)


# ---------------------------------------------------------------------------
# 版式
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PagePlan:
    """一页：场景的放置（版面 px：x' = ox + scale·x，y' = oy + scale·y）和已定位的页脚图元。"""

    scene: Scene
    scale: float
    ox: float
    oy: float
    footer: tuple[Prim, ...]
    footer_top: float

    @property
    def view_id(self) -> str:
        return self.scene.view_id


@dataclass(frozen=True)
class DeckPlan:
    layout: str      # "16:9" / "4:3" / "3:4"
    width: int       # 版面宽 px
    height: int      # 版面高 px
    pages: tuple[PagePlan, ...]

    @property
    def width_emu(self) -> int:
        return self.width * EMU_PER_PX

    @property
    def height_emu(self) -> int:
        return self.height * EMU_PER_PX


def _as_scenes(scenes) -> tuple[Scene, ...]:
    if isinstance(scenes, Scene):
        return (scenes,)
    out = tuple(scenes)
    if not out:
        raise SceneError("没有要渲染的场景")
    for sc in out:
        if not isinstance(sc, Scene):
            raise SceneError(f"render_pptx 只接受 Scene，收到 {type(sc).__name__}")
    return out


def _require_finalized(scene: Scene) -> None:
    if scene.meta_get("finalized") != "1":
        raise SceneError(f"{scene.view_id}：场景还没有经过 legend.finalize（没有标题和图例），不能出 PPTX",
                         ["流程：layout / validate_geometry → legend.finalize → checks.check_scene → 渲染"])


def source_docs(scene: Scene, facts: Facts, *, external: bool = False) -> tuple[str, ...]:
    """本页所画记录的来源文书编号（按记录在图上首次出现的顺序，再按记录 sources 的顺序；去重）。
    external=True（法官版/客户版）时过滤法院调取保密记录与保密文书。"""
    out: list[str] = []
    for rid in scene.record_ids():
        if rid not in facts:
            continue
        if external and facts.is_confidential(rid):
            continue
        for s in facts.get(rid).sources:
            doc_id = s["doc_id"]
            if external and facts.is_confidential_source(doc_id):
                continue
            if doc_id not in out:
                out.append(doc_id)
    return tuple(out)


def _footer(scene: Scene, width: float, facts: Facts | None, style, m: Metrics) -> tuple[tuple[Prim, ...], float]:
    """页脚图元（以页脚顶为 y=0、版面 px），返回 (图元, 页脚高)。分隔线在页脚顶上方 gap/2 处。"""
    margin, pad, gap = style.spacing("margin"), style.spacing("pad"), style.spacing("gap")
    size, lh = style.size("small"), style.line_height
    row = lh * size
    slack = 1.0
    aud = scene.meta_get("audience") or ""
    external = aud in ("judge", "client")
    rule_data: tuple[tuple[str, str], ...] = (("chart-type", scene.type), ("audience", aud)) if aud else (
        ("chart-type", scene.type),)
    prims: list[Prim] = [Line(id="footer.rule", role="legend", layer="background", x1=margin, y1=-gap / 2,
                              x2=width - margin, y2=-gap / 2, data=rule_data)]
    mark_w = m.width(chrome("review.draft"), size, 600)
    tag_h = row + pad / 2
    tag_w = mark_w + slack + 2 * pad
    prims.append(Rect(id="footer.review.box", role="tag", x=margin, y=0, w=tag_w, h=tag_h,
                      rx=style.radius("tag"), fill="paper"))
    prims.append(chrome_slot("review.draft", Box(margin + pad, (tag_h - row) / 2, mark_w + slack, row), size, 600,
                             "start", 1, m, id="footer.review.mark", role="tag", line_height=lh,
                             min_size=style.min_size))
    note_x = margin + tag_w + pad
    if facts is not None and not facts.frozen:
        unc_w = m.width(chrome("review.unconfirmed"), size, 600)
        unc_box_w = unc_w + slack + 2 * pad
        prims.append(Rect(id="footer.review.unconfirmed.box", role="tag", x=note_x, y=0, w=unc_box_w, h=tag_h,
                          rx=style.radius("tag"), fill="paper"))
        prims.append(chrome_slot("review.unconfirmed", Box(note_x + pad, (tag_h - row) / 2, unc_w + slack, row),
                                 size, 600, "start", 1, m, id="footer.review.unconfirmed", role="tag",
                                 line_height=lh, min_size=style.min_size))
        note_x = note_x + unc_box_w + pad
    if facts is not None and not external:
        ckey = required_board_badge(facts, scene.record_ids())
        if ckey:
            cw = m.width(chrome(ckey), size, 600)
            cbox_w = cw + slack + 2 * pad
            prims.append(Rect(id="footer.board.conf.box", role="tag", x=note_x, y=0, w=cbox_w, h=tag_h,
                              rx=style.radius("tag"), fill="paper"))
            prims.append(chrome_slot(ckey, Box(note_x + pad, (tag_h - row) / 2, cw + slack, row),
                                     size, 600, "start", 1, m, id="footer.board.conf", role="tag",
                                     line_height=lh, min_size=style.min_size))
            note_x = note_x + cbox_w + pad
    prims.append(chrome_slot("review.not_final", Box(note_x, (tag_h - row) / 2, width - margin - note_x, row), size,
                             400, "start", 1, m, id="footer.review.note", role="legend", line_height=lh,
                             min_size=style.min_size))
    height = tag_h
    if facts is not None:
        y = height + pad / 2
        head_w = m.width(chrome("source.heading"), size, 600)
        prims.append(chrome_slot("source.heading", Box(margin, y, head_w + slack, row), size, 600, "start", 1, m,
                                 id="footer.source.head", role="legend", line_height=lh, min_size=style.min_size))
        list_x = margin + head_w + slack + pad
        list_w = width - margin - list_x
        docs = source_docs(scene, facts, external=external)
        has_conf = external and (
            bool(scene.meta_get("withheld_time_records"))
            or any(facts.is_confidential(r) for r in scene.record_ids() if r in facts)
            or any(facts.is_confidential_source(s["doc_id"])
                   for r in scene.record_ids() if r in facts for s in facts.get(r).sources)
        )
        if docs:
            refs = tuple(f"src:{d}.title" for d in docs)
            joiner = "sep.pause" if len(refs) > 1 else None
            n = len(m.wrap(compose(facts, refs, joiner), list_w, size, None, 400, keep_together=facts.keep_terms))
            prims.append(fill_slot(facts, refs, Box(list_x, y, list_w, n * row), size, 400, "start", None, m,
                                   id="footer.source.list", role="legend", line_height=lh, valign="top",
                                   joiner=joiner, min_size=style.min_size))
            height = y + n * row
            if has_conf:
                prims.append(chrome_slot("review.court_obtained", Box(list_x, height, list_w, row), size, 400,
                                         "start", 1, m, id="footer.source.conf", role="legend", line_height=lh,
                                         min_size=style.min_size))
                height += row
        elif has_conf:
            prims.append(chrome_slot("review.court_obtained", Box(list_x, y, list_w, row), size, 400, "start", 1, m,
                                     id="footer.source.list", role="legend", line_height=lh,
                                     min_size=style.min_size))
            height = y + row
        else:
            prims.append(chrome_slot("source.none", Box(list_x, y, list_w, row), size, 400, "start", 1, m,
                                     id="footer.source.list", role="legend", line_height=lh,
                                     min_size=style.min_size))
            height = y + row
    return tuple(prims), height


def _choose_layout(need_w: float, need_h: float) -> tuple[str, int, int, int]:
    ratio = need_w / need_h
    return min(LAYOUTS, key=lambda c: abs(math.log(ratio) - math.log(c[1] / c[2])))


def plan_deck(scenes, style, facts: Facts | None = None, metrics: Metrics | None = None) -> DeckPlan:
    """按第二节的规则定幻灯片尺寸和每页的放置。不出图，只算位置（check_pptx 也用它重算期望值）。"""
    scenes = _as_scenes(scenes)
    m = metrics or default_metrics()
    for sc in scenes:
        _require_finalized(sc)
    margin, gap = style.spacing("margin"), style.spacing("gap")
    need_w = max(sc.width for sc in scenes) + 2 * margin
    # 选版式时先按“至少最窄起步宽”估页脚高（最终版面不会更窄，页脚只会更矮），免得极窄的图把页脚挤爆
    est_w = max(need_w, min(a * j0 for _, a, _, j0 in LAYOUTS))
    est = [_footer(sc, est_w, facts, style, m)[1] for sc in scenes]
    need_h = max(sc.height + f for sc, f in zip(scenes, est)) + 2 * margin + gap
    name, a, b, j0 = _choose_layout(need_w, need_h)
    j = max(j0, math.ceil(need_w / a - 1e-9))
    for _ in range(64):
        width, height = a * j, b * j
        if width > MAX_SLIDE_PX or height > MAX_SLIDE_PX:
            raise SceneError(f"场景太大：需要 {width}×{height}px 的幻灯片，超过 PowerPoint 上限 {MAX_SLIDE_PX}px（56 英寸）",
                             [f"{sc.view_id}：{sc.width:g}×{sc.height:g}px" for sc in scenes])
        footers = [_footer(sc, width, facts, style, m) for sc in scenes]
        need_h = max(sc.height + fh for sc, (_, fh) in zip(scenes, footers)) + 2 * margin + gap
        if need_h <= height + 1e-9:
            break
        j = max(j + 1, math.ceil(need_h / b - 1e-9))
    else:  # pragma: no cover - 页脚高度随版面变宽只减不增，几轮内必收敛
        raise SceneError("版面尺寸算不收敛")
    pages = []
    for sc, (fprims, fh) in zip(scenes, footers):
        footer_top = height - margin - fh
        area_w, area_h = width - 2 * margin, footer_top - gap - margin
        raw = min(area_w / sc.width, area_h / sc.height, MAX_UPSCALE)
        if raw < 1 - 1e-9:  # pragma: no cover - 由上面的尺寸选择保证
            raise SceneError(f"{sc.view_id}：版面装不下场景（缩放 {raw:.3f} < 1）")
        s = max(1.0, math.floor(raw * SCALE_STEP + 1e-6) / SCALE_STEP)
        ox = margin + (area_w - s * sc.width) / 2      # 水平居中
        oy = margin                                     # 顶端对齐：每页标题都在页顶同一位置
        pages.append(PagePlan(sc, s, ox, oy, tuple(translate(p, 0, footer_top) for p in fprims), footer_top))
    return DeckPlan(name, width, height, tuple(pages))


# ---------------------------------------------------------------------------
# 单位与出处串
# ---------------------------------------------------------------------------

def _emu(v: float) -> int:
    return int(round(v * EMU_PER_PX))


@dataclass(frozen=True)
class _Xf:
    s: float
    ox: float
    oy: float

    def x(self, v: float) -> int:
        return _emu(self.ox + self.s * v)

    def y(self, v: float) -> int:
        return _emu(self.oy + self.s * v)

    def box(self, b: Box) -> tuple[int, int, int, int]:
        return self.x(b.x), self.y(b.y), self.x(b.right), self.y(b.bottom)


_IDENT = _Xf(1.0, 0.0, 0.0)


def _font_cpt(size_px: float, s: float) -> int:
    return int(round(size_px * s * CPT_PER_PX))


def descr_of(p: Prim, group: str | None = None) -> str:
    """形状 cNvPr@descr 里的出处串（确定性：键的顺序固定，值做百分号编码）。group：所在的场景组合编号。"""
    items: list[tuple[str, str]] = []
    if isinstance(p, Text):
        if p.refs:
            items.append(("fill", ",".join(p.refs)))
        elif p.chrome_key is not None:
            items.append(("chrome", p.chrome_key))
        else:
            items.append(("derived", p.derived_key))
        if p.joiner:
            items.append(("joiner", p.joiner))
    rids = p.record_ids()
    if rids:
        items.append(("ref", ",".join(rids)))
    items.append(("role", p.role))
    if p.status:
        items.append(("status", p.status))
    items.append(("layer", p.layer))
    if isinstance(p, (Line, Polyline, Path)):
        for k in ("semantic", "src", "dst"):
            v = getattr(p, k)
            if v:
                items.append((k, v))
    if group:
        items.append(("group", group))
    for k, v in p.data:
        items.append(("data-" + k, v))
    return DESCR_PREFIX + ";".join(f"{k}={quote(v, safe=DESCR_SAFE)}" for k, v in items)


def parse_descr(s: str | None) -> dict[str, str] | None:
    """descr_of 的逆。不是本引擎写的出处串返回 None。"""
    if not s or not s.startswith(DESCR_PREFIX):
        return None
    out: dict[str, str] = {}
    for part in s[len(DESCR_PREFIX):].split(";"):
        k, sep, v = part.partition("=")
        if not sep or not k or k in out:
            return None
        out[k] = unquote(v)
    return out


# ---------------------------------------------------------------------------
# 形状写出
# ---------------------------------------------------------------------------

def _sub(parent, tag: str, attrs: Sequence[tuple[str, str]] = ()):
    el = etree.SubElement(parent, qn(tag))
    for k, v in attrs:
        el.set(k, v)
    return el


def _solid(parent, color: str, alpha: float | None = None) -> None:
    sf = _sub(parent, "a:solidFill")
    c = _sub(sf, "a:srgbClr", (("val", color.lstrip("#").upper()),))
    if alpha is not None and alpha < 1:
        _sub(c, "a:alpha", (("val", str(int(round(alpha * 100000)))),))


def _xfrm(parent, box: tuple[int, int, int, int], *, flip_h: bool = False, flip_v: bool = False,
          child: bool = False, min_ext: int = 0) -> None:
    x0, y0, x1, y1 = box
    attrs = []
    if flip_h:
        attrs.append(("flipH", "1"))
    if flip_v:
        attrs.append(("flipV", "1"))
    x = _sub(parent, "a:xfrm", attrs)
    cx, cy = max(x1 - x0, min_ext), max(y1 - y0, min_ext)
    _sub(x, "a:off", (("x", str(x0)), ("y", str(y0))))
    _sub(x, "a:ext", (("cx", str(cx)), ("cy", str(cy))))
    if child:
        _sub(x, "a:chOff", (("x", str(x0)), ("y", str(y0))))
        _sub(x, "a:chExt", (("cx", str(cx)), ("cy", str(cy))))


def _prst(parent, prst: str, adj: int | None = None) -> None:
    g = _sub(parent, "a:prstGeom", (("prst", prst),))
    av = _sub(g, "a:avLst")
    if adj is not None:
        _sub(av, "a:gd", (("name", "adj"), ("fmla", f"val {adj}")))


def _arrow_size(target_px: float, width_px: float) -> str:
    ratio = target_px / max(width_px, 1e-6)
    return min(ARROW_PRESETS, key=lambda kv: (abs(kv[1] - ratio), kv[1]))[0]


def _union(boxes) -> tuple[int, int, int, int]:
    x0 = min(b[0] for b in boxes)
    y0 = min(b[1] for b in boxes)
    x1 = max(b[2] for b in boxes)
    y1 = max(b[3] for b in boxes)
    return x0, y0, x1, y1


def _is_empty_group(p: Prim) -> bool:
    return isinstance(p, Group) and all(_is_empty_group(c) for c in p.children)


def _has_freeform(p: Prim) -> bool:
    if isinstance(p, (Polyline, Path)):
        return True
    return isinstance(p, Group) and any(_has_freeform(c) for c in p.children)


def _keeps_group(g: Group) -> bool:
    """组合里有自由曲线（Polyline/Path）就不建 PPTX 组合，子图元按原顺序直接写出。
    原因：macOS/iOS 的快速预览（访达、邮件等）画不出组合里的自由曲线（只剩一个小点），桑基带子、
    组织结构图的折线会整条消失；PowerPoint/WPS 无此问题。节点框、文字、标注词组成的组合照建，
    挪动节点时状态标注词跟着走。"""
    return not _is_empty_group(g) and not _has_freeform(g)


def _path_cmds(p: Polyline | Path) -> list[tuple[str, tuple[float, ...]]]:
    if isinstance(p, Polyline):
        return [("M", p.pts[0])] + [("L", pt) for pt in p.pts[1:]]
    return p.commands()


def _cmd_points(cmds) -> list[tuple[float, float]]:
    pts = []
    for _, a in cmds:
        pts.extend((a[i], a[i + 1]) for i in range(0, len(a), 2))
    return pts


class _Writer:
    """往一页的 spTree 里按图元顺序写原生形状。"""

    def __init__(self, sp_tree, style, metrics: Metrics, view_id: str):
        self.tree = sp_tree
        self.style = style
        self.m = metrics
        self.vid = view_id
        self.next_id = 2
        self.names: set[str] = set()
        self.group_id: str | None = None      # 当前所在的场景组合编号（写进 descr 的 group=）

    # 公共 -----------------------------------------------------------------
    def _nv(self, parent, wrapper: str, inner: str, p: Prim, *, txbox: bool = False) -> None:
        name = f"{self.vid}--{p.id}"
        if name in self.names:
            raise SceneError(f"{self.vid}：图元编号 {p.id} 重复（页脚编号以 footer. 开头，场景里不要用）")
        self.names.add(name)
        nv = _sub(parent, wrapper)
        _sub(nv, "p:cNvPr", (("id", str(self.next_id)), ("name", name), ("descr", descr_of(p, self.group_id))))
        self.next_id += 1
        c = _sub(nv, inner)
        if txbox:
            c.set("txBox", "1")
        _sub(nv, "p:nvPr")

    def _base_width(self, p: Prim) -> float:
        if isinstance(p, Path) and p.filled:
            return self.style.stroke("thin")
        if getattr(p, "semantic", None) == "time_order":
            return self.style.stroke("thin")      # 先后箭头：细线＋空心箭头，与关系、流向分开（与 SVG 一致）
        return self.style.stroke("thin") if p.layer == "background" else self.style.stroke("default")

    def _fill_color(self, p: Prim) -> str | None:
        paint = self.style.role(p.role)
        if p.status and self.style.status(p.status).fill == "hollow":
            return self.style.color("paper")
        mode = getattr(p, "fill", "role")
        if mode == "none":
            return None
        if mode == "paper":
            return self.style.color("paper")
        return paint.fill

    def _shape_fill(self, sp_pr, p: Prim) -> None:
        color = self._fill_color(p)
        if color is None:
            _sub(sp_pr, "a:noFill")
        else:
            _solid(sp_pr, color)

    def _ln(self, sp_pr, p: Prim, s: float, *, head: bool = False, tail: bool = False) -> None:
        width = self._base_width(p)
        if getattr(p, "emphasis", False):
            width *= self.style.stroke("emphasis_factor")
        dash, cap = "solid", "flat"
        if p.status:
            st = self.style.status(p.status)
            width *= st.width_factor
            dash, cap = st.pptx_dash, LINE_CAP[st.linecap]
        ln = _sub(sp_pr, "a:ln", (("w", str(_emu(width * s))), ("cap", cap)))
        _solid(ln, self.style.role(p.role).stroke)
        _sub(ln, "a:prstDash", (("val", dash),))
        _sub(ln, "a:miter", (("lim", MITER_LIMIT),))
        head_type = "arrow" if getattr(p, "semantic", None) == "time_order" else "triangle"   # arrow = 空心 V 形
        size = (("type", head_type), ("w", _arrow_size(self.style.arrow("width"), width)),
                ("len", _arrow_size(self.style.arrow("length"), width)))
        if head:
            _sub(ln, "a:headEnd", size)
        if tail:
            _sub(ln, "a:tailEnd", size)

    # 分派 -----------------------------------------------------------------
    def emit(self, parent, p: Prim, xf: _Xf) -> tuple[int, int, int, int] | None:
        if isinstance(p, Group):
            return self.group(parent, p, xf)
        if isinstance(p, (Rect, Ellipse, Diamond)):
            return self.shape(parent, p, xf)
        if isinstance(p, Line):
            return self.line(parent, p, xf)
        if isinstance(p, (Polyline, Path)):
            return self.freeform(parent, p, xf)
        if isinstance(p, Text):
            return self.text(parent, p, xf)
        raise SceneError(f"不认识的图元 {p!r}")

    # 各图元 ---------------------------------------------------------------
    def group(self, parent, g: Group, xf: _Xf):
        if _is_empty_group(g):
            return None
        outer = self.group_id
        self.group_id = g.id
        try:
            if not _keeps_group(g):          # 含自由曲线：不建组合，子图元原样按顺序写在当前层
                boxes = [b for b in (self.emit(parent, c, xf) for c in g.children) if b is not None]
                return _union(boxes)
            grp = _sub(parent, "p:grpSp")
            self.group_id = outer
            self._nv(grp, "p:nvGrpSpPr", "p:cNvGrpSpPr", g)
            self.group_id = g.id
            gpr = _sub(grp, "p:grpSpPr")
            boxes = [b for b in (self.emit(grp, c, xf) for c in g.children) if b is not None]
            box = _union(boxes)
            _xfrm(gpr, box, child=True)
            return box
        finally:
            self.group_id = outer

    def shape(self, parent, p: Rect | Ellipse | Diamond, xf: _Xf):
        sp = _sub(parent, "p:sp")
        self._nv(sp, "p:nvSpPr", "p:cNvSpPr", p)
        sp_pr = _sub(sp, "p:spPr")
        box = xf.box(p.box)
        _xfrm(sp_pr, box)
        if isinstance(p, Rect):
            if p.rx > 0:
                _prst(sp_pr, "roundRect", min(50000, int(round(p.rx / min(p.w, p.h) * 100000))))
            else:
                _prst(sp_pr, "rect")
        elif isinstance(p, Ellipse):
            _prst(sp_pr, "ellipse")
        else:
            _prst(sp_pr, "diamond")
        self._shape_fill(sp_pr, p)
        self._ln(sp_pr, p, xf.s)
        return box

    def line(self, parent, p: Line, xf: _Xf):
        x1, y1, x2, y2 = xf.x(p.x1), xf.y(p.y1), xf.x(p.x2), xf.y(p.y2)
        box = (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))
        cxn = _sub(parent, "p:cxnSp")
        self._nv(cxn, "p:nvCxnSpPr", "p:cNvCxnSpPr", p)
        sp_pr = _sub(cxn, "p:spPr")
        _xfrm(sp_pr, box, flip_h=x2 < x1, flip_v=y2 < y1)
        _prst(sp_pr, "line")
        _sub(sp_pr, "a:noFill")
        self._ln(sp_pr, p, xf.s, head=p.arrow_start, tail=p.arrow_end)
        return box

    def freeform(self, parent, p: Polyline | Path, xf: _Xf):
        cmds = [(c, tuple(v for i in range(0, len(a), 2) for v in (xf.x(a[i]), xf.y(a[i + 1]))))
                for c, a in _path_cmds(p)]
        pts = _cmd_points(cmds)
        box = (min(q[0] for q in pts), min(q[1] for q in pts), max(q[0] for q in pts), max(q[1] for q in pts))
        w, h = max(box[2] - box[0], 1), max(box[3] - box[1], 1)
        sp = _sub(parent, "p:sp")
        self._nv(sp, "p:nvSpPr", "p:cNvSpPr", p)
        sp_pr = _sub(sp, "p:spPr")
        _xfrm(sp_pr, box, min_ext=1)
        geo = _sub(sp_pr, "a:custGeom")
        for t in ("a:avLst", "a:gdLst", "a:ahLst", "a:cxnLst"):
            _sub(geo, t)
        _sub(geo, "a:rect", (("l", "0"), ("t", "0"), ("r", "r"), ("b", "b")))
        lst = _sub(geo, "a:pathLst")
        filled = isinstance(p, Path) and p.filled
        attrs = [("w", str(w)), ("h", str(h))]
        if not filled:
            attrs.append(("fill", "none"))
        path = _sub(lst, "a:path", attrs)
        x0, y0 = box[0], box[1]
        tag = {"M": "a:moveTo", "L": "a:lnTo", "C": "a:cubicBezTo"}
        for cmd, a in cmds:
            if cmd == "Z":
                _sub(path, "a:close")
                continue
            el = _sub(path, tag[cmd])
            for i in range(0, len(a), 2):
                _sub(el, "a:pt", (("x", str(a[i] - x0)), ("y", str(a[i + 1] - y0))))
        if filled:
            _solid(sp_pr, self.style.role(p.role).fill, self.style.ribbon_opacity)
        else:
            _sub(sp_pr, "a:noFill")
        self._ln(sp_pr, p, xf.s, head=p.arrow_start, tail=p.arrow_end)
        return box

    def _rpr(self, parent, tag: str, sz: int, bold: bool, color: str, latin: str, ea: str) -> None:
        r = _sub(parent, tag, (("lang", "zh-CN"), ("altLang", "en-US"), ("sz", str(sz)),
                               ("b", "1" if bold else "0"), ("i", "0"), ("dirty", "0")))
        _solid(r, color)
        _sub(r, "a:latin", (("typeface", latin),))
        _sub(r, "a:ea", (("typeface", ea),))
        _sub(r, "a:cs", (("typeface", latin),))

    def text(self, parent, t: Text, xf: _Xf):
        box = xf.box(text_block(t, self.m))
        sp = _sub(parent, "p:sp")
        self._nv(sp, "p:nvSpPr", "p:cNvSpPr", t, txbox=True)
        sp_pr = _sub(sp, "p:spPr")
        _xfrm(sp_pr, box)
        _prst(sp_pr, "rect")
        _sub(sp_pr, "a:noFill")
        ln = _sub(sp_pr, "a:ln")
        _sub(ln, "a:noFill")
        body = _sub(sp, "p:txBody")
        bpr = _sub(body, "a:bodyPr", (("wrap", "none"), ("lIns", "0"), ("tIns", "0"), ("rIns", "0"),
                                       ("bIns", "0"), ("rtlCol", "0"), ("anchor", "t"), ("anchorCtr", "0")))
        _sub(bpr, "a:noAutofit")
        _sub(body, "a:lstStyle")
        sz = _font_cpt(t.size, xf.s)
        spacing = str(int(round(t.line_height * t.size * xf.s * CPT_PER_PX)))
        latin, ea = self.style.pptx_font(t.family)
        color = self.style.role(t.role).text
        bold = t.weight >= 600
        for line in t.lines:
            para = _sub(body, "a:p")
            ppr = _sub(para, "a:pPr", (("marL", "0"), ("indent", "0"), ("algn", TEXT_ALIGN[t.anchor])))
            _sub(_sub(ppr, "a:lnSpc"), "a:spcPts", (("val", spacing),))
            _sub(_sub(ppr, "a:spcBef"), "a:spcPts", (("val", "0"),))
            _sub(_sub(ppr, "a:spcAft"), "a:spcPts", (("val", "0"),))
            _sub(ppr, "a:buNone")
            run = _sub(para, "a:r")
            self._rpr(run, "a:rPr", sz, bold, color, latin, ea)
            _sub(run, "a:t").text = line
            self._rpr(para, "a:endParaRPr", sz, bold, color, latin, ea)
        return box


# ---------------------------------------------------------------------------
# 出图前的把关（不过即抛错，不留半成品）
# ---------------------------------------------------------------------------

def _check_style(style) -> None:
    """PPTX 里事实状态靠预设线型区分：六种状态的 pptx_dash 必须两两不同（转灰度后仍能分清）。"""
    seen: dict[str, str] = {}
    problems = []
    for name in style.statuses():
        st = style.status(name)
        if st.linecap not in LINE_CAP:
            problems.append(f"status.{name}.linecap={st.linecap} 在 PPTX 里没有对应线帽")
        if st.pptx_dash in seen:
            problems.append(f"status.{name} 与 status.{seen[st.pptx_dash]} 的 PPTX 线型同为 {st.pptx_dash}，转灰度后分不清")
        seen[st.pptx_dash] = name
    if style.statuses() and style.status("confirmed").pptx_dash != "solid":
        problems.append("status.confirmed 在 PPTX 里必须是实线（pptx_dash=solid）")
    for fam in ("sans", "serif"):
        latin, ea = style.pptx_font(fam)
        if not latin.strip() or not ea.strip():
            problems.append(f"pptx_fonts.{fam} 的字体名不能为空")
    if problems:
        raise StyleError(f"风格令牌 {style.name} 不能用于 PPTX", problems)


def _walk(prims) -> Iterator[Prim]:
    for p in prims:
        yield p
        if isinstance(p, Group):
            yield from _walk(p.children)


def _validate_page(page: PagePlan, facts: Facts | None, style) -> None:
    problems = []
    ids = [p.id for p in _walk(page.scene.primitives)] + [p.id for p in _walk(page.footer)]
    dup = sorted({i for i in ids if ids.count(i) > 1})
    if dup:
        problems.append(f"图元编号重复：{', '.join(dup)}")
    for p in _walk(page.scene.primitives):
        if p.id.startswith(FOOTER_PREFIX):
            problems.append(f"{p.id}：footer. 开头的编号留给页脚")
        if isinstance(p, Text):
            if p.size < style.min_size - 1e-9:
                problems.append(f"{p.id}：字号 {p.size:g}px 低于下限 {style.min_size:g}px")
            if p.line_height < 1.5 - 1e-9:
                problems.append(f"{p.id}：行高 {p.line_height:g} 低于 1.5")
    if problems:
        raise SceneError(f"{page.view_id}：场景不能出 PPTX", problems)
    external = page.scene.meta_get("audience") in ("judge", "client")
    if facts is not None and external:
        for p in _walk(page.scene.primitives):
            for rid in p.record_ids():
                if rid not in facts:
                    continue
                if facts.is_privacy_restricted(rid):
                    raise ProvenanceError(f"{page.view_id}：对外版 PPTX 不得包含隐私限制记录 {rid}")
                if page.scene.type in ("waterfall", "sankey") and facts.is_confidential(rid):
                    raise ProvenanceError(f"{page.view_id}：对外版 {page.scene.type} PPTX 不得包含保密记录 {rid}")
    for p in list(_walk(page.scene.primitives)) + list(_walk(page.footer)):
        if not isinstance(p, Text):
            continue
        if p.chrome_key is not None:
            want = chrome(p.chrome_key)
        elif p.derived_key is not None:
            want = derived_text(p.derived_key)
        elif facts is not None:
            if external:
                for r in p.refs:
                    if facts.ref_is_restricted_external(r):
                        raise ProvenanceError(f"{page.view_id}：{p.id} 不得在对外版 PPTX 中引用保密/隐私字段 {r}")
            want = compose(facts, p.refs, p.joiner)
        else:
            continue
        if p.content != want:
            raise ProvenanceError(f"{page.view_id}：{p.id} 的文字与来源不符，拒绝出图",
                                  [f"图上“{p.content}”，来源是“{want}”"])


# ---------------------------------------------------------------------------
# 出图
# ---------------------------------------------------------------------------

def _drop_rels(rels, reltype: str) -> None:
    for rid in [k for k, rel in rels.items() if rel.reltype == reltype]:
        rels.pop(rid)


def _setup_presentation(prs, plan: DeckPlan) -> None:
    prs.slide_width = Emu(plan.width_emu)
    prs.slide_height = Emu(plan.height_emu)
    prs._element.sldSz.attrib.pop("type", None)        # 自定义尺寸（模板写的是 screen4x3）
    for el in prs._element.iter(qn("a:defRPr")):        # 新加文字默认按中文校对
        el.set("lang", "zh-CN")
    _drop_rels(prs.part.package._rels, RT.THUMBNAIL)    # 模板缩略图是与本图无关的 JPEG
    _drop_rels(prs.part._rels, RT.PRINTER_SETTINGS)     # 打印机设置二进制
    cp = prs.core_properties
    cp.title = chrome("review.draft")
    cp.author = AUTHOR
    cp.last_modified_by = AUTHOR
    cp.comments = ""
    cp.subject = ""
    cp.keywords = ""
    cp.category = ""
    cp.revision = 1
    cp.created = FIXED_TIME
    cp.modified = FIXED_TIME


def _blank_layout(prs):
    layout = prs.slide_layouts.get_by_name("Blank")
    if layout is None:  # pragma: no cover - python-pptx 1.0.2 默认模板必有
        raise SceneError("PPTX 模板里没有空白版式（Blank）")
    return layout


def _app_xml(plan: DeckPlan) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" '
        'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">'
        f"<TotalTime>0</TotalTime><Words>0</Words><Application>{APPLICATION}</Application>"
        f"<PresentationFormat>{plan.layout}</PresentationFormat><Paragraphs>0</Paragraphs>"
        f"<Slides>{len(plan.pages)}</Slides><Notes>0</Notes><HiddenSlides>0</HiddenSlides><MMClips>0</MMClips>"
        "<ScaleCrop>false</ScaleCrop><LinksUpToDate>false</LinksUpToDate><SharedDoc>false</SharedDoc>"
        "<HyperlinksChanged>false</HyperlinksChanged><AppVersion>16.0000</AppVersion></Properties>"
    ).encode("utf-8")


def _theme_fonts(data: bytes, style) -> bytes:
    """主题字体改成风格令牌的 PPTX 字体（用户在 PowerPoint/WPS 里新加的文字也默认用它）。"""
    root = etree.fromstring(data, _SAFE_PARSER)
    latin, ea = style.pptx_font("sans")
    for tag in ("a:majorFont", "a:minorFont"):
        for f in root.iter(qn(tag)):
            for child, face in (("a:latin", latin), ("a:ea", ea)):
                node = f.find(qn(child))
                if node is not None:
                    node.set("typeface", face)
            for node in f.findall(qn("a:font")):
                if node.get("script") == "Hans":
                    node.set("typeface", ea)
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def _normalize_package(raw: bytes, plan: DeckPlan, style) -> bytes:
    """压缩包归一化：条目排序、时间戳固定、压缩参数固定；重写 app.xml、主题字体。"""
    payload: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(raw)) as src:
        for info in src.infolist():
            if info.is_dir():
                continue
            name, data = info.filename, src.read(info)
            if name == "docProps/app.xml":
                data = _app_xml(plan)
            elif re.fullmatch(r"ppt/theme/theme\d+\.xml", name):
                data = _theme_fonts(data, style)
            payload[name] = data
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=ZIP_LEVEL) as dst:
        for name in sorted(payload):
            zi = zipfile.ZipInfo(name, date_time=ZIP_DATE)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.create_system = ZIP_CREATE_SYSTEM
            zi.external_attr = ZIP_EXTERNAL_ATTR   # 写 0 会被 zipfile 改成 0o600<<16，所以显式固定
            dst.writestr(zi, payload[name], compress_type=zipfile.ZIP_DEFLATED, compresslevel=ZIP_LEVEL)
    return out.getvalue()


def build(scenes, style, facts: Facts | None = None, *, metrics: Metrics | None = None,
          verify: bool = True) -> bytes:
    """场景 -> PPTX 字节。verify=True（默认）时出图后立即用 check_pptx 复核，有 error 抛 CheckFailed。"""
    scenes = _as_scenes(scenes)
    m = metrics or default_metrics()
    _check_style(style)
    plan = plan_deck(scenes, style, facts, m)
    for page in plan.pages:
        _validate_page(page, facts, style)
    prs = Presentation()
    _setup_presentation(prs, plan)
    blank = _blank_layout(prs)
    paper = style.color("paper").lstrip("#")
    for page in plan.pages:
        slide = prs.slides.add_slide(blank)
        slide._element.cSld.set("name", page.view_id)
        slide.background.fill.solid()
        slide.background.fill.fore_color.rgb = RGBColor.from_string(paper)
        tree = slide.shapes._spTree
        w = _Writer(tree, style, m, page.view_id)
        xf = _Xf(page.scale, page.ox, page.oy)
        for p in page.scene.primitives:
            w.emit(tree, p, xf)
        for p in page.footer:
            w.emit(tree, p, _IDENT)
    buf = io.BytesIO()
    prs.save(buf)
    data = _normalize_package(buf.getvalue(), plan, style)
    if verify:
        errs = errors(check_pptx(data, scenes, facts=facts, style=style, metrics=m))
        if errs:
            raise CheckFailed(f"PPTX 复核未通过（{len(errs)} 项错误）", [str(f) for f in errs], findings=errs)
    return data


def render(scenes, style, out_path, facts: Facts | None = None, *, metrics: Metrics | None = None) -> FsPath:
    """场景 -> PPTX 文件（每张图一页）。先在内存里生成并复核，通过后才原子写入 out_path；返回 out_path。

    facts 可选但 CLI 应当传：有它页脚才列出处文书，渲染前、复核时才能逐字核对事实表文字。
    """
    data = build(scenes, style, facts, metrics=metrics)
    out = FsPath(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(out, data)
    return out


def _atomic_write(out: FsPath, data: bytes) -> None:
    """先写同目录临时文件再改名：要么是完整的新文件，要么原样不动。权限按 umask（不用 mkstemp 的 0600）。"""
    for i in range(1000):
        tmp = out.with_name(f".{out.name}.{os.getpid()}.{i}.tmp")
        try:
            fh = open(tmp, "xb")
        except FileExistsError:
            continue
        try:
            with fh:
                fh.write(data)
            os.replace(tmp, out)
            return
        finally:
            if tmp.exists():
                tmp.unlink()
    raise OSError(f"无法在 {out.parent} 建临时文件")


# ---------------------------------------------------------------------------
# 检查（只查不改）
# ---------------------------------------------------------------------------

def _f(code: str, message: str, severity: str = "error", prims: Sequence[str] = ()) -> Finding:
    return Finding(code, severity, message, tuple(prims))


_FORBIDDEN_PARTS = [
    (re.compile(r"vbaproject|vbadata", re.I), "pptx.macro", "宏工程"),
    (re.compile(r"activex", re.I), "pptx.macro", "ActiveX 控件"),
    (re.compile(r"(^|/)embeddings/|oleobject", re.I), "pptx.macro", "嵌入的 OLE 对象"),
    (re.compile(r"customui", re.I), "pptx.macro", "自定义功能区（常与宏同用）"),
    (re.compile(r"\.bin$", re.I), "pptx.macro", "二进制部件"),
    (re.compile(r"(^|/)media/", re.I), "pptx.picture", "媒体部件"),
    (re.compile(r"\.(png|jpe?g|gif|bmp|tiff?|emf|wmf|svg|webp|ico|mp4|mov|wav|mp3|m4a|avi|wmv)$", re.I),
     "pptx.picture", "图片或音视频部件"),
    (re.compile(r"(^|/)fonts/|\.fntdata$|\.odttf$", re.I), "pptx.external", "嵌入字体（交付件只用系统字体名）"),
]
_BAD_CT = [
    (re.compile(r"macroenabled|vbaproject|vbadata|activex|ole", re.I), "pptx.macro"),
    (re.compile(r"^(image|audio|video)/", re.I), "pptx.picture"),
]
_BAD_REL = [
    (re.compile(r"/(hyperlink|attachedTemplate|frame)$"), "pptx.external"),
    (re.compile(r"/(image|audio|video|media|oleObject|package|control|vbaProject|font)$"), "pptx.picture"),
]
_SLIDE_FORBIDDEN = {
    "pic": ("pptx.picture", "图片 p:pic"),
    "blip": ("pptx.picture", "图片引用 a:blip"),
    "blipFill": ("pptx.picture", "图片填充 a:blipFill"),
    "oleObj": ("pptx.macro", "OLE 对象"),
    "graphicFrame": ("pptx.foreign_shape", "图表/表格/OLE 框架"),
    "contentPart": ("pptx.foreign_shape", "墨迹等外来内容"),
    "AlternateContent": ("pptx.foreign_shape", "mc:AlternateContent"),
    "videoFile": ("pptx.picture", "视频"),
    "audioFile": ("pptx.picture", "音频"),
    "quickTimeFile": ("pptx.picture", "视频"),
    "hlinkClick": ("pptx.external", "超链接"),
    "hlinkHover": ("pptx.external", "超链接"),
    "hlinkMouseOver": ("pptx.external", "超链接"),
    "fld": ("pptx.text_field", "域字段（文字会被程序改写）"),
}
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_REL_ATTRS = {f"{{{_R_NS}}}link", f"{{{_R_NS}}}embed", f"{{{_R_NS}}}pict", f"{{{_R_NS}}}href"}


def _local(el) -> str:
    return etree.QName(el).localname if isinstance(el.tag, str) else ""


def _check_package(data: bytes) -> tuple[list[Finding], dict[str, bytes] | None]:
    out: list[Finding] = []
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError) as exc:
        return [_f("pptx.unreadable", f"不是合法的压缩包：{exc}")], None
    with zf:
        infos = zf.infolist()
        names = [i.filename for i in infos]
        if len(names) != len(set(names)):
            out.append(_f("pptx.zip_duplicate", "压缩包里有重名条目"))
        if names != sorted(names):
            out.append(_f("pptx.zip_order", "压缩包条目没有按名称排序（确定性）"))
        stamps = sorted({i.date_time for i in infos if i.date_time != ZIP_DATE})
        if stamps:
            out.append(_f("pptx.zip_time", f"压缩包条目时间戳不是固定的 1980-01-01（见 {stamps[0]}）"))
        if any(i.compress_type != zipfile.ZIP_DEFLATED for i in infos):
            out.append(_f("pptx.zip_compression", "压缩包条目的压缩方式不统一"))
        payload = {i.filename: zf.read(i) for i in infos if not i.is_dir()}
    for name in sorted(payload):
        for rx, code, what in _FORBIDDEN_PARTS:
            if rx.search(name):
                out.append(_f(code, f"包里有{what}：{name}"))
    ct_raw = payload.get("[Content_Types].xml")
    if ct_raw is None:
        out.append(_f("pptx.unreadable", "缺少 [Content_Types].xml"))
        return out, None
    try:
        ct = etree.fromstring(ct_raw, _SAFE_PARSER)
    except etree.XMLSyntaxError as exc:
        return out + [_f("pptx.unreadable", f"[Content_Types].xml 解析失败：{exc}")], None
    main = [el.get("ContentType") for el in ct if el.get("PartName") == "/ppt/presentation.xml"]
    if main != [PRESENTATION_CT]:
        out.append(_f("pptx.not_pptx", f"主文档的内容类型不是普通演示文稿：{main}"))
    for el in ct:
        v = el.get("ContentType") or ""
        for rx, code in _BAD_CT:
            if rx.search(v):
                out.append(_f(code, f"内容类型不允许：{v}"))
    for name in sorted(payload):
        if not (name.endswith(".xml") or name.endswith(".rels")) or name == "[Content_Types].xml":
            continue
        try:
            root = etree.fromstring(payload[name], _SAFE_PARSER)
        except etree.XMLSyntaxError as exc:
            out.append(_f("pptx.unreadable", f"{name} 解析失败：{exc}"))
            continue
        is_rels = name.endswith(".rels")
        for el in root.iter():
            if not isinstance(el.tag, str):
                continue
            if is_rels:
                if (el.get("TargetMode") or "").lower() == "external":
                    out.append(_f("pptx.external", f"{name}：外部关系 → {el.get('Target')}"))
                for rx, code in _BAD_REL:
                    if rx.search(el.get("Type") or ""):
                        out.append(_f(code, f"{name}：不允许的关系类型 {el.get('Type')}"))
                continue
            loc = _local(el)
            if name.startswith("ppt/slides/") and loc in _SLIDE_FORBIDDEN:
                code, what = _SLIDE_FORBIDDEN[loc]
                out.append(_f(code, f"{name}：幻灯片里有{what}"))
            for k, v in el.attrib.items():
                if k in _REL_ATTRS:
                    out.append(_f("pptx.external", f"{name}：<{loc}> 引用了关系 {etree.QName(k).localname}={v}"))
                elif _URL_RE.search(v) and not (k == "uri" and v.startswith("http://schemas.")):
                    out.append(_f("pptx.external", f"{name}：<{loc} {etree.QName(k).localname}> 含网址 {v[:80]}"))
            for txt in (el.text, el.tail):
                if txt and _URL_RE.search(txt):
                    out.append(_f("pptx.external", f"{name}：文字里有网址 {txt.strip()[:80]}"))
    return out, payload


def _kind(el) -> str | None:
    tag = _local(el)
    if tag == "grpSp":
        return "group"
    sp_pr = el.find(qn("p:spPr"))
    prst = None
    if sp_pr is not None and sp_pr.find(qn("a:prstGeom")) is not None:
        prst = sp_pr.find(qn("a:prstGeom")).get("prst")
    if tag == "cxnSp":
        return "line" if prst == "line" else None
    if tag != "sp":
        return None
    nv = el.find(qn("p:nvSpPr"))
    if nv is None or nv.find(qn("p:nvPr")) is None or nv.find(qn("p:nvPr")).find(qn("p:ph")) is not None:
        return None
    if nv.find(qn("p:cNvSpPr")) is not None and nv.find(qn("p:cNvSpPr")).get("txBox") == "1":
        return "text" if prst == "rect" else None
    if sp_pr is not None and sp_pr.find(qn("a:custGeom")) is not None:
        return "freeform"
    return prst if prst in ("rect", "roundRect", "ellipse", "diamond") else None


def _cnv(el):
    for wrapper in ("p:nvSpPr", "p:nvCxnSpPr", "p:nvGrpSpPr", "p:nvPicPr", "p:nvGraphicFramePr"):
        nv = el.find(qn(wrapper))
        if nv is not None:
            return nv.find(qn("p:cNvPr"))
    return None


@dataclass(frozen=True)
class _Actual:
    el: object
    name: str
    kind: str | None
    descr: dict[str, str] | None
    geom: tuple[int, int, int, int] | None   # 形状/组：(x0, y0, x1, y1)；连线：(起x, 起y, 止x, 止y)
    lines: tuple[str, ...] | None


def _xfrm_of(el) -> tuple[int, int, int, int, bool, bool] | None:
    holder = el.find(qn("p:grpSpPr")) if _local(el) == "grpSp" else el.find(qn("p:spPr"))
    x = holder.find(qn("a:xfrm")) if holder is not None else None
    if x is None or x.find(qn("a:off")) is None or x.find(qn("a:ext")) is None:
        return None
    off, ext = x.find(qn("a:off")), x.find(qn("a:ext"))
    return (int(off.get("x")), int(off.get("y")), int(ext.get("cx")), int(ext.get("cy")),
            x.get("flipH") == "1", x.get("flipV") == "1")


def _actual(el) -> _Actual:
    cnv = _cnv(el)
    name = cnv.get("name", "") if cnv is not None else ""
    descr = parse_descr(cnv.get("descr")) if cnv is not None else None
    kind = _kind(el)
    xf = _xfrm_of(el)
    geom = None
    if xf is not None:
        x, y, cx, cy, fh, fv = xf
        if kind == "line":
            bx, ex = (x + cx, x) if fh else (x, x + cx)
            by, ey = (y + cy, y) if fv else (y, y + cy)
            geom = (bx, by, ex, ey)
        else:
            geom = (x, y, x + cx, y + cy)
    lines = None
    body = el.find(qn("p:txBody"))
    if body is not None:
        lines = tuple("".join(t.text or "" for r in p.findall(qn("a:r")) for t in r.findall(qn("a:t")))
                      for p in body.findall(qn("a:p")))
    return _Actual(el, name, kind, descr, geom, lines)


def _walk_xml(parent) -> Iterator:
    for el in parent:
        tag = _local(el)
        if tag in ("nvGrpSpPr", "grpSpPr", "extLst", ""):
            continue
        yield el
        if tag == "grpSp":
            yield from _walk_xml(el)


def _check_textbox(where: str, a: _Actual, style, facts: Facts | None, *,
                   chart_type: str | None = None, date_range=None, audience: str | None = None) -> list[Finding]:
    out: list[Finding] = []
    el = a.el
    nv = el.find(qn("p:nvSpPr"))
    locks = nv.find(qn("p:cNvSpPr")).find(qn("a:spLocks"))
    if locks is not None and locks.get("noTextEdit") == "1":
        out.append(_f("pptx.text_locked", f"{where}：文本框锁定了文字编辑", prims=(a.name,)))
    body = el.find(qn("p:txBody"))
    if body is None:
        return out + [_f("pptx.text_missing", f"{where}：文本框没有文字", prims=(a.name,))]
    bpr = body.find(qn("a:bodyPr"))
    if bpr is None or bpr.get("wrap") != "none":
        out.append(_f("pptx.text_wrap", f"{where}：没有关闭自动换行（wrap 应为 none）", prims=(a.name,)))
    if bpr is None or bpr.find(qn("a:noAutofit")) is None or bpr.find(qn("a:normAutofit")) is not None \
            or bpr.find(qn("a:spAutoFit")) is not None:
        out.append(_f("pptx.text_autofit", f"{where}：没有关闭自动缩放（应为 a:noAutofit）", prims=(a.name,)))
    min_sz = int(round(style.min_size * CPT_PER_PX))
    paras = body.findall(qn("a:p"))
    if not paras or any(not ln for ln in (a.lines or ())):
        out.append(_f("pptx.text_empty_line", f"{where}：有空段落（每一行都应是一个非空段落）", prims=(a.name,)))
    for para in paras:
        for child in para:
            if _local(child) in ("br", "fld"):
                out.append(_f("pptx.text_field", f"{where}：段落里有 <a:{_local(child)}>，应一行一段", prims=(a.name,)))
        spc = para.find(f"{qn('a:pPr')}/{qn('a:lnSpc')}/{qn('a:spcPts')}")
        sizes = [int(r.get("sz") or 0) for r in para.iter(qn("a:rPr"))]
        if spc is None or not sizes or int(spc.get("val") or 0) < 1.5 * max(sizes) - 1:
            out.append(_f("pptx.text_line_height", f"{where}：行距不是固定磅值或低于 1.5 倍字号", prims=(a.name,)))
        for r in para.findall(qn("a:r")):
            rpr = r.find(qn("a:rPr"))
            latin = rpr.find(qn("a:latin")) if rpr is not None else None
            ea = rpr.find(qn("a:ea")) if rpr is not None else None
            if rpr is None or latin is None or ea is None or not latin.get("typeface") or not ea.get("typeface"):
                out.append(_f("pptx.text_font", f"{where}：文字没有同时设西文（latin）和东亚（ea）字体", prims=(a.name,)))
                continue
            if not rpr.get("lang"):
                out.append(_f("pptx.text_font", f"{where}：文字没有设语言", prims=(a.name,)))
            try:
                sz = int(rpr.get("sz") or "0")
            except ValueError:
                sz = 0
            if sz < min_sz:
                out.append(_f("pptx.text_size", f"{where}：字号 {sz / 100:g}pt 低于下限 {min_sz / 100:g}pt", prims=(a.name,)))
    d = a.descr
    src_cnt = int("fill" in d) + int("chrome" in d) + int("derived" in d) if d is not None else 0
    if d is None or src_cnt != 1:
        out.append(_f("pptx.text_unsourced",
                      f"{where}：文本框没有出处（descr 里应正好有 fill=、chrome= 或 derived= 之一）",
                      prims=(a.name,)))
        return out
    actual = "".join(a.lines or ())
    try:
        if "chrome" in d:
            want = chrome(d["chrome"])
        elif "derived" in d:
            if "joiner" in d:
                out.append(_f("derived.mixed_with_fact", f"{where}：派生刻度文本框不得带 joiner", prims=(a.name,)))
            if (d.get("ref") or "").strip():
                out.append(_f("derived.mixed_with_fact", f"{where}：派生刻度文本框不得带 ref（不与事实混排）",
                              prims=(a.name,)))
            if facts is not None:
                for code, msg in check_derived_key_bounds(d["derived"], chart_type, d.get("role"), date_range):
                    out.append(_f(code, f"{where}：{msg}", prims=(a.name,)))
            else:
                if d.get("role") not in ("tick", "axis"):
                    out.append(_f("derived.mixed_with_fact",
                                  f"{where}：派生刻度 {d['derived']} 仅限 tick/axis 角色", prims=(a.name,)))
                if chart_type is not None and chart_type not in ("timeline", "gantt"):
                    out.append(_f("derived.unsupported_chart",
                                  f"{where}：{chart_type} 图不允许使用时间轴派生刻度 {d['derived']}", prims=(a.name,)))
            want = derived_text(d["derived"])
        elif facts is not None:
            external = audience in ("judge", "client")
            for r in d["fill"].split(","):
                pr = parse_ref(r)
                if pr.kind == "record" and pr.path and pr.path[0] == "gap_reason":
                    out.append(_f("pptx.gap_reason_on_chart",
                                  f"{where}：PPTX 不得引用 {r}（gap_reason 不得上幻灯片）", prims=(a.name,)))
                if external and facts.ref_is_restricted_external(r):
                    out.append(_f("pptx.confidential_leak",
                                  f"{where}：对外版（{audience}）PPTX 不得引用保密或隐私限制字段 {r}", prims=(a.name,)))
            want = compose(facts, tuple(d["fill"].split(",")), d.get("joiner"))
        else:
            return out
    except LV4Error as exc:
        return out + [_f("pptx.text_bad_source", f"{where}：出处取不到（{exc.message}）", prims=(a.name,))]
    if actual != want:
        out.append(_f("pptx.text_mismatch", f"{where}：文本框显示“{actual}”，来源是“{want}”", prims=(a.name,)))
    return out


def _check_line_style(where: str, a: _Actual, style) -> list[Finding]:
    sp_pr = a.el.find(qn("p:spPr"))
    ln = sp_pr.find(qn("a:ln")) if sp_pr is not None else None
    if ln is None or ln.find(qn("a:noFill")) is not None:
        return [_f("pptx.line_style", f"{where}：形状没有线条", prims=(a.name,))]
    dash = ln.find(qn("a:prstDash"))
    got = (dash.get("val") if dash is not None else None, ln.get("cap"))
    st = (a.descr or {}).get("status")
    if st:
        s = style.status(st)
        want = (s.pptx_dash, LINE_CAP[s.linecap])
    else:
        want = ("solid", "flat")
    if ln.find(qn("a:custDash")) is not None or got != want:
        return [_f("pptx.line_style", f"{where}：线型 {got} 与事实状态 {st or '无'} 应有的 {want} 不符", prims=(a.name,))]
    return []


def _check_slide(idx: int, slide, style, facts: Facts | None,
                 chart_type: str | None = None, audience: str | None = None) -> tuple[list[Finding], list[_Actual]]:
    out: list[Finding] = []
    where0 = f"第 {idx + 1} 页"
    tree = slide.shapes._spTree
    actual = [_actual(el) for el in _walk_xml(tree)]
    slide_rids: list[str] = []
    slide_date_refs: list[str] = []
    slide_chart_type = chart_type
    slide_audience = audience
    for a in actual:
        d = a.descr or {}
        if slide_chart_type is None and d.get("data-chart-type"):
            slide_chart_type = d["data-chart-type"]
        if slide_audience is None and d.get("data-audience"):
            slide_audience = d["data-audience"]
        if d.get("ref"):
            for r in d["ref"].split(","):
                if r and r not in slide_rids:
                    slide_rids.append(r)
        if d.get("data-date-ref"):
            slide_date_refs.append(d["data-date-ref"])
    if facts is not None and slide_audience in ("judge", "client"):
        for r in slide_rids:
            if r not in facts:
                continue
            if facts.is_privacy_restricted(r):
                out.append(_f("pptx.privacy_leak", f"{where0}：对外版（{slide_audience}）PPTX 不得包含隐私限制记录 {r}"))
            elif slide_chart_type in ("waterfall", "sankey") and facts.is_confidential(r):
                out.append(_f("pptx.confidential_leak",
                              f"{where0}：对外版（{slide_audience}）{slide_chart_type} PPTX 不得包含保密记录 {r}"))
    date_range = fact_date_bounds(facts, slide_rids, slide_date_refs) if facts is not None else None
    ids: list[str] = []
    review = False
    unconfirmed = False
    for a in actual:
        where = f"{where0} {a.name or '(无名)'}"
        cnv = _cnv(a.el)
        if cnv is not None:
            ids.append(cnv.get("id"))
            if cnv.get("hidden") in ("1", "true"):
                out.append(_f("pptx.hidden", f"{where}：形状被设为隐藏", prims=(a.name,)))
        if a.kind is None:
            out.append(_f("pptx.foreign_shape", f"{where}：不是本引擎会写的原生形状（{_local(a.el)}），"
                                                 "可能是图片、占位符、图表或表格", prims=(a.name,)))
            continue
        if a.descr is None:
            out.append(_f("pptx.no_provenance", f"{where}：形状没有 lv4 出处串（descr）", prims=(a.name,)))
        if a.kind == "text":
            out.extend(_check_textbox(where, a, style, facts, chart_type=slide_chart_type, date_range=date_range,
                                      audience=slide_audience))
            if (a.descr or {}).get("chrome") == "review.draft":
                review = True
            if (a.descr or {}).get("chrome") == "review.unconfirmed":
                unconfirmed = True
        elif a.kind != "group":
            out.extend(_check_line_style(where, a, style))
    if len(ids) != len(set(ids)):
        out.append(_f("pptx.duplicate_id", f"{where0}：形状编号（cNvPr id）重复"))
    for t in tree.iter(qn("a:t")):
        anc = t.getparent()
        while anc is not None and _local(anc) not in ("sp", "spTree"):
            anc = anc.getparent()
        ok = anc is not None and _local(anc) == "sp" and _kind(anc) == "text"
        if not ok:
            out.append(_f("pptx.text_not_in_textbox", f"{where0}：文字“{(t.text or '')[:20]}”不在文本框里"))
    if facts is not None and slide_audience == "board":
        badge = required_board_badge(facts, slide_rids)
        if badge and not any(a.kind == "text" and (a.descr or {}).get("chrome") == badge
                             and a.name.endswith("--footer.board.conf") for a in actual):
            out.append(_f("pptx.confidential_unmarked", f"{where0}：作战板页脚缺少保密标注 {badge}"))
    if not review:
        out.append(_f("pptx.no_review_mark", f"{where0}：没有“审阅稿”字样"))
    if facts is not None and not facts.frozen and not unconfirmed:
        out.append(_f("pptx.no_unconfirmed_mark", f"{where0}：事实表未冻结（frozen=false），页脚必须标“事实未确认”"))
    return out, actual


@dataclass(frozen=True)
class _Expected:
    name: str
    kind: str
    geom: tuple[int, int, int, int]
    lines: tuple[str, ...] | None


def _expected(view_id: str, prims, xf: _Xf, m: Metrics) -> Iterator[_Expected]:
    def rec(p) -> tuple[list[_Expected], tuple[int, int, int, int] | None]:
        name = f"{view_id}--{p.id}"
        if isinstance(p, Group):
            if _is_empty_group(p):
                return [], None
            items, boxes = [], []
            for c in p.children:
                sub, b = rec(c)
                items.extend(sub)
                if b is not None:
                    boxes.append(b)
            box = _union(boxes)
            if not _keeps_group(p):
                return items, box
            return [_Expected(name, "group", box, None)] + items, box
        if isinstance(p, Rect):
            box = xf.box(p.box)
            return [_Expected(name, "roundRect" if p.rx > 0 else "rect", box, None)], box
        if isinstance(p, (Ellipse, Diamond)):
            box = xf.box(p.box)
            return [_Expected(name, "ellipse" if isinstance(p, Ellipse) else "diamond", box, None)], box
        if isinstance(p, Line):
            x1, y1, x2, y2 = xf.x(p.x1), xf.y(p.y1), xf.x(p.x2), xf.y(p.y2)
            return [_Expected(name, "line", (x1, y1, x2, y2), None)], (min(x1, x2), min(y1, y2), max(x1, x2),
                                                                        max(y1, y2))
        if isinstance(p, (Polyline, Path)):
            pts = [(xf.x(x), xf.y(y)) for x, y in _cmd_points(_path_cmds(p))]
            box = (min(q[0] for q in pts), min(q[1] for q in pts), max(q[0] for q in pts), max(q[1] for q in pts))
            shown = (box[0], box[1], box[0] + max(box[2] - box[0], 1), box[1] + max(box[3] - box[1], 1))
            return [_Expected(name, "freeform", shown, None)], box
        if isinstance(p, Text):
            box = xf.box(text_block(p, m))
            return [_Expected(name, "text", box, p.lines)], box
        raise SceneError(f"不认识的图元 {p!r}")

    for p in prims:
        items, _ = rec(p)
        yield from items


def _check_against_plan(idx: int, actual: list[_Actual], page: PagePlan, m: Metrics) -> list[Finding]:
    out: list[Finding] = []
    where0 = f"第 {idx + 1} 页（{page.view_id}）"
    exp = list(_expected(page.view_id, page.scene.primitives, _Xf(page.scale, page.ox, page.oy), m))
    exp += list(_expected(page.view_id, page.footer, _IDENT, m))
    if [e.name for e in exp] != [a.name for a in actual]:
        want, got = [e.name for e in exp], [a.name for a in actual]
        i = next((k for k in range(min(len(want), len(got))) if want[k] != got[k]), min(len(want), len(got)))
        out.append(_f("pptx.inventory",
                      f"{where0}：形状清单与场景不符（应 {len(want)} 个，实 {len(got)} 个；第 {i + 1} 个起不同："
                      f"应为 {want[i:i + 2]}，实为 {got[i:i + 2]}）"))
        return out
    counts_e: dict[str, int] = {}
    counts_a: dict[str, int] = {}
    for e, a in zip(exp, actual):
        counts_e[e.kind] = counts_e.get(e.kind, 0) + 1
        counts_a[str(a.kind)] = counts_a.get(str(a.kind), 0) + 1
        where = f"{where0} {e.name}"
        if a.kind != e.kind:
            out.append(_f("pptx.inventory", f"{where}：应为 {e.kind}，实为 {a.kind}", prims=(e.name,)))
            continue
        if a.geom is None or any(abs(u - v) > GEOMETRY_TOL_EMU for u, v in zip(a.geom, e.geom)):
            out.append(_f("pptx.geometry", f"{where}：位置 {a.geom} 与场景换算的 {e.geom} 不符（容差 "
                                           f"{GEOMETRY_TOL_EMU} EMU）", prims=(e.name,)))
        if e.lines is not None and a.lines != e.lines:
            out.append(_f("pptx.text_lines", f"{where}：文本框各段 {a.lines} ≠ 场景各行 {e.lines}", prims=(e.name,)))
    if counts_e != counts_a:  # pragma: no cover - 名称与种类逐个相符时计数必相等
        out.append(_f("pptx.inventory", f"{where0}：形状计数 {counts_a} ≠ 场景 {counts_e}"))
    return out


def inventory(source) -> list[dict[str, object]]:
    """产物里每页的形状计数（按种类），便于报告与人工核对。"""
    data = source if isinstance(source, bytes) else FsPath(source).read_bytes()
    prs = Presentation(io.BytesIO(data))
    out = []
    for slide in prs.slides:
        counts = {k: 0 for k in SHAPE_KINDS}
        counts["other"] = 0
        for el in _walk_xml(slide.shapes._spTree):
            counts[_kind(el) or "other"] += 1
        out.append({"name": slide._element.cSld.get("name"), "counts": counts})
    return out


def check_pptx(source, scenes=None, *, facts: Facts | None = None, style=None,
               metrics: Metrics | None = None) -> list[Finding]:
    """复核 PPTX 产物（文件路径或字节），返回 Finding 列表。见模块说明第五节。"""
    data = source if isinstance(source, bytes) else FsPath(source).read_bytes()
    style = style or load_style("base")
    m = metrics or default_metrics()
    out, payload = _check_package(data)
    if payload is None:
        return out
    try:
        prs = Presentation(io.BytesIO(data))
    except Exception as exc:  # python-pptx 打不开的一律视为不合格
        return out + [_f("pptx.unreadable", f"python-pptx 打不开：{type(exc).__name__}: {exc}")]
    slides = list(prs.slides)
    plan = None
    if scenes is not None:
        try:
            plan = plan_deck(scenes, style, facts, m)
        except LV4Error as exc:
            return out + [_f("pptx.plan", f"无法按场景重算版式：{exc.message}")]
        if len(slides) != len(plan.pages):
            out.append(_f("pptx.slide_count", f"幻灯片 {len(slides)} 页，场景 {len(plan.pages)} 张"))
        if (prs.slide_width, prs.slide_height) != (plan.width_emu, plan.height_emu):
            out.append(_f("pptx.slide_size", f"幻灯片尺寸 {prs.slide_width}×{prs.slide_height} EMU，按规则应为 "
                                             f"{plan.width_emu}×{plan.height_emu}（{plan.layout}）"))
    if prs.slide_width > MAX_SLIDE_PX * EMU_PER_PX or prs.slide_height > MAX_SLIDE_PX * EMU_PER_PX:
        out.append(_f("pptx.slide_size", "幻灯片超过 PowerPoint 最大尺寸"))
    for i, slide in enumerate(slides):
        ctype = plan.pages[i].scene.type if plan is not None and i < len(plan.pages) else None
        aud = plan.pages[i].scene.meta_get("audience") if plan is not None and i < len(plan.pages) else None
        found, actual = _check_slide(i, slide, style, facts, chart_type=ctype, audience=aud)
        out.extend(found)
        if plan is not None and i < len(plan.pages):
            if slide._element.cSld.get("name") != plan.pages[i].view_id:
                out.append(_f("pptx.inventory", f"第 {i + 1} 页应为 {plan.pages[i].view_id}，"
                                                f"实为 {slide._element.cSld.get('name')}"))
            out.extend(_check_against_plan(i, actual, plan.pages[i], m))
    return out


def assert_pptx_clean(source, scenes=None, *, facts: Facts | None = None, style=None,
                      metrics: Metrics | None = None) -> None:
    """check_pptx 有 error 即抛 CheckFailed。"""
    found = check_pptx(source, scenes, facts=facts, style=style, metrics=metrics)
    errs = errors(found)
    if errs:
        raise CheckFailed(f"PPTX 复核未通过（{len(errs)} 项错误）", [str(f) for f in errs], findings=found)
