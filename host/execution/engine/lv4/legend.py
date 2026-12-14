"""收尾：给排版产出的场景加标题带和图例带（统一在这里做，三个渲染器都只画图元，不各自画图例）。

流程：layout / validate_geometry → finalize → check_scene → render_svg / render_pptx / render_html。
排版代码不要自己画标题和图例；需要时在 Scene.legend 里声明条目，留空则按图上用到的状态和角色自动生成。
"""
from __future__ import annotations

from .errors import SceneError
from .fill import chrome, chrome_point, chrome_slot, fill_slot
from .measure import LEGAL_TERMS, Metrics, default_metrics
from .model import RID_RE, VISUAL_STATUSES, Facts, View
from .scene import CONNECTORS, Box, Group, LegendItem, Line, Rect, Scene, Text, first_baseline, translate


def derive_legend(scene: Scene, style) -> tuple[LegendItem, ...]:
    """按图上实际用到的事实状态、（需要图例的）角色色、先后箭头和标的物直连语义生成图例条目，顺序固定。"""
    statuses: set[str] = set()
    roles: set[str] = set()
    has_time_order = False
    has_direct_asset = False
    for p in scene.leaves():
        if isinstance(p, Text) or p.layer not in ("node", "connector"):
            continue
        if p.status:
            statuses.add(p.status)
        if style.has_role(p.role) and style.role(p.role).legend:
            roles.add(p.role)
        if isinstance(p, CONNECTORS) and p.semantic == "time_order" and (p.arrow_start or p.arrow_end):
            has_time_order = True
        if isinstance(p, CONNECTORS) and p.data_get("org") == "direct-edge":
            has_direct_asset = True
    items = [LegendItem("status", s) for s in VISUAL_STATUSES if s in statuses]
    items += [LegendItem("role", r) for r in style.roles() if r in roles]
    if has_time_order:
        items.append(LegendItem("semantic", "time_order"))
    if has_direct_asset:
        items.append(LegendItem("semantic", "asset_link"))
    return tuple(items)


def legend_label_key(item: LegendItem, style) -> str:
    if item.kind == "status":
        return style.status(item.key).legend
    if item.kind == "semantic" and item.key == "time_order":
        return "legend.time_order"
    if item.kind == "semantic" and item.key == "asset_link":
        return "legend.asset_link"
    if item.key.startswith("party."):
        return "role." + item.key[len("party."):]
    if item.key.startswith("obj."):
        return "kind." + item.key[len("obj."):]
    raise SceneError(f"图例条目 {item} 没有对应的固定用语")


def title_source(title_ref: str) -> tuple[tuple[str, ...], str | None]:
    """title_ref -> (refs, chrome_key)。"""
    if title_ref.startswith("TITLE:"):
        return (), "title." + title_ref[len("TITLE:"):]
    if RID_RE.match(title_ref):
        return (title_ref + ".label",), None
    return (title_ref,), None


