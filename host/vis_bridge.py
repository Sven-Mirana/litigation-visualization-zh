"""上游冻结桥：已冻结的普通直租工作区/出件 → R8 兼容的可视化工作区（FROZEN-07 + TEXT-PASS 兼容收据 + 交付 profile）。
- 不改 07、不改原始来源、不手写上游成功门：TEXT-PASS 只由上游真实收据推出（case-check 0、直租业务门 PASS/REVIEW_ONLY、produce COMPLETE），
  并原样携带上游实际状态（REVIEW_ONLY、L1 HOLD-NOT-FOR-FILING 等）。它只是可视化的技术输入条件，不是法律终审或原件鉴真。
- 结构预检：九节标题与五个固定表头（标准库）；受控环境可用时再用 r3 引擎本身零输出干跑 DeliveryIR。
- 任何不符 → 退出 3，零写入（新工作区不建立；预检临时目录只在本桥自建的临时位置并清理）。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

MD07 = "07-诉讼案件办案方案工作底稿.md"
TITLES = ["第一节　主体与角色", "第二节　合同与交易链", "第三节　履行与交付链", "第四节　款项与余额", "第五节　通知抗辩与期间",
          "第六节　要件-事实-证据矩阵", "第七节　证据索引", "第八节　诉讼阶段计划", "第九节　风险与暂停事项"]
FIXED = {"A01": [("主体", "角色", "要点", "来源"), ("角色", "主体", "说明")],
         "A04": [("项目", "金额（元）", "口径"), ("口径", "项目", "金额（万元）", "说明")],
         "A06": [("要件", "事实", "证据", "缺口", "状态"), ("要件", "事实主张", "对应证据", "状态", "备注")],
         "A08": [("阶段", "动作", "出口"), ("阶段", "主要动作", "时点")],
         "A09": [("编号", "类别", "内容", "解除条件"), ("风险事项", "等级", "说明", "处置")]}
BOUND_BY = {"PRODUCE-RECEIPT": "出件目录（直租 produce 产物）", "LEASE-RECEIPT": "出件目录（直租 produce 产物）",
            "LEASE-CHECK": "LEASE-RECEIPT.lease_check_sha256", "LEASE-SSOT": "LEASE-CHECK.ssot_sha256",
            "DRAFT-PROVENANCE": "PRODUCE-RECEIPT.input_files_sha256[DRAFT-PROVENANCE.json]",
            "SOURCES": "DRAFT-PROVENANCE.source_files（文件哈希/锚）+ 段哈希由绑定字节重算"}
CASE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PREPARED_BY = "诉讼可视化插件自动整理（待律师复核）"
SUMMARY = ["本审阅稿只依据同案冻结 07 已登记的内容整理，不新增案件事实、金额或法律结论。",
           "页面中的待核、推算、单方陈述等限定语照录 07 原文；未注明来源的条目以 07 行级位置为准。"]
NEXT = ["由律师逐项核对事实、证据与来源原件。", "核对推算金额、未定日期与待核事项后再决定是否对外使用。"]
SCOPE = ["唯一语义输入为同案冻结 07（与上游出件绑定的同一份字节）。", "当前产物为审阅稿，不构成客户放行、法院提交或法律意见。",
         "原文默认保留；若需脱敏须用户另行明确要求并只处理派生件。"]


def sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha(p: Path) -> str:
    return sha_b(p.read_bytes())


def jload(p: Path):
    return json.loads(p.read_text(encoding="utf-8-sig"))


def hold(msgs: list[str]) -> int:
    print("HOLD-VIS-KIT：", file=sys.stderr)
    for m in msgs:
        print(f"  - {m}", file=sys.stderr)
    return 3


def structure_problems(text: str) -> list[str]:
    """R8 九锚结构预检（标准库，逐项诊断）。"""
    P = []
    idx = []
    for t in TITLES:
        m = re.search(rf"^## {re.escape(t)}$", text, re.M)
        if not m:
            P.append(f"07 缺精确节标题“## {t}”")
        idx.append(m.start() if m else -1)
    if P:
        return P
    if idx != sorted(idx):
        return ["07 九节顺序错乱"]
    for i, t in enumerate(TITLES):
        seg = text[idx[i]: idx[i + 1] if i + 1 < 9 else len(text)]
        aid = f"A{i + 1:02d}"
        extra = [l for l in seg.splitlines()[1:] if re.match(r"^#{1,6}\s", l)]
        if extra:
            P.append(f"{aid}（{t}）内有未路由子标题 {extra[:2]}（R8 把第九节延伸到文末；附录等须放到其他文书或作为本节表格/散文）")
        if aid in FIXED:
            rows = [l for l in seg.splitlines() if l.startswith("|")]
            if not rows:
                P.append(f"{aid}（{t}）缺固定表格；可用表头：{' | '.join(FIXED[aid][0])}")
                continue
            head = tuple(c.strip() for c in rows[0].strip().strip("|").split("|"))
            if head not in FIXED[aid]:
                P.append(f"{aid}（{t}）表头 {head} 不是 R8 固定表头之一：{[' | '.join(h) for h in FIXED[aid]]}")
    return P


def freshness_problems(need: dict, pr: dict, lr: dict, lc: dict, dp: dict) -> list:
    """当前上游文件字节 ↔ 上游已核/已出件收据记录的哈希（逐项诊断）。绑定链：LEASE-RECEIPT（出件目录）→ LEASE-CHECK → LEASE-SSOT；
    PRODUCE-RECEIPT（出件目录）→ DRAFT-PROVENANCE → 来源定位副本文件哈希与锚 → SOURCES.json 的文件与段（段哈希由绑定字节重算）。"""
    P = []
    lc_sha = sha(need["LEASE-CHECK"])
    if lr.get("lease_check_sha256") != lc_sha:
        P.append(f"LEASE-CHECK.json 当前 sha256={lc_sha[:16]}… 与 LEASE-RECEIPT.lease_check_sha256={str(lr.get('lease_check_sha256'))[:16]}… 不符（核对收据在出件后被改动）")
    ssot_sha = sha(need["LEASE-SSOT"])
    if lc.get("ssot_sha256") != ssot_sha:
        P.append(f"LEASE-SSOT.json 当前 sha256={ssot_sha[:16]}… 与 LEASE-CHECK.ssot_sha256={str(lc.get('ssot_sha256'))[:16]}… 不符："
                 "SSOT 在 lease-check 之后被改动，不能据此生成客户标签等默认字段（请重新跑直租 lease-check/produce，或核对改动）")
    dp_sha = sha(need["DRAFT-PROVENANCE"])
    if (pr.get("input_files_sha256") or {}).get("DRAFT-PROVENANCE.json") != dp_sha:
        P.append(f"DRAFT-PROVENANCE.json 当前 sha256={dp_sha[:16]}… 与 PRODUCE-RECEIPT.input_files_sha256 登记不符（来源登记在出件后被改动）")
        return P
    try:
        src = jload(need["SOURCES"])
    except (OSError, ValueError) as e:
        return P + [f"SOURCES.json 不可解析：{type(e).__name__}"]
    bound_files = {f.get("relpath"): f for f in dp.get("source_files", [])}
    seen = set()
    for s in src.get("sources", []):
        rel = s.get("relpath"); seen.add(rel); b = bound_files.get(rel)
        if b is None:
            P.append(f"SOURCES.json 含出件来源登记中没有的文件 {rel}"); continue
        if s.get("sha256") != b.get("sha256"):
            P.append(f"SOURCES.json 中 {rel} 的 sha256 与 DRAFT-PROVENANCE 登记不符"); continue
        f = Path(s.get("root") or "") / rel
        try:
            data = f.read_bytes()
        except OSError:
            P.append(f"来源定位副本 {rel} 不可读"); continue
        if sha_b(data) != b.get("sha256"):
            P.append(f"来源定位副本 {rel} 当前字节与出件登记不符"); continue
        try:
            lines = data.decode("utf-8").splitlines()
        except UnicodeDecodeError:
            P.append(f"来源定位副本 {rel} 不是有效 UTF-8，无法重算段哈希"); continue   # rc.2 复核：不让异常代替诊断
        anchors = [c.get("anchor") for c in s.get("sections", [])]
        if anchors != list(b.get("anchors") or []):
            P.append(f"SOURCES.json 中 {rel} 的段锚列表与 DRAFT-PROVENANCE 登记不符")
        for c in s.get("sections", []):
            a, e = c.get("start_line"), c.get("end_line")
            if not (isinstance(a, int) and isinstance(e, int) and 1 <= a <= e <= len(lines)) or sha_b("\n".join(lines[a - 1:e]).encode("utf-8")) != c.get("sha256"):
                P.append(f"SOURCES.json 中 {rel}#{c.get('anchor')} 的行范围/段哈希与绑定字节重算不符"); break
    missing = sorted(set(bound_files) - seen)
    if missing:
        P.append(f"SOURCES.json 缺少出件来源登记中的文件 {missing}")
    return P


def run(up_ws: Path, up_out: Path, vis: Path, *, case_id: str, client_label, matter_label, materials_as_of, data_class: str,
        env_python, package: Path, host: Path) -> int:
    up_ws, up_out, vis = up_ws.expanduser().resolve(), up_out.expanduser().resolve(), vis.expanduser()
    P: list[str] = []
    if vis.is_symlink() or (vis.exists() and (not vis.is_dir() or any(vis.iterdir()))):
        return hold(["新可视化工作区已存在且非空（或为 symlink）；请换新目录，不覆盖已有内容"])
    need = {"PRODUCE-RECEIPT": up_out / "PRODUCE-RECEIPT.json", "LEASE-RECEIPT": up_out / "LEASE-RECEIPT.json",
            "LEASE-CHECK": up_ws / "LEASE-CHECK.json",
            "DRAFT-PROVENANCE": up_ws / "九文书md" / "DRAFT-PROVENANCE.json", "SOURCES": up_ws / "SOURCES.json",
            "LEASE-SSOT": up_ws / "LEASE-SSOT.json", "07": up_ws / "九文书md" / MD07}
    miss = [k for k, p in need.items() if not p.is_file()]
    if miss:
        return hold([f"上游缺必需文件：{miss}（须是普通直租插件已 produce 的同案工作区与出件目录）"])
    try:
        pr, lr, lc = jload(need["PRODUCE-RECEIPT"]), jload(need["LEASE-RECEIPT"]), jload(need["LEASE-CHECK"])
        dp, ss = jload(need["DRAFT-PROVENANCE"]), jload(need["LEASE-SSOT"])
    except (OSError, ValueError) as e:
        return hold([f"上游收据不可解析：{type(e).__name__}"])
    # rc.2（LV-R1-UNBOUND-SSOT-DEFAULT-CLIENT-LABEL-01）：新鲜性绑定——本桥消费的每个上游文件，其当前字节必须等于上游真实门记录的哈希；
    # 在读取任何 SSOT 值（默认客户标签、材料截止日）之前核对，不符即 HOLD，零写入。没有任何上游收据绑定的文件（如 CASE-CHECK.json）不再作为依据读取。
    F = freshness_problems(need, pr, lr, lc, dp)
    if F:
        return hold(F)
    md07_bytes = need["07"].read_bytes()
    md07_sha = sha_b(md07_bytes)
    # 同案
    ids = {"DRAFT-PROVENANCE": dp.get("case_id"), "PRODUCE.binding": (pr.get("binding") or {}).get("case_id"),
           **{f"LEASE-CHECK.{k}": v for k, v in (lc.get("case_id") or {}).items()}, "LEASE-SSOT": ss.get("case_id")}
    off = {k: v for k, v in ids.items() if v != case_id}
    if off:
        P.append(f"跨案：--case-id={case_id}，上游登记 {off}")
    # 冻结：当前 07 字节 = produce 实际消费的 = lease-check 核过的 = provenance 登记的
    bound = {"PRODUCE.input_files_sha256": (pr.get("input_files_sha256") or {}).get(MD07),
             "LEASE-CHECK.md_sha256": (lc.get("md_sha256") or {}).get(MD07),
             "DRAFT-PROVENANCE": next((d.get("md_sha256") for d in dp.get("documents", []) if d.get("md_relpath") == MD07), None)}
    for k, v in bound.items():
        if v != md07_sha:
            P.append(f"冻结不符：当前 07 sha256={md07_sha[:16]}…，{k} 登记 {str(v)[:16]}…（07 在出件后被改动或不是同一份）")
    # 上游真实门
    steps = pr.get("steps") or []
    if pr.get("status") != "COMPLETE" or any(s.get("exit") != 0 for s in steps) or (pr.get("binding") or {}).get("status") != "bound":
        P.append(f"上游 produce 未 COMPLETE（status={pr.get('status')}，非 0 步骤 {[s.get('step') for s in steps if s.get('exit') != 0]}）")
    if (pr.get("case_check") or {}).get("exit") != 0:
        P.append("上游 produce 内 case-check 非 0")
    if pr.get("input_unchanged") is not True:
        P.append("上游 produce 未确认输入不变")
    gate = lr.get("business_gate")
    if lr.get("status") != "COMPLETE" or gate not in ("PASS", "REVIEW_ONLY"):
        P.append(f"上游直租业务门不可用于可视化：LEASE-RECEIPT status={lr.get('status')} business_gate={gate}（FAIL/DIVERT 不出可视化）")
    if lc.get("status") not in ("PASS", "REVIEW_ONLY"):
        P.append(f"上游 LEASE-CHECK status={lc.get('status')}（须 PASS 或 REVIEW_ONLY）")
    if lr.get("inputs_same_as_checked") is not True:
        P.append("LEASE-RECEIPT 未确认出件输入与核对时相同（inputs_same_as_checked）")
    # 结构
    try:
        text07 = md07_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return hold(P + ["07 不是有效 UTF-8"])
    P += structure_problems(text07)
    # profile
    if data_class not in ("identified", "deidentified", "synthetic"):
        P.append("--data-class 须为 identified / deidentified / synthetic")
    parties = ss.get("parties") or {}
    lessor = ((parties.get("lessor") or {}).get("value") or "").strip()
    if not client_label:
        client_label = lessor or None
    if not client_label:
        P.append("无法取得客户标签：SSOT 无出租人全称，请用 --client-label 显式提供")
    matter_label = matter_label or "融资租赁合同纠纷可视化审阅稿"
    if not materials_as_of:
        bd = ((ss.get("amounts") or {}).get("due_rent") or {}).get("basis_date") or {}
        materials_as_of = bd.get("value") if isinstance(bd, dict) else None
    if not materials_as_of or not DATE_RE.fullmatch(str(materials_as_of)):
        P.append("材料截止日期未知：SSOT 无已到期租金基准日，请用 --materials-as-of YYYY-MM-DD 显式提供（不推断）")
    for lab, v in (("client_label", client_label), ("matter_label", matter_label)):
        if v and (len(v) > 160 or "/Users/" in v or "file://" in v or "\\" in v):
            P.append(f"{lab} 过长或含路径")
    if P:
        return hold(P)
    case_ref = case_id if CASE_REF_RE.fullmatch(case_id) else "case-" + sha_b(case_id.encode("utf-8"))[:12]
    status_line = (f"上游直租业务门：{gate}{'（审阅稿：直租链或付款情况待核）' if lr.get('review_only') else ''}；"
                   f"L1：{lr.get('l1_gate')}（不可直接提交）。本可视化不改变上游状态。")
    profile = {"schema": "client-delivery-profile/1.0", "case_ref": case_ref, "internal_case_id_sha256": sha_b(case_id.encode("utf-8")),
               "data_class": data_class, "release_state": "REVIEW_DRAFT", "client_label": client_label, "matter_label": matter_label,
               "materials_as_of": materials_as_of, "confidentiality": "INTERNAL_REVIEW_ONLY", "prepared_by": PREPARED_BY,
               "executive_summary": [status_line] + SUMMARY, "next_steps": NEXT, "scope_items": SCOPE}
    text_pass = {"schema": "vis.text-pass-receipt/v1", "case_id": case_id, "result": "PASS",
                 "meaning": "可视化技术输入条件（R8 兼容）：上游 case-check 0、直租业务门 PASS/REVIEW_ONLY、produce COMPLETE 且 07 字节绑定。不是法律终审、原件鉴真或客户放行。",
                 "upstream": {"business_gate": gate, "review_only": lr.get("review_only"), "l1_gate": lr.get("l1_gate"),
                              "draft_allowed_holds": lr.get("draft_allowed_holds"), "route_status": (lr.get("route") or {}).get("status"),
                              "lease_check_status": lc.get("status"), "produce_status": pr.get("status")},
                 "derived_from": {k: {"sha256": sha(p), "bound_by": BOUND_BY[k]} for k, p in need.items() if k != "07"}, "md07_sha256": md07_sha,
                 "freshness": "rc.2：上列每个上游文件的当前字节均已对回其绑定收据（见 bound_by）；CASE-CHECK.json 无收据绑定，不作依据"}
    manifest = {"schema": "vis.frozen-07-manifest/v1", "case_id": case_id, "md_relpath": MD07, "md_sha256": md07_sha}
    binding = {"schema": "litviz.upstream-binding/v1", "case_id": case_id, "upstream_workspace": str(up_ws), "upstream_output": str(up_out),
               "files": {k: {"path": str(p), "sha256": sha(p)} for k, p in need.items()}, "data_class": data_class,
               "data_class_note": "identified = 原样材料保留（默认）；不是放行或法律终审"}
    vis.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f".{vis.name}.staging-", dir=vis.parent))
    try:
        (stage / "frozen-07").mkdir()
        (stage / "frozen-07" / MD07).write_bytes(md07_bytes)
        w = lambda name, obj: (stage / name).write_text(json.dumps(obj, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
        (stage / "frozen-07" / "FROZEN-07-MANIFEST.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
        w("TEXT-PASS-RECEIPT.json", text_pass); w("CLIENT-DELIVERY-PROFILE.json", profile); w("UPSTREAM-BINDING.json", binding)
        dry = {"status": "SKIPPED", "reason": "受控环境未安装（只做了标准库结构预检）"}
        if env_python:
            import plat  # rc.6：Windows 子进程带 -X utf8，输出按 UTF-8 解码、不弹窗；macOS 参数与 rc.5 相同
            r = plat.run_capture([str(env_python), *plat.PYFLAGS, str(host / "r8_precheck.py"), str(package), case_id, str(stage / "frozen-07"),
                                  str(stage / "TEXT-PASS-RECEIPT.json"), str(stage / "CLIENT-DELIVERY-PROFILE.json")])
            try:
                dry = json.loads(r.stdout.strip().splitlines()[-1])
            except Exception:
                dry = {"status": "FAIL", "error": (r.stderr or r.stdout)[-400:]}
            if r.returncode != 0 or dry.get("status") != "PASS":
                shutil.rmtree(stage, ignore_errors=True)
                return hold([f"R8 引擎干跑未通过：{dry.get('error')}"])
        kit = {"schema": "litviz.vis-kit/v1", "case_id": case_id, "md07_sha256": md07_sha, "upstream_business_gate": gate,
               "upstream_review_only": lr.get("review_only"), "upstream_l1_gate": lr.get("l1_gate"), "r8_dry_run": dry,
               "files": {n: sha(stage / n) for n in ("TEXT-PASS-RECEIPT.json", "CLIENT-DELIVERY-PROFILE.json", "UPSTREAM-BINDING.json")}}
        w("VIS-KIT.json", kit)
        if vis.exists():
            vis.rmdir()           # 只可能是先前确认过的空目录
        os.replace(stage, vis)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    print(json.dumps({"status": "PASS", "vis_workspace": str(vis), "case_id": case_id, "upstream_business_gate": gate, "r8_dry_run": dry.get("status")}, ensure_ascii=False))
    return 0
