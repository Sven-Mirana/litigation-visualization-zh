"""分层布局（Sugiyama 式），供流程、状态、关系图的兜底自动排版用。只做几何，不碰事实表。

步骤（全部确定：每次排序都带稳定的次序键，同样输入同样输出）：
  1. 去环：按节点顺序深度优先，指回栈上节点的边（回边）在分层时反向；
  2. 分层：最长路径定层，只有出边的源点再下沉到紧挨其后继的上一层；
  3. 长边：跨多层的边在中间每层插一个虚节点（走廊）；
  4. 层内排序：重心法上下各扫若干轮，取交叉最少的一次；
  5. 横坐标：保序回归（PAVA）让节点贴近上下层邻居的重心，同时保持层内次序与最小间距；
  6. 连线：正交折线。相邻两层之间依次是“上通道 → 文字层 → 下通道”。每条连线在文字层里占一个竖槽
     （竖线在槽左，文字在竖线右侧 6px），在上下通道里各占一条横轨（彼此相距 8px，不重叠）；
     节点上下边的出入口按槽的左右次序均分（相邻出入口至少 12px，离角至少 8px）；
  7. 自环：画在节点右侧，竖线在节点右边框外 20px，文字在竖线右侧；节点按自环个数加高。
"""
from __future__ import annotations

import heapq
from dataclasses import dataclass, field
from typing import Sequence

from ..scene import Box

Point = tuple[float, float]


@dataclass(frozen=True)
class LNode:
    id: str
    w: float
    h: float


@dataclass(frozen=True)
class LEdge:
    id: str
    src: str
    dst: str
    label: tuple[float, float] | None = None   # 连线文字块的 (宽, 高)；没有文字为 None


@dataclass(frozen=True)
class LOptions:
    margin: float = 24.0
    node_gap: float = 40.0
    dummy_gap: float = 16.0
    corridor: float = 8.0
    slot_side: float = 4.0
    slot_gap: float = 16.0
    label_gap: float = 6.0
    track: float = 8.0
    channel_pad: float = 12.0
    min_label_band: float = 0.0
    loop_out: float = 20.0
    loop_pad: float = 12.0
    sweeps: int = 8
    align_passes: int = 4
    min_width: float = 0.0


@dataclass
class LResult:
    width: float
    height: float
    nodes: dict[str, Box]
    paths: dict[str, tuple[Point, ...]]
    labels: dict[str, Box]
    ranks: dict[str, int]
    reversed: frozenset[str] = field(default_factory=frozenset)


def pava_place(desired: Sequence[float], seps: Sequence[float]) -> list[float]:
    """在 x[i+1] - x[i] >= seps[i] 的约束下，求离 desired 平方和最小的 x（保序回归，池相邻违例者算法）。"""
    c = [0.0]
    for s in seps:
        c.append(c[-1] + s)
    t = [d - ci for d, ci in zip(desired, c)]
    blocks: list[list[float]] = []
    for v in t:
        blocks.append([v, 1.0])
        while len(blocks) > 1 and blocks[-2][0] / blocks[-2][1] > blocks[-1][0] / blocks[-1][1]:
            s, n = blocks.pop()
            blocks[-1][0] += s
            blocks[-1][1] += n
    y: list[float] = []
    for s, n in blocks:
        y.extend([s / n] * int(round(n)))
    return [yi + ci for yi, ci in zip(y, c)]


def simplify(pts: Sequence[Point]) -> tuple[Point, ...]:
    """去掉重复点和同一条横线/竖线上的中间点。"""
    out: list[Point] = []
    for p in pts:
        if out and abs(out[-1][0] - p[0]) < 1e-6 and abs(out[-1][1] - p[1]) < 1e-6:
            continue
        out.append(p)
    i = 1
    while i < len(out) - 1:
        a, b, c = out[i - 1], out[i], out[i + 1]
        if (abs(a[0] - b[0]) < 1e-6 and abs(b[0] - c[0]) < 1e-6) or \
                (abs(a[1] - b[1]) < 1e-6 and abs(b[1] - c[1]) < 1e-6):
            del out[i]
            i = max(1, i - 1)
        else:
            i += 1
    return tuple(out)


