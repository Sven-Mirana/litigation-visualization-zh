"""Windows 私有运行时里跑 r3 生产面脚本（直租冻结 07 路线）的启动垫片（rc.6，标准库）。

用法：rt\\python.exe -I -X utf8 -B host\\rt_launch.py <脚本.py> [参数…]

r3 生产面 24 个文件逐字节不改（SOURCE-PINS.json 照旧核对），它们用 `[sys.executable, 脚本, …]` 起子进程、按
`text=True` 读输出。嵌入式 CPython 有 ._pth 时不把脚本目录放进 sys.path，也不保证读 PYTHONUTF8；macOS venv 里
没有这些差异。垫片只在本进程内做三件事，不改任何文件：
1. 像普通“python 脚本”那样把脚本目录放到 sys.path[0]，以 __main__ 运行该脚本；
2. 该脚本再起 `sys.executable 某.py` 时，改成同样经本垫片、带 `-I -X utf8 -B` 起，子进程同为 UTF-8、无字节码缓存；
3. 文本模式的子进程管道统一按 UTF-8 编解码；本进程无控制台时子进程不弹黑窗。
"""
from __future__ import annotations

import os
import runpy
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True
HERE = str(Path(__file__).resolve())
FLAGS = ["-I", "-X", "utf8", "-B"]
_ORIG = subprocess.Popen.__init__


def _is_self(exe) -> bool:
    try:
        return os.path.normcase(os.path.abspath(str(exe))) == os.path.normcase(os.path.abspath(sys.executable))
    except (TypeError, ValueError):
        return False


def _no_window() -> int:
    if os.name != "nt":
        return 0
    try:
        import ctypes
        return 0 if ctypes.windll.kernel32.GetConsoleWindow() else 0x08000000
    except Exception:  # noqa: BLE001
        return 0


def _init(self, args, *a, **kw):
    if isinstance(args, (list, tuple)) and len(args) >= 2 and _is_self(args[0]) and str(args[1]).lower().endswith(".py"):
        args = [args[0], *FLAGS, HERE, *map(str, args[1:])]
    if (kw.get("text") or kw.get("universal_newlines")) and not kw.get("encoding"):
        kw["encoding"] = "utf-8"
    if os.name == "nt":
        kw["creationflags"] = kw.get("creationflags", 0) | _no_window()
    _ORIG(self, args, *a, **kw)


def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__, file=sys.stderr)
        raise SystemExit(2)
    script = Path(sys.argv[1]).resolve()
    if not script.is_file() or script.suffix.lower() != ".py":
        print(f"rt_launch：不是脚本：{script}", file=sys.stderr)
        raise SystemExit(2)
    subprocess.Popen.__init__ = _init
    sys.argv = [str(script), *sys.argv[2:]]
    sys.path.insert(0, str(script.parent))
    runpy.run_path(str(script), run_name="__main__")


if __name__ == "__main__":
    main()
