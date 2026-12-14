"""平台差异集中处（rc.6，标准库）。macOS 行为与 rc.5 相同；本技能使用调用入口的 CPython 3.12。

- PYFLAGS：起子 Python 的固定参数。Windows 加 `-X utf8`（-I 会忽略 PYTHONUTF8 等环境变量，只有命令行开关可靠），
  保证进程间管道、文件默认编码都是 UTF-8，不随系统代码页（GBK）变。
- run_capture：捕获子进程输出一律按 UTF-8 解码（不用系统代码页），Windows 上无控制台时不弹黑窗。
- utf8_stdio：本进程标准输出改为 UTF-8（宿主多按 UTF-8 读管道）；可用环境变量 LITVIZ_STDIO_ENCODING 覆盖（如 gbk）。
"""
from __future__ import annotations

import os
import subprocess
import sys

IS_WIN = os.name == "nt"
PYFLAGS = ["-I", "-X", "utf8", "-B"] if IS_WIN else ["-I", "-B"]
CREATE_NO_WINDOW = 0x08000000


def has_console() -> bool:
    if not IS_WIN:
        return True
    try:
        import ctypes
        return bool(ctypes.windll.kernel32.GetConsoleWindow())
    except Exception:  # noqa: BLE001
        return True


def creationflags() -> int:
    """Windows：本进程没有控制台（被宿主以隐藏窗口方式启动）时，子进程也不分配控制台，免得闪出黑窗。"""
    return CREATE_NO_WINDOW if IS_WIN and not has_console() else 0


def run_capture(argv, **kw) -> subprocess.CompletedProcess:
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    if kw.get("text"):
        kw.setdefault("encoding", "utf-8")
        kw.setdefault("errors", "replace")
    if IS_WIN:
        kw["creationflags"] = kw.get("creationflags", 0) | creationflags()
    return subprocess.run(argv, **kw)


def run_passthrough(argv, **kw) -> int:
    if IS_WIN:
        kw["creationflags"] = kw.get("creationflags", 0) | creationflags()
    sys.stdout.flush()
    sys.stderr.flush()
    return subprocess.run(argv, **kw).returncode


def utf8_stdio() -> None:
    if not IS_WIN:
        return
    enc = os.environ.get("LITVIZ_STDIO_ENCODING") or "utf-8"
    for s in (sys.stdout, sys.stderr):
        try:
            if (getattr(s, "encoding", "") or "").lower().replace("-", "") != enc.lower().replace("-", ""):
                s.reconfigure(encoding=enc, errors="replace")
        except (AttributeError, ValueError, LookupError):
            pass


def child_env(drop_prefixes=("PYTHON",), extra: dict | None = None) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(drop_prefixes)}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        env.update(extra)
    return env


def norm(p) -> str:
    """比较路径用：Windows 不分大小写、正反斜杠。"""
    return os.path.normcase(os.path.abspath(str(p)))
