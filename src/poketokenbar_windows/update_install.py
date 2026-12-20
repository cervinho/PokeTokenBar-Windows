"""Independent updater and durable recovery for the self-contained Windows bundle.

The updater is copied beside the installation before the application exits.
Only the updater changes the installation directory. The old directory stays
intact until the new application's event loop acknowledges startup.
"""
from __future__ import annotations

import ctypes
import filecmp
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path
from typing import Callable
from uuid import uuid4

from .backups import atomic_write
from .instance import InstanceAlreadyRunning, exclusive_state_instance
from .update_package import (
    EXE_NAME, UPDATER_NAME, ReleaseAsset, download_archive, extract_release,
    validate_install, validate_release_archive, verify_archive,
)
from .windows import RUN_KEY, cache_dir, hidden_subprocess_kwargs, is_isolated_profile, state_dir


JOURNAL = "transaction.json"
READY = "ready"
ACTIVE = "active"
ABORT = "abort"
DONE_PHASES = {"committed", "rolled_back"}
STARTUP_TIMEOUT = 90
EXIT_TIMEOUT = 90


def transaction_dir(install: Path) -> Path:
    return install.parent / f".{install.name}.ptb-update"


def read_journal(work: Path) -> dict:
    return json.loads((work / JOURNAL).read_text(encoding="utf-8"))


def write_journal(work: Path, journal: dict, phase: str) -> None:
    data = dict(journal, phase=phase)
    for attempt in range(20):
        try:
            atomic_write(work / JOURNAL, json.dumps(data, indent=2))
            journal["phase"] = phase
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.1)


def _is_inside(path: Path, root: Path) -> bool:
    return path.resolve().is_relative_to(root.resolve())


def _fixture_marker(install: Path) -> dict | None:
    marker = install.parent / "update-test-fixture.json"
    if install.name != "PokeTokenBar-Windows" or not marker.is_file():
        return None
    config = json.loads(marker.read_text(encoding="utf-8"))
    return config if isinstance(config, dict) and config.get("kind") == "local-update-test" else None


def bind_fixture_profile(install: Path) -> None:
    """Even a direct double-click of the QA EXE must use the dedicated save and cache."""
    root = install.parent
    sentinel = root / ".ptb-isolated-profile"
    if install.name == "PokeTokenBar-Windows" and (sentinel.is_file() or _fixture_marker(install) is not None):
        for key, name in (("PTB_STATE_DIR", "profile"), ("PTB_CACHE_DIR", "cache")):
            path = root / name
            if path.resolve() != path or path.is_symlink():
                raise ValueError("The isolated test profile must not link to another directory")
            os.environ[key] = str(path)


def _fixture_config(install: Path) -> dict | None:
    """Local assets and fault injection are restricted to the dedicated QA layout."""
    root = install.parent
    if (not is_isolated_profile() or not os.environ.get("PTB_CACHE_DIR")
            or state_dir().resolve() != (root / "profile").resolve()
            or cache_dir().resolve() != (root / "cache").resolve()):
        return None
    return _fixture_marker(install)


def install_supported() -> bool:
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return False
    try:
        install = Path(sys.executable).resolve().parent
        validate_install(install)
        if is_isolated_profile() and _fixture_config(install) is None:
            return False  # an ordinary parallel profile may share the real installation
        return not any(
            _is_inside(path, parent)
            for path in (state_dir(), cache_dir()) for parent in (install, transaction_dir(install))
        )
    except (OSError, ValueError, TypeError):
        return False


def fixture_release() -> tuple[str, ReleaseAsset] | None:
    if not install_supported():
        return None
    config = _fixture_config(Path(sys.executable).resolve().parent)
    if config is None:
        return None
    return config["tag"], ReleaseAsset("fixture", config["sha256"], config["size"])


