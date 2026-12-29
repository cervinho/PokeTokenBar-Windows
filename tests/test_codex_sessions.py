import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import zstandard

from poketokenbar_windows.state import GameState, apply_usage, usage_delta
from poketokenbar_windows.usage import scan_all, scan_codex, scan_month_history
from poketokenbar_windows.usage_history import update_usage_archive


def event(when, tokens):
    payload = {"type": "token_count", "info": {"last_token_usage": {"input_tokens": tokens}}}
    return json.dumps({"timestamp": when.isoformat(), "payload": payload}).encode() + b"\n"


class CodexSessionTests(unittest.TestCase):
    def setUp(self):
        profile = tempfile.TemporaryDirectory()
        self.addCleanup(profile.cleanup)
        root = Path(profile.name) / "custom-codex"
        self.sessions = root / "sessions" / "2026" / "09"
        self.archived = root / "archived_sessions"
        self.sessions.mkdir(parents=True)
        self.archived.mkdir()
        self.archive = Path(profile.name) / "usage-history.sqlite3"
        self.now = datetime(2026, 9, 1, 15).astimezone()
        patches = ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(patch.dict(os.environ, CODEX_HOME=str(root)))
        patches.enter_context(patch("poketokenbar_windows.usage.SCANNERS", {"codex": scan_codex}))

    def test_rotation_only_credits_new_usage(self):
        first = self.sessions / "first.jsonl"
        first.write_bytes(event(self.now, 100))
        state = GameState()

        def refresh():
            snapshot, errors = scan_all(self.now, archive_path=self.archive)
            self.assertEqual(errors, {})
            total = snapshot.providers["codex"].today_tokens
            self.assertEqual(snapshot.archived_month[0][0], total)
            delta = usage_delta(state, {"codex": total}, self.now.date())
            apply_usage(state, delta, None)
            return total, delta

        self.assertEqual(refresh(), (100, 0))
        (self.sessions / "second.jsonl").write_bytes(event(self.now - timedelta(minutes=1), 50))
        self.assertEqual(refresh(), (150, 50))
        (self.archived / "first.jsonl.zst").write_bytes(zstandard.compress(first.read_bytes()))
        first.unlink()
        self.assertEqual(refresh(), (150, 0))
        (self.sessions / "third.jsonl").write_bytes(event(self.now - timedelta(minutes=2), 75))
        self.assertEqual(refresh(), (225, 75))
        self.assertEqual(refresh(), (225, 0))
        self.assertEqual(state.used_since_install, 125)
        self.assertEqual(state.egg_usage, 125)

    def test_compressed_history_across_months_preserves_manual_total(self):
        previous = self.now - timedelta(days=1)
        path = self.archived / "old.jsonl.zst"
        original = zstandard.compress(event(previous, 100))
        path.write_bytes(original)
        (self.sessions / "recent.jsonl.zst").write_bytes(zstandard.compress(event(self.now, 50)))
        history = scan_month_history(self.now, archive_path=self.archive)
        self.assertEqual(history["2026-08"][0][-1], 100)
        self.assertEqual(history["2026-09"][0][0], 50)
        update_usage_archive(self.archive, {("2026-08-31", "codex"): (130, 1.25)}, through=self.now.date())
        history = scan_month_history(self.now, archive_path=self.archive)
        self.assertEqual(history["2026-08"][0][-1], 130)
        self.assertEqual(history["2026-08"][1][-1], 1.25)
        self.assertEqual(path.read_bytes(), original)

    def test_mixed_copies_keep_only_distinct_events(self):
        shared = event(self.now, 100)
        later = event(self.now + timedelta(minutes=1), 50)
        plain = self.sessions / "same.jsonl"
        compressed = self.archived / "same.jsonl.zst"
        for plain_log, compressed_log in [(shared, shared + later), (shared + later, shared)]:
            with self.subTest(plain_size=len(plain_log)):
                plain.write_bytes(plain_log)
                compressed.write_bytes(zstandard.compress(compressed_log))
                entries = scan_codex(self.now)
                self.assertCountEqual([entry.total_tokens for entry in entries], [100, 50])

    def test_unreadable_files_do_not_hide_other_sessions(self):
        (self.sessions / "broken.jsonl.zst").write_bytes(b"invalid")
        (self.sessions / "partial.jsonl.zst").write_bytes(zstandard.compress(event(self.now, 80))[:10])
        (self.sessions / "good.jsonl.zst").write_bytes(zstandard.compress(event(self.now, 25)))
        (self.archived / "good.jsonl").write_bytes(event(self.now - timedelta(minutes=1), 50))
        snapshot, errors = scan_all(self.now, archive_path=self.archive)
        self.assertEqual(errors, {})
        self.assertEqual(snapshot.today_tokens, 75)
