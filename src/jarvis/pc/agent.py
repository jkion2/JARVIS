"""The PC agent: runs inside the JARVIS desktop app on sir's Windows PC and answers the hub.

It dials out to the laptop's hub (wss://…/hub/api/pc), so the PC listens on nothing, and it
can only do the operations in OPS below. Read-only ops answer straight away; the actions
(open, run, stop) are only ever sent by the laptop after sir has said yes (see
jarvis.skills.builtin.pc).

Never read: anything that looks like a secret (.env files, keys, tokens, credentials).
"""

import asyncio
import base64
import contextlib
import ctypes
import fnmatch
import io
import logging
import os
import subprocess
import threading
import time
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

DOCUMENTS = Path.home() / "Documents"
MAX_FILE_CHARS = 40_000
MAX_LIST = 200
SCREENSHOT_MAX_WIDTH = 2560  # wide enough for two monitors
SECRET_PATTERNS = (
    ".env", ".env.*", "*.pem", "*.key", "*.pfx", "*.p12", "id_rsa*", "id_ed25519*",
    "*secret*", "*token*", "*credential*", "*password*", "*.kdbx",
)  # fmt: skip
SECRET_DIRS = {".git", "secrets", ".ssh", ".aws", ".gnupg"}
# Never stopped, whatever is asked: Windows itself, and JARVIS.
PROTECTED = {
    "system", "registry", "smss.exe", "csrss.exe", "wininit.exe", "winlogon.exe",
    "services.exe", "lsass.exe", "svchost.exe", "explorer.exe", "dwm.exe", "fontdrvhost.exe",
    "msedgewebview2.exe", "vmmem", "vmmemwsl", "wsl.exe", "wslservice.exe",
}  # fmt: skip
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW
NEW_CONSOLE = 0x00000010  # CREATE_NEW_CONSOLE


class AgentError(Exception):
    """A failure whose message is fine to pass on to sir."""


# --- projects ------------------------------------------------------------------------------