def finalize(scene: Scene, facts: Facts, view: View | None, style, metrics: Metrics | None = None, *,
             title: bool = True, legend: bool = True) -> Scene:
    """加标题带（顶部，原图元整体下移）和图例带（底部）。返回新场景；同一场景只能收尾一次。"""
    if scene.meta_get("finalized"):
        raise SceneError(f"{scene.view_id} 已经收尾过")
    m = metrics or default_metrics()
    margin = style.spacing("margin")
    prims = list(scene.primitives)
    height = scene.height
    meta = list(scene.meta)
    lh = style.line_height
    audience = view.audience if view is not None else scene.meta_get("audience")
    # 顶部角标：未冻结事实表标“事实未确认”；作战板含法院调取保密材料或隐私限制记录时，单独导出的 SVG/PNG 也带“保密”角标
    badge_keys: list[str] = []
    if not facts.frozen:
        badge_keys.append("review.unconfirmed")
    if audience == "board":
        sc_rids = [r for r in scene.record_ids() if r in facts]
        if any(facts.is_confidential(r) for r in sc_rids):
            badge_keys.append("board.confidential")
        elif any(facts.is_privacy_restricted(r) for r in sc_rids):
            badge_keys.append("board.privacy")

    def _layout_badges(start_x: float, start_y: float, max_right: float, *, align_right: bool = False) -> tuple[list, float]:
        usize = style.size("tag")
        upad = 8.0
        bgap = 8.0
        ubh = lh * usize + 4.0
        specs = [(bk, m.width(chrome(bk), usize, 600)) for bk in badge_keys]
        widths = [bw + 2 * upad for _, bw in specs]
        total_w = sum(widths) + bgap * max(0, len(widths) - 1)
        out_p: list = []
        if align_right:
            bx = max_right - total_w
            by = start_y
            for (bk, bw), ubw in zip(specs, widths):
                out_p.append(Rect(id=f"{bk}.box", role="tag", layer="background", x=bx, y=by,
                                  w=ubw, h=ubh, rx=style.radius("tag"), fill="paper"))
                out_p.append(chrome_slot(bk, Box(bx + upad, by + 2.0, bw, lh * usize), usize,
                                         600, "start", 1, m, id=bk, role="tag", line_height=lh,
                                         min_size=style.min_size))
                bx += ubw + bgap
            return out_p, ubh
        bx, by = start_x, start_y
        rows = 1
        for (bk, bw), ubw in zip(specs, widths):
            if bx > start_x and bx + ubw > max_right:
                bx = start_x
                by += ubh + 4.0
                rows += 1
            out_p.append(Rect(id=f"{bk}.box", role="tag", layer="background", x=bx, y=by,
                              w=ubw, h=ubh, rx=style.radius("tag"), fill="paper"))
            out_p.append(chrome_slot(bk, Box(bx + upad, by + 2.0, bw, lh * usize), usize,
                                     600, "start", 1, m, id=bk, role="tag", line_height=lh,
                                     min_size=style.min_size))
            bx += ubw + bgap
        return out_p, rows * ubh + (rows - 1) * 4.0

    if title:
        tref = view.title_ref if view is not None else scene.meta_get("title_ref")
        if not tref:
            raise SceneError(f"{scene.view_id}：没有 title_ref，无法加标题")
        refs, key = title_source(tref)
        size, weight = style.size("title"), 600
        avail = scene.width - 2 * margin
        content = chrome(key) if key else None
        if content is None:
            from .fill import compose
            content = compose(facts, refs)
        terms = LEGAL_TERMS if key else facts.keep_terms
        title_lines = m.wrap(content, avail, size, 2, weight, keep_together=terms)
        n = len(title_lines)
        block_h = n * lh * size
        title_w = max(m.width(ln, size, weight) for ln in title_lines)
        box = Box(margin, margin, avail, block_h)
        if key:
            t = chrome_slot(key, box, size, weight, "start", 2, m, id="title", role="title", line_height=lh,
                            family=style.title_family, min_size=style.min_size, keep_together=terms)
        else:
            t = fill_slot(facts, refs, box, size, weight, "start", 2, m, id="title", role="title", line_height=lh,
                          family=style.title_family, min_size=style.min_size, keep_together=terms)
        head_prims = [t]
        extra_h = 0.0
        if badge_keys:
            usize = style.size("tag")
            upad = 8.0
            bgap = 8.0
            ubh = lh * usize + 4.0
            total_bw = sum(m.width(chrome(bk), usize, 600) + 2 * upad for bk in badge_keys) + bgap * (len(badge_keys) - 1)
            if n == 1 and title_w + 12.0 + total_bw <= avail:
                bp, _ = _layout_badges(margin, margin + (block_h - ubh) / 2, scene.width - margin, align_right=True)
                head_prims.extend(bp)
            else:
                bp, bh = _layout_badges(margin, margin + block_h + 6.0, scene.width - margin, align_right=False)
                head_prims.extend(bp)
                extra_h = bh + 6.0
        band = margin + block_h + extra_h + style.spacing("title_gap")
        prims = [translate(p, 0, band) for p in prims]
        prims = head_prims + prims
        height += band
        meta.append(("title_ref", tref))
    elif badge_keys:
        bp, bh = _layout_badges(margin, margin, scene.width - margin, align_right=False)
        band = margin + bh + style.spacing("pad")
        prims = [translate(p, 0, band) for p in prims]
        prims = bp + prims
        height += band
    items = scene.legend or derive_legend(scene, style)
    if legend and items:
        group, height = _legend_band(items, scene.width, height, style, m,
                                     label_overrides=_party_claim_overrides(scene, facts))
        prims.append(group)
    meta.append(("finalized", "1"))
    if not facts.frozen:
        meta.append(("unconfirmed", "1"))
    if view is not None:
        meta.append(("audience", view.audience))
    return Scene(scene.view_id, scene.type, scene.width, height, tuple(prims), tuple(items), tuple(meta))


