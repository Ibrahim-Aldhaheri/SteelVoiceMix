"""Exercise the real Settings/window lifecycle with only the portal replaced."""
import sys
from types import ModuleType

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QPushButton

from gui import settings


class RecordingShortcut(QObject):
    activated = Signal()
    media_activated = Signal()
    media_status = Signal(str)
    media_bound = Signal(bool)
    bound = Signal(bool)
    status = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.calls = []

    def configure(self):
        self.calls.append("configure")

    def configure_media(self):
        self.calls.append("media")

    def restore(self):
        self.calls.append("restore")

    def close(self):
        self.calls.append("close")


@pytest.fixture
def portal(monkeypatch):
    module = ModuleType("gui.global_shortcut")
    module.GlobalCycleShortcut = RecordingShortcut
    monkeypatch.setitem(sys.modules, module.__name__, module)


def test_permission_requested_only_by_click(portal, window):
    win, _ = window
    button = next((btn for btn in win.settings_tab.findChildren(QPushButton)
                   if btn.text() == "Set up system-wide shortcut…"), None)
    assert button is not None
    client = win.findChild(RecordingShortcut)
    assert client.calls == []
    button.click()
    assert client.calls == ["configure"]
    client.status.emit("Permission denied")
    assert win.settings_tab.global_shortcut_status.text() == "Permission denied"


def test_only_a_confirmed_binding_persists_opt_in(portal, window):
    win, _ = window
    client = win.findChild(RecordingShortcut)
    win.settings_tab.configure_global_shortcut.emit()
    client.bound.emit(False)
    assert not settings.load().get("global_cycle_shortcut_enabled")
    client.bound.emit(True)
    assert settings.load().get("global_cycle_shortcut_enabled") is True
    # Losing a portal session is not a user opt-out.
    client.bound.emit(False)
    assert settings.load()["global_cycle_shortcut_enabled"] is True


def test_restart_restores_without_requesting_permission(portal, qapp, stub_daemon):
    from gui.main_window import MixerGUI

    config = settings.load()
    config["global_cycle_shortcut_enabled"] = True
    settings.save(config)
    win = MixerGUI()
    try:
        assert win.findChild(RecordingShortcut).calls == ["restore"]
    finally:
        win._cleanup_on_quit()


def test_portal_activation_uses_current_exclusions_once(portal, monkeypatch, window):
    from gui import sink_cycle

    win, _ = window
    calls = []
    monkeypatch.setattr(sink_cycle, "cycle_default_sink", lambda exclude: calls.append(exclude))
    win.settings_tab._cycle_exclude_checkboxes["SteelChat"].click()
    win.findChild(RecordingShortcut).activated.emit()
    assert calls == [["SteelChat"]]


def test_session_survives_hide_but_closes_once_on_exit(portal, window):
    win, _ = window
    client = win.findChild(RecordingShortcut)
    win.hide()
    assert client.calls == []
    win._cleanup_on_quit()
    win._cleanup_on_quit()
    assert client.calls == ["close"]


def test_migrate_legacy_in_app_shortcut_only_after_consent(portal, qapp, stub_daemon):
    from gui.main_window import MixerGUI

    config = settings.load()
    config["default_sink_cycle_enabled"] = True
    settings.save(config)
    win = MixerGUI()
    try:
        client = win.findChild(RecordingShortcut)
        assert not client.calls  # A legacy binding is not portal consent.
        client.bound.emit(False)
        assert settings.load()["default_sink_cycle_enabled"] is True
        client.bound.emit(True)
        assert settings.load()["default_sink_cycle_enabled"] is False
    finally:
        win._cleanup_on_quit()

def test_media_shortcut_uses_independent_opt_in_and_sinks_action(portal, qapp, stub_daemon, monkeypatch):
    from gui.main_window import MixerGUI
    from gui.tabs.sinks import SinksTab
    from gui import sink_cycle

    events = []
    monkeypatch.setattr(SinksTab, 'toggle_media_routing', lambda self: events.append('media'), raising=False)
    monkeypatch.setattr(sink_cycle, 'cycle_default_sink', lambda *args: events.append('cycle'))
    win = MixerGUI()
    try:
        client = win.findChild(RecordingShortcut)
        client.media_bound.emit(True)
        assert settings.load().get('global_media_shortcut_enabled') is True
        assert not settings.load().get('global_cycle_shortcut_enabled')
        win.sinks_tab.configure_media_shortcut.emit()
        assert client.calls == ['media']
        client.media_status.emit('Meta+P')
        assert win.sinks_tab.media_shortcut_status.text() == 'Meta+P'
        client.media_activated.emit()
        assert events == ['media']
    finally:
        win._cleanup_on_quit()
    restarted = MixerGUI()
    try:
        assert restarted.findChild(RecordingShortcut).calls == ['restore']
    finally:
        restarted._cleanup_on_quit()
