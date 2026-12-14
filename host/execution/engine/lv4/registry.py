"""事实表版本登记（lv4.version-registry/v0.1）：冻结件不可原地改。

约定（与事实表同目录）：
- ``版本登记.json`` 登记每个冻结版本，版本号与 freeze_sha256 一一对应；
- 每个冻结版本另存为 ``facts.<版本号>.json``，设为只读；现行 ``facts.json`` 必须与现行版本的冻结件逐字节相同。

规则（``check``）：
1. 已登记的冻结件必须存在、只读，内容摘要等于登记值（过去的版本不许被改）；
2. 事实表已冻结时，它的版本号必须已登记、内容摘要等于登记值、与冻结件逐字节相同——
   冻结后在原版本号下改内容（哪怕重算了 freeze_sha256）一律报错，改内容必须另起版本号重新冻结；
3. 未冻结的草稿不得沿用已登记的版本号。

冻结用 ``freeze``（命令行 ``python -m lv4 freeze``）：新版本号不得已登记，先按严格模式校验，再写冻结件、
现行事实表和登记（fail closed）。没有登记文件时 ``check`` 对冻结事实表返回 ``missing``（由调用方决定是否放行）。
"""
from __future__ import annotations

import json
import contextlib
import datetime
import hashlib
import tempfile
import shutil
import os
import re
import stat
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import _win
from .errors import LV4Error
from .model import freeze_content_sha256

REGISTRY_NAME = "版本登记.json"
SCHEMA = "lv4.version-registry/v0.1"
_LABEL_RE = re.compile(r"^v\d+(?:\.\d+){0,2}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HEXPRE = re.compile(r"^[0-9a-f]{8,64}$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def registry_path(facts_path: str | os.PathLike) -> Path:
    return Path(facts_path).resolve().parent / REGISTRY_NAME


def archive_name(label: str) -> str:
    return f"facts.{label}.json"


def _writable(p: Path) -> bool:
    return bool(p.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))