def _party_claim_overrides(scene: Scene, facts: Facts) -> dict[tuple[str, str], str]:
    """本图 party_claim 记录若全部为团队分析表所载，图例该条改用 status.team_analysis（线型不变）；
    无 party_claim 或混合来源时不改，沿用 style 的逐项标签。"""
    rids = [r for r in scene.record_ids() if r in facts and facts.status(r) == "party_claim"]
    if rids and all(facts.get(r).get("verification_basis") == "团队分析表" for r in rids):
        return {("status", "party_claim"): "status.team_analysis"}
    return {}


def _legend_band(items, width: float, top: float, style, m: Metrics, *,
                 label_overrides: dict[tuple[str, str], str] | None = None) -> tuple[Group, float]:
    margin = style.spacing("margin")
    gap = style.spacing("legend_gap")
    item_gap = style.spacing("legend_item_gap")
    sw, sh = style.spacing("legend_sample_w"), style.spacing("legend_sample_h")
    size = style.size("legend")
    lh = style.line_height
    row_h = max(lh * size, sh) + style.spacing("pad")
    children = []
    rule_y = top + gap / 2
    children.append(Line(id="legend.rule", role="legend", layer="background", x1=margin, y1=rule_y,
                         x2=width - margin, y2=rule_y))
    y = top + gap
    head = chrome_point("legend.title", margin, first_baseline(y + (row_h - lh * size) / 2, size, lh), size,
                        "start", 400, m, id="legend.title", role="legend", line_height=lh, min_size=style.min_size)
    children.append(head)
    indent = margin + m.width(chrome("legend.title"), size, 400) + item_gap
    x = indent
    group = None
    for it in items:
        # 分组标题：事实状态 / 主体角色 / 对象类别（红队建议：状态样张与角色样张混排，黑白打印分不清）
        if it.kind == "status":
            g = "legend.status"
        elif it.kind == "semantic":
            g = None
        else:
            g = "legend.role" if it.key.startswith("party.") else "legend.category"
        if g is not None and g != group:
            gw = m.width(chrome(g), size, 400)
            if x + gw > width - margin and x > indent:
                x = indent
                y += row_h
            gy = y + row_h / 2
            children.append(chrome_slot(g, Box(x, gy - lh * size / 2, gw, lh * size), size, 400, "start", 1, m,
                                        id=f"legend.group.{g.split('.', 1)[1]}", role="legend", line_height=lh,
                                        min_size=style.min_size))
            x += gw + 8
            group = g
        key = (label_overrides or {}).get((it.kind, it.key)) or legend_label_key(it, style)
        label_w = m.width(chrome(key), size, 400)
        item_w = sw + 6 + label_w
        if x + item_w > width - margin and x > indent:
            x = indent
            y += row_h
        if x + item_w > width - margin:
            raise SceneError(f"图例条目“{chrome(key)}”放不下（画布宽 {width}px）")
        cy = y + row_h / 2
        sid = f"legend.{it.kind}.{it.key}"
        if it.kind == "status":
            # 状态样张只画线（不填色；缺口按状态画成空心纸色），角色样张才是色块：黑白打印也分得清哪个是线型、哪个是颜色
            children.append(Rect(id=sid + ".sample", role="legend.sample", status=it.key, x=x, y=cy - sh / 2,
                                 w=sw, h=sh, rx=2, fill="none"))
        elif it.kind == "semantic" and it.key == "time_order":
            children.append(Line(id=sid + ".sample", role="connector", layer="background", x1=x, y1=cy,
                                 x2=x + sw, y2=cy, arrow_end=True, semantic="time_order"))
        elif it.kind == "semantic" and it.key == "asset_link":
            children.append(Line(id=sid + ".sample", role="connector", layer="background", x1=x, y1=cy,
                                 x2=x + sw, y2=cy, arrow_end=True, semantic="relation"))
        else:
            children.append(Rect(id=sid + ".sample", role=it.key, x=x, y=cy - sh / 2, w=sw, h=sh, rx=2))
        children.append(chrome_slot(key, Box(x + sw + 6, cy - lh * size / 2, label_w, lh * size), size, 400,
                                    "start", 1, m, id=sid + ".label", role="legend", line_height=lh,
                                    min_size=style.min_size))
        x += item_w + item_gap
    bottom = y + row_h + margin
    return Group(id="legend", role="legend", layer="background", children=tuple(children)), bottom