def _git(path: Path, *args: str) -> str:
    try:
        out = subprocess.run(
            ["git", "-C", str(path), *args],
            capture_output=True, text=True, timeout=10, creationflags=NO_WINDOW,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def find_projects(exclude: list[str], include: list[str]) -> dict[str, Path]:
    """Git repos directly inside Documents, minus the excluded, plus the ones sir added."""
    skip = {name.lower() for name in exclude}
    found: dict[str, Path] = {}
    if DOCUMENTS.is_dir():
        for child in sorted(DOCUMENTS.iterdir()):
            if child.name.lower() in skip:
                continue
            try:
                if child.is_dir() and (child / ".git").exists():
                    found[child.name] = child
            except OSError:
                continue
    for raw in include:
        path = Path(raw) if Path(raw).is_absolute() else DOCUMENTS / raw
        if path.is_dir() and path.name.lower() not in skip:
            found[path.name] = path
    return found


def _project(name: str, exclude: list[str], include: list[str]) -> Path:
    projects = find_projects(exclude, include)
    for key, path in projects.items():
        if key.lower() == name.lower():
            return path
    known = ", ".join(projects) or "none"
    raise AgentError(f"No project called {name!r}. Known projects: {known}.")


def _processes_in(path: Path, procs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    root = str(path).lower()
    return [
        p for p in procs
        if (p.get("cwd") or "").lower().startswith(root)
        or any(root in (arg or "").lower() for arg in (p.get("cmdline") or []))
    ]  # fmt: skip


def _snapshot_processes(sample_seconds: float = 0.5) -> list[dict[str, Any]]:
    """Every process with CPU % (measured over a short sample), memory and command line."""
    import psutil

    procs = list(psutil.process_iter(["pid", "name", "cmdline", "cwd", "memory_info"]))
    for p in procs:
        with contextlib.suppress(psutil.Error):
            p.cpu_percent(None)
    time.sleep(sample_seconds)
    cores = psutil.cpu_count() or 1
    out = []
    for p in procs:
        try:
            cpu = p.cpu_percent(None) / cores
        except psutil.Error:
            continue
        info = p.info
        mem = info.get("memory_info")
        out.append({
            "pid": info["pid"],
            "name": info.get("name") or "?",
            "cmdline": info.get("cmdline") or [],
            "cwd": info.get("cwd") or "",
            "cpu": round(cpu, 1),
            "ram_mb": round(mem.rss / 2**20) if mem else 0,
        })  # fmt: skip
    return out


def _gpu() -> dict[str, Any]:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5, creationflags=NO_WINDOW,
        ).stdout.strip()  # fmt: skip
        util, used, total = (int(v) for v in out.splitlines()[0].split(","))
        return {"gpu_percent": util, "vram_used_mb": used, "vram_total_mb": total}
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return {}


def _short(p: dict[str, Any]) -> dict[str, Any]:
    cmd = " ".join(p["cmdline"])[:160]
    return {"pid": p["pid"], "name": p["name"], "cpu": p["cpu"], "ram_mb": p["ram_mb"], "cmd": cmd}


def op_projects(exclude: list[str], include: list[str]) -> list[dict[str, Any]]:
    procs = _snapshot_processes()
    out = []
    for name, path in find_projects(exclude, include).items():
        mine = _processes_in(path, procs)
        dirty = _git(path, "status", "--porcelain")
        out.append({
            "name": name,
            "path": str(path),
            "branch": _git(path, "branch", "--show-current"),
            "uncommitted_files": len(dirty.splitlines()) if dirty else 0,
            "last_commit": _git(path, "log", "-1", "--format=%s (%cr)"),
            "running": [_short(p) for p in mine],
        })  # fmt: skip
    return out


def op_project(name: str, exclude: list[str], include: list[str]) -> dict[str, Any]:
    path = _project(name, exclude, include)
    readme = next(
        (path / n for n in ("README.md", "README.txt", "README") if (path / n).is_file()), None
    )
    procs = _processes_in(path, _snapshot_processes())
    return {
        "name": path.name,
        "path": str(path),
        "branch": _git(path, "branch", "--show-current"),
        "status": _git(path, "status", "--short")[:3000],
        "recent_commits": _git(path, "log", "-8", "--format=%h %s (%cr)"),
        "top_level": _listing(path, path),
        "readme_start": readme.read_text(errors="replace")[:2000] if readme else None,
        "running": [_short(p) for p in procs],
    }


def _is_secret(rel: Path) -> bool:
    if any(part.lower() in SECRET_DIRS for part in rel.parts[:-1]):
        return True
    name = rel.name.lower()
    return name in SECRET_DIRS or any(fnmatch.fnmatch(name, pat) for pat in SECRET_PATTERNS)


def _inside(root: Path, rel: str) -> Path:
    target = (root / rel).resolve()
    if not target.is_relative_to(root.resolve()):
        raise AgentError("That path is outside the project.")
    if target != root.resolve() and _is_secret(target.relative_to(root.resolve())):
        raise AgentError("That looks like a secret (keys, tokens, .env); I don't read those.")
    return target


def _listing(root: Path, folder: Path) -> list[str]:
    entries = []
    for child in sorted(folder.iterdir(), key=lambda c: (not c.is_dir(), c.name.lower())):
        if child.name in {".git", "__pycache__", "node_modules", ".venv", ".ruff_cache"}:
            continue
        entries.append(child.name + ("/" if child.is_dir() else ""))
        if len(entries) >= MAX_LIST:
            entries.append("…")
            break
    return entries


def op_list_dir(name: str, path: str, exclude: list[str], include: list[str]) -> list[str]:
    root = _project(name, exclude, include)
    folder = _inside(root, path or ".")
    if not folder.is_dir():
        raise AgentError(f"{path} isn't a folder.")
    return _listing(root, folder)


def op_read_file(name: str, path: str, exclude: list[str], include: list[str]) -> dict[str, Any]:
    root = _project(name, exclude, include)
    target = _inside(root, path)
    if not target.is_file():
        raise AgentError(f"No file {path} in {root.name}.")
    data = target.read_bytes()[: MAX_FILE_CHARS * 4]
    if b"\0" in data[:4096]:
        raise AgentError(f"{path} is a binary file.")
    text = data.decode("utf-8", errors="replace")
    return {"path": path, "truncated": len(text) > MAX_FILE_CHARS, "text": text[:MAX_FILE_CHARS]}


def op_running() -> dict[str, Any]:
    procs = [p for p in _snapshot_processes() if p["pid"] > 4]
    by_cpu = sorted(procs, key=lambda p: p["cpu"], reverse=True)[:8]
    by_ram = sorted(procs, key=lambda p: p["ram_mb"], reverse=True)[:8]
    import psutil

    vm = psutil.virtual_memory()
    return {
        "cpu_percent": psutil.cpu_percent(0.3),
        "ram_used_gb": round(vm.used / 2**30, 1),
        "ram_total_gb": round(vm.total / 2**30, 1),
        **_gpu(),
        "top_cpu": [_short(p) for p in by_cpu],
        "top_ram": [_short(p) for p in by_ram],
        "note": "vmmemWSL is JARVIS's own voice server (WSL); ollama is JARVIS's language model.",
    }


# --- the screen ----------------------------------------------------------------------------

user32 = ctypes.windll.user32 if os.name == "nt" else None


def _window_info(hwnd: int) -> tuple[str, str]:
    import psutil

    title = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, title, 512)
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    try:
        app = psutil.Process(pid.value).name()
    except psutil.Error:
        app = "?"
    return title.value, app


