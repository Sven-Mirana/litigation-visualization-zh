#!/usr/bin/env python3
r"""litigation-visualization 宿主公开入口（GitHub 完整版，标准库）。

用当前运行本脚本的 CPython 3.12 及其已装依赖；macOS / Windows / Linux 通用。本包不带私有运行时（无 rt/）、
不下载、不安装、不写系统 Python。依赖缺失时，在工作区外自建私有 venv，按技能根目录 requirements.txt 安装
（HTML 另装 requirements-html.txt，并需系统 Chrome/Edge/Chromium），再用该 venv 的 python 跑本入口：
  <python3.12> -X utf8 "<技能目录>/host/litviz_host.py" <命令> …

  doctor       自检：Python 版本、生产面钉值、依赖导入与版本、可用能力、缺包清单、浏览器（PDF/PNG/HTML 核验用）
  setup        doctor 的别名（本版不安装任何东西）
  vis-kit <上游直租工作区> <上游出件目录> <新可视化工作区> --case-id <ID>
      [--client-label …] [--matter-label …] [--materials-as-of YYYY-MM-DD] [--data-class identified|deidentified|synthetic]
  run <可视化工作区> <新输出目录> [--format pptx|html …] [--run-id …] [--failure-receipt …]
  vis-check <可视化工作区> <输出目录> --receipt <新JSON> [--compare <另一输出目录>]
  execution <子命令> …   执行案件路线：init / add-source / status / check / review / confirm / freeze / revise /
      build / verify / package / diff / demo。用法见 `execution` 不带子命令时的提示与 references/execution/00-总览.md。
退出码：0 成功；2 用法；3 HOLD（业务/门/核对不通过）；4 依赖或插件完整性问题。"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

sys.dont_write_bytecode = True
HOST = Path(__file__).resolve().parent
SKILL = HOST.parent
if str(HOST) not in sys.path:            # -I 不含脚本目录
    sys.path.insert(0, str(HOST))
import plat  # noqa: E402

PACKAGE = SKILL / "package"
RUNNER = PACKAGE / "tools" / "run_client_delivery.py"
IS_WIN = plat.IS_WIN
PLATFORM = sys.platform
PINS = HOST / "SOURCE-PINS.json"
VERSION = "2026.12.14-rc.6"
EXEC = HOST / "execution" / "run_exec.py"
LAUNCH = HOST / "rt_launch.py"
SKILL_NAME = "litigation-visualization"
FLAGS = ["-I", "-X", "utf8", "-B"]        # 所有子 Python：隔离、UTF-8 模式、不写字节码（三平台一致）
REQ_MAIN = SKILL / "requirements.txt"
REQ_HTML = SKILL / "requirements-html.txt"

# 锁定版本（与 r3 生产锁一致）：名称 → (版本, 导入名)
GROUPS = {
    "pptx": {"python-pptx": ("1.0.2", "pptx"), "Pillow": ("12.2.0", "PIL"), "lxml": ("6.1.1", "lxml.etree"),
             "XlsxWriter": ("3.2.9", "xlsxwriter"), "typing-extensions": ("4.15.0", "typing_extensions"),
             "jsonschema": ("4.26.0", "jsonschema"), "attrs": ("26.1.0", "attrs"),
             "jsonschema-specifications": ("2025.9.1", "jsonschema_specifications"), "referencing": ("0.37.0", "referencing"),
             "rpds-py": ("0.30.0", "rpds")},
    "html": {"playwright": ("1.59.0", "playwright.sync_api"), "pyee": ("13.0.1", "pyee"), "greenlet": ("3.5.1", "greenlet")},
}


def say(msg: str) -> None:
    print(msg, file=sys.stderr)


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def env_python() -> Path:
    return Path(sys.executable)


def install_hint() -> str:
    py = "python3.12" if not IS_WIN else "py -3.12"
    act = "<venv>\\Scripts\\python.exe" if IS_WIN else "<venv>/bin/python"
    return (f"在工作区和技能目录之外建私有 venv：{py} -m venv <venv>；{act} -m pip install -r \"{REQ_MAIN}\""
            f"（HTML 另加 -r \"{REQ_HTML}\"）；之后用 {act} 运行本入口")


def python_problems() -> list[str]:
    probs = []
    if sys.implementation.name != "cpython" or sys.version_info[:2] != (3, 12):
        probs.append(f"需要 CPython 3.12，当前 {sys.implementation.name} {sys.version.split()[0]}（{sys.executable}）")
    if (SKILL / "rt").exists():
        probs.append("技能目录里出现 rt/：本 GitHub 完整版不带私有运行时，请删去或重新安装干净的技能包")
    return probs


def verify_surface() -> list[str]:
    """r3 精确生产面逐字节核对（源引擎不改）。"""
    if not PINS.is_file():
        return ["host/SOURCE-PINS.json 缺失"]
    pins = json.loads(PINS.read_text(encoding="utf-8"))
    bad = []
    for rel, digest in pins["production_surface"].items():
        p = SKILL / rel
        if not p.is_file() or p.is_symlink() or sha(p) != digest:
            bad.append(rel)
    return bad


def req_file_problems(path: Path, group: str) -> list[str]:
    """根目录 requirements*.txt 若存在，其钉值须与入口锁一致（防止两处漂移）。"""
    if not path.is_file():
        return [f"缺 {path.name}"]
    pins = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if "==" in line:
            n, v = line.split("==", 1)
            pins[n.strip().lower().replace("_", "-")] = v.strip()
    probs = []
    for name, (ver, _) in GROUPS[group].items():
        got = pins.get(name.lower())
        if got != ver:
            probs.append(f"{path.name} 中 {name} 钉值 {got!r} 与入口锁 {ver} 不符")
    return probs


PROBE = r"""
import importlib, importlib.metadata as m, json, sys
want = json.loads(sys.argv[1]); skill = sys.argv[2].lower()
out = {"python": sys.version.split()[0], "imports": {}, "missing": [], "problems": [], "utf8_mode": sys.flags.utf8_mode,
       "isolated": sys.flags.isolated}