def prepare_update(install: Path, tag: str, asset: ReleaseAsset, progress, *, language: str = "en") -> Path:
    """Download and verify while the original application is still running."""
    install = install.resolve()
    manifest = validate_install(install)
    if is_isolated_profile() and (_fixture_config(install) is None or asset.url != "fixture"):
        raise ValueError("Isolated updates require the dedicated local update test installation")
    work = transaction_dir(install)
    if any(_is_inside(path, root) for path in (state_dir(), cache_dir()) for root in (install, work)):
        raise ValueError("The save and cache must be outside the installation and updater directories")
    work.mkdir(exist_ok=True)
    if work.is_symlink() or getattr(work.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400:
        raise ValueError("Update directory is a link or reparse point")
    with exclusive_state_instance(work / "update"):
        if (work / JOURNAL).exists() and read_journal(work)["phase"] not in DONE_PHASES:
            raise ValueError("An interrupted update must be recovered first")
        if not (work / JOURNAL).exists() and (work / "previous").exists():
            raise ValueError("An unrecognized previous installation must be recovered first")
        # A previous committed/rolled-back transaction may still have its log and
        # helper executable. Only remove the known, disposable transaction files.
        for name in ("staged", "previous", "failed"):
            path = work / name
            if path.exists():
                shutil.rmtree(path)
        for name in (JOURNAL, READY, ACTIVE, ABORT, "release.zip", UPDATER_NAME, "error.txt", "startup-error.txt"):
            (work / name).unlink(missing_ok=True)
        if shutil.disk_usage(work).free < asset.size:
            raise ValueError("Insufficient space to download the update")
        archive = work / "release.zip"
        fixture = _fixture_config(install)
        if asset.url == "fixture" and fixture is not None:
            with (install.parent / "fixture.zip").open("rb") as source, archive.open("xb") as target:
                received = 0
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    target.write(chunk)
                    received += len(chunk)
                    progress("downloading", min(99, received * 100 // max(1, asset.size)))
            progress("downloading", 100)
            progress("verifying", 0)
            verify_archive(archive, asset, lambda value: progress("verifying", value))
        else:
            download_archive(
                asset, archive, lambda value: progress("downloading", value),
                verify_progress=lambda value: progress("verifying", value),
            )
        validate_release_archive(archive, tag)
        shutil.copy2(install / UPDATER_NAME, work / UPDATER_NAME)
        journal = {
            "install": str(install), "state": str(state_dir().resolve()),
            "cache": str(cache_dir().resolve()), "isolated": is_isolated_profile(),
            "source": manifest["version"], "target": tag.removeprefix("v"),
            "source_commit": manifest.get("commit"), "source_release": manifest.get("release"),
            "language": language if language in {"en", "es", "gl"} else "en",
            "token": uuid4().hex, "sha256": asset.sha256, "size": asset.size,
            "fault": fixture.get("fault", "") if fixture is not None and asset.url == "fixture" else "",
        }
        write_journal(work, journal, "prepared")
    return work


def _child_environment(journal: dict) -> dict:
    env = os.environ.copy()
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    env.pop("PTB_STATE_DIR", None)
    env.pop("PTB_CACHE_DIR", None)
    if journal["isolated"]:
        env["PTB_STATE_DIR"] = journal["state"]
    # Preserve an explicitly chosen cache, regardless of the save configuration.
    env["PTB_CACHE_DIR"] = journal["cache"]
    return env


def _spawn(command: list[str], cwd: Path, env: dict | None = None) -> subprocess.Popen:
    child_env = dict(env if env is not None else os.environ)
    child_env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return subprocess.Popen(command, cwd=str(cwd), env=child_env, **hidden_subprocess_kwargs())


def launch_updater(work: Path) -> None:
    _spawn([str(work / UPDATER_NAME), "--apply", str(os.getpid())], work)


def recover_on_launch(install: Path) -> bool:
    work = transaction_dir(install)
    if not (work / JOURNAL).is_file():
        return False
    if read_journal(work)["phase"] in DONE_PHASES:
        return False
    try:
        with exclusive_state_instance(work / "update"):
            journal = read_journal(work)
            if journal["phase"] in DONE_PHASES:
                return False
            # A stopped download/helper before the first rename cannot require a
            # functioning helper to open the untouched old application again.
            if journal["phase"] in {"prepared", "backed_up"} and not (work / "previous").exists():
                manifest = json.loads((install / "build-info.json").read_text(encoding="utf-8-sig"))
                if (
                    manifest.get("version") == journal["source"]
                    and manifest.get("commit") == journal.get("source_commit", manifest.get("commit"))
                    and manifest.get("release") == journal.get("source_release", manifest.get("release"))
                ):
                    was_backed_up = journal["phase"] == "backed_up"
                    journal["reopened"] = True
                    write_journal(work, journal, "rolled_back")
                    if was_backed_up:
                        try:
                            _recovery_registration(work, journal, False)
                        except OSError:
                            pass  # the old application can start even if registry cleanup must be retried
                    return False
    except InstanceAlreadyRunning:
        return True  # the independent updater is already handling the transaction
    _spawn([str(work / UPDATER_NAME), "--recover", str(os.getpid())], work)
    return True


def _wait_for_process(pid: int, timeout: int = EXIT_TIMEOUT) -> None:
    if os.name != "nt" or pid <= 0:
        return
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        if ctypes.get_last_error() == 87:  # process has already exited
            return
        raise OSError("Could not wait for the application's process")
    try:
        if kernel.WaitForSingleObject(handle, timeout * 1000 if timeout else 0xFFFFFFFF) != 0:
            raise TimeoutError("Application did not close in time")
    finally:
        kernel.CloseHandle(handle)


def _recovery_registration(work: Path, journal: dict, enabled: bool) -> None:
    if journal["isolated"] or os.name != "nt":
        return
    import winreg

    identity = hashlib.sha256(journal["install"].casefold().encode()).hexdigest()[:12]
    name = f"PokeTokenBar Update Recovery {identity}"
    command = subprocess.list2cmdline([str(work / UPDATER_NAME), "--recover"])
    access = winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, access) as key:
        if enabled:
            if len(command) > 260:
                raise ValueError("Installation path is too long for Windows update recovery")
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, command)
            winreg.FlushKey(key)
        else:
            try:
                winreg.DeleteValue(key, name)
            except FileNotFoundError:
                pass


def _copy_durable(source: Path, target: Path) -> None:
    with source.open("rb") as reader, target.open("xb") as writer:
        shutil.copyfileobj(reader, writer, 1024 * 1024)
        writer.flush()
        os.fsync(writer.fileno())
    with source.open("rb") as reader, target.open("rb") as writer:
        while True:
            left = reader.read(1024 * 1024)
            right = writer.read(1024 * 1024)
            if left != right:
                raise OSError(f"Backup verification failed: {source.name}")
            if not left:
                break


def permanent_backup(journal: dict) -> Path:
    """Copy the exact saved bytes and local history after every writer has exited."""
    state = Path(journal["state"])
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%SZ")
    root = state / "update-backups"
    root.mkdir(exist_ok=True)
    backup = root / f"v{journal['source']}-to-v{journal['target']}-{stamp}-{journal['token'][:8]}"
    pending = backup.with_name(f".{backup.name}.partial")
    pending.mkdir()
    save = state / "state.json"
    if not save.is_file():
        raise ValueError("No saved game was found; start the application and refresh before updating")
    raw = json.loads(save.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("catches"), list) or "egg_usage" not in raw:
        raise ValueError("The existing save could not be validated")
    for path in state.iterdir():
        if path.is_file() and not path.name.startswith(".") and not path.name.startswith("state-backup-"):
            _copy_durable(path, pending / path.name)
    if not journal["isolated"] and os.name == "nt":
        # QSettings uses this HKCU key in the normal Windows profile.
        import winreg

        key = r"Software\PokeTokenBar\PokeTokenBar-Windows"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key):
                pass
        except FileNotFoundError:
            pass
        else:
            subprocess.run(
                ["reg.exe", "export", f"HKCU\\{key}", str(pending / "settings.reg"), "/y"],
                check=True, timeout=30, **hidden_subprocess_kwargs(),
            )
    atomic_write(pending / "backup-info.json", json.dumps({
        "source": journal["source"], "target": journal["target"], "created_utc": stamp,
    }, indent=2))
    pending.rename(backup)
    return backup