class ForegroundTracker:
    """Remembers the last window sir used that isn't JARVIS itself (polled once a second:
    a window handle, no pictures), so "look at this" means what sir was looking at."""

    def __init__(self, is_jarvis: Callable[[int], bool]) -> None:
        self.is_jarvis = is_jarvis
        self.hwnd = 0
        threading.Thread(target=self._poll, daemon=True, name="foreground").start()

    def _poll(self) -> None:
        while True:
            hwnd = user32.GetForegroundWindow()
            if hwnd and not self.is_jarvis(hwnd) and user32.IsWindowVisible(hwnd):
                self.hwnd = hwnd
            time.sleep(1)


def _is_jarvis_window(hwnd: int) -> bool:
    title, cls = ctypes.create_unicode_buffer(64), ctypes.create_unicode_buffer(128)
    user32.GetWindowTextW(hwnd, title, 64)
    user32.GetClassNameW(hwnd, cls, 128)
    return title.value == "JARVIS" and cls.value.startswith("WindowsForms")


_tracker: ForegroundTracker | None = None


def start_tracking() -> None:
    global _tracker
    if _tracker is None:
        _tracker = ForegroundTracker(_is_jarvis_window)


def _topmost_other_window() -> int:
    """The highest window on screen that isn't JARVIS (EnumWindows goes top to bottom)."""
    found: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def check(hwnd, _):
        title = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, title, 256)
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        if (
            user32.IsWindowVisible(hwnd)
            and not user32.IsIconic(hwnd)
            and title.value
            and title.value not in {"Program Manager", "Windows Input Experience"}
            and rect.right - rect.left > 200
            and rect.bottom - rect.top > 150
            and not _is_jarvis_window(hwnd)
        ):
            found.append(hwnd)
            return False
        return True

    user32.EnumWindows(check, 0)
    return found[0] if found else 0


def _current_window() -> int:
    """The window sir was last using, other than JARVIS itself."""
    start_tracking()
    hwnd = _tracker.hwnd if _tracker and user32.IsWindow(_tracker.hwnd) else 0
    hwnd = hwnd or _topmost_other_window()
    if not hwnd:
        raise AgentError("I can't tell which window you're in.")
    return hwnd


def op_context() -> dict[str, str]:
    title, app = _window_info(_current_window())
    return {"app": app, "title": title}


def _capture(hwnd: int):
    """The window's own pixels (PrintWindow), even if JARVIS is on top of it."""
    from PIL import Image

    user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))  # real pixels, not scaled
    if user32.IsIconic(hwnd):
        raise AgentError("That window is minimised.")
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    w, h = rect.right - rect.left, rect.bottom - rect.top
    if w <= 0 or h <= 0:
        raise AgentError("That window has no size.")
    gdi32 = ctypes.windll.gdi32
    hdc_screen = user32.GetDC(0)
    hdc = gdi32.CreateCompatibleDC(hdc_screen)
    bmp = gdi32.CreateCompatibleBitmap(hdc_screen, w, h)
    old = gdi32.SelectObject(hdc, bmp)
    try:
        user32.PrintWindow(hwnd, hdc, 2)  # PW_RENDERFULLCONTENT: works for GPU-drawn apps

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD), ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD),
            ]  # fmt: skip

        header = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
        buf = ctypes.create_string_buffer(w * h * 4)
        gdi32.GetDIBits(hdc, bmp, 0, h, buf, ctypes.byref(header), 0)
        return Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1)
    finally:
        gdi32.SelectObject(hdc, old)
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(hdc)
        user32.ReleaseDC(0, hdc_screen)


