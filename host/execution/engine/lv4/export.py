"""用本机 Google Chrome 的无头模式导出：HTML → A4 PDF；单张 SVG（或场景）→ PNG（指定设备像素比）。

- 每次新建临时 user-data-dir（用完即删），不碰用户自己的 Chrome 配置；
- 不联网：关掉后台联网、组件更新、同步、扩展、崩溃上报等，另把所有主机名解析成 NOTFOUND、代理指到本机空端口；
  导出前先用 html_checks.scan_external 扫一遍，有外链直接拒绝，不启动 Chrome；
  ※ --host-resolver-rules=MAP * ~NOTFOUND 与 --proxy-server=127.0.0.1:9 是承重的两个参数，不可删、不可改：
    即使带着其余参数，Chrome 每次导出仍会自己发起 3 个后台请求（accounts.google.com ListAccounts、
    www.google.com/async/folae、www.gstatic.com 安全浏览 HPKE 密钥，都不含页面或案件内容），全靠这两个参数拦下
    （net_error -130 代理连接失败）。tests/test_redteam.py 跑一次带 --log-net-log 的导出，断言没有任何 HTTP 响应。
- 进程：Chrome 打印或截图完成后自行退出；它跑在自己的进程组里，超时只结束这个进程组（按 PID，不用 pkill/killall）；
- 产物校验：PDF 头和每页尺寸（A4 竖向或横向）；PNG 尺寸等于 画布 × 像素比。PDF、PNG 不要求逐字节一致。

找 Chrome：参数 chrome= > 环境变量 LV4_CHROME > /Applications/Google Chrome.app。

插件 rc.6（Windows 试跑）补丁：Windows 上依次找 Chrome（Program Files、Program Files (x86)、%LOCALAPPDATA%、
App Paths 注册项）再找 Microsoft Edge（同为 Chromium，参数与离线约束完全相同）；没有进程组，改用 Job Object
（KILL_ON_JOB_CLOSE）收住浏览器及辅助进程，超时整组结束、正常退出后限时等辅助进程退场；子进程不弹控制台窗口；
版本号读 PE 文件版本（Windows 的 chrome.exe --version 不输出）。macOS 分支保持原样。
"""
from __future__ import annotations

import math
import os
import re
import signal
import struct
import subprocess
import tempfile
import time
from pathlib import Path

from . import _win
from .errors import LV4Error
from .html_checks import scan_external

CHROME_CANDIDATES = ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",)
ENV_CHROME = "LV4_CHROME"

A4_PT = (595.28, 841.89)
A4_TOL_PT = 2.0

OFFLINE_FLAGS = (
    "--headless",
    "--disable-gpu",
    "--no-first-run",
    "--no-default-browser-check",
    "--use-mock-keychain",
    "--password-store=basic",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-default-apps",
    "--disable-extensions",
    "--disable-sync",
    "--disable-domain-reliability",
    "--disable-client-side-phishing-detection",
    "--disable-breakpad",
    "--disable-crash-reporter",
    "--metrics-recording-only",
    "--no-pings",
    "--mute-audio",
    "--deny-permission-prompts",
    "--disable-notifications",
    "--disable-features=Translate,OptimizationHints,MediaRouter,DialMediaRouteProvider,"
    "AutofillServerCommunication,CertificateTransparencyComponentUpdater,NetworkTimeServiceQuerying",
    "--host-resolver-rules=MAP * ~NOTFOUND",      # 承重：所有主机名解析失败
    "--proxy-server=127.0.0.1:9",                 # 承重：漏过来的请求一律走本机空端口（discard），连不上
    "--proxy-bypass-list=<-loopback>",
)
LOAD_BEARING_FLAGS = ("--host-resolver-rules=MAP * ~NOTFOUND", "--proxy-server=127.0.0.1:9")
GROUP_DRAIN_SECONDS = 5.0


class ExportError(LV4Error):
    """导出失败：找不到 Chrome、超时、产物不对（不是 A4、尺寸不符）或输入含外链。"""


# ---------------------------------------------------------------------------
# Chrome
# ---------------------------------------------------------------------------

