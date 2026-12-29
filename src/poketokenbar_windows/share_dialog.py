"""Preview local exports and hand a snapshot to Windows Share on request."""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from PySide6.QtCore import QMimeData, QPointF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QCursor, QDrag, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from .formatting import compact_tokens, display_saved_date
from .localization import LANGUAGE_OPTIONS, localized_nature, text
from .pokemon import COLLECTIBLE_IDS
from .models import UsageSnapshot
from .social import DOWNLOAD, REGIONS, recap, region_ids, render, words


@lru_cache(maxsize=1)
def share_folder():
    # Keep files available to the target after the preview closes, until app exit.
    return TemporaryDirectory(prefix="PokeTokenBar-", ignore_cleanup_errors=True)


def temporary_png(image):
    path = Path(share_folder().name) / f"PokeTokenBar-{uuid4().hex}.png"
    if not image.save(str(path), "PNG"):
        raise ValueError("PNG encoding failed")
    return path.resolve()


def windows_file(image):
    from winrt.windows.storage import StorageFile

    return StorageFile.get_file_from_path_async(str(temporary_png(image)))


def zoom_cursor(zoomed):
    pix = QPixmap(32, 32)
    pix.fill(Qt.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.Antialiasing)
    for color, width in [("white", 5), ("#172033", 2)]:
        painter.setPen(QPen(QColor(color), width, Qt.SolidLine, Qt.RoundCap))
        painter.drawEllipse(4, 4, 16, 16)
        painter.drawLine(18, 18, 26, 26)
        painter.drawLine(9, 12, 15, 12)
        if not zoomed:
            painter.drawLine(12, 9, 12, 15)
    painter.end()
    return QCursor(pix, 12, 12)


def combined_copy(image, message):
    # The receiver chooses which representations to paste.
    mime = QMimeData()
    mime.setImageData(image)
    mime.setText(message)
    return mime


def fill_share_package(package, file, bitmap, caption):
    """Offer the photo first. The target controls presentation and message order."""
    package.properties.title = "PokeTokenBar"
    package.set_storage_items([file])
    package.set_bitmap(bitmap)
    package.properties.description = caption
    package.set_text(caption)


class Selector(QComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(self.palette().text().color(), 1.5, Qt.SolidLine, Qt.RoundCap))
        x, y = self.width() - 15, self.height() // 2
        painter.drawLine(x - 4, y - 2, x, y + 2)
        painter.drawLine(x, y + 2, x + 4, y - 2)
        painter.end()


class TitleLabel(QLabel):
    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.window().windowHandle().startSystemMove()


class PreviewImage(QLabel):
    clicked = Signal(QPointF)
    dragRequested = Signal()
    press_position = None

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.press_position = event.position()
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.press_position is not None and event.buttons() & Qt.LeftButton:
            if (event.position() - self.press_position).manhattanLength() >= QApplication.startDragDistance():
                self.press_position = None
                self.dragRequested.emit()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.press_position is not None:
            self.press_position = None
            if self.rect().contains(event.position().toPoint()):
                self.clicked.emit(event.position())
        else:
            super().mouseReleaseEvent(event)