def _capture_screens():
    """Everything on every monitor, as sir sees it."""
    from PIL import ImageGrab

    user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))  # real pixels, not scaled
    return ImageGrab.grab(all_screens=True)


def op_screenshot() -> dict[str, str]:
    title, app = _window_info(_current_window())
    image = _capture_screens()
    if image.width > SCREENSHOT_MAX_WIDTH:
        image = image.resize(
            (SCREENSHOT_MAX_WIDTH, round(image.height * SCREENSHOT_MAX_WIDTH / image.width))
        )
    out = io.BytesIO()
    image.save(out, "JPEG", quality=80)
    return {"app": app, "title": title, "jpeg_b64": base64.b64encode(out.getvalue()).decode()}


# --- actions (only after sir's yes, checked on the laptop) ------------------------------------


def op_open_vscode(name: str, exclude: list[str], include: list[str]) -> str:
    path = _project(name, exclude, include)
    subprocess.Popen(["cmd", "/c", "code", str(path)], creationflags=NO_WINDOW)
    return f"Opened {path.name} in VS Code."


def op_open_folder(name: str, exclude: list[str], include: list[str]) -> str:
    path = _project(name, exclude, include)
    os.startfile(path)  # type: ignore[attr-defined]  # Windows
    return f"Opened the {path.name} folder."


def op_run(name: str, command: str, exclude: list[str], include: list[str]) -> str:
    """In a new, visible console window in the project folder, so sir sees it and can close it."""
    path = _project(name, exclude, include)
    proc = subprocess.Popen(
        ["cmd", "/k", f"title JARVIS: {path.name} && {command}"],
        cwd=path,
        creationflags=NEW_CONSOLE,
    )
    return f"Started `{command}` in {path.name} (window pid {proc.pid})."


def op_stop(pid: int) -> str:
    import psutil

    try:
        proc = psutil.Process(pid)
        name = proc.name()
    except psutil.Error as exc:
        raise AgentError(f"No process {pid}.") from exc
    me = {os.getpid(), os.getppid()}
    if pid in me or pid <= 4 or name.lower() in PROTECTED:
        raise AgentError(f"I won't stop {name} (pid {pid}): Windows or JARVIS needs it.")
    proc.terminate()
    try:
        proc.wait(5)
    except psutil.TimeoutExpired:
        proc.kill()
    return f"Stopped {name} (pid {pid})."


# --- small things: links, apps, media keys -----------------------------------------------------

LINK_SCHEMES = ("http://", "https://", "discord://", "spotify:", "steam://", "mailto:")


def op_open_url(url: str) -> str:
    """A web page in the default browser, or a discord://, spotify: or steam:// link."""
    url = url.strip()
    if not url.lower().startswith(LINK_SCHEMES):
        raise AgentError(f"I only open web, Discord, Spotify, Steam and mail links, not {url!r}.")
    os.startfile(url)  # type: ignore[attr-defined]  # Windows
    return f"Opened {url}"


_apps: tuple[float, dict[str, str]] = (0.0, {})


def _start_menu_apps() -> dict[str, str]:
    """Start menu name -> AppID (cached for 10 minutes; listing takes about a second)."""
    global _apps
    if time.monotonic() - _apps[0] < 600 and _apps[1]:
        return _apps[1]
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "Get-StartApps | ForEach-Object { $_.Name + [char]9 + $_.AppID }"],
        capture_output=True, text=True, timeout=20, creationflags=NO_WINDOW,
    ).stdout  # fmt: skip
    apps = dict(line.split("\t", 1) for line in out.splitlines() if "\t" in line)
    _apps = (time.monotonic(), apps)
    return apps


APP_NICKNAMES = {
    "vs code": "visual studio code", "vscode": "visual studio code", "code": "visual studio code",
    "explorer": "file explorer", "edge": "microsoft edge", "settings": "settings",
    "task manager": "task manager", "terminal": "terminal", "cmd": "command prompt",
}  # fmt: skip


