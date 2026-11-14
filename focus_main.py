# -*- coding: utf-8 -*-
"""Spark Flow - the desktop widget (since 2.9.59).

    python focus_main.py                 # the widget
    python focus_main.py --minimized     # quietly into the tray (if signed in)

The SAME widget as main.py - same sign-in, recording, dialer, tray and update
code, imported unchanged - started as FocusWindow, which lays the one-panel
screen (focus/) over it. This is what build_all.py builds into SparkFlow.exe;
the old screen appears only as the automatic fallback when the panel cannot
start (FocusController._fail).
"""
import os
import sys

from PyQt6.QtCore import Qt, QCoreApplication

# Qt WebEngine has to be loaded before the QApplication exists, or created
# with shared GL contexts. Both, belt and braces.
QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)

import main            # noqa: E402 - the widget, unchanged
import focus_ui        # noqa: E402 - imports QtWebEngineWidgets (optional)

from PyQt6.QtGui import QFont, QIcon          # noqa: E402
from PyQt6.QtWidgets import QApplication      # noqa: E402


def run():
    lp = main.setup_logging()
    print(f">>> Spark Flow widget {main.APP_VERSION} <<<")
    if lp:
        print(f"[startup] logging to {lp}")
    if focus_ui.WEBENGINE_ERROR:
        print(f"[focus] WebEngine unavailable - classic only: {focus_ui.WEBENGINE_ERROR}")
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv)
    # The SAME single-instance key as main.py, so two copies (an old build
    # still running during an update, say) can never record one call twice.
    # Exits silently, exactly as main.main() does.
    if not main.acquire_single_instance():
        print("[startup] Spark Flow is already running - exiting this copy")
        return 0
    app.setApplicationName("Spark Flow")
    app.setOrganizationName(main.ORG)
    app.setQuitOnLastWindowClosed(False)
    icon = main.resource_path("assets/icon.png")
    if os.path.exists(icon):
        app.setWindowIcon(QIcon(icon))
    font = QFont("Plus Jakarta Sans")
    if not font.exactMatch():
        font = QFont("Segoe UI")
    font.setPointSizeF(10)
    font.setHintingPreference(QFont.HintingPreference.PreferFullHinting)
    font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    app.setFont(font)

    win = focus_ui.FocusWindow()
    if "--minimized" in sys.argv and win._token:
        pass
    else:
        win.show()
        if win.focus_active():
            win._focus.place()
    return app.exec()


def selftest(result_path):
    """Prove a build works without touching the PC it runs on.

    Throwaway settings (so nobody is signed in and no server is called), no
    widget.log, no single-instance lock - then the real FocusWindow starts,
    the page must load and connect, and the outcome is written to
    `result_path` (a --windowed build has no console to print to).
    """
    import tempfile
    from PyQt6.QtCore import QSettings, QTimer, QEventLoop
    ini = os.path.join(tempfile.mkdtemp(prefix="sf-focus-selftest-"), "widget.ini")
    main.QSettings = lambda *a, **k: QSettings(ini, QSettings.Format.IniFormat)
    app = QApplication(sys.argv)
    lines = [f"version={main.APP_VERSION}", f"webengine_error={focus_ui.WEBENGINE_ERROR}",
             f"focus_dir={focus_ui.focus_dir()}"]
    # DS1 (2.9.69): calls are sent as 16 kHz mono. A build missing audioop would quietly
    # send the full-size sound again - the 13 Nov cut calls - so the build must prove it.
    send_16k = main.downsample.available() and bool(
        main.downsample.for_stream(2, 48000).convert(b"\x01\x00\x02\x00" * 4800))
    lines.append(f"send_16k={send_16k}")
    win = focus_ui.FocusWindow(start=True)
    lines.append(f"settings_isolated={win._settings.format() == QSettings.Format.IniFormat and not win._token}")
    win.show()
    waited = 0
    while waited < 30000 and not (win._focus.ready or win._focus.failed):
        loop = QEventLoop()
        QTimer.singleShot(200, loop.quit)
        loop.exec()
        waited += 200
    drawn = {}
    if win._focus.ready:
        # The page draws a moment after it connects; ask until it has (3s at most).
        for _ in range(30):
            box = {}
            win._focus.view.page().runJavaScript("!!document.getElementById('f-email')",
                                                 lambda r: box.setdefault("r", r))
            loop = QEventLoop()
            QTimer.singleShot(100, loop.quit)
            loop.exec()
            if box.get("r") is True:
                drawn["login"] = True
                break
    # Once drawn the window must have become visible (it is held transparent
    # until then so no empty frame is ever seen).
    for _ in range(20):
        if win.windowOpacity() == 1.0:
            break
        loop = QEventLoop()
        QTimer.singleShot(100, loop.quit)
        loop.exec()
    shown = win.windowOpacity() == 1.0 and not win._veiled
    ok = bool(win._focus.ready and drawn.get("login") and win.focus_active() and shown
              and send_16k)
    lines += [f"ready={win._focus.ready}", f"failed={win._focus.failed}",
              f"sign_in_drawn={drawn.get('login')}", f"shown_after_drawn={shown}", f"width={win.width()}",
              f"waited_ms={waited}", "RESULT=" + ("OK" if ok else "FAIL")]
    with open(result_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    os._exit(0 if ok else 1)


if __name__ == "__main__":
    for arg in sys.argv[1:]:
        if arg.startswith("--selftest="):
            selftest(arg.split("=", 1)[1])
    sys.exit(run())
