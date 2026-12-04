"""JARVIS's hands on the PC: see a window's controls, click, type, press keys, scroll.

Built on Windows UI Automation (what screen readers use), so it works in any app that's
accessible, with no per-app setup: Spotify, Discord, browsers, Settings, Steam...

Guardrails (sir's rule: nothing that could alter code or sensitive info):
  * no input into code editors, terminals, password managers or registry/system consoles;
  * never type into a password field;
  * JARVIS's own window is off limits.

All UI work runs on one dedicated thread (UI Automation is COM, which wants that).
"""

import concurrent.futures
import ctypes
import logging
import re
import time
from ctypes import wintypes
from typing import Any

import psutil

log = logging.getLogger(__name__)

BLOCKED_APPS = {
    # code editors and IDEs
    "code.exe", "code - insiders.exe", "cursor.exe", "windsurf.exe", "devenv.exe",
    "pycharm64.exe", "idea64.exe", "webstorm64.exe", "rider64.exe", "clion64.exe",
    "sublime_text.exe", "notepad++.exe", "zed.exe", "atom.exe",
    # terminals and shells
    "windowsterminal.exe", "wt.exe", "cmd.exe", "powershell.exe", "pwsh.exe", "conhost.exe",
    "openconsole.exe", "wsl.exe", "bash.exe", "mintty.exe", "claude.exe",
    # system and secrets
    "regedit.exe", "mmc.exe", "keepass.exe", "keepassxc.exe", "1password.exe",
    "bitwarden.exe", "dashlane.exe", "lastpass.exe", "credentialuibroker.exe",
    "consent.exe", "lockapp.exe", "logonui.exe",
}  # fmt: skip
INTERACTIVE = {
    "ButtonControl", "EditControl", "HyperlinkControl", "ListItemControl", "MenuItemControl",
    "TabItemControl", "CheckBoxControl", "ComboBoxControl", "TreeItemControl",
    "SliderControl", "RadioButtonControl", "DataItemControl", "SplitButtonControl",
}  # fmt: skip
MAX_ELEMENTS = 150
KEY_NAMES = {
    "ctrl": "Ctrl", "control": "Ctrl", "alt": "Alt", "shift": "Shift", "win": "Win",
    "enter": "Enter", "return": "Enter", "esc": "Esc", "escape": "Esc", "tab": "Tab",
    "space": "Space", "backspace": "Back", "delete": "Delete", "del": "Delete",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right", "home": "Home",
    "end": "End", "pageup": "PageUp", "pagedown": "PageDown",
    **{f"f{n}": f"F{n}" for n in range(1, 13)},
}  # fmt: skip
UIA_IS_PASSWORD = 30019
# Where Enter or a Send button sends a message to someone. There, JARVIS presses Enter only in
# a search / jump-to box, unless sir asked it to send something (may_send).
CHAT_APPS = {
    "discord.exe", "slack.exe", "ms-teams.exe", "teams.exe", "whatsapp.exe", "telegram.exe",
    "signal.exe", "messenger.exe", "outlook.exe", "olk.exe", "thunderbird.exe",
}  # fmt: skip
SEARCH_FIELD = re.compile(r"search|find|where would you like to go|quick ?switch|jump", re.I)
# Buttons with consequences for other people, money or data, in any app: JARVIS clicks
# them only when sir asked for exactly that (may_send). "Invite <friend>" in Discord sends
# them a DM, so it counts as sending.
SEND_CONTROL = re.compile(
    r"^\s*(send|post|reply|forward|invite|share|submit|publish|delete|remove|uninstall|"
    r"buy|purchase|pay|checkout|check out|place order|order|subscribe|unsubscribe|"
    r"accept|decline|confirm|join|call|start call|video call|leave|block|report|kick|ban|"
    r"add friend|transfer|gift|sign out|log out|discard|reset|format)\b",
    re.I,
)
NO_SEND = (
    "That button would send, share, buy, delete or join something; I only press those when "
    "you ask for exactly that."
)
UIA_HEADING_LEVEL = 30173  # 80050 = not a heading, 80051.. = heading levels 1..9


class UIError(Exception):
    """Fine to tell sir (or the operating model) as is."""


_thread = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="ui")
_state: dict[str, Any] = {"elements": [], "window": None, "init": None}