def find_chrome(chrome: str | os.PathLike | None = None) -> Path:
    cands = [chrome] if chrome else [os.environ.get(ENV_CHROME), *CHROME_CANDIDATES, *_win.browser_candidates()]
    for c in cands:
        if c and Path(c).is_file() and os.access(c, os.X_OK):
            return Path(c)
    raise ExportError("找不到可执行的 Google Chrome（Windows 上也认 Microsoft Edge）",
                      [f"试过：{', '.join(str(c) for c in cands if c)}",
                                                   f"可用参数 chrome= 或环境变量 {ENV_CHROME} 指定"])


def _tail(log: str, n: int = 8) -> str:
    lines = [ln for ln in log.splitlines() if ln.strip() and "cv_display_link" not in ln
             and "task_policy_set" not in ln]
    return "\n".join(lines[-n:])


def _group_alive(pgid: int) -> bool:
    """进程组里还有没有进程。macOS 上组里只剩僵尸进程时 killpg 报 EPERM，也算“还在”（等它被收走）。"""
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _end_group(proc: subprocess.Popen) -> None:
    """结束我们自己起的 Chrome：先给主进程（我们的子进程）发信号并收走，再给它的进程组补发（只动这一个组，
    按进程组号即主进程 PID；组里只剩僵尸时 macOS 报 EPERM，忽略）。不用 pkill/killall。"""
    pgid = proc.pid
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if proc.poll() is None:
            try:
                proc.send_signal(sig)
            except ProcessLookupError:
                pass
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            proc.poll()
            if proc.returncode is not None and not _group_alive(pgid):
                return
            time.sleep(0.05)