def _best_app(name: str, apps: dict[str, str]) -> str | None:
    wanted = name.lower().strip()
    wanted = APP_NICKNAMES.get(wanted, wanted)
    names = list(apps)
    for test in (
        lambda n: n.lower() == wanted,
        lambda n: n.lower().startswith(wanted),
        lambda n: wanted in n.lower(),
        lambda n: all(word in n.lower() for word in wanted.split()),
    ):
        hits = sorted((n for n in names if test(n)), key=len)
        if hits:
            return hits[0]
    return None


def op_open_app(name: str) -> str:
    apps = _start_menu_apps()
    match = _best_app(name, apps)
    if not match:
        raise AgentError(f"No app called {name!r} in the Start menu.")
    subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{apps[match]}"], creationflags=NO_WINDOW)
    return f"Opened {match}."


MEDIA_KEYS = {
    "play_pause": 0xB3, "next": 0xB0, "previous": 0xB1,
    "mute": 0xAD, "volume_down": 0xAE, "volume_up": 0xAF,
}  # fmt: skip


def op_media(action: str, steps: int = 1) -> str:
    """Press a media key, as if on the keyboard: works with Spotify, YouTube, anything."""
    key = MEDIA_KEYS.get(action)
    if key is None:
        raise AgentError(f"Unknown media action {action!r}.")
    for _ in range(max(1, min(steps, 25)) if action.startswith("volume") else 1):
        user32.keybd_event(key, 0, 0, 0)
        user32.keybd_event(key, 0, 2, 0)  # key up
    return f"Pressed {action.replace('_', ' ')}."


OPS: dict[str, Callable[..., Any]] = {
    "projects": op_projects,
    "project": op_project,
    "list_dir": op_list_dir,
    "read_file": op_read_file,
    "running": op_running,
    "context": op_context,
    "screenshot": op_screenshot,
    "open_vscode": op_open_vscode,
    "open_folder": op_open_folder,
    "run": op_run,
    "stop": op_stop,
    "open_url": op_open_url,
    "open_app": op_open_app,
    "media": op_media,
}


def _ui_ops() -> dict[str, Callable[..., Any]]:
    from jarvis.pc import ui

    return ui.OPS


def handle(op: str, params: dict[str, Any]) -> dict[str, Any]:
    fn = OPS.get(op) or (_ui_ops().get(op) if op.startswith("ui_") and os.name == "nt" else None)
    if fn is None:
        return {"ok": False, "error": f"Unknown operation {op!r}."}
    try:
        return {"ok": True, "result": fn(**params)}
    except AgentError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:
        if type(exc).__name__ == "UIError":  # jarvis.pc.ui (imported only on Windows)
            return {"ok": False, "error": str(exc)}
        if isinstance(exc, TypeError):
            return {"ok": False, "error": f"Bad request for {op}: {exc}"}
        log.exception("PC op %s failed", op)
        return {"ok": False, "error": f"{op} failed on the PC: {type(exc).__name__}"}


# --- the connection -------------------------------------------------------------------------


async def run(hub_url: str, token: str) -> None:
    """Stay connected to the hub forever; reconnect after sleep, Wi-Fi blips or laptop restarts."""
    import aiohttp

    url = hub_url.rstrip("/") + "/hub/api/pc"
    delay = 5
    async with aiohttp.ClientSession() as session:
        while True:
            try:
                async with session.ws_connect(
                    url, headers={"Authorization": f"Bearer {token}"}, heartbeat=30
                ) as ws:
                    log.info("Connected to the hub as the PC agent")
                    delay = 5
                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            continue
                        req = msg.json()
                        asyncio.create_task(_answer(ws, req))
            except (aiohttp.ClientError, OSError, TimeoutError) as exc:
                log.debug("Hub connection: %s", exc)
            except Exception:
                log.exception("PC agent connection failed")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


async def _answer(ws, req: dict[str, Any]) -> None:
    reply = await asyncio.to_thread(handle, str(req.get("op")), dict(req.get("params") or {}))
    reply["id"] = req.get("id")
    try:
        await ws.send_json(reply)
    except Exception:
        log.debug("Couldn't send the answer to %s", req.get("op"))


def start_in_background(hub_url: str, token: str) -> threading.Thread:
    if os.name == "nt":
        start_tracking()  # from the start, so "this" means sir's window, not JARVIS
    thread = threading.Thread(
        target=lambda: asyncio.run(run(hub_url, token)), daemon=True, name="pc-agent"
    )
    thread.start()
    return thread