def _rename_with_retry(source: Path, target: Path) -> None:
    for attempt in range(30):
        try:
            source.rename(target)
            return
        except OSError:
            if attempt == 29:
                raise
            time.sleep(0.5)


def _launch_application(install: Path, journal: dict, *, handshake: bool = False):
    command = [str(install / EXE_NAME)]
    if handshake:
        command.extend(["--update-handshake", journal["token"]])
    return _spawn(command, install.parent, _child_environment(journal))


@contextmanager
def _wait_for_save_lock(state: Path):
    """Acquire the profile only after the candidate has honored an abort."""
    for attempt in range(STARTUP_TIMEOUT * 2):
        entered = False
        try:
            with exclusive_state_instance(state / "state.json"):
                entered = True
                yield
                return
        except InstanceAlreadyRunning:
            if entered or attempt == STARTUP_TIMEOUT * 2 - 1:
                raise
            time.sleep(0.5)


def _restore_backup(journal: dict) -> None:
    """Keep the original profile readable even if a candidate changed its startup data."""
    backup = Path(journal["backup"])
    state = Path(journal["state"])
    if not (backup / "backup-info.json").is_file() or backup.parent != state / "update-backups":
        raise ValueError("The permanent update backup is missing")
    preserved = backup / "failed-startup-data"
    preserved.mkdir(exist_ok=True)
    for path in backup.iterdir():
        if not path.is_file() or path.name in {"backup-info.json", "settings.reg"}:
            continue
        destination = state / path.name
        if destination.exists() and filecmp.cmp(path, destination, shallow=False):
            continue
        if destination.exists() and not (preserved / path.name).exists():
            _copy_durable(destination, preserved / path.name)
        temporary = state / f".restore-{uuid4().hex}.tmp"
        try:
            _copy_durable(path, temporary)
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
    for name in ("usage-history.sqlite3-wal", "usage-history.sqlite3-shm", "usage-history.sqlite3-journal"):
        path = state / name
        if path.exists() and not (backup / name).exists():
            path.replace(preserved / name)
    if not journal["isolated"] and (backup / "settings.reg").is_file():
        subprocess.run(["reg.exe", "import", str(backup / "settings.reg")],
                       check=True, timeout=30, **hidden_subprocess_kwargs())