def _crossings(order: list[list[str]], segs: list[list[tuple]]) -> int:
    pos = {v: i for layer in order for i, v in enumerate(layer)}
    total = 0
    for lst in segs:
        pairs = [(pos[a], pos[b]) for _, a, b, _ in lst]
        for i in range(len(pairs)):
            for j in range(i + 1, len(pairs)):
                if (pairs[i][0] - pairs[j][0]) * (pairs[i][1] - pairs[j][1]) < 0:
                    total += 1
    return total


def layered_layout(nodes: Sequence[LNode], edges: Sequence[LEdge], opt: LOptions | None = None) -> LResult:
    opt = opt or LOptions()
    ids = [n.id for n in nodes]
    if not ids:
        raise ValueError("分层布局至少要一个节点")
    if len(set(ids)) != len(ids):
        raise ValueError("节点编号重复")
    nmap = {n.id: n for n in nodes}
    idx = {v: i for i, v in enumerate(ids)}
    eorder = {e.id: i for i, e in enumerate(edges)}
    loops: dict[str, list[LEdge]] = {v: [] for v in ids}
    real: list[LEdge] = []
    for e in edges:
        if e.src not in nmap or e.dst not in nmap:
            raise ValueError(f"连线 {e.id} 的端点不存在")
        (loops[e.src] if e.src == e.dst else real).append(e)

    # 节点尺寸（自环会加高节点、在右侧留出位置）
    W = {v: nmap[v].w for v in ids}
    H = {v: nmap[v].h for v in ids}
    extra = {v: 0.0 for v in ids}
    loop_slots: dict[str, list[float]] = {}
    for v in ids:
        if loops[v]:
            slots = [max(e.label[1] if e.label else 0.0, 16.0) + opt.loop_pad for e in loops[v]]
            loop_slots[v] = slots
            H[v] = max(H[v], sum(slots) + 8.0)
            lw = max((e.label[0] for e in loops[v] if e.label), default=0.0)
            extra[v] = opt.loop_out + (opt.label_gap + lw if lw else 0.0) + 4.0

    # 1. 去环
    out_adj: dict[str, list[LEdge]] = {v: [] for v in ids}
    for e in real:
        out_adj[e.src].append(e)
    color = {v: 0 for v in ids}
    rev: set[str] = set()
    for root in ids:
        if color[root]:
            continue
        color[root] = 1
        stack = [(root, iter(out_adj[root]))]
        while stack:
            v, it = stack[-1]
            advanced = False
            for e in it:
                w = e.dst
                if color[w] == 1:
                    rev.add(e.id)
                elif color[w] == 0:
                    color[w] = 1
                    stack.append((w, iter(out_adj[w])))
                    advanced = True
                    break
            if not advanced:
                color[v] = 2
                stack.pop()

    def ori(e: LEdge) -> tuple[str, str]:
        return (e.dst, e.src) if e.id in rev else (e.src, e.dst)

    # 2. 分层（最长路径），源点下沉
    succ: dict[str, list[str]] = {v: [] for v in ids}
    pred: dict[str, list[str]] = {v: [] for v in ids}
    indeg = {v: 0 for v in ids}
    for e in real:
        u, w = ori(e)
        succ[u].append(w)
        pred[w].append(u)
        indeg[w] += 1
    heap = [(idx[v], v) for v in ids if indeg[v] == 0]
    heapq.heapify(heap)
    topo: list[str] = []
    while heap:
        _, u = heapq.heappop(heap)
        topo.append(u)
        for w in succ[u]:
            indeg[w] -= 1
            if indeg[w] == 0:
                heapq.heappush(heap, (idx[w], w))
    if len(topo) != len(ids):
        raise ValueError("去环后仍有环（不应发生）")
    rank: dict[str, int] = {}
    for u in topo:
        rank[u] = max((rank[p] + 1 for p in pred[u]), default=0)
    for u in ids:
        if not pred[u] and succ[u]:
            rank[u] = min(rank[s] for s in succ[u]) - 1
    R = max(rank.values()) + 1

    # 3. 长边插虚节点
    layers: list[list[str]] = [[] for _ in range(R)]
    for v in ids:
        layers[rank[v]].append(v)
    vw = {v: W[v] + extra[v] for v in ids}
    dummy_of: dict[str, str] = {}
    chain: dict[str, list[str]] = {}
    for e in real:
        u, w = ori(e)
        c = [u]
        for r in range(rank[u] + 1, rank[w]):
            d = f"\x00{e.id}\x00{r}"
            layers[r].append(d)
            rank[d] = r
            vw[d] = opt.corridor
            dummy_of[d] = e.id
            c.append(d)
        c.append(w)
        chain[e.id] = c
    segs: list[list[tuple]] = [[] for _ in range(max(R - 1, 0))]
    for e in real:
        c = chain[e.id]
        for k in range(len(c) - 1):
            segs[rank[c[k]]].append((e.id, c[k], c[k + 1], k))
    up: dict[str, list[str]] = {}
    down: dict[str, list[str]] = {}
    for lst in segs:
        for _, a, b, _ in lst:
            down.setdefault(a, []).append(b)
            up.setdefault(b, []).append(a)

    # 4. 层内排序（重心法）
    order = [list(layer) for layer in layers]
    best, best_c = [list(layer) for layer in order], _crossings(order, segs)
    for it in range(opt.sweeps):
        pos = {v: i for layer in order for i, v in enumerate(layer)}
        rng = range(1, R) if it % 2 == 0 else range(R - 2, -1, -1)
        nb = up if it % 2 == 0 else down
        for r in rng:
            keyed = []
            for i, v in enumerate(order[r]):
                ns = nb.get(v, [])
                k = sum(pos[n] for n in ns) / len(ns) if ns else float(i)
                keyed.append((k, i, v))
            keyed.sort(key=lambda t: (t[0], t[1]))
            order[r] = [v for _, _, v in keyed]
            for i, v in enumerate(order[r]):
                pos[v] = i
        c = _crossings(order, segs)
        if c < best_c:
            best, best_c = [list(layer) for layer in order], c
    order = best

    # 5. 横坐标
    def gap(a: str, b: str) -> float:
        return opt.node_gap if a not in dummy_of and b not in dummy_of else opt.dummy_gap

    def seps(lst: list[str]) -> list[float]:
        return [vw[a] / 2 + vw[b] / 2 + gap(a, b) for a, b in zip(lst, lst[1:])]

    cx: dict[str, float] = {}
    for lst in order:
        xs = [0.0]
        for s in seps(lst):
            xs.append(xs[-1] + s)
        mid = ((xs[0] - vw[lst[0]] / 2) + (xs[-1] + vw[lst[-1]] / 2)) / 2 if lst else 0.0
        for v, x in zip(lst, xs):
            cx[v] = x - mid

    def center(v: str) -> float:
        """形状中心（不含自环留位）。"""
        if v in dummy_of:
            return cx[v]
        return cx[v] - vw[v] / 2 + W[v] / 2

    for _ in range(opt.align_passes):
        for direction in (0, 1):
            rng = range(1, R) if direction == 0 else range(R - 2, -1, -1)
            nb = up if direction == 0 else down
            for r in rng:
                lst = order[r]
                if not lst:
                    continue
                desired = []
                for v in lst:
                    ns = nb.get(v, [])
                    if ns:
                        target = sum(center(n) for n in ns) / len(ns)
                        desired.append(target - (center(v) - cx[v]))
                    else:
                        desired.append(cx[v])
                for v, x in zip(lst, pava_place(desired, seps(lst))):
                    cx[v] = x

    # 文字层的竖槽
    label_seg = {e.id: (len(chain[e.id]) - 2) // 2 for e in real if e.label}
    slot_l: dict[tuple, float] = {}
    slot_r: dict[tuple, float] = {}
    line_x: dict[tuple, float] = {}
    gap_slots: list[list[tuple]] = []
    for r, lst in enumerate(segs):
        items = []
        for s in lst:
            eid, a, b, k = s
            labeled = label_seg.get(eid) == k
            e_label = next(e.label for e in real if e.id == eid) if labeled else None
            slot_l[s] = opt.slot_side
            slot_r[s] = opt.label_gap + e_label[0] if e_label else opt.slot_side
            items.append(((center(a) + center(b)) / 2, eorder[eid], k, s))
        items.sort(key=lambda t: (t[0], t[1], t[2]))
        ordered = [t[3] for t in items]
        gap_slots.append(ordered)
        xs = pava_place([t[0] for t in items],
                        [slot_r[a] + opt.slot_gap + slot_l[b] for a, b in zip(ordered, ordered[1:])])
        for s, x in zip(ordered, xs):
            line_x[s] = x

    # 平移到画布、取整（坐标取整到 0.5px，确定且整齐）
    lefts = [cx[v] - vw[v] / 2 for v in cx] + [line_x[s] - slot_l[s] for s in line_x]
    rights = [cx[v] + vw[v] / 2 for v in cx] + [line_x[s] + slot_r[s] for s in line_x]
    content_w = max(rights) - min(lefts)
    width = max(content_w + 2 * opt.margin, opt.min_width)
    shift = (width - content_w) / 2 - min(lefts)

    def snap(v: float) -> float:
        return round(v * 2) / 2

    for v in list(cx):
        cx[v] = snap(cx[v] + shift)
    for s in list(line_x):
        line_x[s] = snap(line_x[s] + shift)

    def left(v: str) -> float:
        return cx[v] - vw[v] / 2

    # 6. 出入口（节点上下边按槽的左右次序均分；只有一条且槽正对节点时取直）
    def ports() -> tuple[dict, dict]:
        p_up: dict[tuple, float] = {}
        p_low: dict[tuple, float] = {}
        bottom_of: dict[str, list[tuple]] = {}
        top_of: dict[str, list[tuple]] = {}
        for lst in segs:
            for s in lst:
                bottom_of.setdefault(s[1], []).append(s)
                top_of.setdefault(s[2], []).append(s)
        for table, groups, other in ((p_up, bottom_of, 2), (p_low, top_of, 1)):
            for v, ss in groups.items():
                if v in dummy_of:
                    for s in ss:
                        table[s] = cx[v]
                    continue
                ss = sorted(ss, key=lambda s: (line_x[s], center(s[other]), eorder[s[0]]))
                x0 = left(v)
                n = len(ss)
                if n == 1 and x0 + 12 <= line_x[ss[0]] <= x0 + W[v] - 12:
                    table[ss[0]] = line_x[ss[0]]
                    continue
                for i, s in enumerate(ss):
                    table[s] = snap(x0 + W[v] * (i + 1) / (n + 1))
        return p_up, p_low

    p_up, p_low = ports()
    # 竖槽不得与别的连线的出入口竖线重合（否则两条线叠在一起）：重合就把该槽及其右侧各槽右移
    for _ in range(64):
        moved = False
        for ordered in gap_slots:
            for i, s in enumerate(ordered):
                others = [p_up[t] for t in ordered if t != s] + [p_low[t] for t in ordered if t != s]
                if any(abs(line_x[s] - x) < 3.0 for x in others):
                    for t in ordered[i:]:
                        line_x[t] += 6.0
                    moved = True
                    break
            if moved:
                break
        if not moved:
            break
        p_up, p_low = ports()
    right_edge = max([cx[v] + vw[v] / 2 for v in cx] + [line_x[s] + slot_r[s] for s in line_x])
    width = max(width, right_edge + opt.margin)

    # 7. 纵坐标
    y = opt.margin
    band_top: list[float] = []
    band_h: list[float] = []
    up_track: dict[tuple, float] = {}
    low_track: dict[tuple, float] = {}
    label_top: list[float] = []
    label_h: list[float] = []
    for r in range(R):
        h = max((H[v] for v in order[r] if v not in dummy_of), default=8.0)
        band_top.append(y)
        band_h.append(h)
        y += h
        if r == R - 1:
            break
        lst = gap_slots[r]
        k = len(lst)
        ch = 2 * opt.channel_pad + max(0, k - 1) * opt.track

        def track_order(start: dict, end: dict) -> list[tuple]:
            rightward = sorted((s for s in lst if end[s] > start[s] + 0.5), key=lambda s: (-start[s], eorder[s[0]]))
            straight = sorted((s for s in lst if abs(end[s] - start[s]) <= 0.5), key=lambda s: (start[s], eorder[s[0]]))
            leftward = sorted((s for s in lst if end[s] < start[s] - 0.5), key=lambda s: (start[s], eorder[s[0]]))
            return rightward + straight + leftward

        for i, s in enumerate(track_order(p_up, line_x)):
            up_track[s] = y + opt.channel_pad + i * opt.track
        y += ch
        lab = [next(e.label for e in real if e.id == s[0])[1] for s in lst if label_seg.get(s[0]) == s[3]]
        L = max(lab + [opt.min_label_band])
        label_top.append(y)
        label_h.append(L)
        y += L
        for i, s in enumerate(track_order(line_x, p_low)):
            low_track[s] = y + opt.channel_pad + i * opt.track
        y += ch
    height = y + opt.margin

    node_box: dict[str, Box] = {}
    for v in ids:
        r = rank[v]
        node_box[v] = Box(left(v), band_top[r] + (band_h[r] - H[v]) / 2, W[v], H[v])

    def bottom_y(v: str) -> float:
        return band_top[rank[v]] + band_h[rank[v]] if v in dummy_of else node_box[v].bottom

    def top_y(v: str) -> float:
        return band_top[rank[v]] if v in dummy_of else node_box[v].y

    # 8. 折线与文字槽
    paths: dict[str, tuple[Point, ...]] = {}
    labels: dict[str, Box] = {}
    for e in real:
        c = chain[e.id]
        pts: list[Point] = []
        for k in range(len(c) - 1):
            a, b = c[k], c[k + 1]
            s = (e.id, a, b, k)
            xa, xs, xb = p_up[s], line_x[s], p_low[s]
            t1, t2 = up_track[s], low_track[s]
            pts += [(xa, bottom_y(a)), (xa, t1), (xs, t1), (xs, t2), (xb, t2), (xb, top_y(b))]
            if e.label and label_seg[e.id] == k:
                r = rank[a]
                lw, lh = e.label
                labels[e.id] = Box(xs + opt.label_gap, label_top[r] + (label_h[r] - lh) / 2, lw, lh)
        pts_t = simplify(pts)
        paths[e.id] = tuple(reversed(pts_t)) if e.id in rev else pts_t
    for v, lst in loops.items():
        if not lst:
            continue
        b = node_box[v]
        slots = loop_slots[v]
        top = b.y + (b.h - sum(slots)) / 2
        x0, x1 = b.right, b.right + opt.loop_out
        for e, s in zip(lst, slots):
            ya, yb = top + opt.loop_pad / 2, top + s - opt.loop_pad / 2
            paths[e.id] = ((x0, ya), (x1, ya), (x1, yb), (x0, yb))
            if e.label:
                lw, lh = e.label
                labels[e.id] = Box(x1 + opt.label_gap, (ya + yb) / 2 - lh / 2, lw, lh)
            top += s
    return LResult(width=width, height=height, nodes=node_box, paths=paths, labels=labels,
                   ranks={v: rank[v] for v in ids}, reversed=frozenset(rev))