for name, ver, mod in want:
    try:
        got = m.version(name)
    except m.PackageNotFoundError:
        out["missing"].append(name); continue
    try:
        f = getattr(importlib.import_module(mod), "__file__", None) or ""
    except Exception as e:
        out["problems"].append(f"{name}: 导入失败 {type(e).__name__}: {e}"); continue
    out["imports"][name] = got
    if got != ver: out["problems"].append(f"{name} 版本 {got} != 锁 {ver}")
    if f and f.lower().startswith(skill): out["problems"].append(f"{name} 从技能目录内导入（{f}）：不得内嵌依赖")
print(json.dumps(out, ensure_ascii=False))
"""
_PROBES: dict = {}


def probe(group: str) -> dict:
    if group in _PROBES:
        return _PROBES[group]
    want = [(n, v, mod) for n, (v, mod) in GROUPS[group].items()]
    r = plat.run_capture([str(env_python()), *FLAGS, "-c", PROBE, json.dumps(want), str(SKILL)])
    try:
        rep = json.loads(r.stdout.strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        rep = {"missing": [], "problems": ["导入探测失败：" + (r.stderr or "")[-300:]], "imports": {}}
    if rep.get("utf8_mode") not in (None, 1):
        rep["problems"].append("子进程没有进入 UTF-8 模式")
    rep["status"] = "pass" if r.returncode == 0 and not rep["missing"] and not rep["problems"] else "fail"
    _PROBES[group] = rep
    return rep


def find_browser() -> dict:
    """Chrome/Edge/Chromium（PDF、PNG 与旧 07 的 HTML 核验用）。"""
    eng = HOST / "execution" / "engine"
    if str(eng) not in sys.path:
        sys.path.insert(0, str(eng))
    try:
        from lv4 import export as EX  # noqa: E402
        exe = EX.find_chrome(None)
        ver = None
        try:
            ver = EX.chrome_version(str(exe), timeout=20)
        except Exception:  # noqa: BLE001
            pass
        return {"status": "found", "path": str(exe), "version": ver}
    except Exception as exc:  # noqa: BLE001
        return {"status": "not_found", "note": "PDF/PNG 与旧 07 的 HTML 核验需要本机 Chrome、Edge 或 Chromium；PPTX、执行案件的 HTML、SVG 不受影响",
                "detail": str(getattr(exc, "message", exc))[:200]}


def html_browser_env() -> dict:
    """旧 07 的 HTML 核验（r3 html_qa.py，逐字节不改）只认 macOS/Linux 的 Chrome 位置和 S2_CHROMIUM_PATH；
    Windows 上由入口找好 Chrome/Edge 填进这个变量（用户已设的不动）。"""
    if not IS_WIN or os.environ.get("S2_CHROMIUM_PATH"):
        return {}
    b = find_browser()
    return {"S2_CHROMIUM_PATH": b["path"]} if b.get("status") == "found" else {}


def child_env(extra: dict | None = None) -> dict:
    return {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8", **(extra or {})}


def main_ready() -> list[str]:
    """主功能（PPTX、execution）前置核验：Python、钉值、主依赖。返回问题清单（空即可用）。"""
    probs = python_problems()
    bad = verify_surface()
    if bad:
        probs.append(f"插件完整性问题：源引擎文件与钉值不符 {len(bad)} 个：{bad[:5]}")
    if not probs:
        p = probe("pptx")
        if p["status"] != "pass":
            probs.append("主依赖不完整：" + "；".join([*(f"缺 {n}" for n in p["missing"]), *p["problems"]]) + "。" + install_hint())
    return probs


def cmd_doctor(args: list[str]) -> int:
    rep = {"skill": SKILL_NAME, "version": VERSION, "platform": PLATFORM, "skill_dir": str(SKILL),
           "python": {"executable": sys.executable, "version": sys.version.split()[0], "implementation": sys.implementation.name,
                      "stdio_encoding": getattr(sys.stdout, "encoding", None)},
           "entry_sha256": sha(Path(__file__)), "runner_sha256": sha(RUNNER) if RUNNER.is_file() else None,
           "private_runtime_rt": "present" if (SKILL / "rt").exists() else "absent"}
    problems = python_problems()
    rep["surface_mismatch"] = verify_surface()
    if rep["surface_mismatch"]:
        problems.append(f"源引擎文件与钉值不符 {len(rep['surface_mismatch'])} 个")
    req_notes = req_file_problems(REQ_MAIN, "pptx") + req_file_problems(REQ_HTML, "html")
    if req_notes:
        rep["requirements_notes"] = req_notes
    pp = probe("pptx")
    if pp["status"] == "pass":
        r = plat.run_capture([str(env_python()), *FLAGS, str(PACKAGE / "client_delivery" / "pptx_writer.py"), "--doctor"], env=child_env())
        pp["writer_doctor_exit"] = r.returncode
        if r.returncode != 0:
            pp["status"] = "fail"; pp["problems"].append((r.stderr or r.stdout)[-300:])
    if pp["status"] != "pass":
        problems.append("主依赖不完整或版本不符")
    hp = probe("html")
    if hp["status"] == "pass":
        r = plat.run_capture([str(env_python()), *FLAGS, str(PACKAGE / "client_delivery" / "html_qa.py"), "--doctor"],
                             env=child_env(html_browser_env()))
        hp["html_qa_doctor_exit"] = r.returncode
        hp["html_qa_doctor_tail"] = (r.stdout or r.stderr).strip().splitlines()[-1:] if (r.stdout or r.stderr) else []
        if r.returncode != 0:
            hp["status"] = "fail"
    hp["note"] = "可选：只影响直租冻结 07 的 --format html；PPTX 与执行案件（含其 HTML/SVG）不受影响"
    browser = find_browser()
    main_ok = not problems
    rep["capabilities"] = {
        "vis-kit/run(pptx)/vis-check": "available" if main_ok else "unavailable",
        "execution(pptx/html/svg)": "available" if main_ok else "unavailable",
        "execution --pdf/--png": "available" if main_ok and browser["status"] == "found" else "unavailable（需主依赖与本机浏览器）",
        "run --format html": "available" if main_ok and hp["status"] == "pass" else "unavailable（可选，缺 HTML 依赖或浏览器）",
    }
    rep["missing_packages"] = {"main": pp.get("missing", []), "html_optional": hp.get("missing", [])}
    rep["pptx"], rep["html"], rep["browser"] = pp, hp, browser
    rep["problems"] = problems
    if problems or pp.get("missing") or hp.get("missing"):
        rep["install_hint"] = install_hint()
    rep["status"] = "pass" if main_ok else "fail"
    print(json.dumps(rep, ensure_ascii=False, indent=1))
    return 0 if main_ok else 4


def cmd_setup(args: list[str]) -> int:
    say("提示：本版不安装、不下载任何东西；setup 即 doctor。缺包请按 doctor 的 install_hint 在工作区外自建 venv。")
    return cmd_doctor(args)


def opt(args: list[str], name: str, default=None):
    if name in args:
        i = args.index(name)
        if i + 1 < len(args):
            return args[i + 1]
        raise SystemExit(2)
    return default


def positional(args: list[str]) -> list[str]:
    return [a for i, a in enumerate(args) if not a.startswith("--") and (i == 0 or not args[i - 1].startswith("--"))]


def cmd_vis_kit(args: list[str]) -> int:
    pos = positional(args)
    if len(pos) != 3 or not opt(args, "--case-id"):
        say("用法：vis-kit <上游直租工作区> <上游出件目录> <新可视化工作区> --case-id <ID> [--client-label …] [--matter-label …] [--materials-as-of YYYY-MM-DD] [--data-class …]")
        return 2
    probs = main_ready()
    if probs:
        say("依赖或插件完整性问题：" + "；".join(probs)); return 4
    import vis_bridge  # noqa: E402
    return vis_bridge.run(Path(pos[0]), Path(pos[1]), Path(pos[2]), case_id=opt(args, "--case-id"), client_label=opt(args, "--client-label"),
                          matter_label=opt(args, "--matter-label"), materials_as_of=opt(args, "--materials-as-of"),
                          data_class=opt(args, "--data-class", "identified"), env_python=env_python(), package=PACKAGE, host=HOST)


def cmd_run(args: list[str]) -> int:
    pos = positional(args)
    if len(pos) != 2:
        say("用法：run <可视化工作区> <新输出目录> [--format pptx|html …] [--run-id …] [--failure-receipt …]"); return 2
    probs = main_ready()
    if probs:
        say("依赖或插件完整性问题：" + "；".join(probs)); return 4
    vis = Path(pos[0]).expanduser()
    kit_p = vis / "VIS-KIT.json"
    if not kit_p.is_file():
        say("HOLD：可视化工作区缺 VIS-KIT.json（请先运行 vis-kit）"); return 3
    kit = json.loads(kit_p.read_text(encoding="utf-8"))
    # 一律经启动垫片：r3 脚本用 sys.executable 起的子进程同样带 -I -X utf8 -B、管道按 UTF-8，三平台一致
    argv = [str(env_python()), *FLAGS, str(LAUNCH), str(RUNNER), "--enable-client-delivery", "--case-id", kit["case_id"],
            "--frozen07-dir", str(vis / "frozen-07"), "--text-pass-receipt", str(vis / "TEXT-PASS-RECEIPT.json"),
            "--delivery-profile", str(vis / "CLIENT-DELIVERY-PROFILE.json"), "--out", pos[1]]
    i, rest, formats = 0, [a for a in args if a not in pos], []
    while i < len(rest):
        if rest[i] in ("--format", "--run-id", "--failure-receipt") and i + 1 < len(rest):
            argv += [rest[i], rest[i + 1]]
            if rest[i] == "--format":
                formats.append(rest[i + 1])
            i += 2
        else:
            # 未知选项不得静默忽略（如 --formats html 误写会悄悄只出 PPTX）
            say(f"用法错误：run 不认识的参数 {rest[i]!r}（可用 --format pptx|html、--run-id、--failure-receipt）"); return 2
    if "html" in formats:
        hp = probe("html")
        if hp["status"] != "pass":
            say("依赖问题：--format html 需要可选 HTML 依赖：" + "；".join([*(f"缺 {n}" for n in hp["missing"]), *hp["problems"]])
                + f"。在同一 venv 里 pip install -r \"{REQ_HTML}\"，并备好本机 Chrome/Edge/Chromium（PPTX 不受影响）"); return 4
    return plat.run_passthrough(argv, env=child_env(html_browser_env()))


def cmd_vis_check(args: list[str]) -> int:
    pos = positional(args)
    if len(pos) != 2 or not opt(args, "--receipt"):
        say("用法：vis-check <可视化工作区> <输出目录> --receipt <新JSON> [--compare <另一输出目录>]"); return 2
    import vis_check  # noqa: E402
    return vis_check.run(Path(pos[0]), Path(pos[1]), Path(opt(args, "--receipt")), compare=Path(opt(args, "--compare")) if opt(args, "--compare") else None)


def cmd_execution(args: list[str]) -> int:
    # 子命令和参数由 run_exec.py 逐项校验（未知子命令退 2 并打印用法），入口只管环境与完整性
    probs = main_ready()
    if probs:
        say("依赖或插件完整性问题：" + "；".join(probs)); return 4
    if not EXEC.is_file() or EXEC.is_symlink():
        say("插件完整性问题：缺 host/execution/run_exec.py"); return 4
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("PYTHON", "LV4_"))}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return plat.run_passthrough([str(env_python()), *FLAGS, str(EXEC), *args], env=env)


def utf8_stdio() -> None:
    plat.utf8_stdio()
    if not IS_WIN:                        # Linux 在 C/POSIX 区域设置下也固定输出 UTF-8
        for s in (sys.stdout, sys.stderr):
            try:
                if (getattr(s, "encoding", "") or "").lower().replace("-", "") != "utf8":
                    s.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError):
                pass


def main(argv: list[str]) -> int:
    utf8_stdio()
    if not argv:
        print(__doc__); return 2
    cmd, rest = argv[0], argv[1:]
    table = {"setup": cmd_setup, "doctor": cmd_doctor, "vis-kit": cmd_vis_kit, "run": cmd_run, "vis-check": cmd_vis_check,
             "execution": cmd_execution}
    if cmd not in table:
        print(__doc__); return 2
    return table[cmd](rest)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
