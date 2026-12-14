"""Windows 兼容层（插件 rc.6 随包补丁，不在引擎主线 a495814）。纯标准库，macOS/Linux 上各函数走原 POSIX 写法。

- case_lock(dir)：冻结事务的案件锁。POSIX 锁目录本身（flock，与主线相同）；Windows 打不开目录句柄，
  改锁同目录的专用锁文件 .lv4-freeze.lock（msvcrt 字节锁，阻塞等待，与工作区的 .litviz.lock 不是同一个对象）。
- sync_dir(dir)：POSIX 对目录 fsync；Windows 没有目录 fsync（NTFS 元数据自带日志），空操作。
- write_new(path, body, mode)：排他新建并落盘；Windows 没有 os.fchmod，写完关闭后再 chmod（只读位）。
- swap_dirs(a, b)：POSIX 由调用方用 renamex_np/renameat2 原子交换；Windows 没有目录交换，退化为
  “旧目录改名让位 → 新目录就位 → 旧目录改名到 a”，中途失败把旧目录改回原名（不会两份都丢）。
- ChromeJob：Windows 上把无头 Chrome/Edge 及其辅助进程装进一个 Job Object（关闭即全部结束），
  替代 POSIX 的进程组；另有 taskkill /T 兜底。
- file_version(exe)：读 PE 文件版本（chrome.exe/msedge.exe 在 Windows 上 --version 不往 stdout 打字）。
"""
from __future__ import annotations

import contextlib
import errno
import os
import re
import secrets
import stat
import subprocess
import sys
import time
from pathlib import Path

IS_WIN = os.name == "nt"
O_BINARY = getattr(os, "O_BINARY", 0)
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
LOCK_NAME = ".lv4-freeze.lock"


@contextlib.contextmanager
def case_lock(parent: Path):
    if not IS_WIN:
        import fcntl
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)
        return
    import msvcrt
    lp = Path(parent) / LOCK_NAME
    st = None
    with contextlib.suppress(OSError):
        st = os.lstat(lp)
    if st is not None and (stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400):
        raise OSError("冻结锁文件是链接")
    fd = os.open(lp, os.O_RDWR | os.O_CREAT | O_BINARY, 0o600)
    try:
        deadline = time.monotonic() + 600     # 只在锁争用（EACCES/EDEADLOCK）上轮询，最多 10 分钟；其他 OSError 直接抛
        while True:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                break
            except OSError as e:
                if e.errno not in (errno.EACCES, errno.EDEADLOCK) or time.monotonic() > deadline:
                    raise
                time.sleep(0.1)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)


def sync_dir(path: Path) -> None:
    if IS_WIN:
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_new(path: Path, body: bytes, mode: int = 0o600) -> None:
    if not IS_WIN:
        with path.open("xb") as f:
            os.fchmod(f.fileno(), mode)
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        return
    with path.open("xb") as f:
        f.write(body)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(path, mode)          # Windows 只认写位：0o444 → 只读属性


def _rename_retry(a: Path, b: Path) -> None:
    for i in range(8):            # 杀毒/索引服务偶尔短暂占住目录
        try:
            os.rename(a, b)
            return
        except PermissionError:
            if i == 7:
                raise
            time.sleep(0.1 * (i + 1))


def swap_dirs(staging: Path, out: Path) -> None:
    """Windows：两次改名完成“交换”。返回后 out 是新内容，staging 是旧内容（与原子交换的结果相同）。"""
    hold = out.with_name(f".{out.name}.swap-{secrets.token_hex(4)}")
    _rename_retry(out, hold)
    try:
        _rename_retry(staging, out)
    except BaseException:
        _rename_retry(hold, out)
        raise
    try:
        _rename_retry(hold, staging)
    except OSError:               # 新内容已在 out：视为已提交，旧内容留在 hold 作可恢复备份
        print(f"警告：旧目录未能改回 {staging}，保留在 {hold}", file=sys.stderr)


# --- 无头浏览器进程 ----------------------------------------------------------------

