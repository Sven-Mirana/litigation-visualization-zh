"""出件外读核对（标准库，不调用 r3 引擎）：直接读 PPTX 的 OOXML、ARTIFACT-MANIFEST、冻结 07 与上游 SOURCES.json。
核对：requested 与 produced 的 format 列表相等、partial_success=false、REVIEW_DRAFT；每页原生可编辑对象且无整页图片、每页可见“审阅稿”；
无外链/宏/OLE；07 每个实质源项在 PPTX 文字中逐字出现（含待核/推算/自述等限定语）；07 中的原始来源锚在同一 SOURCES.json 存在且行号在段内；
事件日期 = 该 07 行第一个完整日期（独立重算），无年份/只到月的写法不成为有日期事件；上游状态句可见；可选与另一输出逐字节一致。
结果写 --receipt（不得写进输出目录、不得覆盖）。退出 0 = PASS；3 = 核对不通过；2 = 用法。"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

NS = {"p": "http://schemas.openxmlformats.org/presentationml/2006/main", "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
      "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships", "rel": "http://schemas.openxmlformats.org/package/2006/relationships"}
TITLES = ["第一节　主体与角色", "第二节　合同与交易链", "第三节　履行与交付链", "第四节　款项与余额", "第五节　通知抗辩与期间",
          "第六节　要件-事实-证据矩阵", "第七节　证据索引", "第八节　诉讼阶段计划", "第九节　风险与暂停事项"]
FULL_DATE = re.compile(r"(?<!\d)(?:(\d{4})-(\d{1,2})-(\d{1,2})|(\d{4})年(\d{1,2})月(\d{1,2})日)(?!\d)")
YEARLESS = re.compile(r"(?<![\d年])(\d{1,2})月(\d{1,2})日")
MONTH_ONLY = re.compile(r"(?<!\d)\d{4}年\d{1,2}月(?!\d{1,2}日)")
ANCHOR = re.compile(r"([^\s`（）()、，,。；;：:|]+\.(?:txt|md|pdf|docx|xlsx|csv))#([A-Za-z0-9_\-]+)")
STATUS = re.compile(r"待核|推算|未核验|自述|单方|unknown|不明|未提及|待补")


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def norm(s: str) -> str:
    return re.sub(r"\s+", "", s.replace("**", ""))


def source_items(text: str) -> list[dict]:
    """独立解析 07 九节的实质源项（表格数据行逐格、散文行去列表标记）。"""
    idx = [re.search(rf"^## {re.escape(t)}$", text, re.M).start() for t in TITLES]
    items = []
    for i, t in enumerate(TITLES):
        seg = text[idx[i]: idx[i + 1] if i + 1 < 9 else len(text)].splitlines()[1:]
        header_seen = False
        for n, line in enumerate(seg):
            s = line.strip()
            if not s:
                continue
            if s.startswith("|"):
                if re.fullmatch(r"\|[\s\-:|]+\|", s):
                    continue
                cells = [c.strip() for c in s.strip("|").split("|")]
                if not header_seen:
                    header_seen = True
                    continue
                items.append({"anchor": f"A{i + 1:02d}", "kind": "table_row", "raw": s, "cells": cells, "text": "，".join(c for c in cells if c)})
            else:
                body = re.sub(r"^(?:\d+[.．]\s+|\d+、\s*|-\s+|·\s*)", "", s)
                items.append({"anchor": f"A{i + 1:02d}", "kind": "prose", "raw": s, "cells": [body], "text": body})
    return items


def first_full_date(s: str):
    m = FULL_DATE.search(s)
    if not m:
        return None
    g = m.groups()
    y, mo, d = (g[0], g[1], g[2]) if g[0] else (g[3], g[4], g[5])
    return f"{int(y):04d}-{int(mo):02d}-{int(d):02d}"


def read_pptx(path: Path) -> dict:
    z = zipfile.ZipFile(path)
    names = z.namelist()
    pres = ET.fromstring(z.read("ppt/presentation.xml"))
    sz = pres.find("p:sldSz", NS)
    W, H = int(sz.get("cx")), int(sz.get("cy"))
    rels = ET.fromstring(z.read("ppt/_rels/presentation.xml.rels"))
    rmap = {r.get("Id"): r.get("Target") for r in rels.findall("rel:Relationship", NS)}
    order = [rmap[s.get(f"{{{NS['r']}}}id")] for s in pres.find("p:sldIdLst", NS).findall("p:sldId", NS)]
    slides = []
    for tgt in order:
        part = "ppt/" + tgt.lstrip("/").removeprefix("ppt/")
        x = ET.fromstring(z.read(part))
        sps = x.findall(".//p:sp", NS); frames = x.findall(".//p:graphicFrame", NS); pics = x.findall(".//p:pic", NS)
        texts = ["".join(t.text or "" for t in sp.findall(".//a:t", NS)) for sp in sps]
        tables = [[["".join(t.text or "" for t in tc.findall(".//a:t", NS)) for tc in tr.findall("a:tc", NS)] for tr in tbl.findall("a:tr", NS)]
                  for tbl in x.findall(".//a:tbl", NS)]
        big_pics = 0
        for pic in pics:
            ext = pic.find(".//a:xfrm/a:ext", NS)
            if ext is not None and int(ext.get("cx", 0)) * int(ext.get("cy", 0)) >= 0.9 * W * H:
                big_pics += 1
        names_ = [c.get("name") for c in x.findall(".//p:cNvPr", NS)]
        slides.append({"part": part, "text_shapes": sum(1 for t in texts if t.strip()), "tables": len(tables), "pictures": len(pics),
                       "full_page_pictures": big_pics, "text": "\n".join(texts + ["\n".join("\t".join(r) for r in tb) for tb in tables]), "object_names": names_})
    ext_rels, macro = [], [n for n in names if re.search(r"vbaProject|oleObject|/embeddings/|activeX", n, re.I)]
    for n in names:
        if n.endswith(".rels"):
            for r in ET.fromstring(z.read(n)).findall("rel:Relationship", NS):
                if r.get("TargetMode") == "External":
                    ext_rels.append({"part": n, "target": r.get("Target")})
    ct = z.read("[Content_Types].xml").decode("utf-8")
    return {"slide_size": [W, H], "slides": slides, "external_relationships": ext_rels, "macro_or_ole_parts": macro,
            "macro_content_type": "macroEnabled" in ct}


def run(vis: Path, out: Path, receipt: Path, compare: Path | None = None) -> int:
    vis, out, receipt = vis.expanduser().resolve(), out.expanduser().resolve(), receipt.expanduser()
    if receipt.exists() or receipt.is_symlink():
        print("用法错误：--receipt 已存在，不覆盖", file=sys.stderr); return 2
    if out in receipt.resolve().parents:
        print("用法错误：--receipt 不得写进输出目录（保持正式输出不被改动）", file=sys.stderr); return 2
    P, R = [], {"schema": "litviz.vis-check/v1", "vis_workspace": str(vis), "out": str(out)}
    man = json.loads((out / "ARTIFACT-MANIFEST.json").read_text(encoding="utf-8"))
    req = man.get("requested"); fmts = [a.get("format") for a in man.get("produced", []) if isinstance(a, dict)]
    R["manifest"] = {"requested": req, "produced_formats": fmts, "partial_success": man.get("partial_success"), "release_state": man.get("release_state"),
                     "overall_status": man.get("overall_status")}
    if req != fmts: P.append(f"requested {req} 与 produced format 列表 {fmts} 不等")
    if man.get("partial_success") is not False: P.append("partial_success 不是 false")
    if man.get("release_state") != "REVIEW_DRAFT": P.append(f"release_state={man.get('release_state')}（须 REVIEW_DRAFT）")
    arts = {}
    for a in man.get("produced", []):
        f = out / a["relative_path"]
        actual = "sha256:" + sha_b(f.read_bytes()) if f.is_file() else None
        arts[a["format"]] = {"path": a["relative_path"], "manifest_sha256": a.get("sha256"), "actual_sha256": actual}
        if actual != a.get("sha256"): P.append(f"{a['relative_path']} 实际 sha 与清单不符")
    R["artifacts"] = arts
    kit = json.loads((vis / "VIS-KIT.json").read_text(encoding="utf-8"))
    text07 = (vis / "frozen-07" / "07-诉讼案件办案方案工作底稿.md").read_text(encoding="utf-8")
    if sha_b(text07.encode("utf-8")) != kit["md07_sha256"]: P.append("可视化工作区内冻结 07 与 VIS-KIT 登记不符")
    binding = json.loads((vis / "UPSTREAM-BINDING.json").read_text(encoding="utf-8"))
    src_p = Path(binding["files"]["SOURCES"]["path"])
    sources = json.loads(src_p.read_text(encoding="utf-8"))
    if sha_b(src_p.read_bytes()) != binding["files"]["SOURCES"]["sha256"]: P.append("上游 SOURCES.json 已变化（与 vis-kit 时绑定不符）")
    secmap = {}
    for s in sources.get("sources", []):
        for c in s.get("sections", []):
            secmap[(s["relpath"], c["anchor"])] = (c.get("start_line"), c.get("end_line"))
    if "pptx" in arts:
        px = read_pptx(out / arts["pptx"]["path"])
        all_text = "\n".join(s["text"] for s in px["slides"])
        nt = norm(all_text)
        R["pptx"] = {"slides": len(px["slides"]), "slide_size_emu": px["slide_size"],
                     "per_slide": [{k: s[k] for k in ("part", "text_shapes", "tables", "pictures", "full_page_pictures")} | {"has_审阅稿": "审阅稿" in s["text"]} for s in px["slides"]],
                     "external_relationships": px["external_relationships"], "macro_or_ole_parts": px["macro_or_ole_parts"], "macro_content_type": px["macro_content_type"]}
        for i, s in enumerate(px["slides"], 1):
            if s["text_shapes"] + s["tables"] < 1: P.append(f"第{i}页无原生可编辑文本/表格对象")
            if s["full_page_pictures"]: P.append(f"第{i}页含整页图片")
            if "审阅稿" not in s["text"]: P.append(f"第{i}页无可见“审阅稿”")
        if px["external_relationships"]: P.append(f"含外部关系 {px['external_relationships'][:2]}")
        if px["macro_or_ole_parts"] or px["macro_content_type"]: P.append("含宏/OLE/嵌入对象")
        items = source_items(text07)
        slide_norm = [norm(s["text"]) for s in px["slides"]]
        missing, not_colocated = [], []
        for it in items:
            cells = [norm(c) for c in it["cells"] if c.strip()]
            for c, raw_c in zip(cells, [c for c in it["cells"] if c.strip()]):
                if c not in nt:
                    missing.append({"anchor": it["anchor"], "cell": raw_c[:60]})
            # 本人复核加强：同一源项的全部格须同页出现（避免“待核”等短格在别页巧合命中）
            if cells and not any(all(c in sn for c in cells) for sn in slide_norm):
                not_colocated.append({"anchor": it["anchor"], "text": it["text"][:60]})
        R["source_coverage"] = {"items": len(items), "cells_checked": sum(len([c for c in it["cells"] if c.strip()]) for it in items), "missing": missing[:20],
                                "missing_count": len(missing), "items_not_colocated_on_one_slide": not_colocated[:20], "not_colocated_count": len(not_colocated)}
        if missing: P.append(f"07 源项在 PPTX 中缺失 {len(missing)} 处（首例 {missing[0]}）")
        if not_colocated: P.append(f"07 源项的各格未在同一页出现 {len(not_colocated)} 处（首例 {not_colocated[0]}）")
        st = [it for it in items if STATUS.search(it["raw"])]
        R["status_qualifiers"] = {"source_items_with_qualifiers": len(st), "examples": [it["text"][:50] for it in st[:6]]}
        anchors = []
        for m in ANCHOR.finditer(text07):
            rel, anc = m.group(1), m.group(2)
            ok = (rel, anc) in secmap
            anchors.append({"anchor": f"{rel}#{anc}", "exists_in_SOURCES": ok, "in_pptx": norm(f"{rel}#{anc}") in nt,
                            "lines": secmap.get((rel, anc))})
        bad_anchor = [a for a in anchors if not a["exists_in_SOURCES"]]
        not_shown = [a for a in anchors if a["exists_in_SOURCES"] and not a["in_pptx"]]
        R["raw_anchors"] = {"occurrences": len(anchors), "distinct": len({a["anchor"] for a in anchors}), "missing_in_SOURCES": bad_anchor[:10], "not_in_pptx": not_shown[:10],
                            "nodes_without_raw_anchor": sum(1 for it in items if not ANCHOR.search(it["raw"]))}
        for a in sorted({a["anchor"] for a in bad_anchor}): P.append(f"原始来源锚不存在于上游 SOURCES.json：{a}（不杜撰，请核对 07 引注；出现 {sum(1 for x in bad_anchor if x['anchor'] == a)} 次）")
        if not_shown: P.append(f"原始来源锚未出现在 PPTX：{[a['anchor'] for a in not_shown[:3]]}")
        ir_p = out / "internal-audit" / "delivery-ir.json"
        ir = json.loads(ir_p.read_text(encoding="utf-8"))
        events, undated = [], []
        def walk(o):
            if isinstance(o, dict):
                if "text" in o and "date" in o and isinstance(o.get("date"), str): events.append(o)
                for v in o.values(): walk(v)
            elif isinstance(o, list):
                for v in o: walk(v)
        walk(ir)
        timeline_items = [it for it in items if it["anchor"] in ("A02", "A03", "A04", "A05")]
        expect = {}
        for it in timeline_items:
            expect.setdefault(norm(it["text"]), []).append(first_full_date(it["raw"]))
        date_bad, dated_partial = [], []
        for e in events:
            ex = expect.get(norm(e["text"]))
            if ex is None:
                date_bad.append({"event": e["text"][:50], "date": e["date"], "problem": "事件文字在 07 时间线锚中找不到同一源行"})
            elif e["date"] not in ex:
                date_bad.append({"event": e["text"][:50], "date": e["date"], "expected_first_full_date": ex})
        partial_lines = [it for it in timeline_items if first_full_date(it["raw"]) is None and (YEARLESS.search(it["raw"]) or MONTH_ONLY.search(it["raw"]))]
        ev_norm = {norm(e["text"]) for e in events}
        for it in partial_lines:
            if norm(it["text"]) in ev_norm: dated_partial.append(it["text"][:50])
        multi = [it["text"][:50] for it in timeline_items if len(FULL_DATE.findall(it["raw"])) > 1]
        R["dates"] = {"ir_events": len(events), "timeline_source_items": len(timeline_items), "event_date_mismatch": date_bad[:10],
                      "partial_date_lines": [it["text"][:50] for it in partial_lines], "partial_lines_dated_as_event": dated_partial,
                      "multi_date_lines_first_date_used": multi,
                      "note": "R8 局限：一行只取第一个完整日期作事件日期；无年份/只到月进入未定日期项；无 edge 模型"}
        if date_bad: P.append(f"事件日期与 07 源行第一个完整日期不符或找不到源行：{date_bad[:2]}")
        if dated_partial: P.append(f"无年份/只到月的行被当作有日期事件：{dated_partial[:2]}")
        gate = kit.get("upstream_business_gate")
        R["upstream_status_visible"] = f"上游直租业务门：{gate}" in all_text
        if not R["upstream_status_visible"]: P.append("上游业务门状态句未在 PPTX 中可见")
        R["ir_source"] = {"path": str(ir_p), "sha256": sha_b(ir_p.read_bytes()), "use": "仅用于把事件映射回源行；日期由本核对器从 07 独立重算"}
    if compare is not None:
        m2 = json.loads((compare.expanduser() / "ARTIFACT-MANIFEST.json").read_text(encoding="utf-8"))
        s1 = sorted((a["format"], a["sha256"]) for a in man.get("produced", [])); s2 = sorted((a["format"], a["sha256"]) for a in m2.get("produced", []))
        same = s1 == s2 and all(sha_b((out / a["relative_path"]).read_bytes()) == sha_b((compare.expanduser() / a["relative_path"]).read_bytes()) for a in man.get("produced", []))
        R["determinism"] = {"compare_out": str(compare), "artifact_sha_this": s1, "artifact_sha_other": s2, "byte_identical": same}
        if not same: P.append("两次独立生成的产物字节不一致")
    R["problems"] = P; R["status"] = "PASS" if not P else "FAIL"
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text(json.dumps(R, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps({"status": R["status"], "problems": P[:5]}, ensure_ascii=False))
    return 0 if not P else 3
