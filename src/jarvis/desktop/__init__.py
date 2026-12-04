"""JARVIS's desktop app on the PC: the hub in a window of its own, plus a tray icon.

Not a browser: a small Python program that draws the hub with WebView2, the web engine
built into Windows 11, so there's no address bar or tabs, and Windows shows "JARVIS" with
its own icon. (A compiled .exe would need code signing to get past Smart App Control;
Python itself is already trusted on this PC.)

    uv sync
    .venv\\Scripts\\pythonw.exe -m jarvis.desktop [--tray]

Closing the window hides it to the tray, so JARVIS keeps listening; "Quit" in the tray menu
exits. The hub's address and access code come from %USERPROFILE%\\.jarvis (written by
deploy/windows/install-presence.ps1). Only the hub's own address gets the microphone.

It also runs the PC agent (jarvis.pc.agent): it dials out to the hub so JARVIS can see sir's
projects, what's running and, while sir talks to it, the screen; actions need sir's yes.
"""
