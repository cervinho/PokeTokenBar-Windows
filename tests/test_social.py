import os
from datetime import date
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtGui import QHelpEvent, QImage
from PySide6.QtWidgets import QApplication, QLabel, QPushButton

from poketokenbar_windows.models import ProviderUsage, UsageEntry, UsageSnapshot
from poketokenbar_windows.share_dialog import ShareDialog, combined_copy, fill_share_package
from poketokenbar_windows.social import (
    DOWNLOAD, REGIONS, date_label, day_labels, period_label, poster_layout, previous_total,
    recap, region_ids, render, token_ticks, words,
)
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

    def test_month_uses_retained_usage_after_logs_rotate(self):
        now = datetime(2026, 4, 2, 15).astimezone()
        recent = ProviderUsage("codex", month_tokens=10, month_daily=[0, 10], month_cost=1)
        snap = UsageSnapshot({"codex": recent}, now, archived_month=([35, 10, 0], [3, 1, 0]))
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/"usage.db"
            update_usage_archive(path, {("2026-04-01", "codex"): (35, 3),
                                        ("2026-04-02", "codex"): (10, 1)}, through=now.date())
            month = recap(snap, "month", path, [])
            self.assertEqual(month["total"], 45)
            self.assertEqual(month["cost"], 4)
            self.assertEqual(month["daily"], [35, 10])
            self.assertEqual(month["providers"], [("Codex", 45)])
            newer = recap(snap, "month", path, [], ([40, 10], [4, 1]))
            self.assertEqual(newer["total"], 50)
            self.assertEqual(newer["providers"], [])
            self.assertEqual(recap(snap, "today", path, [])["total"], 0)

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
            self.assertFalse(hasattr(dialog, "delivery"))
            self.assertIn("Descargar ou actualizar: " + DOWNLOAD, dialog.message)
            self.assertIn("Ctrl+V", dialog.status.text())
            self.assertFalse(dialog.flags["cost"].isChecked())
            self.assertNotIn("alias", dialog.flags)
            self.assertEqual(dialog.alias.text(), os.environ.get("USERNAME", "")[:32])
            dialog.alias.setText("Hidden trainer")
            dialog.language.setCurrentIndex(dialog.language.findData("en"))
            self.assertEqual(model.language, "gl")
            self.assertIn("Today", dialog.message)
            mime = combined_copy(dialog.image, dialog.message)
            self.assertTrue(mime.hasImage())
            self.assertEqual(mime.text(), dialog.message)
            dialog.alias.clear()
            dialog.flags["cost"].setChecked(True)
            for key in ("providers", "pokemon"):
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
            self.assertNotEqual(expected, preview.image)
            preview.alias.clear()
            self.assertEqual(expected, preview.image)
            target = str(Path(tmp)/"export.png")
            with patch("poketokenbar_windows.share_dialog.QFileDialog.getSaveFileName", return_value=(target, "")):
                preview.save()
            self.assertEqual(QImage(target), expected)
            preview.close()
            preview.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def test_share_package_offers_photo_first_then_caption(self):
        caption = "Captura shiny ★\n" + DOWNLOAD
        package = Mock()
        file, bitmap = object(), object()
        fill_share_package(package, file, bitmap, caption)
        self.assertEqual(package.method_calls, [
            call.set_storage_items([file]), call.set_bitmap(bitmap), call.set_text(caption),
        ])
        self.assertEqual(package.properties.description, caption)

    def test_drag_supplies_one_png_and_copies_caption_only_on_drop(self):
        with TemporaryDirectory() as tmp:
            model = SimpleNamespace(settings=QSettings(str(Path(tmp)/"test.ini"), QSettings.IniFormat),
                                    language="gl", collection=[], share_dex=[], catches=[],
                                    _snapshot=UsageSnapshot(), strings={"share": "Compartir"})
            dialog = ShareDialog(None, model, "usage", 0, None)
            dialog.show()
            self.app.processEvents()
            try:
                for result in (Qt.IgnoreAction, Qt.CopyAction):
                    with patch("poketokenbar_windows.share_dialog.QDrag") as drag, \
                            patch("poketokenbar_windows.share_dialog.QApplication.clipboard") as clipboard:
                        drag.return_value.exec.return_value = result
                        preview = dialog.preview
                        point = preview.rect().center()
                        QTest.mousePress(preview, Qt.LeftButton, pos=point)
                        QTest.mouseMove(preview, point + QPoint(40, 0))
                        QTest.mouseRelease(preview, Qt.LeftButton, pos=point)
                        self.assertFalse(dialog.zoom)
                        drag.return_value.exec.assert_called_once_with(Qt.CopyAction)
                        mime = drag.return_value.setMimeData.call_args.args[0]
                        self.assertEqual(len(mime.urls()), 1)
                        path = Path(mime.urls()[0].toLocalFile())
                        if result == Qt.CopyAction:
                            self.assertEqual(QImage(str(path)), dialog.image)
                            clipboard.return_value.setText.assert_called_once_with(dialog.message)
                        else:
                            clipboard.assert_not_called()
                            self.assertFalse(path.exists())
            finally:
                dialog.close()
                dialog.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def assert_share_tooltips(self, dialog, panel):
        for name in ("send", "both"):
            button = dialog.findChild(QPushButton, name)
            pos = button.rect().center()
            self.app.sendEvent(button, QHelpEvent(QEvent.ToolTip, pos, button.mapToGlobal(pos)))
            tip = next(w for w in self.app.topLevelWidgets()
                       if w.isVisible() and w.windowType() == Qt.ToolTip)
            try:
                self.assertEqual(tip.text(), button.toolTip())
                pixels = tip.grab().toImage()
                background = pixels.pixelColor(4, 4)
                self.assertEqual(background.name(), panel)
                # Check for contrasting text away from the border.
                self.assertTrue(any(
                    abs(pixels.pixelColor(x, y).lightness() - background.lightness()) > 90
                    for y in range(5, pixels.height() - 5)
                    for x in range(5, pixels.width() - 5)
                ), name)
            finally:
                tip.close()
                QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def test_share_controls_and_tooltips_in_each_app_theme(self):
        from poketokenbar_windows.ui import theme_stylesheet

        original = self.app.styleSheet()
        self.addCleanup(self.app.setStyleSheet, original)
        with TemporaryDirectory() as tmp:
            for theme, panel in (("dark", "#18212e"), ("light", "#ffffff")):
                with self.subTest(theme=theme):
                    self.app.setStyleSheet(theme_stylesheet(theme))
                    model = SimpleNamespace(
                        settings=QSettings(str(Path(tmp)/"theme.ini"), QSettings.IniFormat),
                        language="gl", collection=[], share_dex=[], catches=[],
                        darkMode=theme == "dark", _snapshot=UsageSnapshot(), strings={"share": "Compartir"},
                    )
                    dialog = ShareDialog(None, model, "usage", 0, None)
                    try:
                        dialog.resize(840, 740)
                        dialog.show()
                        self.app.processEvents()
                        self.assert_share_tooltips(dialog, panel)
                        shot = dialog.grab()
                        ratio = shot.devicePixelRatio()
                        image = shot.toImage()
                        fields = dialog.findChildren(QLabel, "field")
                        self.assertTrue(fields)
                        for widget in [*fields, *dialog.flags.values(), dialog.findChild(QLabel, "title")]:
                            # Sample the visible part, allowing for text, icons and font scaling.
                            origin = widget.mapTo(dialog, QPoint(0, 0))
                            samples = [
                                image.pixelColor(round((origin.x()+x)*ratio), round((origin.y()+y)*ratio))
                                for x in range(2, min(180, widget.width()), 5)
                                for y in range(1, widget.height(), 3)
                            ]
                            matching = sum(pixel.name() == panel for pixel in samples)
                            self.assertGreater(matching, len(samples) // 2, widget.text())
                        self.assertAlmostEqual(dialog.preview.pixmap().devicePixelRatio(), ratio)
                    finally:
                        dialog.close()
                        dialog.deleteLater()
                        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def test_preview_centers_zoom_on_clicked_image_point(self):
        with TemporaryDirectory() as tmp:
            model = SimpleNamespace(settings=QSettings(str(Path(tmp)/"test.ini"), QSettings.IniFormat),
                                    language="gl", collection=[], share_dex=[], catches=[],
                                    _snapshot=UsageSnapshot(), strings={"share": "Compartir"})
            dialog = ShareDialog(None, model, "usage", 0, None)
            dialog.resize(740, 540)
            dialog.show()
            try:
                self.app.processEvents()
                preview = dialog.preview
                for fx, fy in ((0.5, 0.5), (0.97, 0.98), (0.03, 0.03), (0.65, 0.61)):
                    with self.subTest(x=fx, y=fy):
                        size = preview.size()
                        point = QPoint(round(fx * size.width()), round(fy * size.height()))
                        QTest.mouseClick(preview, Qt.LeftButton, pos=point)
                        self.app.processEvents()
                        self.assertTrue(dialog.zoom)
                        for bar, fraction in (
                            (dialog.area.horizontalScrollBar(), point.x() / size.width()),
                            (dialog.area.verticalScrollBar(), point.y() / size.height()),
                        ):
                            self.assertGreater(bar.maximum(), 0)
                            center = fraction * (bar.maximum() + bar.pageStep()) - bar.pageStep() / 2
                            expected = max(0, min(bar.maximum(), center))
                            self.assertAlmostEqual(bar.value(), expected, delta=1)
                        QTest.mouseClick(preview, Qt.LeftButton, pos=preview.rect().center())
                        self.app.processEvents()
                        self.assertFalse(dialog.zoom)
                        self.assertEqual(preview.size(), size)
            finally:
                dialog.close()
                dialog.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def test_week_month_and_peak_dates(self):
        start, end = date(2026, 12, 21), date(2026, 12, 26)
        self.assertEqual(period_label(start, end, "month", "gl"), "Decembro 2026")
        self.assertIn("luns 21", date_label(start, "gl"))
        self.assertEqual(period_label(start, end, "week", "gl"), "S52  ·  21/12/2026 – 26/12/2026")
        self.assertEqual(period_label(start, end, "week", "en"), "W52  ·  12/21/2026 – 12/26/2026")
        self.assertIn("S1 ", period_label(date(2025, 12, 29), date(2026, 1, 2), "week", "es"))

    def test_poster_regions_and_compact_overview(self):
        numbers = [i for name, _, _ in REGIONS for i in region_ids(name)]
        self.assertEqual(set(numbers), set(range(1, 650)) - {132})
        self.assertEqual(len(numbers), 648)
        self.assertEqual(len(region_ids("Kanto")), 150)
        for size in (0, 1, 42, 144, 648):
            rows = [dict(speciesId=i) for i in numbers[:size]]
            ids, cols, step, height = poster_layout(rows, None)
            self.assertEqual(len(ids), size)
            self.assertLess(height, 1800)
            self.assertLessEqual(514 + ((size + cols - 1) // cols) * step, height - 224)

    def test_night_follows_only_the_featured_variant_and_preserves_privacy(self):
        labels = words("gl")
        row = dict(name="A", number="#001", traits="Rare", date="2026", rarity="rare",
                   shiny=True, stages=[dict(owned=True, name="A")])
        normal = dict(row, shiny=False)
        species = dict(name="A", number="#001", speciesId=1, rarity="rare", hasShiny=True,
                       showShiny=False, representative=True)
        shiny = dict(species, showShiny=True)
        data = recap(UsageSnapshot(), "today", None, [])
        data["catches"] = [row]
        options = dict(providers=True, cost=False, pokemon=True)

        def color(image):
            return image.pixelColor(5, 1).name()

        day_color, night_color = "#6ef2cc", "#ffc866"
        for kind in ("trainer", "usage"):
            for hero, expected in ((species, day_color), (shiny, night_color)):
                with self.subTest(kind=kind, shiny=hero["showShiny"]):
                    image = render(kind, labels, [hero], [row], "", options=options, data=data)
                    self.assertEqual(color(image), expected)
        for i, expected in enumerate((night_color, day_color)):
            image = render("catch", labels, [shiny], [row, normal], "", index=i)
            self.assertEqual(color(image), expected)
        self.assertEqual(color(render("poster", labels, [shiny], [row], "")), day_color)
        options["pokemon"] = False
        hidden = render("usage", labels, [shiny], [row], "", data=data, options=options)
        plain = render("usage", labels, [], [], "", data=dict(data, catches=[]), options=options)
        self.assertEqual(hidden, plain)

    def test_recap_axes_cover_the_peak_and_both_ends_of_the_period(self):
        self.assertEqual(list(token_ticks(159_033_164)), [0, 40_000_000, 80_000_000, 120_000_000, 160_000_000])
        for peak in (0, 1, 5, 999, 1000, 2_500_001, 12_345_678_901):
            ticks = token_ticks(peak)
            self.assertGreaterEqual(ticks[-1], max(1, peak))
            self.assertLessEqual(len(ticks), 5)
        for length in range(2, 32):
            labels = sorted(day_labels(length))
            self.assertEqual((labels[0], labels[-1]), (0, length - 1))
            if length > 14:
                self.assertTrue(all(b - a >= 2 for a, b in zip(labels, labels[1:])))

    def test_cost_does_not_move_or_resize_the_recap_companion(self):
        data = recap(UsageSnapshot(), "today", None, [])
        current = dict(current=True, number="#044")
        def image(cost):
            return render("usage", words("gl"), [], [current], "", data=data,
                          options=dict(providers=False, cost=cost, pokemon=True))

        self.assertEqual(image(False).copy(750, 100, 265, 256), image(True).copy(750, 100, 265, 256))
        data["change"] = 12
        self.assertGreater(image(True).height(), image(False).height())

    def test_recaps_can_feature_current_companion_without_new_catches(self):
        labels = words("gl")
        data = recap(UsageSnapshot(), "today", None, [])
        options = dict(providers=False, cost=True, pokemon=True)
        current = dict(shiny=True, current=True, number="#001")
        image = render("usage", labels, [], [current], "", options=options, data=data)
        self.assertEqual(image.pixelColor(5, 1).name(), "#ffc866")
        stale = render("usage", labels, [], [dict(current, current=False)], "", options=options, data=data)
        self.assertEqual(stale.pixelColor(5, 1).name(), "#6ef2cc")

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