def on_ui_thread(fn):
    """Run on the single UI thread, with UI Automation set up there."""

    def wrapper(**params: Any) -> Any:
        def call() -> Any:
            import uiautomation as auto

            if _state["init"] is None:
                _state["init"] = auto.UIAutomationInitializerInThread()
            return fn(**params)

        return _thread.submit(call).result(timeout=60)

    wrapper.__name__ = fn.__name__
    return wrapper


# --- windows -------------------------------------------------------------------------------------


def _exe(win: Any) -> str:
    try:
        return psutil.Process(win.ProcessId).name().lower()
    except psutil.Error:
        return "?"


def _is_jarvis(win: Any) -> bool:
    return win.Name == "JARVIS" and win.ClassName.startswith("WindowsForms")


def _windows() -> list[Any]:
    import uiautomation as auto

    out = []
    for win in auto.GetRootControl().GetChildren():
        if not win.Name or _is_jarvis(win) or win.IsOffscreen:
            continue
        rect = win.BoundingRectangle
        if rect.width() < 200 or rect.height() < 150:
            continue
        out.append(win)
    return out


def _find_window(app: str) -> Any:
    wanted = app.lower().strip().removesuffix(".exe")
    wins = _windows()
    for test in (
        lambda w: _exe(w).removesuffix(".exe") == wanted,
        lambda w: wanted in w.Name.lower(),
        lambda w: wanted in _exe(w),
    ):
        hits = [w for w in wins if test(w)]
        if hits:
            return hits[0]
    open_names = ", ".join(sorted({f"{w.Name[:40]} ({_exe(w)})" for w in wins})[:12])
    raise UIError(f"No open window for {app!r}. Open windows: {open_names}")


def _foreground() -> Any:
    import uiautomation as auto

    win = auto.ControlFromHandle(auto.GetForegroundWindow())
    if win is None or _is_jarvis(win):
        wins = _windows()
        if not wins:
            raise UIError("No windows are open.")
        win = wins[0]
    return win.GetTopLevelControl() or win


def _check_allowed(win: Any) -> None:
    exe = _exe(win)
    if exe in BLOCKED_APPS or _is_jarvis(win):
        raise UIError(
            f"I don't operate {win.Name[:40]} ({exe}): code editors, terminals and "
            "password managers are off limits."
        )
    if "password" in win.Name.lower():
        raise UIError("That window looks like it handles passwords; I'll leave it to you.")


def _activate(win: Any) -> None:
    _check_allowed(win)
    hwnd = win.NativeWindowHandle
    if ctypes.windll.user32.IsIconic(hwnd):
        ctypes.windll.user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    win.SetActive()  # also works when Windows would otherwise refuse to switch focus
    time.sleep(0.25)


# --- seeing --------------------------------------------------------------------------------------


def _collect(win: Any, headings: list[str] | None = None) -> list[Any]:
    """Visible, named controls; also the page's headings (where am I?) if asked for."""
    import uiautomation as auto

    found = []
    for ctrl, _depth in auto.WalkControl(win, maxDepth=40):
        try:  # controls can vanish mid-walk as the app redraws
            kind = ctrl.ControlTypeName
            if headings is not None and kind == "TextControl" and len(headings) < 8:
                level = ctrl.GetPropertyValue(UIA_HEADING_LEVEL)
                if level and level > 80050 and ctrl.Name:
                    headings.append(ctrl.Name.strip()[:60])
            if kind not in INTERACTIVE:
                continue
            name = (ctrl.Name or "").strip()
            if not name and kind != "EditControl":
                continue
            rect = ctrl.BoundingRectangle
            if rect.width() <= 0 or rect.height() <= 0 or ctrl.IsOffscreen:
                continue
        except Exception:
            continue
        found.append(ctrl)
        if len(found) >= 600:
            break
    return found


