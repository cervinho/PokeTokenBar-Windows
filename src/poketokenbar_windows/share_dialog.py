"""Preview local exports and hand a snapshot to Windows Share on request."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from .formatting import compact_tokens
from .models import UsageSnapshot
from .social import DOWNLOAD, recap, render, words


@lru_cache(maxsize=1)
def share_folder():
    # Keep files available to the target after the preview closes, until app exit.
    return TemporaryDirectory(prefix="PokeTokenBar-", ignore_cleanup_errors=True)


def windows_file(image):
    from winrt.windows.storage import StorageFile

    path = Path(share_folder().name) / f"PokeTokenBar-{uuid4().hex}.png"
    if not image.save(str(path), "PNG"):
        raise ValueError("PNG encoding failed")
    return StorageFile.get_file_from_path_async(str(path.resolve()))


class PreviewImage(QLabel):
    clicked = Signal()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class ShareDialog(QDialog):
    def __init__(self, parent, model, kind, index, archive):
        super().__init__(parent)
        self.settings = model.settings
        self.t = t = words(model.language)
        self.dex = model.share_dex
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
        self.partial = getattr(model, "share_partial", True)
        self.manager = None
        self.pending = None
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.finish_share)
        self.zoom = False
        self.setWindowTitle("PokeTokenBar  ·  " + model.strings["share"])
        self.resize(840, min(780, self.screen().availableGeometry().height()-85))
        self.setStyleSheet("""
            QDialog, QScrollArea, #preview { background: #101c30; border: none; }
            QLabel, QCheckBox { color: #e4efff; }
            QWidget { font: 14px 'Segoe UI'; }
            QLineEdit, QComboBox, QPushButton {
                color: #f2f7ff; background: #253955; border: 1px solid #456080;
                border-radius: 7px; padding: 8px; }
            QPushButton:hover, QComboBox:hover { background: #354e70; }
            QPushButton:focus, QComboBox:focus, QLineEdit:focus { border-color: #6ef2cc; }
            #send { color: #081b29; background: #6ef2cc; font-weight: bold; }
            #send:hover { background: #a4ffe4; }
            #title { font-size: 19px; font-weight: bold; }
            #status { color: #80e7d0; font-size: 12px; }
            QCheckBox { spacing: 8px; padding: 4px 0; }
        """)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(18)
        self.area = QScrollArea()
        self.area.setAlignment(Qt.AlignCenter)
        self.preview = PreviewImage(objectName="preview")
        self.preview.setCursor(Qt.PointingHandCursor)
        self.preview.setToolTip(t["zoom"])
        self.preview.clicked.connect(self.toggle_zoom)
        self.area.setWidget(self.preview)
        layout.addWidget(self.area, 1)
        sidebar = QWidget()
        sidebar.setFixedWidth(246)
        controls = QVBoxLayout(sidebar)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(10)
        layout.addWidget(sidebar)
        controls.addWidget(QLabel({"usage": "Tokens", "dex": "Pokédex",
                                   "catch": t["catch"]}[kind], objectName="title"))
        self.mode = QComboBox()
        for key in {"usage": ["today", "week", "month"], "dex": ["trainer", "poster"], "catch": []}[kind]:
            self.mode.addItem(t[key], key)
        if self.mode.count():
            controls.addWidget(self.mode)
            self.mode.setAccessibleName(model.strings["share"])
            self.mode.currentIndexChanged.connect(self.refresh)
        self.alias = QLineEdit(str(self.settings.value("social/alias", "")))
        self.alias.setMaxLength(24)
        self.alias.setPlaceholderText(t["alias"])
        self.alias.setAccessibleName(t["alias"])
        self.alias.textEdited.connect(self.refresh)
        self.flags = {}
        for key in (["alias", "providers", "pokemon", "cost"] if kind == "usage" else []):
            box = QCheckBox("Pokémon" if key == "pokemon" else t[key])
            box.setChecked(self.settings.value("social/"+key+"Visible", key != "cost", type=bool))
            self.flags[key] = box
            controls.addWidget(box)
            box.toggled.connect(self.refresh)
        controls.addWidget(self.alias)
        controls.addStretch()
        self.status = QLabel(objectName="status")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        controls.addWidget(self.status)
        self.caption = QCheckBox(t["caption"])
        self.caption.setChecked(True)
        controls.addWidget(self.caption)
        for key, action in [("share", self.share), ("image", self.copy_image),
                            ("text", self.copy_message), ("save", self.save)]:
            button = QPushButton(t[key], objectName="send" if key == "share" else key)
            if key == "share":
                self.send = button
            button.setAutoDefault(False)
            button.clicked.connect(action)
            controls.addWidget(button)
        self.finished.connect(self.release_manager)
        self.refresh()

    def toggle_zoom(self):
        self.zoom = not self.zoom
        self.fit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "image"):
            QTimer.singleShot(0, self.fit)

    def fit(self):
        pix = QPixmap.fromImage(self.image)
        if not self.zoom:
            pix = pix.scaled(self.area.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.preview.setPixmap(pix)
        self.preview.resize(pix.size())

    def refresh(self):
        options = {k: box.isChecked() for k, box in self.flags.items()}
        for key, value in options.items():
            self.settings.setValue("social/"+key+"Visible", value)
        self.settings.setValue("social/alias", self.alias.text())
        self.alias.setVisible(options.get("alias", True))
        alias = self.alias.text().strip() if options.get("alias", True) else ""
        mode = self.mode.currentData()
        kind = mode if self.kind == "dex" else self.kind
        data = None
        if kind == "usage":
            data = recap(self.snapshot, mode, self.archive, self.catches)
            data["partial"] = self.partial
            summary = self.t[mode] + " · " + compact_tokens(data["total"]) + " tokens"
        elif kind == "catch":
            row = self.catches[self.index]
            summary = row["number"] + " " + row["name"] + (" ★ Shiny" if row["shiny"] else "")
        else:
            summary = f'Pokédex · {len(self.dex)} {self.t["dex"]} · {sum(r["hasShiny"] for r in self.dex)} Shiny'
        self.message = f'{summary}\nPokeTokenBar · Windows\n{self.t["download"]}  {DOWNLOAD}'
        self.image = render(kind, self.t, self.dex, self.catches, alias, index=self.index,
                            period=mode, options=options, data=data)
        self.zoom = False
        self.status.setText(self.t["zoom"])
        self.fit()

    def copy_image(self):
        QApplication.clipboard().setImage(self.image)
        self.status.setText(self.t["copied"])

    def copy_message(self):
        QApplication.clipboard().setText(self.message)
        self.status.setText(self.t["copied"])

    def save(self):
        name = self.mode.currentData() or self.kind
        path, _ = QFileDialog.getSaveFileName(self, self.t["save"], f"PokeTokenBar-{name}.png", "PNG (*.png)")
        if path:
            self.status.setText(self.t["saved" if self.image.save(path, "PNG") else "failed"])

    def release_manager(self):
        if self.manager is not None:
            self.manager.remove_data_requested(self.token)
            self.manager = None

    def share(self):
        self.release_manager()
        try:
            self.pending = windows_file(self.image)
            self.pending_message = self.message if self.caption.isChecked() else ""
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

            operation = self.pending
            if operation.status == AsyncStatus.STARTED:
                return
            file = operation.get_results()
            bitmap = RandomAccessStreamReference.create_from_file(file)
            hwnd = int(self.winId())
            message = self.pending_message
            failure = self.t["fallback"]

            def supply(sender, args):
                try:
                    data = args.request.data
                    data.properties.title = "PokeTokenBar"
                    data.set_storage_items([file])
                    data.set_bitmap(bitmap)
                    if message:
                        data.set_text(message)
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