def _rollback(work: Path, journal: dict) -> None:
    install = Path(journal["install"])
    previous = work / "previous"
    atomic_write(work / ABORT, journal["token"])
    with _wait_for_save_lock(Path(journal["state"])):
        if journal["phase"] in {"installed", "starting", "restoring"} or previous.exists():
            write_journal(work, journal, "restoring")
            _restore_backup(journal)
        if previous.exists():
            if install.exists():
                _rename_with_retry(install, work / "failed")
            _rename_with_retry(previous, install)
        validate_install(install, journal["source"])
        write_journal(work, journal, "rolled_back")


def _reopen_previous(work: Path, journal: dict) -> None:
    if journal.get("reopened"):
        return
    _launch_application(Path(journal["install"]), journal)
    journal["reopened"] = True
    write_journal(work, journal, "rolled_back")


def _fault(journal: dict, point: str) -> None:
    if journal["isolated"] and journal.get("fault") == point:
        if point.startswith("interrupt"):
            os._exit(79)  # simulate a stopped updater with its durable journal intact
        raise RuntimeError(f"Test fixture: {point}")


def execute_update(work: Path, journal: dict, progress: Callable[[str], None]) -> None:
    install = Path(journal["install"])
    state = Path(journal["state"])
    previous = work / "previous"
    if transaction_dir(install) != work or install.resolve() != install:
        raise ValueError("Update journal does not match the installation")
    validate_install(install, journal["source"])
    progress("update_verifying")
    verify_archive(work / "release.zip", ReleaseAsset("", journal["sha256"], journal["size"]))
    # Extract once from independently verified bytes. A legacy prepared update
    # may already contain a staging directory; never trust those staged files.
    if (work / "staged").exists():
        shutil.rmtree(work / "staged")
    progress("update_extracting")
    extract_release(work / "release.zip", work / "staged", journal["target"])
    with exclusive_state_instance(state / "state.json"):
        progress("update_backup")
        backup = permanent_backup(journal)
        journal["backup"] = str(backup)
        write_journal(work, journal, "backed_up")
        _recovery_registration(work, journal, True)
        # A second independent process observes this updater. Windows login
        # recovery remains available if both processes are stopped (e.g. power loss).
        if os.name == "nt":
            _spawn([str(work / UPDATER_NAME), "--watch", str(os.getpid())], work)
        progress("update_replacing")
        _fault(journal, "fail-before-swap")
        _rename_with_retry(install, previous)
        _fault(journal, "interrupt-after-old")
        _rename_with_retry(work / "staged", install)
        write_journal(work, journal, "installed")
        _fault(journal, "interrupt-after-new")
    progress("update_restarting")
    child = _launch_application(install, journal, handshake=True)
    try:
        for _ in range(STARTUP_TIMEOUT * 4):
            if child.poll() is not None:
                details = work / "startup-error.txt"
                error = details.read_text(encoding="utf-8") if details.is_file() else ""
                raise RuntimeError(f"The new application exited before confirming startup. {error}".strip())
            if journal["phase"] == "installed":
                if (work / READY).is_file() and (work / READY).read_text(encoding="utf-8") == journal["token"]:
                    write_journal(work, journal, "starting")
            elif (work / ACTIVE).is_file() and (work / ACTIVE).read_text(encoding="utf-8") == journal["token"]:
                _fault(journal, "interrupt-before-confirm")
                write_journal(work, journal, "committed")
                return
            time.sleep(0.25)
        raise TimeoutError("The new application did not confirm startup")
    finally:
        if journal["phase"] != "committed":
            atomic_write(work / ABORT, journal["token"])
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.terminate()
                child.wait(timeout=10)