@on_ui_thread
def op_ui_elements(app: str = "", filter: str = "") -> dict[str, Any]:
    """The window's clickable/typeable controls, numbered for ui_click / ui_type."""
    win = _find_window(app) if app else _foreground()
    headings: list[str] = []
    found = _collect(win, headings)
    if len(found) < 15:  # Chromium apps (Spotify, Discord) build their tree on first request
        time.sleep(0.8)
        headings = []
        found = _collect(win, headings)
    if filter:
        words = filter.lower().split()
        found = [c for c in found if all(w in (c.Name or "").lower() for w in words)]
    seen: set[tuple[str, str]] = set()
    elements, lines = [], []
    for ctrl in found:
        kind = ctrl.ControlTypeName.removesuffix("Control")
        name = (ctrl.Name or "").strip().replace("\n", " ")[:80]
        key = (kind, name)
        if key in seen and kind != "Edit":
            continue
        seen.add(key)
        elements.append(ctrl)
        value = ""
        if kind == "Edit":
            try:
                value = ctrl.GetValuePattern().Value[:40]
            except Exception:
                value = ""
        lines.append(f"[{len(elements)}] {kind}: {name or '(unnamed field)'}"
                     + (f" = {value!r}" if value else ""))  # fmt: skip
        if len(elements) >= MAX_ELEMENTS:
            lines.append("... (more; use filter to narrow down)")
            break
    _state["elements"], _state["window"] = elements, win
    others = [
        f"{w.Name[:50]} ({_exe(w)})"
        for w in _windows()
        if w.NativeWindowHandle != win.NativeWindowHandle
    ]
    return {
        "window": f"{win.Name[:80]} ({_exe(win)})",
        "headings": headings,
        "allowed": _exe(win) not in BLOCKED_APPS,
        "elements": "\n".join(lines) or "(no named controls)",
        "other_windows": others[:12],
    }


def _element(element_id: int) -> Any:
    elements = _state["elements"]
    if not 1 <= element_id <= len(elements):
        raise UIError(f"No element [{element_id}]: list the window's elements again.")
    return elements[element_id - 1]


# --- doing ---------------------------------------------------------------------------------------


# Lists whose entries are things sir asks for by name. Their labels can be hidden (Discord's
# server names are tooltip text), so they're read even when off screen.
NAME_LISTS = {"servers", "your library", "direct messages", "playlists", "library"}


@on_ui_thread
def op_ui_names(app: str) -> list[str]:
    """Names in an app's lists (servers, playlists, DMs), read only: nothing is clicked."""
    import uiautomation as auto

    win = _find_window(app)
    _check_allowed(win)
    names: list[str] = []

    def walk(ctrl: Any, depth: int, inside: bool) -> None:
        if depth > 45 or len(names) >= 300:
            return
        try:
            children = ctrl.GetChildren()
        except Exception:
            return
        for child in children:
            try:
                name = (child.Name or "").strip()
                kind = child.ControlTypeName
            except Exception:
                continue
            here = inside or (kind in ("GroupControl", "ListControl", "TreeControl")
                              and name.lower() in NAME_LISTS)  # fmt: skip
            if here and name and kind in ("TextControl", "ListItemControl", "TreeItemControl",
                                           "HyperlinkControl", "DataItemControl"):  # fmt: skip
                label = name.removeprefix("Unread messages, ")
                if label not in names:
                    names.append(label)
            walk(child, depth + 1, here)

    del auto  # (imported for the COM setup in on_ui_thread)
    walk(win, 0, False)
    return names


@on_ui_thread
def op_ui_focus(app: str) -> str:
    win = _find_window(app)
    _activate(win)
    return f"{win.Name[:60]} is in front."


@on_ui_thread
def op_ui_click(
    element_id: int, double: bool = False, right: bool = False, may_send: bool = False
) -> str:
    ctrl = _element(element_id)
    win = _state["window"]
    _activate(win)
    name = (ctrl.Name or ctrl.ControlTypeName)[:60]
    if not may_send and SEND_CONTROL.search(ctrl.Name or ""):
        raise UIError(NO_SEND)
    if right:
        ctrl.RightClick(simulateMove=False, waitTime=0.3)
    elif double:
        ctrl.DoubleClick(simulateMove=False, waitTime=0.3)
    else:
        ctrl.Click(simulateMove=False, waitTime=0.3)
    return f"Clicked {name}."


def _escape(text: str) -> str:
    """uiautomation.SendKeys treats {...} as key names; send braces literally."""
    return "".join("{{}" if ch == "{" else "{}}" if ch == "}" else ch for ch in text)


