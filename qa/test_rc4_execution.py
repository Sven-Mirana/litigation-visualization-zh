"""rc.4 执行路线：每个子命令与防护的合成用例。全部虚构数据（2099 年、示例区）。

运行：PYTHONPATH 不用设；用带 jsonschema、lxml、python-pptx、pytest 的 Python 3.12：
  <python> -B -m pytest qa/test_rc4_execution.py -q -p no:cacheprovider
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
EXEC = ROOT / "host/execution"
for p in (EXEC / "engine", EXEC):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import run_exec as R  # noqa: E402

D001 = """<!-- page: 1 -->
示例区人民法院
执 行 裁 定 书
（2099）示例0101执0001号
申请执行人：甲机械公司。
被执行人：乙某。
本院于2099年5月6日立案执行。
"""
D002 = """<!-- page: 1 -->
进程补充页（承办团队）
2099年6月1日 申请执行人向法院提交财产线索。
"""


def run(*argv) -> int:
    return R.main([str(a) for a in argv])


@pytest.fixture(autouse=True)
def _no_pins(monkeypatch):
    monkeypatch.setattr(R, "verify_pins", lambda: None)


def _src_files(tmp: Path) -> tuple[Path, Path]:
    a, b = tmp / "执行裁定书.txt", tmp / "进程补充页.txt"
    a.write_text(D001, encoding="utf-8")
    b.write_text(D002, encoding="utf-8")
    return a, b


def _rec(rid, kind, label, doc, quote, detail, **kw):
    r = {"id": rid, "kind": kind, "label": label, "sources": [{"doc_id": doc, "page": 1, "quote": quote}],
         "asserted_by": kw.pop("asserted_by", "示例区人民法院"), "verification_basis": kw.pop("basis", "文书原文"),
         "fact_status": "confirmed", "record_type": kw.pop("record_type", "fact"), "lifecycle": "current",
         "adjudication_status": "not_adjudicated", "flags": kw.pop("flags", []), "detail": detail}
    r.update(kw)
    return r


def _records():
    return [
        _rec("P001", "party", "甲机械公司", "D001", "申请执行人：甲机械公司", {"role": "申请执行人", "party_type": "法人"}),
        _rec("P002", "party", "乙某", "D001", "被执行人：乙某", {"role": "被执行人", "party_type": "自然人"}),
        _rec("P003", "party", "示例区人民法院", "D001", "示例区人民法院", {"role": "执行法院", "party_type": "机关"}),
        _rec("C001", "case", "（2099）示例0101执0001号", "D001", "（2099）示例0101执0001号",
             {"case_no": "（2099）示例0101执0001号", "court": "P003", "case_type": "执"}),
        _rec("E001", "event", "2099年5月6日 立案执行", "D001", "本院于2099年5月6日立案执行",
             {"date": {"value": "2099-05-06", "precision": "day"}, "action": "立案执行", "actor": "P003"},
             case_ref="C001"),
        _rec("E002", "event", "2099年6月1日 申请执行人提交财产线索", "D002", "2099年6月1日 申请执行人向法院提交财产线索",
             {"date": {"value": "2099-06-01", "precision": "day"}, "action": "申请", "actor": "P001"},
             asserted_by="承办团队（进程补充页）", basis="团队分析表", record_type="source_statement"),
    ]


def _view(vid, ids):
    return {"view_id": vid, "type": "timeline", "title_ref": "TITLE:enforcement_timeline",
            "one_sentence_task": "帮读者看清执行进度", "barrier": "节点分散在不同材料里", "core_element": "时间",
            "why_not_text": "比先后要靠时间轴", "record_ids": ids, "excluded": []}


def _selection(case_id, label):
    return {"schema": "lv4.selection/v0.1", "case_id": case_id, "fact_table_version": label, "audiences": {
        "judge": {"who": "执行法官", "task": "核对进度", "views": [_view("judge-01", ["C001", "E001"])], "text_only": []},
        "client": {"who": "委托人", "task": "了解进度", "views": [_view("client-01", ["C001", "E001", "E002"])], "text_only": []},
        "board": {"who": "承办律师", "task": "全案研判", "views": [_view("board-01", ["C001", "E001", "E002"])], "text_only": []},
    }}


def _case(tmp: Path) -> Path:
    """建工作区、登记两份材料、写入记录（草稿）。"""
    ws = tmp / "案件"
    assert run("init", ws, "--case-id", "t-0001", "--matter-label", "甲机械公司执行案（测试）") == 0
    a, b = _src_files(tmp)
    assert run("add-source", ws, a, "--kind", "裁定书", "--title", "执行裁定书", "--case-no", "（2099）示例0101执0001号",
               "--court", "示例区人民法院", "--date", "2099-05-06") == 0
    assert run("add-source", ws, b, "--kind", "分析表", "--title", "进程补充页") == 0
    f = json.loads((ws / "facts.json").read_text(encoding="utf-8"))
    f["records"] = _records()
    (ws / "facts.json").write_text(json.dumps(f, ensure_ascii=False, indent=2), encoding="utf-8")
    return ws


def _freeze_and_select(ws: Path, label="v1"):
    assert run("check", ws) == 0
    assert run("freeze", ws, "--label", label) == 0
    (ws / "selection.json").write_text(json.dumps(_selection("t-0001", label), ensure_ascii=False), encoding="utf-8")


# --- init / add-source --------------------------------------------------------------

def test_init_needs_fresh_dir_and_valid_names(tmp_path, capsys):
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / "a.txt").write_text("1")
    assert run("init", tmp_path / "x", "--case-id", "t1", "--matter-label", "测试案") == 3
    assert run("init", tmp_path / "y", "--case-id", "张三案", "--matter-label", "测试案") == 2
    assert run("init", tmp_path / "z", "--case-id", "t1", "--matter-label", "已执行完毕的2099案") == 3
    assert "对外案名" in capsys.readouterr().err


def test_add_source_text_layout_and_guards(tmp_path):
    ws = _case(tmp_path)
    f = json.loads((ws / "facts.json").read_text(encoding="utf-8"))
    s1 = f["sources"][0]
    assert s1["doc_id"] == "D001" and s1["path"].startswith("材料/D001-") and s1["text_path"] == "文字稿/D001.txt"
    assert s1["doc_date"] == {"value": "2099-05-06", "precision": "day"} and s1["pages"] == 1
    assert not os.access(ws / s1["path"], os.W_OK) or os.stat(ws / s1["path"]).st_mode & 0o222 == 0
    a, _ = _src_files(tmp_path / ".." if False else tmp_path)
    assert run("add-source", ws, a, "--kind", "裁定书") == 3          # 同内容不重复登记
    pdf = tmp_path / "扫描件.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    assert run("add-source", ws, pdf, "--kind", "裁定书") == 2       # PDF 必须给 --text
    link = tmp_path / "链接.txt"
    link.symlink_to(a)
    assert run("add-source", ws, link, "--kind", "其他") == 3        # 不接受链接
    assert run("add-source", ws, a, "--kind", "不存在的种类") == 2


def _docx(paragraphs: list[str], breaks_after: set[int]) -> bytes:
    W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = []
    for i, t in enumerate(paragraphs):
        run_ = f'<w:r><w:t>{t}</w:t></w:r>' + ('<w:r><w:br w:type="page"/></w:r>' if i in breaks_after else "")
        body.append(f"<w:p>{run_}</w:p>")
    doc = f'<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="{W}"><w:body>{"".join(body)}</w:body></w:document>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        z.writestr("word/document.xml", doc)
    return buf.getvalue()


def test_docx_pages_follow_page_breaks(tmp_path):
    ws = tmp_path / "w"
    assert run("init", ws, "--case-id", "t2", "--matter-label", "测试案") == 0
    d = tmp_path / "底稿.docx"
    d.write_bytes(_docx(["第一页文字", "仍在第一页", "第二页文字", "第三页文字"], {1, 2}))
    assert run("add-source", ws, d, "--kind", "分析表") == 0
    text = (ws / "文字稿" / "D001.txt").read_text(encoding="utf-8")
    assert "<!-- page: 3 -->" in text and text.index("第二页文字") > text.index("<!-- page: 2 -->")


# --- check / review / confirm --------------------------------------------------------

def test_check_reports_engine_and_plugin_problems(tmp_path, capsys):
    ws = _case(tmp_path)
    f = json.loads((ws / "facts.json").read_text(encoding="utf-8"))
    f["records"][4]["label"] = "2099年5月7日 立案执行"                  # 日期不在引文里
    f["records"][5]["detail"]["date"] = {"value": "2099-06", "precision": "month"}
    f["records"][5]["stage_key"] = "不存在的阶段"
    f["records"][0]["label"] = "甲机械公司"
    (ws / "facts.json").write_text(json.dumps(f, ensure_ascii=False), encoding="utf-8")
    assert run("check", ws) == 3
    out = capsys.readouterr().out
    assert "2099-5-7" in out or "日期" in out


def test_plugin_extra_checks(tmp_path, capsys):
    ws = _case(tmp_path)
    f = json.loads((ws / "facts.json").read_text(encoding="utf-8"))
    f["records"][5]["stage_key"] = "不存在的阶段"
    f["records"][5]["detail"]["date"] = {"value": "2099-06", "precision": "month"}
    f["records"][5]["label"] = "2099年6月 申请执行人提交财产线索"
    f["records"][5]["flags"] = ["date_approx"]
    f["records"][5]["confirm_note"] = "只到月"
    del f["records"][5]["flags"][0]
    (ws / "facts.json").write_text(json.dumps(f, ensure_ascii=False), encoding="utf-8")
    assert run("check", ws) == 3
    out = capsys.readouterr().out
    assert "stage_key" in out and "date_approx" in out


def test_confirm_ledger_binds_content(tmp_path, capsys):
    ws = _case(tmp_path)
    f = json.loads((ws / "facts.json").read_text(encoding="utf-8"))
    r = f["records"][5]
    r["flags"] = ["needs_confirmation"]
    r["confirm_note"] = "团队补充页所载，需律师确认"
    (ws / "facts.json").write_text(json.dumps(f, ensure_ascii=False), encoding="utf-8")
    assert run("review", ws) == 0
    assert "需要确认" in (ws / "核定单.md").read_text(encoding="utf-8")
    assert run("freeze", ws, "--label", "v1") == 3                    # 未核定不能冻结
    capsys.readouterr()
    assert run("confirm", ws, "--ids", "E002", "--by", "测试律师") == 0
    assert run("check", ws) == 0
    f = json.loads((ws / "facts.json").read_text(encoding="utf-8"))
    f["records"][5]["label"] = "2099年6月1日 申请执行人提交财产线索（改）"   # 核定后改动
    (ws / "facts.json").write_text(json.dumps(f, ensure_ascii=False), encoding="utf-8")
    assert run("check", ws) == 3
    assert "核定已失效" in capsys.readouterr().out


def test_handwritten_confirmation_is_rejected(tmp_path, capsys):
    ws = _case(tmp_path)
    f = json.loads((ws / "facts.json").read_text(encoding="utf-8"))
    f["records"][0]["confirmed_by_root"] = True
    (ws / "facts.json").write_text(json.dumps(f, ensure_ascii=False), encoding="utf-8")
    assert run("check", ws) == 3
    out = capsys.readouterr().out
    assert "不能手填" in out or "把 confirmed_by_root 删掉" in out


def test_confirm_writes_privacy_key(tmp_path):
    ws = _case(tmp_path)
    f = json.loads((ws / "facts.json").read_text(encoding="utf-8"))
    p = f["records"][1]
    p.update(label="被执行人（自然人）", flags=["privacy_minimized"], confirm_note="对外不写姓名；原名“乙某”")
    (ws / "facts.json").write_text(json.dumps(f, ensure_ascii=False), encoding="utf-8")
    assert run("confirm", ws, "--ids", "P002") == 3                     # 没呈过核定单，不能核定
    assert run("review", ws) == 0
    assert run("confirm", ws, "--ids", "P002") == 0
    f = json.loads((ws / "facts.json").read_text(encoding="utf-8"))
    assert "label@sha256=" in f["records"][1]["confirm_note"] and f["records"][1]["confirmed_by_root"] is True
    assert run("check", ws) == 0


# --- freeze / build / verify / package / revise / diff --------------------------------

def test_full_cycle_and_delivery_whitelist(tmp_path, capsys):
    ws = _case(tmp_path)
    _freeze_and_select(ws)
    assert json.loads((ws / "facts.json").read_text(encoding="utf-8"))["version"]["frozen"] is True
    assert (ws / "facts.v1.json").is_file() and not os.access(ws / "facts.v1.json", os.W_OK)
    assert run("build", ws) == 0
    assert run("verify", ws) == 0
    out = tmp_path / "交付客户"
    assert run("package", ws, "--audience", "client", "--to", out) == 0
    names = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())
    assert "client.html" in names and "client.pptx" in names and "文件清单.txt" in names
    assert not any(n.startswith(("board", "judge")) or "/board-" in n or "/judge-" in n for n in names)
    assert run("package", ws, "--audience", "client", "--to", out) == 3            # 非空目录不覆盖
    assert run("package", ws, "--audience", "client", "--to", ws / "交付") == 2      # 不放进工作区
    capsys.readouterr()
    assert run("package", ws, "--audience", "board", "--to", tmp_path / "交付作战板") == 0
    assert "只限内部" in capsys.readouterr().err


def test_frozen_facts_cannot_be_edited_in_place(tmp_path, capsys):
    ws = _case(tmp_path)
    _freeze_and_select(ws)
    f = json.loads((ws / "facts.json").read_text(encoding="utf-8"))
    f["records"][4]["label"] = "2099年5月6日 立案执行（改）"
    (ws / "facts.json").write_text(json.dumps(f, ensure_ascii=False, indent=2), encoding="utf-8")
    assert run("build", ws) == 3
    assert run("add-source", ws, tmp_path / "进程补充页.txt", "--kind", "分析表") == 3


def test_revise_refreeze_and_diff(tmp_path, capsys):
    ws = _case(tmp_path)
    _freeze_and_select(ws)
    assert run("build", ws) == 0
    assert run("revise", ws) == 0
    f = json.loads((ws / "facts.json").read_text(encoding="utf-8"))
    assert f["version"]["frozen"] is False and f["version"]["label"].startswith("draft-")
    assert run("freeze", ws, "--label", "v1") == 3                    # 版本号不得复用
    f["records"][5]["label"] = "2099年6月1日 申请执行人向法院提交财产线索"
    (ws / "facts.json").write_text(json.dumps(f, ensure_ascii=False, indent=2), encoding="utf-8")
    assert run("freeze", ws, "--label", "v1.1") == 0
    assert json.loads((ws / "selection.json").read_text(encoding="utf-8"))["fact_table_version"] == "v1.1"
    assert run("build", ws) == 0
    capsys.readouterr()
    assert run("diff", ws, "--from", "v1", "--to", "v1.1") == 0
    out = capsys.readouterr().out
    assert "改动 1" in out and "律师作战板：受影响的图 board-01" in out and "法官版：受影响的图 无" in out
    assert (ws / "差异" / "v1→v1.1.md").is_file()
    assert run("verify", ws, "--label", "v1") == 0                   # 历史版本只核清单


def test_old_rc3_workspace_is_refused(tmp_path, capsys):
    ws = tmp_path / "旧"
    ws.mkdir()
    (ws / "WORKSPACE.json").write_text(json.dumps({"schema": "litviz.execution-workspace/v1", "token": "0" * 16}),
                                       encoding="utf-8")
    assert run("status", ws) == 3
    assert "rc.3 的旧工作区" in capsys.readouterr().err


def test_usage_errors(tmp_path):
    assert run() == 2
    assert run("nope") == 2
    assert run("freeze", tmp_path) == 2
    assert run("confirm", tmp_path, "--all", "--ids", "E001") in (2, 3)


def test_pins_detect_tampering(tmp_path, monkeypatch):
    monkeypatch.undo()
    skill = tmp_path / "skill"
    ex = skill / "host/execution"
    shutil.copytree(EXEC, ex, ignore=shutil.ignore_patterns("__pycache__"))
    files = {}
    for p in sorted(ex.rglob("*.py")):
        files[p.relative_to(skill).as_posix()] = __import__("hashlib").sha256(p.read_bytes()).hexdigest()
    (ex / "EXEC-PINS.json").write_text(json.dumps({"schema": "litviz.exec-pins/v1", "files": files}), encoding="utf-8")
    monkeypatch.setattr(R, "HERE", ex)
    monkeypatch.setattr(R, "SKILL_DIR", skill)
    R.verify_pins()
    (ex / "extra.py").write_text((ex / "extra.py").read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
    with pytest.raises(R.Stop) as e:
        R.verify_pins()
    assert e.value.code == 4


# --- 文档组复查后补的修复 -------------------------------------------------------------

def test_privacy_alias_is_pending_not_error_before_confirm(tmp_path, capsys):
    ws = _case(tmp_path)
    f = json.loads((ws / "facts.json").read_text(encoding="utf-8"))
    f["records"][1].update(label="被执行人（自然人）", flags=["privacy_minimized"], confirm_note="对外不写姓名；原名“乙某”")
    (ws / "facts.json").write_text(json.dumps(f, ensure_ascii=False), encoding="utf-8")
    assert run("check", ws) == 0                                     # 核定前：待核定，不算错
    assert "要等律师核定" in capsys.readouterr().err
    assert run("freeze", ws, "--label", "v1") == 3                   # 未核定不能冻结
    assert run("review", ws) == 0
    assert run("confirm", ws, "--ids", "P002") == 0
    assert run("freeze", ws, "--label", "v1") == 0


def test_transcript_tampering_is_detected(tmp_path, capsys):
    ws = _case(tmp_path)
    t = ws / "文字稿" / "D002.txt"
    os.chmod(t, 0o644)
    t.write_text(t.read_text(encoding="utf-8").replace("财产线索", "财产线索和存款"), encoding="utf-8")
    assert run("check", ws) == 3
    assert "文字稿" in capsys.readouterr().out


def test_handwritten_source_is_rejected(tmp_path, capsys):
    ws = _case(tmp_path)
    f = json.loads((ws / "facts.json").read_text(encoding="utf-8"))
    s = dict(f["sources"][1])
    s["doc_id"] = "D003"
    f["sources"].append(s)
    (ws / "facts.json").write_text(json.dumps(f, ensure_ascii=False), encoding="utf-8")
    assert run("check", ws) == 3
    assert "不是 execution add-source 登记的" in capsys.readouterr().out


def test_bad_page_marker_is_refused(tmp_path, capsys):
    ws = tmp_path / "w"
    assert run("init", ws, "--case-id", "t3", "--matter-label", "测试案") == 0
    bad = tmp_path / "稿.txt"
    bad.write_text("<!-- page: 1 -->\n第一页\n<!-- Page：2 -->\n第二页\n", encoding="utf-8")
    assert run("add-source", ws, bad, "--kind", "分析表") == 3
    assert "页码标记" in capsys.readouterr().err


def test_kind_and_basis_must_match(tmp_path, capsys):
    ws = _case(tmp_path)
    f = json.loads((ws / "facts.json").read_text(encoding="utf-8"))
    f["records"][5]["verification_basis"] = "文书原文"
    f["records"][5]["record_type"] = "fact"
    (ws / "facts.json").write_text(json.dumps(f, ensure_ascii=False), encoding="utf-8")
    assert run("check", ws) == 3
    assert "团队分析表" in capsys.readouterr().out


def test_lineage_kept_and_selection_synced_on_revise(tmp_path):
    ws = _case(tmp_path)
    _freeze_and_select(ws)
    assert run("revise", ws) == 0
    sel = json.loads((ws / "selection.json").read_text(encoding="utf-8"))
    assert sel["fact_table_version"].startswith("draft-")
    assert run("freeze", ws, "--label", "v2") == 0
    reg = json.loads((ws / "版本登记.json").read_text(encoding="utf-8"))
    v2 = [e for e in reg["entries"] if e["label"] == "v2"][0]
    assert str(v2.get("based_on", "")).startswith("v1")


def test_revise_recovers_frozen_table_edited_in_place(tmp_path, capsys):
    ws = _case(tmp_path)
    _freeze_and_select(ws)
    f = json.loads((ws / "facts.json").read_text(encoding="utf-8"))
    f["records"][5]["label"] = "2099年6月1日 申请执行人向法院提交财产线索"
    (ws / "facts.json").write_text(json.dumps(f, ensure_ascii=False, indent=2), encoding="utf-8")
    assert run("build", ws) == 3
    assert run("revise", ws) == 0
    assert "原地改过" in capsys.readouterr().err
    assert run("freeze", ws, "--label", "v1.1") == 0
    assert run("build", ws) == 0


def test_confirm_all_except(tmp_path):
    ws = _case(tmp_path)
    f = json.loads((ws / "facts.json").read_text(encoding="utf-8"))
    for i in (4, 5):
        f["records"][i]["flags"] = ["needs_confirmation"]
        f["records"][i]["confirm_note"] = "需确认"
    (ws / "facts.json").write_text(json.dumps(f, ensure_ascii=False), encoding="utf-8")
    assert run("review", ws) == 0
    assert run("confirm", ws, "--all", "--except", "E002") == 0
    f = json.loads((ws / "facts.json").read_text(encoding="utf-8"))
    assert f["records"][4].get("confirmed_by_root") is True and not f["records"][5].get("confirmed_by_root")
    assert run("confirm", ws, "--ids", "E001", "--except", "E002") == 2
