"""rc.5：Codex 独立验收（2026-12-14）退修的四项，加作战板覆盖检查。全部虚构数据（2099 年、示例区）。

1. 核定只认本草稿最新一张核定单（旧单、空单、上一份草稿的单都作废）；
2. 退回、收回退回后旧呈报作废，要重新出单；
3. 交付旧版本时，文件清单只取那一版冻结件的案名，清单本身也查第三人名称；
4. 续版差异按读者能看到的文字比（标题、正文、折叠区、页眉页脚），不再只看图；
5. 律师作战板要覆盖只有内部能看的记录（未核实线索、团队记录、缺口待办、保密记录）。

运行：<python> -B -m pytest qa/test_rc5_fixes.py -q -p no:cacheprovider（同 test_rc4_execution.py 的环境）
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from test_rc4_execution import R, _case, _freeze_and_select, _selection, _view, run  # noqa: F401

import extra as X  # noqa: E402


@pytest.fixture(autouse=True)
def _no_pins(monkeypatch):
    monkeypatch.setattr(R, "verify_pins", lambda: None)


def _load(ws: Path) -> dict:
    return json.loads((ws / "facts.json").read_text(encoding="utf-8"))


def _save(ws: Path, f: dict) -> None:
    (ws / "facts.json").write_text(json.dumps(f, ensure_ascii=False, indent=2), encoding="utf-8")


def _flag(rec: dict, note: str = "合成：请律师核对") -> None:
    rec["flags"] = ["needs_confirmation"]
    rec["confirm_note"] = note


def _rec_of(ws: Path, rid: str) -> dict:
    return next(r for r in _load(ws)["records"] if r["id"] == rid)


def _ledger(ws: Path) -> list[dict]:
    return json.loads((ws / "核定记录.json").read_text(encoding="utf-8"))["entries"]


def _sheet1_then_pull_e002(ws: Path, flag_e001: bool) -> dict:
    """第 1 号单只有 E002；把 E002 拿出草稿（可选给 E001 加标记）再出第 2 号单。返回拿出的 E002。"""
    f = _load(ws)
    _flag(f["records"][5])
    _save(ws, f)
    assert run("review", ws) == 0
    f = _load(ws)
    e2 = f["records"].pop()
    if flag_e001:
        _flag(f["records"][4])
    _save(ws, f)
    assert run("review", ws) == 0
    return e2


def _put_back(ws: Path, rec: dict) -> None:
    f = _load(ws)
    f["records"].append(rec)
    _save(ws, f)


# --- 1. 只认本草稿最新一张核定单 ---------------------------------------------------------

def test_record_only_on_an_older_sheet_is_not_confirmed(tmp_path, capsys):
    ws = _case(tmp_path)
    e2 = _sheet1_then_pull_e002(ws, flag_e001=False)      # 第 2 号单是空的
    _put_back(ws, e2)                                      # 第 1 号单上的原文放回，不再 review
    capsys.readouterr()
    assert run("confirm", ws, "--all", "--note", "律师：最新核定单上的全部确认") == 3
    assert "不在第 2 号核定单" in capsys.readouterr().err
    assert _rec_of(ws, "E002").get("confirmed_by_root") is not True
    assert run("confirm", ws, "--ids", "E002") == 3
    assert run("freeze", ws, "--label", "v1") == 3         # 缺核定，挡冻结
    assert run("review", ws) == 0                          # 重新出单（第 3 号）、律师确认后才行
    assert "第 3 号" in (ws / "核定单.md").read_text(encoding="utf-8")
    assert run("confirm", ws, "--ids", "E002") == 0
    assert run("freeze", ws, "--label", "v1") == 0


def test_mixed_batch_confirms_only_the_latest_sheet(tmp_path, capsys):
    ws = _case(tmp_path)
    e2 = _sheet1_then_pull_e002(ws, flag_e001=True)       # 第 2 号单只有 E001
    _put_back(ws, e2)
    capsys.readouterr()
    assert run("confirm", ws, "--all", "--note", "律师：最新核定单上的全部确认") == 0
    cap = capsys.readouterr()
    assert "核定 1 条：E001" in cap.out and "E002 不在第 2 号核定单" in cap.err
    assert _rec_of(ws, "E001").get("confirmed_by_root") is True
    assert _rec_of(ws, "E002").get("confirmed_by_root") is not True
    assert run("freeze", ws, "--label", "v1") == 3


def test_sheet_of_the_previous_draft_is_void(tmp_path, capsys):
    ws = _case(tmp_path)
    e2 = _sheet1_then_pull_e002(ws, flag_e001=True)
    assert run("confirm", ws, "--all") == 0
    assert run("freeze", ws, "--label", "v1") == 0
    assert run("revise", ws) == 0
    _put_back(ws, e2)                                      # 第 1 号单（上一份草稿）上的原文
    capsys.readouterr()
    assert run("confirm", ws, "--all") == 3
    assert "这份草稿还没出过核定单" in capsys.readouterr().err
    assert run("freeze", ws, "--label", "v1.1") == 3
    assert run("review", ws) == 0                          # 给新草稿出单
    assert run("confirm", ws, "--all") == 0
    assert run("freeze", ws, "--label", "v1.1") == 0


def test_lost_flag_is_restored_without_a_new_sheet(tmp_path, capsys):
    ws = _case(tmp_path)
    f = _load(ws)
    _flag(f["records"][5])
    _save(ws, f)
    assert run("review", ws) == 0
    assert run("confirm", ws, "--all") == 0
    assert run("review", ws) == 0                          # 第 2 号单：没有待核定的了
    f = _load(ws)
    f["records"][5].pop("confirmed_by_root")               # facts.json 的标记丢了，账里还在
    _save(ws, f)
    n = len(_ledger(ws))
    capsys.readouterr()
    assert run("confirm", ws, "--ids", "E002") == 0
    assert "补回 1 条" in capsys.readouterr().out
    assert _rec_of(ws, "E002").get("confirmed_by_root") is True and len(_ledger(ws)) == n
    assert run("freeze", ws, "--label", "v1") == 0


def test_every_review_records_a_numbered_sheet(tmp_path, capsys):
    ws = _case(tmp_path)
    assert run("review", ws) == 0
    assert run("review", ws) == 0
    sheets = [e for e in _ledger(ws) if e.get("action") == X.SHEET]
    assert [e["sheet"] for e in sheets] == [1, 2] and all(e["draft"] == X.draft_key(_load(ws)) for e in sheets)
    assert "（第 2 号）" in (ws / "核定单.md").read_text(encoding="utf-8")
    capsys.readouterr()
    assert run("status", ws) == 0
    assert "最新的是第 2 号" in capsys.readouterr().out


# --- 2. 退回、收回退回后要重新出单 ---------------------------------------------------------

def test_unreject_without_a_new_sheet_is_refused(tmp_path, capsys):
    ws = _case(tmp_path)
    f = _load(ws)
    _flag(f["records"][5])
    _save(ws, f)
    assert run("review", ws) == 0
    assert run("confirm", ws, "--reject", "E002", "--note", "合成：退回") == 0
    assert run("confirm", ws, "--unreject", "E002", "--note", "合成：收回退回，等我重新核定") == 0
    capsys.readouterr()
    assert run("confirm", ws, "--all") == 3
    assert "收回退回" in capsys.readouterr().err
    assert run("confirm", ws, "--ids", "E002") == 3
    assert run("freeze", ws, "--label", "v1") == 3
    assert run("review", ws) == 0                          # 重新出单后律师确认
    assert run("confirm", ws, "--all") == 0
    assert run("freeze", ws, "--label", "v1") == 0


def test_rejection_still_blocks_and_voids_the_sheet(tmp_path):
    ws = _case(tmp_path)
    f = _load(ws)
    _flag(f["records"][5])
    _save(ws, f)
    assert run("review", ws) == 0
    assert run("confirm", ws, "--reject", "E002", "--note", "合成：退回") == 0
    assert run("confirm", ws, "--all") == 3
    assert run("freeze", ws, "--label", "v1") == 3
    assert "E002" not in X.presented({"entries": _ledger(ws)}, _load(ws))


# --- 3. 旧版交付的清单只取那一版的冻结件 ---------------------------------------------------

def _built_v1(tmp_path: Path) -> Path:
    ws = _case(tmp_path)
    _freeze_and_select(ws)
    assert run("build", ws) == 0
    return ws


def test_old_version_listing_uses_its_frozen_label(tmp_path, capsys):
    ws = _built_v1(tmp_path)
    assert run("revise", ws) == 0
    f = _load(ws)
    f["matter_label"] = "丁某相关执行案"
    f["records"].append({"id": "P009", "kind": "party", "label": "丁某", "flags": ["privacy_restricted"],
                         "sources": [], "detail": {"role": "案外人", "party_type": "自然人"}})
    _save(ws, f)
    assert run("check", ws) == 3                            # 草稿过不了核对
    for aud in ("judge", "client"):
        out = tmp_path / f"交付-{aud}"
        assert run("package", ws, "--label", "v1", "--audience", aud, "--to", out) == 0
        head = (out / "文件清单.txt").read_text(encoding="utf-8").splitlines()[0]
        assert "甲机械公司执行案（测试）" in head and "丁某" not in head
        for p in out.rglob("*"):
            if p.is_file() and p.suffix in (".txt", ".html", ".svg"):
                assert "丁某" not in p.read_text(encoding="utf-8")


def test_listing_text_is_scanned_for_third_party_names():
    facts = {"sources": [], "records": [{"id": "P009", "kind": "party", "label": "丁某", "flags": ["privacy_restricted"]}]}
    assert X.scan_text("文件清单.txt", "# 交付清单：丁某相关执行案｜客户版", facts)
    assert not X.scan_text("文件清单.txt", "# 交付清单：甲机械公司执行案｜客户版", facts)


def test_package_refuses_a_frozen_table_that_no_longer_matches(tmp_path):
    ws = _built_v1(tmp_path)
    p = ws / "facts.v1.json"
    os.chmod(p, 0o644)
    data = json.loads(p.read_text(encoding="utf-8"))
    data["matter_label"] = "改过的案名"
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    assert run("package", ws, "--label", "v1", "--audience", "client", "--to", tmp_path / "交付") == 3
    assert not (tmp_path / "交付").exists()


# --- 4. 续版差异按读者能看到的文字比 ---------------------------------------------------------

def _next_version(ws: Path, label: str, change=None) -> None:
    assert run("revise", ws) == 0
    if change:
        f = _load(ws)
        change(f)
        _save(ws, f)
    assert run("freeze", ws, "--label", label) == 0
    assert run("build", ws) == 0


def test_diff_reports_a_renamed_matter(tmp_path, capsys):
    ws = _built_v1(tmp_path)
    _next_version(ws, "v1.1", lambda f: f.update(matter_label="乙机械公司执行案（测试）"))
    capsys.readouterr()
    assert run("diff", ws, "--from", "v1", "--to", "v1.1") == 0
    out = capsys.readouterr().out
    assert "对外案名改了" in out and "只有版本号不同" not in out
    for aud in ("法官版", "客户版", "律师作战板"):
        assert f"{aud}：受影响的图 无；可见文字" in out
    md = (ws / "差异" / "v1→v1.1.md").read_text(encoding="utf-8")
    assert "“甲机械公司执行案（测试）”改成“乙机械公司执行案（测试）”" in md


def test_diff_says_version_only_when_nothing_visible_changed(tmp_path, capsys):
    ws = _built_v1(tmp_path)
    _next_version(ws, "v1.1")
    capsys.readouterr()
    assert run("diff", ws, "--from", "v1", "--to", "v1.1") == 0
    out = capsys.readouterr().out
    assert out.count("只有版本号不同") == 3


def test_page_words_strip_only_the_own_version_label(tmp_path):
    p = tmp_path / "a.html"
    p.write_text("<html><head><title>案名</title></head><body><p>事实表版本：v1.1</p>"
                 "<details><summary>保密</summary><p>v1.10 不是本版</p></details></body></html>", encoding="utf-8")
    words = R.page_words(p, "v1.1")
    text = " ".join(words)
    assert words[0] == "案名" and f"事实表版本：{R.VER_TOKEN}" in text and "v1.10" in text   # v1.10 不是本版，不换
    assert "保密" in text                                   # 折叠区也比


# --- 5. 作战板覆盖 ---------------------------------------------------------------------

def _no_e002_selection(label: str) -> dict:
    sel = _selection("t-0001", label)
    for aud in ("judge", "client", "board"):
        sel["audiences"][aud]["views"] = [_view(f"{aud}-01", ["C001", "E001"])]
    return sel


def test_internal_only_categories():
    base = {"fact_status": "confirmed", "kind": "event", "verification_basis": "文书原文", "flags": []}
    assert X.internal_only(base) == []
    assert X.internal_only({**base, "fact_status": "unknown"}) == ["未核实"]
    assert X.internal_only({**base, "kind": "gap"}) == ["缺口或待办"]
    assert X.internal_only({**base, "verification_basis": "团队分析表"}) == ["团队记录"]
    assert X.internal_only({**base, "flags": ["lawyer_statement"]}) == ["团队记录"]
    assert X.internal_only({**base, "flags": ["court_obtained"]}) == ["保密"]


def test_board_must_cover_internal_records(tmp_path, capsys):
    ws = _case(tmp_path)
    assert run("check", ws) == 0
    assert run("freeze", ws, "--label", "v1") == 0
    sel = _no_e002_selection("v1")
    (ws / "selection.json").write_text(json.dumps(sel, ensure_ascii=False), encoding="utf-8")
    capsys.readouterr()
    assert run("check", ws) == 3
    cap = capsys.readouterr()
    assert "律师作战板覆盖" in cap.out and "E002" in cap.out and "团队记录" in cap.out
    assert run("build", ws) == 3
    assert run("build", ws, "--audience", "judge", "--audience", "client") == 0    # 不出作战板就不查
    # 律师明确不要上板：在作战板的图里写明理由
    sel["audiences"]["board"]["views"][0]["excluded"] = [
        {"record_ids": ["E002"], "reason": "与目的无关", "note": "律师：这条不上板"}]
    (ws / "selection.json").write_text(json.dumps(sel, ensure_ascii=False), encoding="utf-8")
    assert X.board_coverage_problems(_load(ws), sel) == []
    # 放进作战板的图也行
    sel["audiences"]["board"]["views"][0]["excluded"] = []
    sel["audiences"]["board"]["views"][0]["record_ids"].append("E002")
    assert X.board_coverage_problems(_load(ws), sel) == []
    # 不出作战板（views 为空）就不查
    sel["audiences"]["board"]["views"] = []
    assert X.board_coverage_problems(_load(ws), sel) == []
