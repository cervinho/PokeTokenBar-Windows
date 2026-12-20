from __future__ import annotations

import ctypes
import os
import sys
import time
from pathlib import Path

from .instance import InstanceAlreadyRunning, exclusive_state_instance
from .backups import atomic_write
from .update_install import (
    ABORT, ACTIVE, READY, STARTUP_TIMEOUT, bind_fixture_profile, read_journal, recover_on_launch,
    transaction_dir,
)
from .windows import APP_NAME, is_isolated_profile, refresh_autostart_registration, state_dir


def _configure_windows_identity() -> None:
    if os.name != "nt":
        return
    try:
        app_id = "PokeTokenBar.Windows.Isolated" if is_isolated_profile() else "PokeTokenBar.Windows"
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except (AttributeError, OSError):
        pass


def _hide_console_window() -> None:
    if os.name != "nt":
        return
    try:
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)
    except (AttributeError, OSError):
        pass


def _background_launch_requested(argv: list[str] | None = None) -> bool:
    arguments = sys.argv if argv is None else argv
    return "--background" in arguments[1:]


def main() -> int:
    background_launch = _background_launch_requested()
    handshake = "--update-handshake" in sys.argv
    work = transaction_dir(Path(sys.executable).resolve().parent) if getattr(sys, "frozen", False) else None
    journal = None
    if work is not None:
        try:
            bind_fixture_profile(Path(sys.executable).resolve().parent)
            if handshake:
                token = sys.argv[sys.argv.index("--update-handshake") + 1]
                journal = read_journal(work)
                if journal["phase"] != "installed" or token != journal["token"]:
                    return 2
                if journal["isolated"] and journal.get("fault") == "fail-startup":
                    return 3
            elif recover_on_launch(Path(sys.executable).resolve().parent):
                return 0
        except (OSError, ValueError, KeyError, IndexError) as exc:
            if os.name == "nt":
                ctypes.windll.user32.MessageBoxW(None, str(exc), "PokeTokenBar Update", 0x30)
            return 2
    elif handshake:
        return 2
    refresh_autostart_registration()
    _configure_windows_identity()
    _hide_console_window()
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import QApplication, QMessageBox

    from PySide6.QtQuickWidgets import QQuickWidget

    from . import __version__
    from .ui import TrayController, application_icon, _migrate_legacy_settings

    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    qt_argv = [argument for argument in sys.argv if argument != "--background"]
    if handshake:
        index = qt_argv.index("--update-handshake")
        del qt_argv[index:index + 2]
    app = QApplication(qt_argv)
    icon = application_icon()
    app.setWindowIcon(icon)
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_NAME)
    app.setOrganizationName("PokeTokenBar")
    app.setQuitOnLastWindowClosed(False)

    try:
        with exclusive_state_instance(state_dir() / "state.json"):
            controller = TrayController(app, awaiting_update_confirmation=handshake)
            # Interactive launches request the window after the first real snapshot.
            # The Windows login entry keeps the application in the tray.
            if handshake:
                if (journal["target"] != __version__ or controller.store.load_error is not None
                        or controller.window.quick.status() != QQuickWidget.Status.Ready
                        or controller.window.quick.rootObject() is None):
                    return 3
                # The candidate owns the normal save but cannot refresh or accept
                # gameplay until the external updater durably commits the install.
                controller.window.setEnabled(False)
                controller.window.show()
                started = time.monotonic()
                services_started = None
                timer = QTimer(app)
                timer.setInterval(250)

                def check_confirmation() -> None:
                    nonlocal services_started
                    try:
                        phase = read_journal(work)["phase"]
                        if phase == "committed":
                            timer.stop()
                            controller.store.ensure_daily_on_open()
                            controller.update_closing = False
                            controller.window.setEnabled(True)
                            controller.tray.show()
                            controller.refresh()
                            controller.show_window()
                        elif (work / ABORT).exists():
                            app.exit(3)
                        elif time.monotonic() - started > STARTUP_TIMEOUT:
                            recover_on_launch(Path(sys.executable).resolve().parent)
                            app.exit(3)
                        elif phase == "starting":
                            if services_started is None:
                                _migrate_legacy_settings(controller.settings)
                                controller.start_services(paused=True)
                                services_started = time.monotonic()
                            elif time.monotonic() - services_started >= 1 and not (work / ACTIVE).exists():
                                atomic_write(work / ACTIVE, journal["token"])
                        elif time.monotonic() - started >= 1 and not (work / READY).exists():
                            if controller.window.quick.grabFramebuffer().isNull():
                                app.exit(3)
                            else:
                                atomic_write(work / READY, journal["token"])
                    except Exception as exc:
                        try:
                            atomic_write(work / "startup-error.txt", f"{type(exc).__name__}: {exc}")
                        except OSError:
                            pass
                        app.exit(3)

                timer.timeout.connect(check_confirmation)
                timer.start()
            elif not background_launch:
                controller.show_window()

            app._poketokenbar_controller = controller  # keep QObject graph alive
            return app.exec()
    except InstanceAlreadyRunning:
        if handshake:
            return 3
        if not background_launch:
            QMessageBox.warning(
                None,
                APP_NAME,
                "PokeTokenBar is already using this save folder. Open the existing "
                "window from the tray. To test another build, set PTB_STATE_DIR "
                "to a separate folder.",
            )
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
