"""execution demo：用随包合成样例走一遍 rc.4 全流程（两版、三受众、差异、客户交付包）。

演示目录结构：
  <目录>/工作区/          一个完整的执行工作区（材料、文字稿、事实表、冻结件、核定账、选图、版本、差异）
  <目录>/补充材料/        第二版用到的合成补充页
  <目录>/交付-客户版-v1/  execution package 出的客户交付包
演示里的“律师核定”是模拟的（核定人写“演示：模拟律师核定”），真实案件必须由律师本人确认。
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from wsutil import Stop, dumps, fresh_dir, put, read_json, require

DEMO_BY = "演示：模拟律师核定"
SUPPLEMENT = """<!-- page: 1 -->
进程补充页（合成演示，承办团队编写）
2101年1月10日 申请执行人向示例区人民法院提交恢复执行申请书。
"""


def _args(R, pos, **opts):
    a = R.Args()
    a.pos = [str(p) for p in pos]
    for k, v in opts.items():
        a["--" + k.replace("_", "-")] = v
    return a


def run(dest_arg: str, R) -> None:
    ex = R.SKILL_DIR / "references" / "execution" / "examples"
    for name in ("facts.json", "selection.json"):
        require((ex / name).is_file(), f"随包合成样例缺少 {name}，插件不完整。", 4)
    root = fresh_dir(dest_arg, "演示目录")
    ws = root / "工作区"
    sample = read_json(ex / "facts.json")
    R.emit("【1/7】新建工作区并登记合成材料")
    R.cmd_init(_args(R, [ws], case_id=sample["case_id"], matter_label=sample["matter_label"]))
    for src in sorted(sample["sources"], key=lambda s: s["doc_id"]):
        opts = {"kind": src["kind"], "title": src["title"]}
        if src.get("case_no"):
            opts["case_no"] = src["case_no"]
        if src.get("court"):
            opts["court"] = src["court"]
        dd = src.get("doc_date") or {}
        if dd.get("precision") == "day" and dd.get("value"):
            opts["date"] = dd["value"]
        if src.get("court_obtained"):
            opts["court_obtained"] = True
        if src.get("note"):
            opts["note"] = src["note"]
        text_file = ex / (src.get("text_path") or src["path"])
        R.cmd_add_source(_args(R, [ws, ex / src["path"]], **opts) if text_file == ex / src["path"]
                         else _args(R, [ws, ex / src["path"]], text=str(text_file), **opts))
    facts = read_json(ws / "facts.json")
    got = [s["doc_id"] for s in facts["sources"]]
    require(got == sorted(s["doc_id"] for s in sample["sources"]), "合成样例的来源编号不连续，演示无法对齐。", 4)
    # 记录照样例搬进草稿；样例本身是冻结版，这里先撤掉核定，演示由“律师”重新核定
    facts["vocab"] = sample["vocab"]
    records = json.loads(json.dumps(sample["records"]))
    for r in records:
        r["confirmed_by_root"] = False
    facts["records"] = records
    put(ws / "facts.json", dumps(facts))
    for sub in ("intents", "geometry"):
        if (ex / sub).is_dir():
            for f in sorted((ex / sub).glob("*.json")):
                shutil.copyfile(f, ws / sub / f.name)
    shutil.copyfile(ex / "selection.json", ws / "selection.json")

    R.emit("【2/7】核对、生成核定单、模拟律师核定")
    R.cmd_check(_args(R, [ws]))
    R.cmd_review(_args(R, [ws]))
    R.cmd_confirm(_args(R, [ws], all=True, by=DEMO_BY))

    R.emit("【3/7】冻结 v1 并出三版图")
    R.cmd_freeze(_args(R, [ws], label="v1", as_of=sample["version"].get("as_of") or "2100-12-31", change=["合成演示首版"]))
    R.cmd_build(_args(R, [ws]))
    R.cmd_verify(_args(R, [ws]))

    R.emit("【4/7】出客户交付包")
    R.cmd_package(_args(R, [ws], audience="client", to=str(root / "交付-客户版-v1")))

    R.emit("【5/7】续版：另起草稿，登记补充页，加一条新进展")
    R.cmd_revise(_args(R, [ws]))
    sup_dir = root / "补充材料"
    sup_dir.mkdir(mode=0o700)
    sup = sup_dir / "进程补充页.txt"
    sup.write_text(SUPPLEMENT, encoding="utf-8", newline="\n")
    R.cmd_add_source(_args(R, [ws, sup], kind="分析表", title="进程补充页（合成）"))
    facts = read_json(ws / "facts.json")
    did = facts["sources"][-1]["doc_id"]
    used = {r["id"] for r in facts["records"]}
    n = 900
    while f"E{n}" in used:
        n += 1
    eid = f"E{n}"
    actor = next((r["id"] for r in facts["records"] if r.get("kind") == "party"
                  and (r.get("detail") or {}).get("role") == "申请执行人"), None)
    detail = {"date": {"value": "2101-01-10", "precision": "day"}, "action": "申请"}
    if actor:
        detail["actor"] = actor
    if "申请" not in facts["vocab"]["event_actions"]:
        facts["vocab"]["event_actions"].append("申请")
    facts["records"].append({
        "id": eid, "kind": "event", "label": "2101年1月10日 申请执行人提交恢复执行申请书",
        "sources": [{"doc_id": did, "page": 1, "quote": "2101年1月10日 申请执行人向示例区人民法院提交恢复执行申请书"}],
        "asserted_by": "承办团队（进程补充页）", "verification_basis": "团队分析表", "fact_status": "confirmed",
        "record_type": "source_statement", "lifecycle": "current", "adjudication_status": "not_adjudicated",
        "flags": [], "detail": detail, "confirmed_by_root": False})
    put(ws / "facts.json", dumps(facts))
    # 新进展是团队记录：放进律师作战板的时间线（作战板是团队全量用的；对外版是否加入由律师另行决定）
    sel = read_json(ws / "selection.json")
    board = sel["audiences"]["board"]
    tl = next((v for v in board.get("views") or () if v.get("type") == "timeline"), None)
    if tl is None:
        base_ids: list[str] = []
        for aud in ("judge", "client"):
            views = (sel.get("audiences", {}).get(aud) or {}).get("views") or []
            first = next((v for v in views if v.get("type") == "timeline"), None)
            if first:
                base_ids = [x for x in first["record_ids"] if x != eid]
                break
        used_views = {v["view_id"] for a in sel["audiences"].values() for v in a.get("views") or ()}
        k = 90
        while f"board-{k:02d}" in used_views:
            k += 1
        tl = {"view_id": f"board-{k:02d}", "type": "timeline", "title_ref": "TITLE:enforcement_timeline",
              "one_sentence_task": "帮承办律师看清续版后执行进展走到哪一步", "barrier": "新进展与原有节点分散在不同材料里",
              "core_element": "时间", "why_not_text": "节点多，比先后要靠时间轴", "record_ids": base_ids, "excluded": []}
        board.setdefault("views", []).append(tl)
    tl["record_ids"] = [x for x in tl["record_ids"] if x != eid] + [eid]
    put(ws / "selection.json", dumps(sel))
    R.emit(f"新进展 {eid} 放进律师作战板的时间线 {tl['view_id']}。")

    R.emit("【6/7】核对、冻结 v1.1、出图")
    R.cmd_check(_args(R, [ws]))
    R.cmd_freeze(_args(R, [ws], label="v1.1", as_of="2101-01-10", change=["补入一条恢复执行申请（合成）"]))
    R.cmd_build(_args(R, [ws]))
    R.cmd_verify(_args(R, [ws]))

    R.emit("【7/7】版本差异")
    R.cmd_diff(_args(R, [ws], **{"from": "v1", "to": "v1.1"}))
    R.emit("")
    R.emit("演示完成。工作区在 工作区/，三版图在 工作区/版本/v1 与 v1.1，客户交付包在 交付-客户版-v1/，差异在 工作区/差异/。")
    R.emit("提醒：演示里的律师核定是模拟的；真实案件必须由律师本人确认后才运行 execution confirm。")
