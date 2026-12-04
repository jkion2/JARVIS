"""Run the JARVIS desktop app (Windows). See __init__.py."""

import argparse
import ctypes
import json
import logging
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

CONFIG_DIR = Path.home() / ".jarvis"
STATE_FILE = CONFIG_DIR / "desktop.json"  # window size and position
ICON_FILE = CONFIG_DIR / "jarvis.ico"
APP_ID = "JARVIS.Hub"  # groups the taskbar button as JARVIS, not Python
ALLOWED_PERMISSIONS = ("Microphone", "Notifications")

log = logging.getLogger("jarvis.desktop")


def read_config() -> tuple[str, str]:
    try:
        url = (CONFIG_DIR / "hub-url").read_text().strip().rstrip("/")
        token = (CONFIG_DIR / "hub-token").read_text().strip()
    except FileNotFoundError:
        ctypes.windll.user32.MessageBoxW(
            None,
            "JARVIS isn't set up on this PC yet.\n\n"
            "Run deploy\\windows\\install-presence.ps1 from the JARVIS folder first.",
            "JARVIS",
            0x10,
        )
        sys.exit(1)
    return url, token


def make_icon(size: int = 256):
    """JARVIS's glowing blue circle on a transparent background, drawn rather than shipped."""
    from PIL import Image, ImageDraw, ImageFilter

    k = 4  # draw large, then shrink: smooth edges
    big = size * k
    c = big / 2
    blue = (92, 200, 255)

    def disc(r, fill=None, outline=None, width=0):
        layer = Image.new("RGBA", (big, big), (0, 0, 0, 0))
        ImageDraw.Draw(layer).ellipse(
            (c - r, c - r, c + r, c + r), fill=fill, outline=outline, width=width
        )
        return layer

    ring_r, ring_w = big * 0.40, max(k, int(big * 0.085))
    img = disc(ring_r, outline=blue + (110,), width=ring_w).filter(
        ImageFilter.GaussianBlur(big * 0.04)
    )  # glow
    img.alpha_composite(disc(ring_r, outline=blue + (255,), width=ring_w))
    img.alpha_composite(
        disc(big * 0.24, fill=blue + (120,)).filter(ImageFilter.GaussianBlur(big * 0.05))
    )
    img.alpha_composite(disc(big * 0.17, fill=blue + (255,)))
    img.alpha_composite(disc(big * 0.08, fill=(225, 246, 255, 255)))
    return img.resize((size, size), Image.LANCZOS)


def save_icon() -> None:
    """Rewritten each start, so the window and shortcuts pick up icon changes."""
    sizes = (16, 20, 24, 32, 40, 48, 64, 256)
    images = [make_icon(n) for n in sizes]  # each size drawn on its own: crisp when small
    images[-1].save(ICON_FILE, sizes=[(n, n) for n in sizes], append_images=images[:-1])


def dark_title_bar(hwnd: int) -> None:
    """Windows 11: a dark title bar in JARVIS's background colour, so the window is one piece."""
    dwm = ctypes.windll.dwmapi
    for attribute, value in ((20, 1), (35, 0x00140F0B)):  # dark mode; caption colour (0x00BBGGRR)
        v = ctypes.c_int(value)
        dwm.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(v), ctypes.sizeof(v))


def show_running_instance() -> None:
    """JARVIS is already running (maybe hidden in the tray): bring its window forward.

    Matched by title AND window class, since an Explorer window on the JARVIS folder is
    also titled "JARVIS"; pywebview's windows are WinForms ones.
    """
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    found: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def check(hwnd, _):
        title, cls = ctypes.create_unicode_buffer(64), ctypes.create_unicode_buffer(128)
        user32.GetWindowTextW(hwnd, title, 64)
        user32.GetClassNameW(hwnd, cls, 128)
        if title.value == "JARVIS" and cls.value.startswith("WindowsForms"):
            found.append(hwnd)
            return False
        return True

    user32.EnumWindows(check, 0)
    for hwnd in found:
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE: shows it if hidden, un-minimises it
        user32.SetForegroundWindow(hwnd)


def single_instance() -> bool:
    """False if JARVIS is already running (a named mutex, released when this process exits)."""
    ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\JARVIS.Hub")
    return ctypes.windll.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