class ChromeJob:
    """Windows Job Object：KILL_ON_JOB_CLOSE。assign 之后，浏览器派生的辅助进程都在这个作业里。"""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes
        self._c = ctypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        self._k = k
        k.CreateJobObjectW.restype = wintypes.HANDLE
        k.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        k.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
        k.QueryInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
                                                wintypes.LPVOID)
        k.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
        k.CloseHandle.argtypes = (wintypes.HANDLE,)
        self.h = k.CreateJobObjectW(None, None)
        if not self.h:
            raise OSError("CreateJobObject 失败")

        class IO(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in ("r", "w", "o", "rb", "wb", "ob")]

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class EXT(ctypes.Structure):
            _fields_ = [("Basic", BASIC), ("Io", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        info = EXT()
        info.Basic.LimitFlags = 0x2000          # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k.SetInformationJobObject(self.h, 9, ctypes.byref(info), ctypes.sizeof(info)):
            self.close()
            raise OSError("SetInformationJobObject 失败")

    def assign(self, pid: int) -> bool:
        ph = self._k.OpenProcess(0x0001 | 0x0100, False, pid)     # PROCESS_TERMINATE | PROCESS_SET_QUOTA
        if not ph:
            return False
        try:
            return bool(self._k.AssignProcessToJobObject(self.h, ph))
        finally:
            self._k.CloseHandle(ph)

    def active(self) -> int:
        c = self._c
        buf = (c.c_ulonglong * 6)()       # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION：4×LARGE_INTEGER + 4×DWORD
        if not self._k.QueryInformationJobObject(self.h, 1, c.byref(buf), c.sizeof(buf), None):
            return 0
        raw = bytes(buf)
        return int.from_bytes(raw[40:44], "little")   # 4×LARGE_INTEGER，PageFault@32，Total@36，Active@40

    def kill(self) -> None:
        if self.h:
            self._k.TerminateJobObject(self.h, 1)

    def close(self) -> None:
        if self.h:
            self._k.CloseHandle(self.h)      # KILL_ON_JOB_CLOSE：残留辅助进程随之结束
            self.h = None


def kill_tree(pid: int) -> None:
    """兜底：按 PID 结束进程树（只动我们自己起的那一棵）。"""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
                       creationflags=CREATE_NO_WINDOW)


def file_version(exe: str | os.PathLike) -> str | None:
    """PE 文件版本 a.b.c.d；读不到时看同目录下形如 131.0.6778.86 的版本子目录（Chrome/Edge 安装布局）。"""
    exe = Path(exe)
    if IS_WIN:
        with contextlib.suppress(Exception):
            import ctypes
            from ctypes import wintypes
            v = ctypes.WinDLL("version")
            n = v.GetFileVersionInfoSizeW(str(exe), None)
            if n:
                buf = ctypes.create_string_buffer(n)
                if v.GetFileVersionInfoW(str(exe), 0, n, buf):
                    p, ln = ctypes.c_void_p(), wintypes.UINT()
                    if v.VerQueryValueW(buf, "\\", ctypes.byref(p), ctypes.byref(ln)) and ln.value >= 52:
                        raw = ctypes.string_at(p.value, 52)
                        ms, ls = int.from_bytes(raw[8:12], "little"), int.from_bytes(raw[12:16], "little")
                        return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
    best = None
    with contextlib.suppress(OSError):
        for d in exe.parent.iterdir():
            if d.is_dir() and re.fullmatch(r"\d+\.\d+\.\d+\.\d+", d.name):
                key = tuple(int(x) for x in d.name.split("."))
                best = max(best or key, key)
    return ".".join(map(str, best)) if best else None


def browser_candidates() -> list[str]:
    """Windows 上常见的 Chrome、Edge 安装位置（先 Chrome 后 Edge；系统级先于用户级）。"""
    if not IS_WIN:
        return []
    out: list[str] = []
    pf, pf86, la = (os.environ.get(k) for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"))
    for base in (pf, pf86, la):
        if base:
            out.append(str(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"))
    with contextlib.suppress(Exception):
        import winreg
        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for name in ("chrome.exe", "msedge.exe"):
                try:
                    with winreg.OpenKey(root, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{name}") as key:
                        val, _ = winreg.QueryValueEx(key, None)
                        if val:
                            out.append(str(val).strip('"'))
                except OSError:
                    continue
    for base in (pf86, pf, la):
        if base:
            out.append(str(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"))
    seen: list[str] = []
    for c in out:
        if c not in seen:
            seen.append(c)
    return seen


__all__ = ["IS_WIN", "case_lock", "sync_dir", "write_new", "swap_dirs", "ChromeJob", "kill_tree", "file_version",
           "browser_candidates", "CREATE_NO_WINDOW", "CREATE_NEW_PROCESS_GROUP"]
