from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from poketokenbar_windows import update_install as install
from poketokenbar_windows.instance import exclusive_state_instance
from poketokenbar_windows.update_package import (
    ASSET_NAME, EXE_NAME, RELEASE_ROOT, UPDATER_NAME, ReleaseAsset,
    extract_release, release_asset, validate_release_archive, verify_archive,
)


def manifest(version: str, release: bool = True) -> str:
    return json.dumps({"version": version, "release": release, "commit": "a" * 40})


def bundle(folder: Path, version: str) -> None:
    folder.mkdir()
    (folder / "_internal").mkdir()
    (folder / "_internal" / "runtime.dll").write_bytes(version.encode())
    (folder / EXE_NAME).write_bytes(version.encode())
    (folder / UPDATER_NAME).write_bytes(b"updater")
    (folder / "build-info.json").write_text(manifest(version), encoding="utf-8")


def archive(path: Path, version: str, extras: dict | None = None) -> ReleaseAsset:
    with zipfile.ZipFile(path, "w") as package:
        for name, value in {
            EXE_NAME: version, UPDATER_NAME: "updater",
            "_internal/runtime.dll": version, "build-info.json": manifest(version),
            **(extras or {}),
        }.items():
            package.writestr(name, value)
    contents = path.read_bytes()
    return ReleaseAsset("", hashlib.sha256(contents).hexdigest(), len(contents))


