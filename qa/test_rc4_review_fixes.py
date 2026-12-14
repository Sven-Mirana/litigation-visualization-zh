"""rc.4 对抗复核（15 项实测问题）后补的修复。全部虚构数据（2099 年、示例区）。

运行：<python> -B -m pytest qa/test_rc4_review_fixes.py -q -p no:cacheprovider（同 test_rc4_execution.py 的环境）
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from test_rc4_execution import R, _case, _freeze_and_select, _rec, run  # noqa: F401
from test_rc4_e2e_fixes import _privacy_facts

import extra as X  # noqa: E402


@pytest.fixture(autouse=True)
def _no_pins(monkeypatch):
    monkeypatch.setattr(R, "verify_pins", lambda: None)


def _load(ws: Path) -> dict:
    return json.loads((ws / "facts.json").read_text(encoding="utf-8"))


def _save(ws: Path, f: dict) -> None:
    (ws / "facts.json").write_text(json.dumps(f, ensure_ascii=False, indent=2), encoding="utf-8")


def _flag(ws: Path, idx: int, note: str = "补充页所载，请律师确认") -> None:
    f = _load(ws)
    f["records"][idx]["flags"] = ["needs_confirmation"]
    f["records"][idx]["confirm_note"] = note
    _save(ws, f)


# --- 高-1 退回后把旧稿整份写回，不算核定 --------------------------------------------------

def test_restoring_old_facts_after_rejection_is_blocked(tmp_path, capsys):
    ws = _case(tmp_path)
    _flag(ws, 5)
    assert run("review", ws) == 0
    assert run("confirm", ws, "--ids", "E002") == 0
    before = (ws / "facts.json").read_text(encoding="utf-8")            # confirmed_by_root=true 的旧稿
    assert run("confirm", ws, "--reject", "E002", "--note", "律师：这条不行") == 0
    (ws / "facts.json").write_text(before, encoding="utf-8")            # 模型把旧稿整份写回
    capsys.readouterr()
    assert run("check", ws) == 3
    out = capsys.readouterr().out
    assert "E002：confirmed_by_root 不能手填" in out and "内容与律师退回的 E002 相同" in out
    assert run("freeze", ws, "--label", "v1") == 3


# --- 高-4、中-5 换编号、调顺序、删补确认键都不算改写 ------------------------------------------

def test_renamed_rejected_record_is_blocked(tmp_path, capsys):
    ws = _case(tmp_path)
    _flag(ws, 5)
    assert run("review", ws) == 0
    assert run("confirm", ws, "--reject", "E002") == 0
    f = _load(ws)
    f["records"][5]["id"] = "E009"                                      # 删旧建新，内容不动
    _save(ws, f)
    capsys.readouterr()
    assert run("check", ws) == 3
    assert "E009：内容与律师退回的 E002 相同" in capsys.readouterr().out
    assert run("freeze", ws, "--label", "v1") == 3


def test_trivial_edits_keep_the_same_content_digest():
    base = _rec("E002", "event", "2099年6月1日 申请执行人提交财产线索", "D002", "2099年6月1日 申请执行人向法院提交财产线索",
                {"date": {"value": "2099-06-01", "precision": "day"}, "action": "申请"},
                flags=["needs_confirmation", "date_approx"], confirm_note="补充页所载；需确认")
    d0 = X.content_digest(base)
    same = [
        dict(base, id="E099"),
        dict(base, flags=["date_approx", "needs_confirmation"]),
        dict(base, label="2099年6月1日  申请执行人 提交财产线索"),
        dict(base, confirm_note="补充页所载；需确认；label@sha256=" + "0" * 64),
        dict(base, confirm_note="补充页所载，需确认。"),
        dict(base, confirmed_by_root=True),
    ]
    assert all(X.content_digest(r) == d0 for r in same)
    assert X.content_digest(dict(base, label="2099年6月1日 申请执行人提交财产线索（待核实）")) != d0


# --- 高-2 只有代称主体的第三人：原名要写明，真名只能在保密区 --------------------------------

def _minimized_facts(note: str, quote: str = "2099-11-05 转出 48,000.00 对方户名：丁某") -> dict:
    srcs = [{"doc_id": "D001", "kind": "流水", "title": "账户交易明细"}]
    recs = [
        _rec("P001", "party", "乙某", "D001", "户名：乙某", {"role": "被执行人", "party_type": "自然人"}),
        _rec("P007", "party", "第三人", "D001", quote, {"role": "案外人", "party_type": "自然人"},
             flags=["privacy_minimized"], confirm_note=note),
        _rec("M007", "amount", "转给第三人的款项", "D001", "2099-11-05 转出 48,000.00 对方户名：丁某",
             {"value": "48000.00", "currency": "CNY"}),
    ]
    return {"sources": srcs, "records": recs}


def test_pseudonym_party_must_name_the_real_name():
    probs = X.privacy_name_problems(_minimized_facts("图上以“第三人”代称"))
    assert any(p.startswith("P007：标了 privacy_minimized（图上用代称），要在 confirm_note 里写机读的原名") for p in probs)
    probs = X.privacy_name_problems(_minimized_facts("代称；原名“丙某”"))
    assert any("原名“丙某”在本记录的引文里找不到" in p for p in probs)
    f = _minimized_facts("代称；原名“丁某”")
    f["records"][1]["label"] = "丁某"
    assert any("P007：标签或简称里有原名“丁某”" in p for p in X.privacy_name_problems(f))


def test_real_name_of_pseudonym_is_kept_inside_folds():
    f = _minimized_facts("代称；原名“丁某”")
    probs = X.privacy_name_problems(f)
    assert len(probs) == 1 and probs[0].startswith("M007：引文（D001 第 1 页）里有第三人 P007 的名称“丁某”")
    f["records"][2]["flags"] = ["privacy_minimized"]                    # 引文离不开名字：打代称，出处折叠
    f["records"][2]["confirm_note"] = "对方户名以“第三人”代称；原名“丁某”"
    assert X.privacy_name_problems(f) == []
    f["records"][2]["label"] = "转给丁某的款项"                           # 标签写真名照样拦
    assert any(p.startswith("M007：标签") for p in X.privacy_name_problems(f))


def test_package_scan_knows_pseudonym_real_names(tmp_path):
    svg = tmp_path / "judge-01.svg"
    svg.write_text("<svg><text>乙某向丁某转账</text></svg>", encoding="utf-8")
    assert X.scan_outputs([svg], _minimized_facts("代称；原名“丁某”")) == \
        ["judge-01.svg：出现了第三人隐私记录 P007 的名称“丁某”"]


# --- 中-6、中-7、低-15 空白、案号、对外案名、非人名豁免 ---------------------------------------

def test_spaced_names_are_found():
    priv = [("P011", "己某")]
    assert X.find_name("查封的挖掘机被己 某开走", priv, []) == ("P011", "己某")
    assert X.find_name("查封的挖掘机被己　某开走", priv, []) == ("P011", "己某")


def test_case_no_and_matter_label_are_checked_note_is_not():
    f = _privacy_facts("今年陆续还给他了")
    f["sources"][0]["case_no"] = "（2100）示例0101执恢0001号（案外人丁某）"
    f["sources"][0]["note"] = "丁某提供的复印件"                          # note 不印在图上，不核
    f["matter_label"] = "乙某执行案（涉丁某）"
    probs = X.privacy_name_problems(f)
    assert any(p.startswith("来源 D001 的案号") for p in probs)
    assert any(p.startswith("对外案名里有第三人") for p in probs)
    assert len(probs) == 2 and not any("的说明里" in p for p in probs)


def test_not_a_name_exemption_needs_a_flagged_record():
    f = _privacy_facts("今年陆续还给他了")
    f["records"][1]["label"] = "高峰"
    f["records"].append(_rec("E009", "event", "春节前还款高峰期法院集中扣划", "D001", "今年陆续还给他了",
                             {"date": {"value": "2099-01-20", "precision": "day"}, "action": "扣划"}))
    assert any(p.startswith("E009：标签") for p in X.privacy_name_problems(f))
    f["records"][-1]["confirm_note"] = "非人名“还款高峰期”"
    assert any(p.startswith("E009：标签") for p in X.privacy_name_problems(f))      # 没打标记：律师看不到，不豁免
    f["records"][-1]["flags"] = ["needs_confirmation"]
    assert X.privacy_name_problems(f) == []


# --- 高-3、低-10 法院调取的标记随原件走；停用来源不能再引用；同一原件只一个在用 ------------------

def test_court_obtained_flag_is_sticky(tmp_path, capsys):
    ws = tmp_path / "w"
    assert run("init", ws, "--case-id", "t5", "--matter-label", "测试案") == 0
    src = tmp_path / "流水.txt"
    src.write_text("<!-- page: 1 -->\n账户交易明细\n2099-12-06 收入 150,000.00\n", encoding="utf-8")
    assert run("add-source", ws, src, "--kind", "流水", "--title", "账户交易明细", "--court-obtained") == 0
    f = _load(ws)
    f["sources"][0]["in_scope"] = False
    _save(ws, f)
    fixed = tmp_path / "更正稿.txt"
    fixed.write_text("<!-- page: 1 -->\n账户交易明细（更正稿）\n2099-12-06 收入 150,000.00\n", encoding="utf-8")
    capsys.readouterr()
    assert run("add-source", ws, src, "--kind", "流水", "--title", "账户交易明细", "--text", fixed) == 0
    assert "新登记沿用" in capsys.readouterr().err
    f = _load(ws)
    assert f["sources"][1]["court_obtained"] is True
    del f["sources"][1]["court_obtained"]                               # 手工删掉标记
    _save(ws, f)
    capsys.readouterr()
    assert run("check", ws) == 3
    assert "来源 D002 的 court_obtained 与登记时不同" in capsys.readouterr().out
    f = _load(ws)
    f["sources"][1]["court_obtained"] = True
    f["sources"][0]["in_scope"] = True                                  # 旧的又改回在用
    _save(ws, f)
    capsys.readouterr()
    assert run("check", ws) == 3
    assert "是同一份原件，只能有一个在用" in capsys.readouterr().out


def test_out_of_scope_source_cannot_be_cited(tmp_path, capsys):
    ws = _case(tmp_path)
    f = _load(ws)
    f["sources"][1]["in_scope"] = False                                 # E002 还引着 D002
    _save(ws, f)
    capsys.readouterr()
    assert run("check", ws) == 3
    assert "E002：引用了已停用的来源 D002" in capsys.readouterr().out


# --- 中-8、中-9 核定只认律师看过的那一版；核定单印内容 ------------------------------------------

def test_confirm_all_only_covers_the_sheet(tmp_path, capsys):
    ws = _case(tmp_path)
    _flag(ws, 4, "立案日期请律师确认")
    assert run("review", ws) == 0
    _flag(ws, 5, "核定单之后才加的标记")
    capsys.readouterr()
    assert run("confirm", ws, "--all", "--note", "律师：核定单上的全部确认") == 0
    cap = capsys.readouterr()
    assert "核定 1 条：E001" in cap.out and "E002 不在第 1 号核定单" in cap.err
    assert run("confirm", ws, "--ids", "E002") == 3
    assert run("review", ws) == 0
    assert run("confirm", ws, "--ids", "E002") == 0


def test_review_prints_what_is_being_approved(tmp_path):
    ws = _case(tmp_path)
    f = _load(ws)
    f["records"][3]["short_label"] = "示例执行案"
    f["records"][3]["flags"] = ["short_form"]
    f["records"][3]["confirm_note"] = "图上用简称"
    _save(ws, f)
    assert run("review", ws) == 0
    sheet = (ws / "核定单.md").read_text(encoding="utf-8")
    assert "内容：简称“示例执行案”" in sheet and '"case_type":"执"' in sheet


# --- 低-11、低-12 出图用快照；交付过的版本不重出；存档里的 .DS_Store 不算改动 ---------------------

def test_build_snapshot_and_no_rebuild_after_delivery(tmp_path, capsys):
    ws = _case(tmp_path)
    _freeze_and_select(ws)
    (ws / "intents").mkdir(exist_ok=True)
    outside = tmp_path / "外部意图.json"
    outside.write_text("{}", encoding="utf-8")
    (ws / "intents" / "judge-01.json").symlink_to(outside)
    assert run("build", ws) == 3                                        # 快照阶段就停，没动版本目录
    assert not (ws / "版本" / "v1").exists() and not (ws / "出图输入" / "v1").exists()
    (ws / "intents" / "judge-01.json").unlink()
    assert run("build", ws) == 0
    (ws / "出图输入" / "v1" / ".DS_Store").write_bytes(b"\x00")
    assert run("verify", ws) == 0
    assert run("package", ws, "--audience", "client", "--to", tmp_path / "交付") == 0
    capsys.readouterr()
    assert run("build", ws) == 3
    assert "已经打过交付包（客户版）" in capsys.readouterr().err
    sel = json.loads((ws / "selection.json").read_text(encoding="utf-8"))
    sel["audiences"]["judge"]["views"][0]["one_sentence_task"] = "帮法官核对进度（改）"
    (ws / "selection.json").write_text(json.dumps(sel, ensure_ascii=False), encoding="utf-8")
    capsys.readouterr()
    assert run("verify", ws) == 0
    assert "改动不在产物里" in capsys.readouterr().err
    assert run("status", ws) == 0
    out = capsys.readouterr().out
    assert "已交付：v1 客户版" in out and "改动还不在图里" in out


# --- 低-13 结构坏了不报内部错误；页码写成小数要报 ---------------------------------------------

def test_malformed_facts_do_not_crash(tmp_path, capsys):
    ws = _case(tmp_path)
    f = _load(ws)
    f["records"][5]["sources"] = ["D002"]
    _save(ws, f)
    assert run("check", ws) == 3                                        # 不是 4（内部错误）
    f["records"][5]["sources"] = [{"doc_id": "D002", "page": 1.0,
                                   "quote": "2099年6月1日 申请执行人向法院提交财产线索"}]
    _save(ws, f)
    capsys.readouterr()
    assert run("check", ws) == 3
    assert "页码 1.0 要写成整数" in capsys.readouterr().out


# --- 其他：对外案名改动提醒、冻结说法 --------------------------------------------------------

def test_matter_label_change_is_reported_and_freeze_wording(tmp_path, capsys):
    ws = _case(tmp_path)
    f = _load(ws)
    f["matter_label"] = "甲机械公司执行案"
    _save(ws, f)
    capsys.readouterr()
    run("check", ws)
    assert "对外案名改成了“甲机械公司执行案”" in capsys.readouterr().err
    f["matter_label"] = "甲机械公司执行案（测试）"
    _save(ws, f)
    assert run("freeze", ws, "--label", "v1") == 0
    assert "不会自动印在图上" in capsys.readouterr().out


# --- 文档组第三轮发现：改种类的路、只出部分受众、非主体代称不补确认键 ------------------------------

def test_wrong_kind_is_fixed_by_reregistering_same_original(tmp_path, capsys):
    from test_rc4_execution import _docx
    ws = tmp_path / "w"
    assert run("init", ws, "--case-id", "t6", "--matter-label", "测试案") == 0
    d = tmp_path / "对账函.docx"
    d.write_bytes(_docx(["对账函", "截至2099年3月31日尚欠货款"], set()))
    assert run("add-source", ws, d, "--kind", "证明") == 0                       # 种类登记错了
    f = _load(ws)
    f["sources"][0]["in_scope"] = False
    _save(ws, f)
    same_text = ws / "文字稿" / "D001.txt"
    assert run("add-source", ws, d, "--kind", "证明", "--text", same_text) == 3   # 文字稿、种类都没变
    capsys.readouterr()
    assert run("add-source", ws, d, "--kind", "对账函", "--text", same_text) == 0
    assert "之前登记的种类是 证明" in capsys.readouterr().err
    assert [s["kind"] for s in _load(ws)["sources"]] == ["证明", "对账函"]


def test_partial_audience_build_cannot_wipe_others(tmp_path, capsys):
    ws = _case(tmp_path)
    _freeze_and_select(ws)
    assert run("build", ws) == 0
    capsys.readouterr()
    assert run("build", ws, "--audience", "judge") == 2
    assert "会把它们整个冲掉" in capsys.readouterr().err
    assert run("build", ws, "--audience", "judge", "--audience", "client", "--audience", "board") == 0


def test_confirm_adds_name_key_only_to_party_pseudonyms(tmp_path):
    ws = _case(tmp_path)
    f = _load(ws)
    f["records"][5]["flags"] = ["privacy_minimized"]
    f["records"][5]["confirm_note"] = "补充页里的对方以代称写"
    _save(ws, f)
    assert run("review", ws) == 0
    assert run("confirm", ws, "--ids", "E002") == 0
    assert "@sha256=" not in _load(ws)["records"][5]["confirm_note"]


# ===== 对抗复核第二轮 =====================================================================

def test_non_party_privacy_records_register_their_real_names():
    f = _minimized_facts("代称；原名“丁某”")
    f["records"].append(_rec("E028", "event", "乙某将钥匙交给第三人", "D001", "2099-11-05 转出 48,000.00 对方户名：丁某",
                             {"date": {"value": "2099-11-05", "precision": "day"}, "action": "交付"},
                             flags=["privacy_minimized"], confirm_note="代称"))
    assert any(p.startswith("E028：标了 privacy_minimized") for p in X.privacy_name_problems(f))
    f["records"][-1]["confirm_note"] = "代称；原名“庚某某”"                 # 声明的原名不在引文里
    assert any("E028：原名“庚某某”在本记录的引文里找不到" in p for p in X.privacy_name_problems(f))
    f2 = _minimized_facts("代称；原名“丁某”")
    f2["records"].append(_rec("E028", "event", "乙某开走挖掘机", "D001", "户名：乙某", {"action": "移走"},
                              flags=["privacy_restricted"], confirm_note="涉及第三人"))
    assert any(p.startswith("E028：标了 privacy_restricted，但认不出它保护的是谁") for p in X.privacy_name_problems(f2))
    f2["records"][-1]["confirm_note"] = "涉及第三人；原名“庚某某”"
    f2["records"].append(_rec("E029", "event", "庚某某当晚开走挖掘机", "D001", "户名：乙某", {"action": "移走"}))
    assert any(p.startswith("E029：标签里有第三人 E028 的名称“庚某某”") for p in X.privacy_name_problems(f2))


def test_declared_names_must_look_like_names():
    for bad in ("对方户名：丁某", "转出48,000.00"):
        probs = X.privacy_name_problems(_minimized_facts(f"代称；原名“{bad}”"))
        assert any("不像人名" in p for p in probs), bad
    f = _privacy_facts("今年陆续还给他了")
    f["records"][1]["label"] = "丁某（乙某表弟）"
    assert any("第三人隐私主体的标签或简称“丁某（乙某表弟）”要写纯姓名" in p for p in X.privacy_name_problems(f))


def test_exemption_only_covers_its_own_record():
    f = _minimized_facts("代称；原名“丁某”")
    f["records"][2]["flags"] = ["privacy_minimized"]
    f["records"][2]["confirm_note"] = "对方户名以“第三人”代称；原名“丁某”"
    f["records"].append(_rec("T001", "period", "冻结期限", "D001", "户名：乙某", {},
                             flags=["date_approx"], confirm_note="推算；非人名“向丁某转账”"))
    f["records"].append(_rec("E027", "event", "乙某向丁某转账48,000.00元", "D001", "户名：乙某", {"action": "转账"}))
    probs = X.privacy_name_problems(f)
    assert any(p.startswith("E027：标签") for p in probs)


def test_real_name_declaration_in_an_open_note_is_a_leak():
    f = _minimized_facts("代称；原名“丁某”")
    f["records"][2]["flags"] = ["privacy_minimized"]
    f["records"][2]["confirm_note"] = "对方户名以“第三人”代称；原名“丁某”"
    f["records"].append(_rec("E021", "event", "钥匙交给了第三人", "D001", "户名：乙某", {"action": "交付"},
                             confirm_note="交给了第三人（原名“丁某”），未见收条"))
    assert any(p.startswith("E021：核定说明里有第三人") for p in X.privacy_name_problems(f))


def test_content_digest_ignores_more_cosmetic_edits():
    base = _rec("M007", "amount", "转给第三人的款项", "D010", "2099-11-05 转出 48,000.00 对方户名：丁某",
                {"value": "48000.00", "currency": "CNY", "parties": ["P002", "P007"]},
                flags=["privacy_minimized"], confirm_note="代称；原名“丁某”")
    base["sources"].append({"doc_id": "D009", "page": 3, "quote": "转给了丁某"})
    d0 = X.content_digest(base)
    same = [
        dict(base, sources=list(reversed(base["sources"]))),
        dict(base, gap_reason=None, context_refs=[], support_refs=[]),
        {k: v for k, v in base.items() if k != "flags"} | {"flags": ["privacy_minimized"]},
        dict(base, detail=dict(base["detail"], value="48000.0", parties=["P007", "P002"])),
        dict(base, confirm_note="图上用代称，说明改了措辞；原名“丁某”"),
    ]
    assert all(X.content_digest(r) == d0 for r in same)
    assert X.content_digest(dict(base, confirm_note="代称；原名“丙某”")) != d0       # 原名变了是实质改动
    assert X.content_digest(dict(base, detail=dict(base["detail"], value="48001.00"))) != d0


def test_deleted_rejected_record_needs_lawyer_drop(tmp_path, capsys):
    ws = _case(tmp_path)
    _flag(ws, 5)
    assert run("review", ws) == 0
    assert run("confirm", ws, "--reject", "E002") == 0
    f = _load(ws)
    rec = f["records"].pop(5)
    rec["id"] = "E009"
    rec["label"] = "2099年6月1日 申请执行人提交了财产线索"                  # 换编号、改一个字
    rec["flags"] = []
    f["records"].append(rec)
    _save(ws, f)
    capsys.readouterr()
    assert run("freeze", ws, "--label", "v1") == 3
    assert "律师退回的 E002 不在事实表里了" in capsys.readouterr().out
    assert run("confirm", ws, "--drop", "E002") == 2                         # 要记律师原话
    assert run("confirm", ws, "--drop", "E002", "--note", "律师：这条删掉，改写成新的那条可以") == 0
    assert run("freeze", ws, "--label", "v1") == 0


def test_unreject_lets_original_wording_back_after_lawyer_says_so(tmp_path, capsys):
    ws = _case(tmp_path)
    _flag(ws, 5)
    assert run("review", ws) == 0
    assert run("confirm", ws, "--reject", "E002") == 0
    capsys.readouterr()
    assert run("check", ws) == 3
    assert "--unreject E002" in capsys.readouterr().out
    assert run("confirm", ws, "--unreject", "E002", "--note", "律师：原样保留") == 0
    assert run("review", ws) == 0
    assert run("confirm", ws, "--ids", "E002") == 0
    assert run("freeze", ws, "--label", "v1") == 0


def test_record_that_no_longer_needs_review_is_not_deadlocked(tmp_path, capsys):
    ws = _case(tmp_path)
    f = _load(ws)
    f["records"][2]["short_label"] = "示例法院"
    f["records"][2]["flags"] = ["short_form"]
    f["records"][2]["confirm_note"] = "图上用简称“示例法院”"
    _save(ws, f)
    assert run("review", ws) == 0
    assert run("confirm", ws, "--ids", "P003") == 0
    f = _load(ws)
    f["records"][2].pop("short_label")                                   # 律师说不用简称了
    f["records"][2]["flags"] = []
    _save(ws, f)
    capsys.readouterr()
    assert run("check", ws) == 3
    assert "P003：这条已不需要律师核定" in capsys.readouterr().out
    f = _load(ws)
    f["records"][2].pop("confirmed_by_root")
    _save(ws, f)
    assert run("freeze", ws, "--label", "v1") == 0


def test_proves_with_objects_does_not_crash(tmp_path):
    ws = _case(tmp_path)
    f = _load(ws)
    f["records"].append(_rec("V001", "evidence", "执行裁定书", "D001", "执 行 裁 定 书",
                             {"doc_ref": "D001", "pages": [1], "proves": [{"id": "E001"}]}))
    _save(ws, f)
    assert run("check", ws) == 3                                            # 报结构问题，不是内部错误 4


def test_freeze_stops_before_freezing_on_broken_selection(tmp_path, capsys):
    ws = _case(tmp_path)
    (ws / "selection.json").write_text("{坏了", encoding="utf-8")
    assert run("freeze", ws, "--label", "v1") == 3
    assert not (ws / "facts.v1.json").exists()


def test_partial_build_warns_about_delivery_lock(tmp_path, capsys):
    ws = _case(tmp_path)
    _freeze_and_select(ws)
    capsys.readouterr()
    assert run("build", ws, "--audience", "judge") == 0
    assert "打包前一次出齐" in capsys.readouterr().err


def test_missing_court_flag_is_added_by_reregistering(tmp_path, capsys):
    ws = tmp_path / "w"
    assert run("init", ws, "--case-id", "t7", "--matter-label", "测试案") == 0
    src = tmp_path / "流水.txt"
    src.write_text("<!-- page: 1 -->\n账户交易明细\n2099-12-06 收入 150,000.00\n", encoding="utf-8")
    assert run("add-source", ws, src, "--kind", "流水", "--title", "账户交易明细") == 0     # 忘了 --court-obtained
    f = _load(ws)
    f["sources"][0]["in_scope"] = False
    _save(ws, f)
    assert run("add-source", ws, src, "--kind", "流水", "--title", "账户交易明细", "--court-obtained",
               "--text", ws / "文字稿" / "D001.txt") == 0
    assert _load(ws)["sources"][1]["court_obtained"] is True


def test_restricted_relation_tied_by_reference_to_private_party():
    f = _minimized_facts("代称；原名“丁某”")
    f["records"].append(_rec("R006", "relation", "第三人与乙某系配偶", "D001", "户名：乙某",
                             {"from": "P007", "to": "P001", "verb": "配偶"}, flags=["privacy_restricted"],
                             confirm_note="私密关系，只进作战板"))
    assert not any(p.startswith("R006") for p in X.privacy_name_problems(f))


@pytest.mark.parametrize("name", ["丁某", "阿卜杜热依木·阿卜杜拉", "José García", "欧阳某某"])
def test_long_or_foreign_person_names_are_accepted(name):
    assert X._valid_name(name, True)


# ===== Sonnet 操作员复跑后的小改 ==============================================================

def test_lost_confirmations_get_a_specific_hint(tmp_path, capsys):
    ws = _case(tmp_path)
    _flag(ws, 5)
    assert run("review", ws) == 0
    assert run("confirm", ws, "--ids", "E002") == 0
    f = _load(ws)
    f["records"][5].pop("confirmed_by_root")                            # 整表重写把它弄丢了
    _save(ws, f)
    capsys.readouterr()
    run("check", ws)
    assert "账里已核定、内容也没变，只是 facts.json 里的 confirmed_by_root 丢了" in capsys.readouterr().err
    assert run("confirm", ws, "--ids", "E002") == 0                       # 不用再呈律师


def test_no_reminder_when_evidence_is_the_statement_itself():
    f = _privacy_facts("今年陆续还给他了")
    f["records"].append(_rec("V001", "evidence", "情况说明", "D001", "情况说明",
                             {"doc_ref": "D001", "pages": [1], "proves": ["Q001"]}))
    assert not any("proves" in n for n in X.notes(f, {"entries": []}))


def test_build_lists_formats_per_audience(tmp_path, capsys):
    ws = _case(tmp_path)
    _freeze_and_select(ws)
    capsys.readouterr()
    assert run("build", ws) == 0
    out = capsys.readouterr().out
    assert "法官版：" in out and "律师作战板：" in out


# ===== 文档组第四轮发现 ======================================================================

def test_asset_pseudonym_masks_identifiers_without_real_name():
    f = _minimized_facts("代称；原名“丁某”")
    f["records"].append(_rec("A001", "asset", "挖掘机（编号打码）", "D001", "户名：乙某",
                             {"identifiers": ["SL200-*******"]}, flags=["privacy_minimized"],
                             confirm_note="识别码只留前缀；原名“SL200-0000001”"))
    probs = X.privacy_name_problems(f)
    assert not any(p.startswith("A001") for p in probs)
    assert all(n != "SL200-0000001" for _, n in X.private_names(f)[0])


@pytest.mark.parametrize("name,ok", [("示例市示例区丁某某商贸有限责任公司", True), ("丁某", True),
                                     ("示例支付机构", True), ("转出4800000", False), ("对方户名：丁某", False)])
def test_non_party_real_names_accept_people_and_organisations(name, ok):
    assert X._valid_name(name, None) is ok


def test_review_counts_lost_confirmations_as_approved(tmp_path, capsys):
    ws = _case(tmp_path)
    _flag(ws, 5)
    assert run("review", ws) == 0
    assert run("confirm", ws, "--ids", "E002") == 0
    f = _load(ws)
    f["records"][5].pop("confirmed_by_root")
    _save(ws, f)
    capsys.readouterr()
    assert run("review", ws) == 0
    assert "已核定 1 条、待核定 0 条" in capsys.readouterr().out
    assert "标记丢了，confirm --ids 补回即可" in (ws / "核定单.md").read_text(encoding="utf-8")
    assert run("confirm", ws, "--ids", "E002") == 0