class App:
    def __init__(self, url: str, token: str, start_hidden: bool) -> None:
        import webview

        self.webview = webview
        self.origin = "{0.scheme}://{0.netloc}".format(urlsplit(url))
        self.quitting = False
        self.agent = (url, token)
        state = self._load_state()
        self.window = webview.create_window(
            "JARVIS",
            f"{url}/hub/#token={token}",
            width=state.get("width", 980),
            height=state.get("height", 660),
            x=state.get("x"),
            y=state.get("y"),
            min_size=(380, 480),
            background_color="#0b0f14",
            hidden=start_hidden,
            js_api=Api(self),
        )
        self.window.events.closing += self._on_closing
        self.window.events.shown += self._on_shown
        self.tray = self._make_tray()

    # --- window -----------------------------------------------------------------------------

    def _on_shown(self) -> None:
        """Taskbar and title-bar icon. WinForms only allows this on the window's own thread."""
        try:
            from System import Action  # type: ignore[import-not-found]
            from System.Drawing import Icon  # type: ignore[import-not-found]

            form = self.window.native
            form.Invoke(Action(lambda: setattr(form, "Icon", Icon(str(ICON_FILE)))))
            dark_title_bar(int(form.Handle.ToInt64()))
        except Exception:
            log.warning("Couldn't style the window", exc_info=True)

    def _on_closing(self) -> bool:
        """The X hides JARVIS to the tray: it keeps listening. Only "Quit" really exits."""
        self._save_state()
        if self.quitting:
            return True
        self.window.hide()
        if not self._load_state().get("tray_hint_shown"):
            self.tray.notify(
                "Still here and listening, sir. Open me from the Start menu, the taskbar, or the"
                " blue circle by the clock (under ^).",
                "JARVIS",
            )
            self._update_state(tray_hint_shown=True)
        return False

    def show(self) -> None:
        self.window.show()
        self.window.restore()

    def quit(self) -> None:
        self.quitting = True
        self.tray.stop()
        self.window.destroy()

    def _load_state(self) -> dict:
        try:
            return json.loads(STATE_FILE.read_text())
        except (FileNotFoundError, ValueError):
            return {}

    def _update_state(self, **values) -> None:
        STATE_FILE.write_text(json.dumps({**self._load_state(), **values}))

    def _save_state(self) -> None:
        w = self.window
        if w.width and w.height:
            self._update_state(width=w.width, height=w.height, x=w.x, y=w.y)

    # --- tray ---------------------------------------------------------------------------------

    def _make_tray(self):
        import pystray

        menu = pystray.Menu(
            pystray.MenuItem("Open JARVIS", lambda: self.show(), default=True),
            pystray.MenuItem(
                "Mute / unmute",
                lambda: self.window.evaluate_js("window.jarvisToggleMute && jarvisToggleMute()"),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit JARVIS", lambda: self.quit()),
        )
        return pystray.Icon("JARVIS", make_icon(64), "JARVIS", menu)

    # --- microphone permission: only for the hub itself ------------------------------------------

    def allow_hub_permissions(self) -> None:
        """Answer WebView2's permission requests ourselves: no pop-ups, and only for the hub."""
        from webview.platforms import edgechromium

        original = edgechromium.EdgeChrome.on_webview_ready
        origin = self.origin

        def on_ready(chrome, sender, args):
            original(chrome, sender, args)
            from Microsoft.Web.WebView2.Core import (  # type: ignore[import-not-found]
                CoreWebView2PermissionState as State,
            )

            def on_permission(_sender, e):
                allowed = str(e.PermissionKind) in ALLOWED_PERMISSIONS and str(e.Uri).startswith(
                    origin + "/"
                )
                e.State = State.Allow if allowed else State.Deny
                log.info(
                    "Permission %s for %s: %s",
                    e.PermissionKind,
                    e.Uri,
                    "allowed" if allowed else "denied",
                )

            sender.CoreWebView2.PermissionRequested += on_permission

        edgechromium.EdgeChrome.on_webview_ready = on_ready

    def announce_launch(self) -> None:
        """Tell the hub JARVIS just opened, so it greets sir (the hub skips repeats)."""
        import urllib.request

        url, token = self.agent
        request = urllib.request.Request(
            f"{url}/hub/api/presence",
            data=b'{"event": "launch"}',
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        for _ in range(12):  # right after sign-in the network may not be up yet
            try:
                urllib.request.urlopen(request, timeout=10).close()
                return
            except OSError:
                time.sleep(5)
        log.warning("Couldn't tell the hub JARVIS opened")

    def run(self) -> None:
        self.allow_hub_permissions()
        threading.Thread(target=self.announce_launch, daemon=True, name="launch").start()
        if self.agent:  # sir's projects, the screen and actions, for the brain on the laptop
            from jarvis.pc import agent

            agent.start_in_background(*self.agent)
        threading.Thread(target=self.tray.run, daemon=True, name="tray").start()
        self.webview.start(private_mode=False, storage_path=str(CONFIG_DIR / "webview"))


class Api:
    """Called from the hub page as window.pywebview.api.*"""

    def __init__(self, app: App) -> None:
        self._app = app

    def notify(self, title: str, body: str) -> None:
        self._app.tray.notify(body[:250], title[:60])

    def show(self) -> None:
        self._app.show()


def main() -> None:
    parser = argparse.ArgumentParser(description="JARVIS desktop app")
    parser.add_argument("--tray", action="store_true", help="start hidden in the tray")
    parser.add_argument("--url", help="development: another hub, e.g. http://127.0.0.1:8799")
    parser.add_argument("--token", help="development: that hub's access code")
    args = parser.parse_args()
    CONFIG_DIR.mkdir(exist_ok=True)
    logging.basicConfig(
        filename=CONFIG_DIR / "desktop.log",
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    if not single_instance():
        show_running_instance()
        return
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    save_icon()
    url, token = (args.url.rstrip("/"), args.token) if args.url else read_config()
    App(url, token, start_hidden=args.tray).run()


if __name__ == "__main__":
    main()
