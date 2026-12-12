"""Select audio applications by stable PulseAudio properties, never stream titles."""

import json
import os
import unicodedata

from PySide6.QtCore import QProcess, Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem, QPushButton, QVBoxLayout,
)


def _valid_app(app: str) -> bool:
    # Keep in sync with valid_media_apps in src/protocol.rs (UTF-8 bytes).
    return (bool(app.strip()) and not any(unicodedata.category(c) in ("Cc", "Cs") for c in app)
            and len(app.encode()) <= 256)


def active_apps(data: bytes) -> list[str]:
    streams = json.loads(data)
    if not isinstance(streams, list):
        raise ValueError("Expected a list of sink inputs")
    apps = set()
    for stream in streams:
        props = stream.get("properties") if isinstance(stream, dict) else None
        if not isinstance(props, dict):
            continue
        for key in ("application.process.binary", "application.name"):
            app = props.get(key)
            if isinstance(app, str) and app.strip():
                if _valid_app(app.strip()):
                    apps.add(app.strip())
                break
    return sorted(apps, key=str.casefold)


class MediaAppPicker(QDialog):
    def __init__(self, apps: list[str], parent=None):
        super().__init__(parent)
        self.setWindowTitle(self.tr("Choose apps"))
        self.resize(420, 360)
        layout = QVBoxLayout(self)
        description = QLabel(self.tr(
            "Only checked apps switch between Game and Media. "
            "The system default stays unchanged. Uncheck an app to stop managing it."
        ))
        description.setWordWrap(True)
        layout.addWidget(description)
        self.apps = QListWidget()
        self.apps.setAccessibleName(self.tr("Apps to switch"))
        self.scan_status = QLabel()
        self.scan_status.setWordWrap(True)
        layout.addWidget(self.scan_status)
        layout.addWidget(self.apps)
        for app in apps:
            self._include(app, checked=True)

        row = QHBoxLayout()
        self.entry = QComboBox()
        self.entry.setEditable(True)
        self.entry.setInsertPolicy(QComboBox.NoInsert)
        self.entry.addItems([
            "firefox", "chrome", "chromium", "brave", "vivaldi", "msedge",
            "spotify", "mpv", "vlc",
        ])
        self.entry.setCurrentIndex(-1)
        hint = self.tr("Choose or type an app binary")
        self.entry.setAccessibleName(hint)
        self.entry.lineEdit().setPlaceholderText(hint)
        row.addWidget(self.entry, 1)
        self.add_btn = QPushButton(self.tr("Add"))
        self.add_btn.clicked.connect(self._add_manual)
        row.addWidget(self.add_btn)
        layout.addLayout(row)
        self.validation = QLabel()
        self.validation.setWordWrap(True)
        self.validation.hide()
        layout.addWidget(self.validation)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        if not os.environ.get("STEELVOICEMIX_STUB_SYSTEM"):
            self.scan_status.setText(self.tr("Looking for audio apps…"))
            self._scan = QProcess(self)
            self._scan.finished.connect(self._scan_finished)
            self._scan.errorOccurred.connect(self._scan_failed)
            self.finished.connect(self._scan.kill)
            timeout = QTimer(self._scan)
            timeout.setSingleShot(True)
            timeout.timeout.connect(self._scan.kill)
            self._scan.finished.connect(timeout.stop)
            timeout.start(3000)
            self._scan.start("pactl", ["-f", "json", "list", "sink-inputs"])

    def _scan_failed(self) -> None:
        self.scan_status.setText(self.tr("Could not list audio apps. Add an app below."))

    def _scan_finished(self, code: int, status: QProcess.ExitStatus) -> None:
        if code or status != QProcess.NormalExit:
            self._scan_failed()
            return
        try:
            apps = active_apps(bytes(self._scan.readAllStandardOutput()))
        except ValueError:
            self._scan_failed()
            return
        for app in apps:
            self._include(app, checked=False)
        self.scan_status.setText(
            self.tr("Saved and active audio apps") if apps else self.tr("No active audio apps.")
        )

    def _include(self, app: str, *, checked: bool) -> None:
        matches = self.apps.findItems(app, Qt.MatchExactly | Qt.MatchCaseSensitive)
        if matches:
            if checked:
                matches[0].setCheckState(Qt.Checked)
            return
        item = QListWidgetItem(app, self.apps)
        item.setCheckState(Qt.Checked if checked else Qt.Unchecked)

    def _add_manual(self) -> bool:
        app = self.entry.currentText().strip()
        if app and not _valid_app(app):
            self.validation.setText(self.tr("Use up to 256 bytes without control characters."))
            self.validation.show()
            return False
        if app:
            self.validation.hide()
            self._include(app, checked=True)
            self.entry.clearEditText()
        return True

    def accept(self) -> None:
        if not self._add_manual():
            return
        if len(self.selected_apps()) > 128:
            self.validation.setText(self.tr("Choose up to 128 apps."))
            self.validation.show()
            return
        super().accept()

    def selected_apps(self) -> list[str]:
        items = (self.apps.item(i) for i in range(self.apps.count()))
        return [item.text() for item in items if item.checkState() == Qt.Checked]
