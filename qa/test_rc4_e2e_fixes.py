"""rc.4 合成全流程试跑（两位操作员从零跑 v1、v1.1）后补的修复。全部虚构数据（2099 年、示例区）。

运行：<python> -B -m pytest qa/test_rc4_e2e_fixes.py -q -p no:cacheprovider（同 test_rc4_execution.py 的环境）
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from test_rc4_execution import R, _case, _freeze_and_select, _rec, run  # noqa: F401  （_no_pins 在下面重设）

import extra as X  # noqa: E402


@pytest.fixture(autouse=True)
def _no_pins(monkeypatch):
    monkeypatch.setattr(R, "verify_pins", lambda: None)


def _load(ws: Path) -> dict:
    return json.loads((ws / "facts.json").read_text(encoding="utf-8"))


def _save(ws: Path, f: dict) -> None:
    (ws / "facts.json").write_text(json.dumps(f, ensure_ascii=False, indent=2), encoding="utf-8")


# --- 第三人名称：保密区以外不得出现 -------------------------------------------------------

def _privacy_facts(quote: str, **q_kw) -> dict:
    srcs = [{"doc_id": "D001", "kind": "其他", "title": "情况说明"},
            {"doc_id": "D002", "kind": "流水", "title": "账户交易明细", "court_obtained": True}]
    recs = [
        _rec("P001", "party", "乙某", "D001", "乙某", {"role": "被执行人", "party_type": "自然人"}),
        _rec("P002", "party", "丁某", "D002", "对方户名：丁某", {"role": "案外人", "party_type": "自然人"},
             flags=["court_obtained", "privacy_restricted"], basis="法院调取、律师留档"),
        _rec("Q001", "proposition", "乙某称向他人借款已陆续归还", "D001", quote, {"text": "向他人借款已陆续归还"},
             record_type="source_statement", asserted_by="乙某", **q_kw),
    ]
    return {"sources": srcs, "records": recs}


def test_third_party_name_in_open_record_is_reported():
    probs = X.privacy_name_problems(_privacy_facts("我以前向表弟丁某借过钱，今年陆续还给他了"))
    assert len(probs) == 1 and probs[0].startswith("Q001：引文") and "“丁某”" in probs[0] and "privacy_restricted" in probs[0]


@pytest.mark.parametrize("quote,kw", [
    ("我以前向表弟丁某借过钱", {"flags": ["privacy_restricted"]}),          # 整条进保密区
    ("今年陆续还给他了", {}),                                                 # 引文截掉了名字
    ("我以前向表弟丁某借过钱", {"flags": ["privacy_minimized"], "confirm_note": "代称；原名“丁某”"}),  # 代称记录：原文在折叠框里
    ("我欠丁某某公司的货款", {}),                                             # 更长的其他主体名（见下）
])
def test_third_party_name_allowed_cases(quote, kw):
    f = _privacy_facts(quote, **kw)
    f["records"].append(_rec("P003", "party", "丁某某公司", "D001", "丁某某公司", {"role": "案外人", "party_type": "法人"}))
    assert X.privacy_name_problems(f) == []


def test_third_party_name_in_label_of_minimized_record_is_reported():
    f = _privacy_facts("今年陆续还给他了", flags=["privacy_minimized"])
    f["records"][2]["label"] = "乙某称向丁某借款已陆续归还"
    assert any("Q001：标签" in p for p in X.privacy_name_problems(f))


def test_check_blocks_third_party_name_leak(tmp_path, capsys):
    ws = _case(tmp_path)
    src = tmp_path / "情况说明.txt"
    src.write_text("<!-- page: 1 -->\n情况说明\n我以前向表弟丁某借过钱，今年陆续还给他了。\n乙某\n", encoding="utf-8")
    assert run("add-source", ws, src, "--kind", "其他", "--title", "情况说明") == 0
    f = _load(ws)
    f["records"] += [
        _rec("P004", "party", "丁某", "D003", "表弟丁某", {"role": "案外人", "party_type": "自然人"},
             flags=["privacy_restricted"], confirm_note="自然人第三人，只进作战板保密区"),
        _rec("Q001", "proposition", "乙某称向他人借款已陆续归还", "D003", "我以前向表弟丁某借过钱，今年陆续还给他了",
             {"text": "乙某称向他人借款已陆续归还"}, record_type="source_statement", asserted_by="乙某", basis="文书原文"),
    ]
    _save(ws, f)
    capsys.readouterr()
    assert run("check", ws) == 3
    assert "Q001：引文（D003 第 1 页）里有第三人 P004 的名称“丁某”" in capsys.readouterr().out
    f["records"][-1]["sources"][0]["quote"] = "今年陆续还给他了"
    _save(ws, f)
    capsys.readouterr()
    run("check", ws)
    assert "第三人 P004" not in capsys.readouterr().out


def test_scan_outputs_finds_split_names(tmp_path):
    f = _privacy_facts("今年陆续还给他了")
    svg = tmp_path / "judge-01.svg"
    svg.write_text('<svg><text><tspan>向丁</tspan>\n<tspan>某转账</tspan></text></svg>', encoding="utf-8")
    ok = tmp_path / "client-01.svg"
    ok.write_text("<svg><text>转给第三人</text></svg>", encoding="utf-8")
    hits = X.scan_outputs([svg, ok], f)
    assert hits == ["judge-01.svg：出现了第三人隐私记录 P002 的名称“丁某”"]


# --- 提醒：证据挂在对方陈述的“支持”栏 ---------------------------------------------------

def test_note_when_evidence_supports_respondent_statement():
    f = _privacy_facts("今年陆续还给他了")
    f["records"].append(_rec("V001", "evidence", "账户交易明细", "D002", "账户交易明细",
                             {"doc_ref": "D002", "pages": [1], "proves": ["Q001"]}))
    notes = X.notes(f, {"entries": []})
    assert any(n.startswith("V001 把 Q001 写在 proves") and "conflict_refs" in n for n in notes)
    f["records"][-1]["detail"] = {"doc_ref": "D002", "pages": [1], "proves": []}
    f["records"][-1]["conflict_refs"] = ["Q001"]
    assert not any("proves" in n for n in X.notes(f, {"entries": []}))


# --- 律师退回：记账、不能原样再核定、改写后仍须核定 ---------------------------------------

def _flag(f: dict, idx: int, note: str) -> None:
    f["records"][idx]["flags"] = ["needs_confirmation"]
    f["records"][idx]["confirm_note"] = note


def test_except_records_rejection_and_blocks_unchanged_reconfirm(tmp_path, capsys):
    ws = _case(tmp_path)
    f = _load(ws)
    _flag(f, 4, "立案日期请律师确认")
    _flag(f, 5, "补充页所载线索，未经核实")
    _save(ws, f)
    assert run("review", ws) == 0
    assert run("confirm", ws, "--all", "--except", "E002", "--by", "测试律师", "--note", "其余确认，E002 退回") == 0
    led = json.loads((ws / "核定记录.json").read_text(encoding="utf-8"))
    rej = [e for e in led["entries"] if e.get("action") == "退回"]
    assert [e["id"] for e in rej] == ["E002"] and rej[0]["note"] == "其余确认，E002 退回"
    capsys.readouterr()
    assert run("confirm", ws, "--ids", "E002") == 3                         # 原样不能再核定
    assert "律师退回过的内容，没有实质改写" in capsys.readouterr().err
    f = _load(ws)
    f["records"][5]["flags"] = []                                            # 去掉标记也躲不过
    f["records"][5]["label"] = "2099年6月1日 申请执行人提交财产线索（待核实）"
    _save(ws, f)
    capsys.readouterr()
    assert run("freeze", ws, "--label", "v1") == 3
    assert "E002：律师退回过，改写后冻结前须经律师核定" in capsys.readouterr().out
    assert run("review", ws) == 0
    sheet = (ws / "核定单.md").read_text(encoding="utf-8")
    assert "律师退回过" in sheet and "E002" in sheet
    assert run("confirm", ws, "--ids", "E002", "--by", "测试律师", "--note", "改后的写法认可") == 0
    assert run("freeze", ws, "--label", "v1") == 0
    assert "已冻结" in (ws / "核定单.md").read_text(encoding="utf-8").split("\n")[2]   # 冻结后重写，不留过期说法


def test_reject_option_revokes_earlier_confirmation(tmp_path, capsys):
    ws = _case(tmp_path)
    f = _load(ws)
    _flag(f, 5, "补充页所载")
    _save(ws, f)
    assert run("review", ws) == 0
    assert run("confirm", ws, "--ids", "E002") == 0
    assert run("confirm", ws, "--reject", "E002", "--note", "律师改主意") == 0
    assert "confirmed_by_root" not in _load(ws)["records"][5]
    capsys.readouterr()
    assert run("confirm", ws, "--all") == 3                                  # 唯一待核定的是退回原样的那条
    assert "没有可以核定的记录" in capsys.readouterr().err
    assert run("confirm", ws, "--ids", "E002", "--reject", "E002") == 2


def test_confirm_all_reports_unchanged_ones(tmp_path, capsys):
    ws = _case(tmp_path)
    f = _load(ws)
    _flag(f, 4, "立案日期请律师确认")
    _save(ws, f)
    assert run("review", ws) == 0
    assert run("confirm", ws, "--all") == 0
    f = _load(ws)
    _flag(f, 5, "补充页所载")
    _save(ws, f)
    assert run("review", ws) == 0
    capsys.readouterr()
    assert run("confirm", ws, "--all") == 0
    out = capsys.readouterr().out
    assert "核定 1 条：E002" in out and "另有 1 条早先已核定" in out


# --- 核定单：推断前提、补充阶段键、两张词表分开比 ---------------------------------------------

def test_review_lists_premises_stage_keys_and_vocab(tmp_path):
    ws = _case(tmp_path)
    f = _load(ws)
    f["records"].append(_rec("Q009", "proposition", "转出在执行通知之前", "D001", "本院于2099年5月6日立案执行",
                             {"text": "转出在执行通知之前"}, record_type="inference", flags=["needs_confirmation"],
                             confirm_note="按日期先后推断", context_refs=["E001", "E002"]))
    f["records"][5]["stage_key"] = "x-lawyer-contact"
    f["records"][5]["confirm_note"] = "律师电话联系，正式主线没有这一阶段"
    f["vocab"]["event_actions"] += ["转账", "电话联系"]                      # “转账”在关系词表里本来就有
    f["vocab"]["relation_verbs"] += ["亲属"]
    _save(ws, f)
    assert run("review", ws) == 0
    sheet = (ws / "核定单.md").read_text(encoding="utf-8")
    assert "推断前提：E001 2099年5月6日 立案执行；E002 " in sheet
    assert "阶段键 x-lawyer-contact；理由：律师电话联系" in sheet
    assert "新增的事件动作（2 个）" in sheet and "转账、电话联系" in sheet
    assert "新增的关系用词（1 个）" in sheet


# --- 出图输入存档：历史版本完整复核 -------------------------------------------------------------

def test_history_verifies_fully_from_archived_inputs(tmp_path, capsys):
    ws = _case(tmp_path)
    _freeze_and_select(ws)
    assert run("build", ws) == 0
    idx = json.loads((ws / "出图输入" / "v1" / "存档索引.json").read_text(encoding="utf-8"))
    assert "selection.json" in idx["files"]
    assert run("revise", ws) == 0
    f = _load(ws)
    f["records"][5]["label"] = "2099年6月1日 申请执行人向法院提交财产线索"
    _save(ws, f)
    assert run("freeze", ws, "--label", "v1.1") == 0
    (ws / "intents").mkdir(exist_ok=True)
    assert run("build", ws) == 0
    capsys.readouterr()
    assert run("verify", ws, "--label", "v1") == 0
    out = capsys.readouterr().out
    assert "完整复核" in out and "部分" not in out
    sel = ws / "出图输入" / "v1" / "selection.json"                          # 存档被改：不能拿来复核
    os.chmod(sel, 0o644)
    sel.write_text(sel.read_text(encoding="utf-8").replace("帮读者", "帮"), encoding="utf-8")
    capsys.readouterr()
    assert run("verify", ws, "--label", "v1") == 3
    assert "存档被改过" in capsys.readouterr().err


# --- 同一原件换文字稿；PDF 页数提醒 ---------------------------------------------------------

def test_same_original_reregisters_only_after_old_is_out_of_scope(tmp_path, capsys):
    ws = tmp_path / "w"
    assert run("init", ws, "--case-id", "t3", "--matter-label", "测试案") == 0
    pdf = tmp_path / "情况说明.pdf"
    pdf.write_bytes(b"%PDF-1.4\n1 0 obj << /Type /Pages /Kids [2 0 R] /Count 1 >> endobj\n2 0 obj << /Type /Page >> endobj\n")
    t1, t2 = tmp_path / "稿一.txt", tmp_path / "稿二.txt"
    t1.write_text("<!-- page: 1 -->\n收到执行栽定书\n", encoding="utf-8")
    t2.write_text("<!-- page: 1 -->\n收到执行裁定书\n", encoding="utf-8")
    assert run("add-source", ws, pdf, "--kind", "其他", "--text", t1) == 0
    capsys.readouterr()
    assert run("add-source", ws, pdf, "--kind", "其他", "--text", t2) == 3          # 旧来源还在用
    assert "in_scope 改成 false" in capsys.readouterr().err
    f = _load(ws)
    f["sources"][0]["in_scope"] = False
    _save(ws, f)
    assert run("add-source", ws, pdf, "--kind", "其他", "--text", t1) == 3          # 文字稿没改
    assert run("add-source", ws, pdf, "--kind", "其他") == 2                        # 重新登记必须给 --text
    assert run("add-source", ws, pdf, "--kind", "其他", "--text", t2) == 0
    assert [s["doc_id"] for s in _load(ws)["sources"]] == ["D001", "D002"]


def test_pdf_page_count_reminders(tmp_path, capsys):
    ws = tmp_path / "w"
    assert run("init", ws, "--case-id", "t4", "--matter-label", "测试案") == 0
    empty = tmp_path / "空.pdf"
    empty.write_bytes(b"%PDF-1.4\n1 0 obj << /Type /Pages /Kids [] /Count 0 >> endobj\n")
    t = tmp_path / "稿.txt"
    t.write_text("<!-- page: 1 -->\n文字\n<!-- page: 2 -->\n文字二\n", encoding="utf-8")
    capsys.readouterr()
    assert run("add-source", ws, empty, "--kind", "其他", "--text", t) == 0
    assert "0 页" in capsys.readouterr().err
    one = tmp_path / "一页.pdf"
    one.write_bytes(b"%PDF-1.4\n1 0 obj << /Type /Pages /Kids [2 0 R] /Count 1 >> endobj\n")
    assert run("add-source", ws, one, "--kind", "其他", "--text", t) == 0
    assert "约 1 页，文字稿是 2 页" in capsys.readouterr().err


def test_third_party_name_in_source_title_is_reported():
    f = _privacy_facts("今年陆续还给他了")
    f["sources"][0]["title"] = "乙某关于向丁某还款的情况说明"
    assert any(p.startswith("来源 D001 的题名") for p in X.privacy_name_problems(f))
    f["sources"][0]["title"] = "情况说明"
    f["sources"][1]["title"] = "丁某账户交易明细"                           # 调取材料：对外只显示固定说明
    assert X.privacy_name_problems(f) == []