def _enter_would_send(win: Any, focused: Any) -> bool:
    """In a chat app, Enter in a text box (other than a search box) sends what's typed, and
    Enter on a Send button sends. Enter on a list item, link or menu item just opens it
    (e.g. the highlighted result in Discord's ctrl+k switcher)."""
    name = (focused.Name or "") if focused is not None else ""
    if focused is not None and focused.ControlTypeName == "ButtonControl":
        return bool(SEND_CONTROL.search(name))  # in any app
    if _exe(win) not in CHAT_APPS:
        return False
    if focused is None:
        return True
    if focused.ControlTypeName in SELECTS:
        return False
    return not SEARCH_FIELD.search(name)


# Controls where Enter selects or opens rather than submitting typed text.
SELECTS = {
    "ListItemControl", "TreeItemControl", "MenuItemControl", "HyperlinkControl",
    "TabItemControl", "DataItemControl",
}  # fmt: skip


@on_ui_thread
def op_ui_type(
    text: str, element_id: int | None = None, enter: bool = False, may_send: bool = False
) -> str:
    import uiautomation as auto

    win = _state["window"] if element_id else _foreground()
    if win is None:
        raise UIError("List the window's elements first.")
    _activate(win)
    if element_id:
        ctrl = _element(element_id)
        ctrl.Click(simulateMove=False, waitTime=0.2)
    focused = auto.GetFocusedControl()
    if focused is not None and focused.GetPropertyValue(UIA_IS_PASSWORD):
        raise UIError("That's a password field; I don't type passwords.")
    if enter and not may_send and _enter_would_send(win, focused):
        raise UIError(NO_SEND + " (Typed nothing; that field isn't a search box.)")
    auto.SendKeys(_escape(text) + ("{Enter}" if enter else ""), interval=0.01, waitTime=0.3)
    return f"Typed {text[:60]!r}" + (" and pressed Enter." if enter else ".")


@on_ui_thread
def op_ui_keys(keys: str, may_send: bool = False) -> str:
    """A shortcut like 'ctrl+k', 'alt+left', 'enter', 'esc'."""
    import uiautomation as auto

    win = _foreground()
    _activate(win)
    parts = [p.strip().lower() for p in keys.replace(" ", "").split("+") if p.strip()]
    if not parts:
        raise UIError("No keys given.")
    sends = parts[-1] in ("enter", "return") and not may_send
    if sends and _enter_would_send(win, auto.GetFocusedControl()):
        raise UIError(NO_SEND)
    # uiautomation holds {Ctrl}/{Alt}/{Shift}/{Win} for the key after them: "{Ctrl}k" is Ctrl+K.
    sequence = ""
    for part in parts:
        if part in KEY_NAMES:
            sequence += "{" + KEY_NAMES[part] + "}"
        elif len(part) == 1:
            sequence += part
        else:
            raise UIError(f"Unknown key {part!r}.")
    auto.SendKeys(sequence, waitTime=0.3)
    return f"Pressed {keys}."


@on_ui_thread
def op_ui_scroll(direction: str = "down", amount: int = 5) -> str:
    import uiautomation as auto

    win = _state["window"] or _foreground()
    _activate(win)
    rect = win.BoundingRectangle
    auto.SetCursorPos(rect.xcenter(), rect.ycenter())
    wheel = auto.WheelDown if direction == "down" else auto.WheelUp
    wheel(wheelTimes=max(1, min(amount, 20)), waitTime=0.3)
    return f"Scrolled {direction}."


def _cursor_back(fn):
    """Put the mouse back where sir left it after JARVIS clicks."""

    def wrapper(**params: Any) -> Any:
        point = wintypes.POINT()
        ctypes.windll.user32.GetCursorPos(ctypes.byref(point))
        try:
            return fn(**params)
        finally:
            ctypes.windll.user32.SetCursorPos(point.x, point.y)

    wrapper.__name__ = fn.__name__
    return wrapper


OPS = {
    "ui_elements": op_ui_elements,
    "ui_names": op_ui_names,
    "ui_focus": op_ui_focus,
    "ui_click": _cursor_back(op_ui_click),
    "ui_type": _cursor_back(op_ui_type),
    "ui_keys": op_ui_keys,
    "ui_scroll": _cursor_back(op_ui_scroll),
}