def _notify(message: str, *, isolated: bool = False) -> None:
    if os.name == "nt" and not (isolated and os.environ.get("QT_QPA_PLATFORM") == "offscreen"):
        ctypes.windll.user32.MessageBoxW(None, message, "PokeTokenBar Update", 0x30)


def _recovery_message(journal: dict, error: Exception, work: Path, *, restored: bool) -> str:
    messages = {
        "en": ("The previous version was restored.",
               "Update recovery needs attention. Your backup and previous files are retained.",
               "Details", "Run the updater with --recover from"),
        "es": ("Se ha restaurado la versión anterior.",
               "La recuperación necesita atención. Se conservan la copia y los archivos anteriores.",
               "Detalles", "Ejecuta el actualizador con --recover desde"),
        "gl": ("Restaurouse a versión anterior.",
               "A recuperación precisa atención. Consérvanse a copia e os ficheiros anteriores.",
               "Detalles", "Executa o actualizador con --recover desde"),
    }
    success, failure, details, recovery = messages.get(journal.get("language"), messages["en"])
    return f"{success if restored else failure}\n\n{error}\n\n{details if restored else recovery}: {work}"


def _cleanup(work: Path, journal: dict) -> None:
    # The registration may remain if cleanup is interrupted, so committed recovery
    # is also idempotent and can finish deleting only these known temporary files.
    expected = journal["target"] if journal["phase"] == "committed" else journal["source"]
    validate_install(Path(journal["install"]), expected)
    for name in ("previous", "staged", "failed"):
        path = work / name
        if path.exists():
            shutil.rmtree(path)
    (work / "release.zip").unlink(missing_ok=True)
    _recovery_registration(work, journal, False)


def run_updater(
    work: Path, apply: bool, parent_pid: int = 0,
    progress: Callable[[str], None] = lambda _phase: None,
) -> int:
    """Run outside the application. An interrupted attempt always rolls back."""
    journal = {}
    try:
        with exclusive_state_instance(work / "update"):
            journal = read_journal(work)
            install = Path(journal["install"])
            if transaction_dir(install) != work or install.resolve() != install:
                raise ValueError("Update journal does not match the installation")
            if journal["phase"] in DONE_PHASES:
                if journal["phase"] == "rolled_back":
                    _reopen_previous(work, journal)
                _cleanup(work, journal)
                return 0
            progress("update_waiting")
            _wait_for_process(parent_pid)
            try:
                if apply and journal["phase"] == "prepared":
                    execute_update(work, journal, progress)
                else:
                    raise RuntimeError("An interrupted update was detected")
            except Exception as exc:
                atomic_write(work / "error.txt", str(exc))
                progress("update_recovering")
                _rollback(work, journal)
                _reopen_previous(work, journal)
                _cleanup(work, journal)
                _notify(_recovery_message(journal, exc, work, restored=True), isolated=journal["isolated"])
                return 1
            progress("update_finishing")
            _cleanup(work, journal)
            return 0
    except InstanceAlreadyRunning:
        return 0
    except Exception as exc:
        atomic_write(work / "error.txt", str(exc))
        _notify(_recovery_message(journal, exc, work, restored=False), isolated=journal.get("isolated", False))
        return 2


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--recover", action="store_true")
    mode.add_argument("--watch", action="store_true")
    parser.add_argument("parent_pid", type=int, nargs="?", default=0)
    arguments = parser.parse_args()
    work = Path(sys.executable).resolve().parent
    if arguments.watch:
        _wait_for_process(arguments.parent_pid, timeout=0)
    try:
        journal = read_journal(work)
    except (OSError, ValueError):
        return run_updater(work, arguments.apply, 0 if arguments.watch else arguments.parent_pid)
    if journal.get("phase") in DONE_PHASES:
        return run_updater(work, False)
    from .update_progress import run_with_progress

    return run_with_progress(
        journal.get("language", "en"),
        lambda progress: run_updater(
            work, arguments.apply, 0 if arguments.watch else arguments.parent_pid, progress
        ),
    )