def _dump(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def load_registry(path: Path) -> tuple[dict | None, list[str]]:
    """读登记文件并做格式检查。文件不存在返回 (None, [])。"""
    if path.is_symlink() or (path.exists() and path.stat().st_nlink != 1):
        return None, ["登记文件必须是独立的普通文件"]
    try:
        reg = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, []
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, [f"{path.name} 读不了：{exc}"]
    probs: list[str] = []
    if not isinstance(reg, dict) or reg.get("schema") != SCHEMA:
        return None, [f"{path.name} 不是 {SCHEMA} 格式"]
    entries = reg.get("entries")
    if not isinstance(entries, list):
        return None, [f"{path.name} 缺 entries 列表"]
    seen: set[str] = set()
    for i, e in enumerate(entries):
        if not isinstance(e, dict):
            probs.append(f"{path.name} 第 {i + 1} 条不是对象")
            continue
        lab = e.get("label")
        if not isinstance(lab, str) or not _LABEL_RE.match(lab):
            probs.append(f"{path.name} 第 {i + 1} 条版本号 {lab!r} 不合格式（如 v1.1）")
            continue
        if lab in seen:
            probs.append(f"版本号 {lab} 在 {path.name} 里登记了两次")
        seen.add(lab)
        h, pre = e.get("freeze_sha256"), e.get("freeze_sha256_prefix")
        if h is None and not pre:
            probs.append(f"{lab}：freeze_sha256 与 freeze_sha256_prefix 至少要有一个")
        if h is not None and not (isinstance(h, str) and _HEX64.match(h)):
            probs.append(f"{lab}：freeze_sha256 必须是 64 位小写十六进制")
        if pre is not None and not (isinstance(pre, str) and _HEXPRE.match(pre)):
            probs.append(f"{lab}：freeze_sha256_prefix 必须是 8–64 位小写十六进制")
        if isinstance(h, str) and isinstance(pre, str) and not h.startswith(pre):
            probs.append(f"{lab}：freeze_sha256 与 freeze_sha256_prefix 对不上")
        f = e.get("file")
        if f is not None and not h:
            probs.append(f"{lab}：留存原件必须有完整摘要，前缀只用于占用无原件的历史版本号")
        if f is not None and f != archive_name(lab):
            probs.append(f"{lab}：冻结件文件名应为 {archive_name(lab)}（登记写的是 {f!r}）")
    return reg, probs


def check(facts_path: str | os.PathLike) -> tuple[str, list[str]]:
    """核对事实表与版本登记。返回 (状态, 问题列表)。

    状态：ok（已冻结且与登记一致）、missing（已冻结但没有登记文件）、draft（未冻结且没有登记文件）、
    draft-registered（未冻结，有登记且没有复用版本号）、invalid（有问题，见问题列表）。
    """
    fp = Path(facts_path)
    if fp.is_symlink() or not fp.is_file() or fp.stat().st_nlink != 1:
        return "invalid", ["事实表必须是独立的普通文件"]
    if _pending(fp).exists() or _pending(fp).is_symlink():
        return "invalid", ["上次冻结未完成，须先恢复，禁止出图"]
    raw = fp.read_bytes()
    data = json.loads(raw.decode("utf-8"))
    ver = data.get("version") or {}
    label, frozen = ver.get("label"), bool(ver.get("frozen"))
    reg, probs = load_registry(registry_path(fp))
    if reg is None and not probs:
        if any(fp.parent.glob("facts.v[0-9]*.json")):
            return "invalid", ["已有冻结件但缺少登记，请先核对"]
        return ("missing" if frozen else "draft"), []
    if probs:
        return "invalid", probs
    entries = {e["label"]: e for e in reg["entries"]}
    if reg.get("case_id") is not None and reg["case_id"] != data.get("case_id"):
        probs.append("登记案件与当前案件不一致")
    active = [lab for lab,e in entries.items() if e.get("status") == "现行"]
    if any(e.get("file") for e in entries.values()):
        if len(active) != 1 or not entries[active[0]].get("file"):
            probs.append("登记必须有且只有一个完整的现行版本")
        elif frozen and fp.name == "facts.json" and active[0] != label:
            probs.append("现行事实表与登记的现行版本不一致")
    for lab, e in entries.items():
        f = e.get("file")
        if not f:
            continue
        ap = fp.resolve().parent / f
        if ap.is_symlink() or (ap.is_file() and ap.stat().st_nlink != 1):
            probs.append(f"{lab}：冻结件不能是链接")
            continue
        if not ap.is_file():
            probs.append(f"{lab}：登记的冻结件 {f} 不存在")
            continue
        try:
            archive_bytes = ap.read_bytes()
            adata = json.loads(archive_bytes)
            if not isinstance(adata,dict) or not isinstance(adata.get("version"),dict):
                raise ValueError
        except (OSError,ValueError):
            probs.append(f"{lab}：无法读取冻结件")
            continue
        if adata.get("case_id") != data.get("case_id") or not adata["version"].get("frozen"):
            probs.append(f"{lab}：冻结件案件不一致或没有冻结")
        if e.get("file_sha256") and e["file_sha256"] != _digest(archive_bytes):
            probs.append(f"{lab}：冻结件被改动，原始字节不一致")
        got = freeze_content_sha256(adata)
        want = e.get("freeze_sha256")
        if want and (got != want or adata["version"].get("freeze_sha256") != want):
            probs.append(f"{lab}：冻结件 {f} 的内容摘要 {got[:16]}… 与登记的 {want[:16]}… 不符（冻结件被改动）")
        if (adata.get("version") or {}).get("label") != lab:
            probs.append(f"{lab}：冻结件 {f} 里的版本号是 {(adata.get('version') or {}).get('label')!r}，与登记不符")
        if _writable(ap):
            probs.append(f"{lab}：冻结件 {f} 没有设成只读")
    if frozen:
        e = entries.get(label)
        got = freeze_content_sha256(data)
        if e is None:
            probs.append(f"事实表已冻结为 {label}，但 {REGISTRY_NAME} 没有登记这个版本号（冻结请用 python -m lv4 freeze）")
        else:
            want, pre = e.get("freeze_sha256"), e.get("freeze_sha256_prefix")
            if (want and got != want) or (not want and pre and not got.startswith(pre)):
                probs.append(f"版本号 {label} 登记的内容摘要是 {(want or pre)[:16]}…，事实表现在的内容摘要是 {got[:16]}…："
                             f"冻结后被原地改动，或复用了已登记的版本号。改内容必须另起新版本号重新冻结")
            elif not want or not e.get("file"):
                probs.append(f"{label}：登记里没有完整摘要或冻结件，不能作为现行冻结版本出图")
            else:
                ap = fp.resolve().parent / e["file"]
                if not ap.is_symlink() and ap.is_file() and ap.read_bytes() != raw:
                    probs.append(f"事实表与登记的冻结件 {e['file']} 不是同一份文件（逐字节不同）")
    elif label in entries:
        probs.append(f"未冻结的事实表不得沿用已登记的版本号 {label}")
    if probs:
        return "invalid", probs
    return ("ok" if frozen else "draft-registered"), []


def _pending(fp: Path) -> Path:
    return fp.parent / ".lv4-freeze.pending"


def _digest(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


@contextlib.contextmanager
def _case_lock(parent: Path):
    # 插件 rc.6：POSIX 仍锁目录本身；Windows 锁同目录的 .lv4-freeze.lock（见 _win.case_lock）
    with _win.case_lock(parent):
        yield


def _write_new(path: Path, body: bytes, mode=0o600) -> None:
    _win.write_new(path, body, mode)


def _syncdir(path: Path) -> None:
    _win.sync_dir(path)


def _clear(journal: Path):
    # Moving the transaction out of the way is the commit point.
    done = Path(tempfile.mkdtemp(prefix=".lv4-retired-", dir=journal.parent))
    try:
        os.replace(journal, done / "retired")
        _syncdir(journal.parent)
    finally:
        shutil.rmtree(done, ignore_errors=True)
        if _win.IS_WIN and done.exists():   # Windows：只读文件 rmtree 删不掉，去只读再删（提交点已过，尽力而为）
            with contextlib.suppress(OSError):
                shutil.rmtree(done, onexc=lambda f, q, e: (os.chmod(q, stat.S_IWRITE), f(q)))


def _resume(fp: Path, label: str) -> dict:
    """Finish only the prepared transaction, never overwrite a later edit."""
    j = _pending(fp)
    if j.is_symlink() or not j.is_dir():
        raise LV4Error("冻结恢复目录不可用")
    def blob(name):
        p = j / name
        if p.is_symlink() or not p.is_file() or p.stat().st_nlink != 1:
            raise LV4Error("冻结恢复资料不完整")
        return p.read_bytes()
    plan = json.loads(blob("plan"))
    if plan["label"] != label:
        raise LV4Error("上次冻结中断，请使用原版本号重试")
    out, meta = blob("table"), blob("register")
    if (_digest(out), _digest(meta)) != (plan["next"], plan["registry"]):
        raise LV4Error("冻结恢复内容不一致")
    rp = registry_path(fp)
    ap = fp.parent / archive_name(label)
    for path, old, new in ((fp,plan["old"],plan["next"]), (rp,plan["prior"],plan["registry"]),
                           (ap,None,plan["next"])):
        if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
            raise LV4Error("不允许链接或非普通文件")
        found = _digest(path.read_bytes()) if path.exists() else None
        if found not in (old, new):
            raise LV4Error("数据在冻结途中已变化，保留现场待核对")
    for previous in json.loads(meta)["entries"][:-1]:
        if not previous.get("file"):
            continue
        archive = fp.parent / archive_name(previous["label"])
        if (archive.name != previous["file"] or archive.is_symlink() or not archive.is_file()
                or archive.stat().st_nlink != 1 or _writable(archive)):
            raise LV4Error("冻结期间历史版本文件状态发生变化")
        b = archive.read_bytes()
        if (_digest(b) != previous.get("file_sha256",_digest(b))
                or freeze_content_sha256(json.loads(b)) != previous.get("freeze_sha256")):
            raise LV4Error("冻结期间历史版本已变化")
    if not ap.exists():
        _write_new(ap, out, 0o444)
    if _writable(ap):
        raise LV4Error("恢复时冻结件不是只读")
    for path, body in ((fp, out), (rp, meta)):
        if path.exists() and path.read_bytes() == body:
            continue
        with tempfile.TemporaryDirectory(dir=j) as td:
            tmp = Path(td) / "ready"
            _write_new(tmp,body)
            os.replace(tmp,path)
    _syncdir(fp.parent)
    _clear(j)
    return json.loads(meta)["entries"][-1]


def freeze(facts_path: str | os.PathLike, label: str, as_of: str, *, based_on: str | None = None,
           changes: Sequence[str] = (), case_root: str | os.PathLike | None = None) -> dict[str, Any]:
    """Prepare before writing. An interrupted transaction blocks check, retry same label to finish."""
    from .model import load_facts
    fp = Path(facts_path)
    if fp.name != "facts.json" or fp.is_symlink() or not fp.is_file() or fp.stat().st_nlink != 1:
        raise LV4Error("冻结只接受工作副本 facts.json，不可直接选择只读归档或链接")
    if not _LABEL_RE.fullmatch(label or ""):
        raise LV4Error("请填写 v1.0 形式的版本号")
    try:
        if not _DATE.fullmatch(as_of or ""):
            raise ValueError
        datetime.date.fromisoformat(as_of)
    except ValueError:
        raise LV4Error("冻结日期必须是有效的 YYYY-MM-DD 日历日期") from None
    fp = fp.resolve()
    with _case_lock(fp.parent):
        try:
            j = _pending(fp)
            if j.exists() or j.is_symlink():
                return _resume(fp,label)
            rp = registry_path(fp)
            reg, problems = load_registry(rp)
            if problems:
                raise LV4Error("版本登记不完整", problems)
            prior = _digest(rp.read_bytes()) if reg is not None else None
            before = fp.read_bytes()
            data = json.loads(before)
            if not isinstance(data,dict):
                raise LV4Error("事实表格式不正确")
            if reg is None:
                reg = {"schema":SCHEMA,"entries":[]}
            if any(e["label"] == label for e in reg["entries"]):
                raise LV4Error(f"版本号 {label} 已经登记过，请另起新版本")
            ap = fp.parent / archive_name(label)
            if ap.exists() or ap.is_symlink():
                raise LV4Error("目标冻结件已存在，拒绝覆盖")
            status, problems = check(fp)
            if problems:
                raise LV4Error("冻结前请核对版本登记",problems)
            prev = data.get("version") or {}
            if based_on is None:
                based_on = str(prev.get("label","草稿")) + ("（freeze_sha256 " + prev["freeze_sha256"] + "）"
                         if prev.get("frozen") and prev.get("freeze_sha256") else "（未登记摘要）")
            reg.setdefault("case_id",data.get("case_id"))
            data["version"] = {"label":label, "as_of":as_of, "frozen":True, "freeze_sha256":None,"based_on":based_on}
            sha = freeze_content_sha256(data)
            data["version"]["freeze_sha256"] = sha
            out = _dump(data)
            for e in reg["entries"]:
                if e.get("status")=="现行":
                    e["status"]="已被取代"
            entry = dict(label=label, frozen_on=as_of, freeze_sha256=sha, file_sha256=_digest(out),
                         file=ap.name,based_on=based_on,changes=list(changes),status="现行")
            reg["entries"].append(entry)
            meta = _dump(reg)
            with tempfile.TemporaryDirectory(dir=fp.parent,prefix=".lv4-prep-") as td:
                stage = Path(td)/"tx"
                stage.mkdir(mode=0o700)
                _write_new(stage/"table",out)
                load_facts(stage/"table",strict=True,case_root=case_root)
                _write_new(stage/"register",meta)
                _write_new(stage/"plan",_dump(dict(label=label,old=_digest(before),prior=prior,
                                                   next=_digest(out),registry=_digest(meta))))
                _syncdir(stage)
                os.rename(stage,j)
                _syncdir(fp.parent)
            return _resume(fp,label)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise LV4Error("冻结中断，请保留原文件，核对后用相同版本号重试") from exc


__all__ = ["REGISTRY_NAME", "SCHEMA", "registry_path", "archive_name", "load_registry", "check", "freeze"]
