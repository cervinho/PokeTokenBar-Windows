import os
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QSettings
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from poketokenbar_windows.models import UsageEntry, UsageSnapshot
from poketokenbar_windows.share_dialog import ShareDialog
from poketokenbar_windows.social import DOWNLOAD, previous_total, recap, render, words
from poketokenbar_windows.usage import scan_all
from poketokenbar_windows.usage_history import update_usage_archive


class ShareTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_week_includes_prior_month_and_excludes_future(self):
        now = datetime(2026, 4, 1, 15).astimezone()
        entries = [UsageEntry(str(n), now + timedelta(days=n), "codex", "test",
                              input_tokens=10, explicit_cost=.5) for n in (-2, -1, 0, 1)]
        with patch("poketokenbar_windows.usage.SCANNERS", {"codex": lambda start: [
            entry for entry in entries if entry.date >= start
        ]}):
            snapshot, errors = scan_all(now)
        self.assertFalse(errors)
        rows = [{"caughtAt": entry.date.isoformat()} for entry in entries]
        weekly = recap(snapshot, "week", None, rows)
        self.assertEqual(weekly["daily"], [10, 10, 10])
        self.assertEqual(weekly["total"], 30)
        self.assertEqual(weekly["cost"], 1.5)
        self.assertEqual(len(weekly["catches"]), 3)
        self.assertEqual(recap(snapshot, "month", None, rows)["daily"], [10])

    def test_comparison_requires_matching_days(self):
        start = datetime(2026, 4, 6).date()
        end = start + timedelta(days=1)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "usage.db"
            update_usage_archive(path, {("2026-03-30", "codex"): (35, .1)}, through=end)
            self.assertIsNone(previous_total(path, start, end, "week"))
            update_usage_archive(path, {("2026-03-31", "codex"): (7, .1)}, through=end)
            self.assertEqual(previous_total(path, start, end, "week"), 42)

    def test_preview_remembers_switches_and_exports_exact_pixels(self):
        with TemporaryDirectory() as tmp:
            settings = QSettings(str(Path(tmp)/"test.ini"), QSettings.IniFormat)
            model = SimpleNamespace(settings=settings, language="gl", collection=[], share_dex=[],
                                    catches=[], _snapshot=UsageSnapshot(), strings={"share": "Compartir"})
            dialog = ShareDialog(None, model, "usage", 0, None)
            self.assertFalse(dialog.flags["cost"].isChecked())
            dialog.alias.setText("Hidden trainer")
            dialog.flags["cost"].setChecked(True)
            for key in ("alias", "providers", "pokemon"):
                dialog.flags[key].setChecked(False)
            dialog.close()
            dialog.deleteLater()
            preview = ShareDialog(None, model, "usage", 0, None)
            self.assertEqual([k for k, v in preview.flags.items() if v.isChecked()], ["cost"])
            self.assertIn(DOWNLOAD, preview.message)
            self.assertNotIn("Hidden trainer", preview.message)
            expected = preview.image
            preview.alias.setText("Changed")
            preview.refresh()
            self.assertEqual(expected, preview.image)
            target = str(Path(tmp)/"export.png")
            with patch("poketokenbar_windows.share_dialog.QFileDialog.getSaveFileName", return_value=(target, "")):
                preview.save()
            self.assertEqual(QImage(target), expected)
            preview.close()
            preview.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def test_all_formats_and_unreached_stages(self):
        row = dict(name="A", number="#001", traits="Rare", date="2026", rarity="rare",
                   shiny=True, stages=[dict(owned=True, name="A"), dict(owned=False, name="Future")])
        for lang in ("gl", "es", "en"):
            t = words(lang)
            card = render("catch", t, [], [row], "")
            without_future = dict(row, stages=row["stages"][:1])
            self.assertEqual(card, render("catch", t, [], [without_future], ""))
            for kind in ("trainer", "poster"):
                self.assertEqual(render(kind, t, [], [], "").width(), 1080)
            for period in ("today", "week", "month"):
                data = recap(UsageSnapshot(), period, None, [])
                img = render("usage", t, [], [], "", period=period, data=data,
                             options=dict(providers=True, cost=True, pokemon=True))
                self.assertFalse(img.isNull())