class ShareDialog(QDialog):
    def __init__(self, parent, model, kind, index, archive):
        super().__init__(parent)
        self.settings = model.settings
        self.t = t = words(model.language)
        self.app_language = model.language
        self.api = getattr(model, "api", None)
        self.translations = {}
        self.dex = [r for r in model.share_dex if r["speciesId"] in COLLECTIBLE_IDS]
        # A Pokédex variant toggle must not override the chosen representative.
        selected = next((r for r in model.collection if r["selected"] and r["speciesId"]), None)
        if selected:
            self.dex = [
                dict(r, representative=True, sprite=selected["sprite"], showShiny=selected["shiny"])
                if r["speciesId"] == selected["speciesId"] else r for r in self.dex
            ]
        self.catches = model.catches
        self.index = index
        self.kind = kind
        self.archive = archive
        self.snapshot = model._snapshot or UsageSnapshot()
        self.month_series = getattr(model, "current_month_series", None)
        self.partial = getattr(model, "share_partial", True)
        self.manager = None
        self.pending = None
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.finish_share)
        self.zoom = False
        self.setWindowTitle("PokeTokenBar  ·  " + model.strings["share"])
        self.setWindowFlag(Qt.FramelessWindowHint)
        screen = parent.screen() if parent else self.screen()
        size = screen.availableGeometry()
        self.resize(min(840, size.width()-32), min(780, size.height()-85))
        dark = getattr(model, "darkMode", False)
        bg, panel, line, ink, muted, accent, fill, hover = (
            ("#0d121b", "#18212e", "#2b394e", "#edf2ff", "#b9c7db", "#8facff", "#172033", "#263754")
            if dark else
            ("#f4f7fb", "#ffffff", "#dce3ed", "#172033", "#5b6a80", "#315da8", "white", "#dbe7fb")
        )
        self.setStyleSheet("""
            QDialog { background: %s; border: 1px solid %s; }
            QWidget { font: 13px 'Segoe UI'; color: %s; }
            QScrollArea, QLabel { background: transparent; border: none; }
            QToolTip { color: %s; background-color: %s; border: 1px solid %s; padding: 6px; }
            #side, #bar { background: %s; }
            #side { border-left: 1px solid %s; }
            #bar { border-bottom: 1px solid %s; }
            QLineEdit, QComboBox, QPushButton {
                color: %s; background: %s; border: 1px solid %s;
                border-radius: 7px; padding: 7px; }
            QComboBox::drop-down { border: none; width: 24px; }
            QComboBox QAbstractItemView { background: %s; color: %s; selection-background-color: %s; }
            QPushButton:hover, QComboBox:hover { background: %s; }
            QPushButton:focus, QComboBox:focus, QLineEdit:focus { border-color: %s; }
            #send { color: %s; background: %s; font-weight: 600; }
            #send:hover { background: #4774c3; color: white; }
            #title { font-size: 15px; font-weight: 600; }
            #close { font-size: 18px; border: none; padding: 2px; }
            #field, #status { color: %s; font-size: 12px; }
            QCheckBox { background: transparent; spacing: 7px; padding: 2px 0; }
            QCheckBox::indicator:unchecked { border: 1px solid #8799b4; border-radius: 3px; }
        """ % (bg, line, ink, ink, panel, line, panel, line, line, ink, panel, line, panel, ink, hover,
               hover, accent, fill, accent, muted))
        frame = QVBoxLayout(self)
        frame.setContentsMargins(1, 1, 1, 1)
        frame.setSpacing(0)
        bar = QWidget(objectName="bar")
        title_layout = QHBoxLayout(bar)
        title_layout.setContentsMargins(16, 6, 8, 6)
        name = {"usage": "Tokens", "dex": "Pokédex", "catch": t["catch"]}[kind]
        title_layout.addWidget(TitleLabel(f'{model.strings["share"]}  ·  {name}', objectName="title"), 1)
        close = QPushButton("×", objectName="close")
        close.setFixedSize(32, 32)
        close.setAutoDefault(False)
        close.setAccessibleName(text(model.language, "bag_activity_close"))
        close.clicked.connect(self.reject)
        title_layout.addWidget(close)
        frame.addWidget(bar)
        layout = QHBoxLayout()
        layout.setSpacing(0)
        frame.addLayout(layout, 1)
        self.area = QScrollArea()
        self.area.setAlignment(Qt.AlignCenter)
        self.preview = PreviewImage(objectName="preview")
        self.preview.setAccessibleName(name)
        self.area.setContentsMargins(12, 12, 12, 12)
        self.preview.clicked.connect(self.toggle_zoom)
        self.preview.dragRequested.connect(self.drag_image)
        self.preview.setAccessibleDescription(t["drag_hint"])
        self.area.setWidget(self.preview)
        layout.addWidget(self.area, 1)
        sidebar = QWidget(objectName="side")
        controls = QVBoxLayout(sidebar)
        controls.setContentsMargins(16, 16, 16, 16)
        controls.setSpacing(8)
        scroll = QScrollArea()
        scroll.setFixedWidth(249)
        scroll.setWidgetResizable(True)
        scroll.setWidget(sidebar)
        layout.addWidget(scroll)

        def field(key, widget):
            label = QLabel(t[key], objectName="field")
            label.setBuddy(widget)
            widget.setAccessibleName(t[key])
            controls.addWidget(label)
            controls.addWidget(widget)
            return label

        self.mode = Selector()
        for key in {"usage": ["today", "week", "month"], "dex": ["trainer", "poster"], "catch": []}[kind]:
            self.mode.addItem(t[key], key)
        if self.mode.count():
            field("period" if kind == "usage" else "format", self.mode)
            self.mode.currentIndexChanged.connect(self.refresh)
        self.region = Selector()
        self.region.addItem(t["all"], "")
        for region, _, _ in REGIONS:
            self.region.addItem(region, region)
        self.region_label = field("region", self.region)
        self.region.currentIndexChanged.connect(self.refresh)
        self.language = Selector()
        for option in LANGUAGE_OPTIONS:
            self.language.addItem(option["label"], option["key"])
        self.language.setCurrentIndex(self.language.findData(model.language))
        field("language", self.language)
        self.language.currentIndexChanged.connect(self.refresh)
        # Keep a previously hidden alias private during migration.
        default = self.settings.value("social/alias", "")
        if not self.settings.value("social/aliasVisible", True, type=bool):
            default = ""
        elif not default and (not self.settings.contains("social/alias") or self.settings.contains("social/aliasVisible")):
            default = os.environ.get("USERNAME", "")
        self.alias = QLineEdit(str(default))
        self.alias.setMaxLength(32)
        field("alias", self.alias)
        self.alias.textChanged.connect(self._alias_changed)
        self.flags = {}
        controls.addSpacing(6)
        for key in (["providers", "pokemon", "cost"] if kind == "usage" else []):
            box = QCheckBox("Pokémon" if key == "pokemon" else t[key])
            box.setChecked(self.settings.value("social/"+key+"Visible", key != "cost", type=bool))
            self.flags[key] = box
            controls.addWidget(box)
            box.toggled.connect(self.refresh)
        controls.addStretch()
        self.status = QLabel(objectName="status")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        controls.addWidget(self.status)
        for key, action in [("share", self.share), ("both", self.copy_both),
                            ("image", self.copy_image), ("text", self.copy_message), ("save", self.save)]:
            button = QPushButton(t[key], objectName="send" if key == "share" else key)
            if key == "share":
                self.send = button
            elif key == "both":
                button.setToolTip(t["paste_hint"])
                button.setAccessibleDescription(t["paste_hint"])
            button.setAutoDefault(False)
            button.clicked.connect(action)
            controls.addWidget(button)
        self.finished.connect(self.release_manager)
        self.refresh()

    def drag_image(self):
        # Give the target a single real file. Only copy the matching caption
        # after a successful drop so cancelling a drag preserves the clipboard.
        caption = self.message
        try:
            path = temporary_png(self.image)
        except (OSError, ValueError):
            self.status.setText(self.t["failed"])
            return
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(path))])
        drag = QDrag(self.preview)
        drag.setMimeData(mime)
        drag.setPixmap(self.preview.pixmap().scaled(144, 144, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        if drag.exec(Qt.CopyAction) == Qt.CopyAction:
            QApplication.clipboard().setText(caption)
            self.status.setText(self.t["caption_copied"])
        else:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass  # The share folder is cleaned at exit if a target still holds the file.

    def _alias_changed(self, value):
        self.settings.setValue("social/alias", value)
        self.refresh()

    def toggle_zoom(self, position: QPointF):
        # The click is local to the scaled image, excluding the surrounding margins.
        scaled = self.preview.size()
        self.zoom = not self.zoom
        self.fit()
        if self.zoom and not scaled.isEmpty():
            x = position.x() * self.preview.width() / scaled.width()
            y = position.y() * self.preview.height() / scaled.height()
            # Wait for the viewport to account for both scroll bars.
            QTimer.singleShot(0, self, lambda: self.center_zoom(x, y))

    def center_zoom(self, x, y):
        if self.zoom:
            for bar, target in ((self.area.horizontalScrollBar(), x),
                                (self.area.verticalScrollBar(), y)):
                bar.setValue(round(target - bar.pageStep() / 2))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "image"):
            QTimer.singleShot(0, self.fit)

    def fit(self):
        self.preview.setCursor(zoom_cursor(self.zoom))
        pix = QPixmap.fromImage(self.image)
        if not self.zoom:
            # Render at physical resolution on scaled Windows displays.
            ratio = self.preview.devicePixelRatioF()
            bounds = (self.area.size() - QSize(32, 32)) * ratio
            pix = pix.scaled(bounds, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            pix.setDevicePixelRatio(ratio)
        self.preview.setPixmap(pix)
        self.preview.resize(pix.deviceIndependentSize().toSize())

    def localized_rows(self, lang):
        if lang == self.app_language:
            return self.dex, self.catches

        if lang in self.translations:
            return self.translations[lang]
        names = {}

        def translate(row):
            number = row.get("speciesId")
            if not number or not self.api:
                return row
            if number not in names:
                # Do not make network requests when changing the preview language.
                cache = getattr(self.api, "json_dir", None)
                if cache is None or not (cache / f"species-{number}.json").is_file():
                    return row
                names[number] = self.api.localized_name(number, lang)
            return dict(row, name=names[number])

        def capture(row):
            stages = [translate(stage) for stage in row["stages"] if stage["owned"]]
            traits = text(lang, row["rarity"]) + "  ·  " + localized_nature(row["nature"], lang)
            return dict(row, stages=stages, name=stages[-1]["name"], traits=traits,
                        date=display_saved_date(row["caughtAt"], lang))

        self.translations[lang] = [translate(r) for r in self.dex], [capture(r) for r in self.catches]
        return self.translations[lang]

    def refresh(self):
        options = {k: box.isChecked() for k, box in self.flags.items()}
        for key, value in options.items():
            self.settings.setValue("social/"+key+"Visible", value)
        if self.settings.contains("social/aliasVisible"):
            self.settings.setValue("social/alias", self.alias.text())
        self.settings.remove("social/aliasVisible")
        alias = self.alias.text().strip()
        mode = self.mode.currentData()
        kind = mode if self.kind == "dex" else self.kind
        self.region_label.setVisible(kind == "poster")
        self.region.setVisible(kind == "poster")
        region = self.region.currentData() if kind == "poster" else None
        lang = self.language.currentData()
        labels = words(lang)
        dex, captures = self.localized_rows(lang)
        data = None
        if kind == "usage":
            data = recap(self.snapshot, mode, self.archive, captures, self.month_series)
            data["partial"] = self.partial
            summary = labels[mode] + " · " + compact_tokens(data["total"]) + " tokens"
        elif kind == "catch":
            row = captures[self.index]
            summary = row["number"] + " " + row["name"] + (" ★ Shiny" if row["shiny"] else "")
        else:
            valid = set(region_ids(region)) if region else None
            rows = [r for r in dex if valid is None or r["speciesId"] in valid]
            summary = f'{region or "Pokédex"} · {len(rows)} {labels["dex"]} · {sum(r["hasShiny"] for r in rows)} Shiny'
        self.message = f'{summary}\nPokeTokenBar · Windows\n{labels["download"]}: {DOWNLOAD}'
        self.image = render(kind, labels, dex, captures, alias, index=self.index,
                            period=mode, options=options, data=data, region=region)
        self.zoom = False
        self.status.setText(self.t["drag_hint"])
        self.send.setToolTip(self.message)
        self.fit()

    def copy_both(self):
        QApplication.clipboard().setMimeData(combined_copy(self.image, self.message))
        self.status.setText(self.t["copied"] + ". " + self.t["paste_hint"])

    def copy_image(self):
        QApplication.clipboard().setImage(self.image)
        self.status.setText(self.t["copied"])

    def copy_message(self):
        QApplication.clipboard().setText(self.message)
        self.status.setText(self.t["copied"])

    def save(self):
        name = self.mode.currentData() or self.kind
        if name == "poster" and self.region.currentData():
            name += "-" + self.region.currentData()
        path, _ = QFileDialog.getSaveFileName(self, self.t["save"], f"PokeTokenBar-{name}.png", "PNG (*.png)")
        if path:
            self.status.setText(self.t["saved" if self.image.save(path, "PNG") else "failed"])

    def release_manager(self):
        if self.manager is not None:
            self.manager.remove_data_requested(self.token)
            self.manager = None

    def share(self):
        if self.pending is not None:
            return
        self.release_manager()
        try:
            # Snapshot all content before the asynchronous file handoff.
            self.pending = (windows_file(self.image), self.message)
            self.send.setEnabled(False)
            self.timer.start(15)
        except (ImportError, OSError, RuntimeError, ValueError, TypeError):
            self.status.setText(self.t["fallback"])

    def finish_share(self):
        # The Qt GUI thread is an STA. Never wait synchronously for a WinRT operation.
        try:
            from winrt.windows.foundation import AsyncStatus
            from winrt.windows.storage.streams import RandomAccessStreamReference
            from winrt.windows.applicationmodel.datatransfer.interop import get_for_window, show_share_ui_for_window

            operation, caption = self.pending
            if operation.status == AsyncStatus.STARTED:
                return
            file = operation.get_results()
            bitmap = RandomAccessStreamReference.create_from_file(file)
            hwnd = int(self.winId())
            failure = self.t["fallback"]

            def supply(sender, args):
                try:
                    fill_share_package(args.request.data, file, bitmap, caption)
                except Exception:
                    args.request.fail_with_display_text(failure)

            manager = get_for_window(hwnd)
            self.token = manager.add_data_requested(supply)
            self.manager = manager
            show_share_ui_for_window(hwnd)
        except (ImportError, OSError, RuntimeError, ValueError, TypeError):
            self.release_manager()
            self.status.setText(self.t["fallback"])
        self.timer.stop()
        self.pending = None
        self.send.setEnabled(True)
