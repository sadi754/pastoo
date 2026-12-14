"""The window: a native desktop window (Edge WebView2) showing the web UI.

It runs as its own process, like NetMon's: closing the window ends that
process and frees the browser engine's memory; the app keeps running in the tray.
When the native window cannot start - pythonnet/.NET missing or broken by an
antivirus - the same UI opens in the default browser instead, so the app stays usable.
"""
import logging
import os
import shutil
import sys
import threading
import webbrowser

import webview

from . import icons, paths, winutil

log = logging.getLogger(__name__)

BACKGROUND = "#0a0e14"
CAPTION_RGB = (13, 18, 27)  # matches the top bar (#0d121b)

CLR_ENV = "PYTHONNET_RUNTIME"


class WindowApi:
    """Called from the page as window.pywebview.api.<name>()."""

    def pick_folder(self, start=""):
        """Windows' folder dialog; the chosen folder or None."""
        kind = webview.FileDialog.FOLDER if hasattr(webview, "FileDialog") else webview.FOLDER_DIALOG
        chosen = webview.windows[0].create_file_dialog(kind, directory=start if os.path.isdir(start) else "")
        return chosen[0] if chosen else None


def run(url):
    winutil.set_app_id()
    try:
        webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
        # PASTOO_WINDOW_HIDDEN=1: build check - make the window without showing it
        window = webview.create_window("Pastoo", url, width=1000, height=720, min_size=(760, 540),
                                       background_color=BACKGROUND, js_api=WindowApi(),
                                       hidden=os.environ.get("PASTOO_WINDOW_HIDDEN") == "1")
        window.events.shown += _decorate
        webview.start()
    except Exception:
        log.exception("The native window could not start")
        if _retry_with_dotnet(url):         # a broken .NET Framework: the .NET runtime may work
            return
        log.warning("Opening the UI in the browser instead")
        _in_browser(url)


def _retry_with_dotnet(url):
    """pythonnet's .NET Framework loader cannot resolve its own runtime assembly on some PCs
    (an unfinished .NET Framework install, a broken profile, an antivirus). The .NET runtime
    that comes with the `dotnet` command is a different host and works there. A failed CLR load
    cannot be undone in the same process, so this one starts itself again with the other host."""
    if os.environ.get(CLR_ENV) == "coreclr" or not shutil.which("dotnet"):
        return False
    log.info("Starting the window again with the .NET runtime")
    os.environ[CLR_ENV] = "coreclr"
    command = ([sys.executable] if getattr(sys, "frozen", False) else [sys.executable, "-m", "pastoo"]) + \
              ["--window", url]
    try:
        os.execv(command[0], command)
    except OSError:
        log.exception("Could not start the window again")
    return False                            # execv did not replace us: fall through to the browser


def _in_browser(url):
    """No native window at all: the UI is a web page, so the browser does. This process stays
    alive so the app does not start another window process; the app ends it when it exits.
    The marker tells the app that "Open Pastoo" has to open a browser tab, not a window."""
    try:
        with open(paths.BROWSER_UI, "w", encoding="utf-8") as f:
            f.write(url)
    except OSError:
        log.warning("Could not leave the browser-UI marker", exc_info=True)
    webbrowser.open(url)
    threading.Event().wait()


def _decorate():
    """Dark title bar and our own icon instead of Python's."""
    small, big = winutil.small_icon_size(), winutil.big_icon_size()
    small_icon = winutil.icon_from_png(icons.png(icons.icon(small)), small)
    big_icon = winutil.icon_from_png(icons.png(icons.icon(big)), big)
    for hwnd in winutil.windows_of(os.getpid()):
        winutil.style_dark_window(hwnd, CAPTION_RGB)
        winutil.set_window_icon(hwnd, small_icon, big_icon)