class PackageTests(unittest.TestCase):
    def test_release_asset_requires_exact_name_origin_size_and_digest(self):
        accepted = {
            "name": ASSET_NAME, "state": "uploaded", "size": 20,
            "browser_download_url": f"{RELEASE_ROOT}v1.4.0/{ASSET_NAME}",
            "digest": "sha256:" + "a" * 64,
        }
        self.assertEqual(release_asset({"assets": [accepted]}, "v1.4.0").sha256, "a" * 64)
        versioned = dict(accepted, name="PokeTokenBar-Windows-v1.4.0.zip",
                         browser_download_url=f"{RELEASE_ROOT}v1.4.0/PokeTokenBar-Windows-v1.4.0.zip")
        self.assertEqual(release_asset({"assets": [versioned]}, "v1.4.0").url, versioned["browser_download_url"])
        self.assertIsNone(release_asset({"assets": [accepted, versioned]}, "v1.4.0"))
        for changes in (
            {"digest": None}, {"size": 0}, {"size": True}, {"state": "new"},
            {"browser_download_url": "https://example.com/asset.zip"},
            {"name": "unknown.zip"},
        ):
            self.assertIsNone(release_asset({"assets": [{**accepted, **changes}]}, "v1.4.0"))
        self.assertIsNone(release_asset({"assets": [accepted, accepted]}, "v1.4.0"))

    def test_archive_size_digest_and_manifest_are_verified(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "release.zip"
            asset = archive(path, "1.4.0")
            progress = []
            verify_archive(path, asset, progress.append)
            self.assertEqual(progress[-1], 100)
            validate_release_archive(path, "v1.4.0")
            self.assertEqual(set(root.iterdir()), {path})
            with self.assertRaisesRegex(ValueError, "identity"):
                validate_release_archive(path, "v1.5.0")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                verify_archive(path, ReleaseAsset("", "0" * 64, asset.size))
            with self.assertRaisesRegex(ValueError, "size"):
                verify_archive(path, ReleaseAsset("", asset.sha256, asset.size + 1))
            extract_release(path, root / "valid", "v1.4.0")
            with self.assertRaisesRegex(ValueError, "identity"):
                extract_release(path, root / "wrong-version", "v1.5.0")

    def test_existing_release_archive_with_parallel_launcher_is_accepted(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "release.zip"
            archive(path, "1.3.0", {"Probar-en-paralelo.cmd": "@echo off"})
            validate_release_archive(path, "v1.3.0")
            extract_release(path, root / "staged", "v1.3.0")
            self.assertEqual((root / "staged" / "Probar-en-paralelo.cmd").read_bytes(), b"@echo off")

    def test_rejects_traversal_absolute_paths_aliases_and_unexpected_files(self):
        for member in (
            "../escape", "/absolute", "C:/escape", "_internal/../escape",
            "_internal/evil:stream", "_internal/NUL.txt", "_internal/trailing.",
            "_internal/RUNTIME.dll", "state.json",
        ):
            with self.subTest(member=member), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                path = root / "release.zip"
                archive(path, "1.4.0", {member: "bad"})
                with self.assertRaises(ValueError):
                    validate_release_archive(path, "v1.4.0")
                with self.assertRaises(ValueError):
                    extract_release(path, root / "staged", "v1.4.0")
                self.assertFalse((root / "escape").exists())

    def test_rejects_backslash_in_raw_zip_entry(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "release.zip"
            archive(path, "1.4.0", {"_internal/evil": "bad"})
            path.write_bytes(path.read_bytes().replace(b"_internal/evil", b"_internal\\evil"))
            with self.assertRaises(ValueError):
                extract_release(path, root / "staged", "v1.4.0")


class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.install = self.root / "PokeTokenBar-Windows"
        bundle(self.install, "1.3.0")
        (self.install / "Probar-en-paralelo.cmd").write_bytes(b"@echo off")
        self.work = install.transaction_dir(self.install)
        self.work.mkdir()
        self.state = self.root / "profile"
        self.state.mkdir()
        self.original = b'{"catches": [], "egg_usage": 1234, "inventory": {"mint": 2}}'
        (self.state / "state.json").write_bytes(self.original)
        (self.state / "settings.ini").write_bytes(b"settings")
        (self.state / "usage-history.sqlite3").write_bytes(b"history")
        asset = archive(self.work / "release.zip", "1.4.0")
        # A newly prepared transaction only contains the verified archive.
        validate_release_archive(self.work / "release.zip", "v1.4.0")
        self.journal = {
            "install": str(self.install), "state": str(self.state), "cache": str(self.root / "cache"),
            "source": "1.3.0", "target": "1.4.0", "token": "token123456",
            "isolated": True, "sha256": asset.sha256, "size": asset.size, "fault": "",
        }
        install.write_journal(self.work, self.journal, "prepared")
        self.spawn = patch.object(install, "_spawn", return_value=Mock()).start()
        self.launch = patch.object(install, "_launch_application").start()
        self.notify = patch.object(install, "_notify").start()
        self.addCleanup(patch.stopall)

    def check_original(self):
        self.assertEqual((self.install / EXE_NAME).read_bytes(), b"1.3.0")
        self.assertEqual((self.install / "Probar-en-paralelo.cmd").read_bytes(), b"@echo off")
        self.assertEqual((self.state / "state.json").read_bytes(), self.original)
        self.assertEqual((self.state / "settings.ini").read_bytes(), b"settings")
        self.assertEqual((self.state / "usage-history.sqlite3").read_bytes(), b"history")

    def check_permanent_backup(self):
        backups = list((self.state / "update-backups").glob("v1.3.0-to-v1.4.0-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0] / "state.json").read_bytes(), self.original)
        self.assertEqual((backups[0] / "settings.ini").read_bytes(), b"settings")
        self.assertEqual((backups[0] / "usage-history.sqlite3").read_bytes(), b"history")
        return backups[0]

    def test_success_commits_only_after_startup_marker_and_preserves_backup(self):
        def healthy(folder, journal, *, handshake=False):
            self.assertTrue(handshake)
            self.assertEqual((folder / EXE_NAME).read_bytes(), b"1.4.0")
            self.assertTrue((self.work / "previous" / EXE_NAME).is_file())
            self.check_permanent_backup()
            (self.work / install.READY).write_text(journal["token"], encoding="utf-8")
            (self.work / install.ACTIVE).write_text(journal["token"], encoding="utf-8")
            child = Mock()
            child.poll.return_value = None
            return child

        self.launch.side_effect = healthy
        phases = []
        self.assertEqual(install.run_updater(self.work, True, progress=phases.append), 0)
        self.assertEqual(phases, [
            "update_waiting", "update_verifying", "update_extracting", "update_backup",
            "update_replacing", "update_restarting", "update_finishing",
        ])
        self.assertEqual(install.read_journal(self.work)["phase"], "committed")
        self.assertEqual((self.install / EXE_NAME).read_bytes(), b"1.4.0")
        self.assertFalse((self.install / "Probar-en-paralelo.cmd").exists())
        self.assertFalse((self.work / "previous").exists())
        self.assertEqual((self.state / "state.json").read_bytes(), self.original)
        self.check_permanent_backup()

    def test_existing_prepared_transactions_extract_a_fresh_copy(self):
        extract_release(self.work / "release.zip", self.work / "staged", "v1.4.0")
        (self.work / "staged" / EXE_NAME).write_bytes(b"unexpected staged bytes")
        def healthy(folder, journal, *, handshake=False):
            self.assertEqual((folder / EXE_NAME).read_bytes(), b"1.4.0")
            (self.work / install.READY).write_text(journal["token"], encoding="utf-8")
            (self.work / install.ACTIVE).write_text(journal["token"], encoding="utf-8")
            child = Mock()
            child.poll.return_value = None
            return child
        self.launch.side_effect = healthy
        self.assertEqual(install.run_updater(self.work, True), 0)

    def test_ui_ready_but_startup_services_fail_still_rolls_back(self):
        def partial_start(_folder, journal, *, handshake=False):
            child = Mock()
            if handshake:
                (self.work / install.READY).write_text(journal["token"], encoding="utf-8")
                child.poll.side_effect = [None, 3]
            return child

        self.launch.side_effect = partial_start
        self.assertEqual(install.run_updater(self.work, True), 1)
        self.check_original()
        self.check_permanent_backup()

    def test_failed_startup_restores_previous_binary_and_profile_bytes(self):
        def crash(_folder, _journal, *, handshake=False):
            child = Mock()
            if handshake:
                (self.state / "state.json").write_bytes(b"changed by candidate")
                (self.state / "settings.ini").write_bytes(b"changed settings")
                (self.state / "usage-history.sqlite3-wal").write_bytes(b"new WAL")
                child.poll.return_value = 3
            return child

        self.launch.side_effect = crash
        self.assertEqual(install.run_updater(self.work, True), 1)
        self.check_original()
        backup = self.check_permanent_backup()
        self.assertEqual((backup / "failed-startup-data" / "state.json").read_bytes(), b"changed by candidate")
        self.assertEqual(install.read_journal(self.work)["phase"], "rolled_back")
        self.assertFalse((self.state / "usage-history.sqlite3-wal").exists())
        self.assertEqual(install.run_updater(self.work, False), 0)

    def test_interruption_after_renaming_old_directory_is_recoverable(self):
        with patch.object(install, "_fault") as fault:
            def stop(_journal, point):
                if point == "interrupt-after-old":
                    raise KeyboardInterrupt
            fault.side_effect = stop
            with self.assertRaises(KeyboardInterrupt):
                install.run_updater(self.work, True)
        self.assertFalse(self.install.exists())
        self.assertTrue((self.work / "previous" / EXE_NAME).is_file())
        self.assertEqual(install.run_updater(self.work, False), 1)
        self.check_original()
        self.check_permanent_backup()

    def test_interruption_before_swap_does_not_depend_on_the_helper_to_reopen(self):
        self.assertFalse((self.work / UPDATER_NAME).exists())
        self.assertFalse(install.recover_on_launch(self.install))
        self.assertEqual(install.read_journal(self.work)["phase"], "rolled_back")
        self.spawn.assert_not_called()
        self.check_original()

    def test_interruption_after_previous_directory_moved_requires_recovery(self):
        install.permanent_backup(self.journal)
        install.write_journal(self.work, self.journal, "backed_up")
        self.install.rename(self.work / "previous")
        self.assertTrue(install.recover_on_launch(self.install))
        self.spawn.assert_called_once()

    def test_completed_rollback_can_reopen_while_helper_finishes_cleanup(self):
        install.write_journal(self.work, self.journal, "rolled_back")
        with exclusive_state_instance(self.work / "update"):
            self.assertFalse(install.recover_on_launch(self.install))
        self.spawn.assert_not_called()

    def test_integrity_failure_does_not_replace_installation(self):
        (self.work / "release.zip").write_bytes(b"corrupted")
        self.assertEqual(install.run_updater(self.work, True), 1)
        self.check_original()
        self.assertFalse((self.work / "previous").exists())
        self.assertFalse((self.state / "update-backups").exists())

    def test_invalid_save_stops_installation(self):
        bad_save = b"unreadable save bytes"
        (self.state / "state.json").write_bytes(bad_save)
        self.assertEqual(install.run_updater(self.work, True), 1)
        self.assertEqual((self.state / "state.json").read_bytes(), bad_save)
        self.assertEqual((self.install / EXE_NAME).read_bytes(), b"1.3.0")

    def test_backup_copies_exact_bytes_and_does_not_prune_prior_backups(self):
        first = install.permanent_backup(self.journal)
        self.journal["token"] = "different123"
        second = install.permanent_backup(self.journal)
        self.assertNotEqual(first, second)
        self.assertEqual((first / "state.json").read_bytes(), self.original)
        self.assertEqual((second / "state.json").read_bytes(), self.original)

    def test_isolated_profile_cannot_replace_a_shared_installation(self):
        with patch.object(sys, "frozen", True, create=True), patch.object(
            sys, "executable", str(self.install / EXE_NAME)
        ), patch.dict(os.environ, {
            "PTB_STATE_DIR": str(self.state), "PTB_CACHE_DIR": str(self.root / "cache"),
        }):
            self.assertFalse(install.install_supported())
            with self.assertRaisesRegex(ValueError, "dedicated"):
                install.prepare_update(self.install, "v1.4.0", ReleaseAsset("", "", 1), Mock())

    def test_direct_launch_of_qa_exe_binds_to_the_fixture_profile(self):
        (self.root / "update-test-fixture.json").write_text(
            '{"kind": "local-update-test"}', encoding="utf-8"
        )
        with patch.dict(os.environ, {"PTB_STATE_DIR": "other", "PTB_CACHE_DIR": "other"}):
            install.bind_fixture_profile(self.install)
            self.assertEqual(Path(os.environ["PTB_STATE_DIR"]), self.state)
            self.assertEqual(Path(os.environ["PTB_CACHE_DIR"]), self.root / "cache")

    @unittest.skipUnless(os.name == "nt", "Windows registry access flags")
    def test_recovery_registration_can_durably_flush_its_own_run_value(self):
        import winreg

        self.journal["isolated"] = False
        with patch.object(winreg, "CreateKeyEx") as create, patch.object(
            winreg, "SetValueEx"
        ) as set_value, patch.object(winreg, "FlushKey") as flush:
            install._recovery_registration(self.work, self.journal, True)
            self.assertEqual(create.call_args.args[3], winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE)
            self.assertTrue(set_value.call_args.args[1].startswith("PokeTokenBar Update Recovery "))
            self.assertIn("--recover", set_value.call_args.args[4])
            flush.assert_called_once_with(create.return_value.__enter__.return_value)


if __name__ == "__main__":
    unittest.main()