def _run_chrome_win(exe: Path, args: list[str], timeout: float) -> tuple[int, str]:
    """Windows：浏览器装进 Job Object；超时结束整个作业（兜底 taskkill /T），正常退出后限时等辅助进程退场。"""
    try:
        job = _win.ChromeJob()
    except OSError:
        job = None
    proc = subprocess.Popen([str(exe), *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            creationflags=_win.CREATE_NO_WINDOW | _win.CREATE_NEW_PROCESS_GROUP)
    if job is not None and not job.assign(proc.pid):
        job.close()
        job = None
    try:
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            if job is not None:
                job.kill()
            _win.kill_tree(proc.pid)
            proc.kill()
            try:
                out, _ = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                out = b""
                if proc.stdout is not None:
                    proc.stdout.close()
            raise ExportError(f"Chrome 超过 {timeout:g} 秒没有结束，已结束它及其辅助进程（PID {proc.pid}）",
                              [_tail(out.decode("utf-8", "replace"))]) from None
        if job is not None:
            deadline = time.monotonic() + GROUP_DRAIN_SECONDS
            while job.active() > 0 and time.monotonic() < deadline:
                time.sleep(0.05)
            if job.active() > 0:
                job.kill()
        return proc.returncode, out.decode("utf-8", "replace")
    finally:
        if job is not None:
            job.close()


def run_chrome(args: list[str], *, timeout: float, chrome=None) -> tuple[int, str]:
    """起一次无头 Chrome（自己的进程组），等它自行退出。超时结束该进程组并抛 ExportError。返回 (退出码, 日志)。"""
    exe = find_chrome(chrome)
    if _win.IS_WIN:
        return _run_chrome_win(exe, args, timeout)
    proc = subprocess.Popen([str(exe), *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _end_group(proc)
        try:  # 辅助进程继承了输出管道；它们退出后管道才关，这里也限时
            out, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            out = b""
            if proc.stdout is not None:
                proc.stdout.close()
        raise ExportError(f"Chrome 超过 {timeout:g} 秒没有结束，已结束它的进程组（PID {proc.pid}）",
                          [_tail(out.decode("utf-8", "replace"))]) from None
    # 主进程退出后，等同组的辅助进程自己退出；真等不到才结束（只动本进程组）
    deadline = time.monotonic() + GROUP_DRAIN_SECONDS
    while _group_alive(proc.pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    if _group_alive(proc.pid):
        _end_group(proc)
    return proc.returncode, out.decode("utf-8", "replace")


def chrome_version(chrome=None, timeout: float = 30.0) -> str:
    if _win.IS_WIN:      # Windows 的 chrome.exe/msedge.exe --version 不往标准输出写，读 PE 文件版本
        exe = find_chrome(chrome)
        ver = _win.file_version(exe)
        if not ver:
            raise ExportError("读不出 Chrome 版本", [str(exe)])
        return ver
    code, log = run_chrome(["--version"], timeout=timeout, chrome=chrome)
    m = re.search(r"(\d+\.\d+\.\d+\.\d+)", log)
    if code != 0 or not m:
        raise ExportError("读不出 Chrome 版本", [_tail(log)])
    return m.group(1)


# ---------------------------------------------------------------------------
# 产物校验
# ---------------------------------------------------------------------------

_MEDIABOX = re.compile(rb"/MediaBox\s*\[\s*(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s*\]")
_PAGE_OBJ = re.compile(rb"/Type\s*/Page(?![A-Za-z])")


def pdf_pages(data: bytes | str | os.PathLike) -> list[tuple[float, float]]:
    """PDF 各页尺寸（pt）。只认 Chrome（Skia）写法：每页对象自带 MediaBox、不用对象流。"""
    if not isinstance(data, bytes):
        data = Path(data).read_bytes()
    if not data.startswith(b"%PDF-"):
        raise ExportError("不是 PDF 文件")
    boxes = [(float(m.group(3)) - float(m.group(1)), float(m.group(4)) - float(m.group(2)))
             for m in _MEDIABOX.finditer(data)]
    n = len(_PAGE_OBJ.findall(data))
    if not boxes or len(boxes) != n:
        raise ExportError(f"读不出各页尺寸（MediaBox {len(boxes)} 个、页面 {n} 个）")
    return boxes


def is_a4(w_pt: float, h_pt: float) -> bool:
    a, b = sorted((w_pt, h_pt))
    return abs(a - A4_PT[0]) <= A4_TOL_PT and abs(b - A4_PT[1]) <= A4_TOL_PT


def png_size(data: bytes | str | os.PathLike) -> tuple[int, int]:
    if not isinstance(data, bytes):
        data = Path(data).read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        raise ExportError("不是 PNG 文件")
    return struct.unpack(">II", data[16:24])


_SVG_TAG = re.compile(r"<svg\b[^>]*>", re.S)


def svg_size(svg: str) -> tuple[float, float]:
    """根 <svg> 的 width/height（px 数字），没有就取 viewBox。"""
    m = _SVG_TAG.search(svg)
    if not m:
        raise ExportError("找不到 <svg> 根元素")
    tag = m.group(0)

    def attr(name: str) -> str | None:
        a = re.search(r'\s' + name + r'\s*=\s*"([^"]*)"', tag)
        return a.group(1) if a else None

    w, h = attr("width"), attr("height")
    num = re.compile(r"^\s*([\d.]+)\s*(?:px)?\s*$")
    if w and h and num.match(w) and num.match(h):
        return float(num.match(w).group(1)), float(num.match(h).group(1))
    vb = attr("viewBox")
    if vb:
        parts = [float(x) for x in re.split(r"[\s,]+", vb.strip())]
        if len(parts) == 4 and parts[2] > 0 and parts[3] > 0:
            return parts[2], parts[3]
    raise ExportError("SVG 没有可用的 width/height 或 viewBox")


def _refuse_external(markup: str, what: str) -> None:
    bad = [f for f in scan_external(markup) if f.severity == "error"]
    if bad:
        raise ExportError(f"{what}含外链，不导出", [f.message for f in bad])


def _read(src: str | os.PathLike) -> str:
    """文字原样返回；路径（PathLike，或不含 < 和换行的短字符串）读成文字。"""
    if isinstance(src, os.PathLike):
        return Path(src).read_text(encoding="utf-8")
    if isinstance(src, str) and "<" not in src and "\n" not in src and len(src) < 4096:
        p = Path(src)
        if not p.is_file():
            raise ExportError(f"文件不存在：{src}")
        return p.read_text(encoding="utf-8")
    return str(src)


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------

def html_to_pdf(html: str | os.PathLike, out_pdf: str | os.PathLike, *, timeout: float = 90.0,
                chrome=None) -> Path:
    """HTML（文字或文件路径）→ A4 PDF。页面尺寸、方向、页眉页脚都由页面里的 @page 决定；不加 Chrome 自带的页眉页脚。"""
    text = _read(html)
    _refuse_external(text, "HTML ")
    out = Path(out_pdf)
    with tempfile.TemporaryDirectory(prefix="lv4-chrome-", ignore_cleanup_errors=True) as tmp:
        wd = Path(tmp)
        page, pdf = wd / "page.html", wd / "out.pdf"
        page.write_bytes(text.encode("utf-8"))
        args = [*OFFLINE_FLAGS, f"--user-data-dir={wd / 'profile'}", "--no-pdf-header-footer",
                "--print-to-pdf-no-header", f"--print-to-pdf={pdf}", page.as_uri()]
        code, log = run_chrome(args, timeout=timeout, chrome=chrome)
        if code != 0 or not pdf.is_file():
            raise ExportError(f"Chrome 没有打出 PDF（退出码 {code}）", [_tail(log)])
        data = pdf.read_bytes()
    sizes = pdf_pages(data)
    bad = [f"第 {i} 页 {w:.1f}×{h:.1f}pt" for i, (w, h) in enumerate(sizes, 1) if not is_a4(w, h)]
    if bad:
        raise ExportError("PDF 不是 A4", bad)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    return out


def svg_to_png(svg: str | os.PathLike, out_png: str | os.PathLike, *, scale: float = 2.0,
               timeout: float = 60.0, chrome=None) -> Path:
    """单张 SVG（文字或文件路径）→ PNG。画布按 SVG 的 width/height（向上取整），像素 = 画布 × scale。"""
    if not 0.5 <= float(scale) <= 8:
        raise ExportError(f"设备像素比 {scale} 超出 0.5~8")
    text = _read(svg)
    _refuse_external(text, "SVG ")
    w, h = svg_size(text)
    cw, ch = math.ceil(w - 1e-9), math.ceil(h - 1e-9)
    page_html = ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
                 '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">'
                 '<style>html,body{margin:0;padding:0;overflow:hidden}svg{display:block}</style></head><body>'
                 + text + "</body></html>")
    out = Path(out_png)
    with tempfile.TemporaryDirectory(prefix="lv4-chrome-", ignore_cleanup_errors=True) as tmp:
        wd = Path(tmp)
        page, png = wd / "page.html", wd / "out.png"
        page.write_bytes(page_html.encode("utf-8"))
        s = f"{float(scale):.4f}".rstrip("0").rstrip(".")
        args = [*OFFLINE_FLAGS, f"--user-data-dir={wd / 'profile'}", "--hide-scrollbars",
                f"--force-device-scale-factor={s}", f"--window-size={cw},{ch}",
                "--run-all-compositor-stages-before-draw", f"--screenshot={png}", page.as_uri()]
        code, log = run_chrome(args, timeout=timeout, chrome=chrome)
        if code != 0 or not png.is_file():
            raise ExportError(f"Chrome 没有截出 PNG（退出码 {code}）", [_tail(log)])
        data = png.read_bytes()
    pw, ph = png_size(data)
    ew, eh = round(cw * float(scale)), round(ch * float(scale))
    if abs(pw - ew) > 1 or abs(ph - eh) > 1:
        raise ExportError(f"PNG 尺寸 {pw}×{ph} 与预期 {ew}×{eh}（画布 {cw}×{ch} × {s}）不符")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    return out


def scene_to_png(scene, style, out_png: str | os.PathLike, *, scale: float = 2.0, timeout: float = 60.0,
                 chrome=None) -> Path:
    """场景 → SVG（render_svg.render）→ PNG。"""
    from .render_svg import render
    return svg_to_png(render(scene, style), out_png, scale=scale, timeout=timeout, chrome=chrome)


__all__ = ["ExportError", "find_chrome", "chrome_version", "run_chrome", "html_to_pdf", "svg_to_png", "scene_to_png",
           "pdf_pages", "png_size", "svg_size", "is_a4", "OFFLINE_FLAGS"]
