"""Offscreen tests of the selected-app routing contract."""
from gui.daemon_client import DaemonClient, DaemonSignals


def test_media_snapshot_and_event(qapp):
    client = DaemonClient(DaemonSignals())
    seen = []
    client.signals.media_routing_changed.connect(lambda apps, route: seen.append((apps, route)))
    client._handle_event(dict(event="status", media_apps=["firefox"], media_to_media=True))
    client._handle_event({"event": "media-routing-changed", "media_apps": ["vlc"], "media_to_media": False})
    client._handle_event({"event": "status"})
    assert seen == [(["firefox"], True), (["vlc"], False), ([], False)]


def make_tab():
    from gui.tabs.sinks import SinksTab
    return SinksTab(DaemonClient(DaemonSignals()), settings={})


def test_hidden_and_button_use_confirmed_route_only(qapp, stub_daemon):
    tab = make_tab()
    assert tab.isHidden()
    tab.on_media_routing_changed(["firefox", "mpv"], False)
    tab.toggle_media_routing()
    assert not stub_daemon
    assert "Add Media" in tab.media_route_status.text()
    tab.on_media_changed(True)
    tab.toggle_media_routing()
    assert "Game" in tab.media_route_status.text()
    tab.on_media_routing_changed(["firefox", "mpv"], True)
    assert "Media" in tab.media_route_status.text()
    assert "Game" in tab.media_route_btn.text()
    tab.media_route_btn.click()
    tab.on_media_routing_changed([], False)
    tab.toggle_media_routing()
    assert stub_daemon == [
        ("set-media-routing", {"apps": ["firefox", "mpv"], "to_media": target})
        for target in (True, False)
    ]


def test_portal_setup_is_a_signal_not_a_command(qapp, stub_daemon):
    from PySide6.QtWidgets import QLabel, QPushButton
    tab = make_tab()
    calls = []
    tab.configure_media_shortcut.connect(lambda: calls.append(True))
    assert isinstance(tab.media_shortcut_status, QLabel)
    next(b for b in tab.findChildren(QPushButton) if b.text() == "Set up Media shortcut…").click()
    assert calls == [True]
    assert not stub_daemon


def test_only_application_identifiers_are_offered():
    from gui.media_app_picker import active_apps
    assert active_apps(b'''[
        {"properties":{"application.process.binary":"firefox","application.name":"Wrong",
                       "media.name":"Private tab", "window.title":"Private title"}},
        {"properties":{"application.process.binary":"firefox"}},
        {"properties":{"application.process.binary":" ","application.name":"Music Player"}},
        {"properties":{"media.name":"Private"}}, {"properties":null}, null
    ]''') == ["firefox", "Music Player"]


def test_edit_saved_rules_and_add_idle_app(qapp, stub_daemon):
    from gui.media_app_picker import MediaAppPicker
    tab = make_tab()
    tab.on_media_changed(True)
    tab.on_media_routing_changed(["Player"], True)
    tab.choose_apps_btn.click()
    picker = tab.findChild(MediaAppPicker)
    assert picker.isVisible()
    assert picker.selected_apps() == ["Player"]
    assert picker.entry.findText("firefox") >= 0
    picker.entry.setEditText("  my-browser  ")
    picker.add_btn.click()
    picker.add_btn.click()
    assert picker.selected_apps() == ["Player", "my-browser"]
    assert not stub_daemon
    picker.accept()
    assert stub_daemon == [("set-media-routing", {"apps": ["Player", "my-browser"], "to_media": True})]


def test_active_scan_async_and_preserves_edits(qapp, monkeypatch, tmp_path):
    from PySide6.QtCore import Qt, QProcess
    from PySide6.QtTest import QSignalSpy
    from gui.media_app_picker import MediaAppPicker

    exe = tmp_path / "pactl"
    exe.write_text("""#!/bin/sh
[ "$*" = "-f json list sink-inputs" ] || exit 1
printf '%s' '[{"properties":{"application.process.binary":"firefox"}},
              {"properties":{"application.name":"Music"}}]'
""")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("STEELVOICEMIX_STUB_SYSTEM")
    picker = MediaAppPicker(["firefox"])
    picker.open()
    process = picker.findChild(QProcess)
    assert process is not None
    picker.apps.item(0).setCheckState(Qt.Unchecked)
    assert QSignalSpy(process.finished).wait(3000)
    assert picker.apps.count() == 2
    assert not picker.selected_apps()
    assert picker.apps.item(1).text() == "Music"
    picker.apps.item(1).setCheckState(Qt.Checked)
    assert picker.selected_apps() == ["Music"]
    picker.reject()


def test_legacy_routing_cannot_erase_rules(qapp, stub_daemon):
    from PySide6.QtCore import Qt
    from gui.media_app_picker import MediaAppPicker
    tab = make_tab()
    tab.on_media_changed(True)
    tab.on_media_routing_changed(["mpv"], True)
    assert not tab.auto_route_toggle.isEnabled()
    tab.auto_route_toggle.click()
    assert not stub_daemon
    tab.choose_apps_btn.click()
    picker = tab.findChild(MediaAppPicker)
    picker.apps.item(0).setCheckState(Qt.Unchecked)
    picker.accept()
    assert stub_daemon == [("set-media-routing", {"apps": [], "to_media": False})]
    tab.on_media_routing_changed([], False)
    assert tab.auto_route_toggle.isEnabled()
    tab.on_auto_route_changed(True)
    assert not tab.choose_apps_btn.isEnabled()
    assert "Auto-Routing" in tab.media_route_status.text()
    tab.on_auto_route_changed(False)
    assert tab.choose_apps_btn.isEnabled()


def test_picker_respects_daemon_limits(qapp):
    from gui.media_app_picker import MediaAppPicker
    picker = MediaAppPicker([str(n) for n in range(128)])
    picker.entry.setEditText("extra")
    picker.add_btn.click()
    picker.accept()
    assert not picker.result()
    assert "128" in picker.validation.text()
    picker = MediaAppPicker([])
    for bad in ["é" * 129, "bad\x07name"]:
        picker.entry.setEditText(bad)
        picker.add_btn.click()
        assert not picker.selected_apps()
        assert picker.validation.text()


def test_media_command_written_off_gui_thread(qapp, monkeypatch, tmp_path):
    import json
    import socket
    import threading
    import gui.daemon_client as dc

    monkeypatch.chdir(tmp_path)
    path = "daemon.sock"
    threads = []

    def resolve():
        threads.append(threading.get_ident())
        return path

    monkeypatch.setattr(dc, "socket_path", resolve)
    client = DaemonClient(DaemonSignals())
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(path)
        server.listen()
        server.settimeout(2)
        client.send_command("set-media-routing", apps=["chrome"], to_media=True)
        conn, _ = server.accept()
        with conn:
            conn.settimeout(2)
            with conn.makefile() as reader:
                assert json.loads(reader.readline()) == {
                    "cmd": "set-media-routing", "apps": ["chrome"], "to_media": True,
                }
        assert threads[0] != threading.get_ident()


def test_outstanding_edit_cannot_be_overwritten_by_shortcut(qapp, stub_daemon):
    from gui.media_app_picker import MediaAppPicker
    tab = make_tab()
    tab.on_media_changed(True)
    tab.on_media_routing_changed(["mpv"], False)
    tab.choose_apps_btn.click()
    picker = tab.findChild(MediaAppPicker)
    picker.entry.setEditText("vlc")
    picker.add_btn.click()
    picker.accept()
    tab.toggle_media_routing()
    assert len(stub_daemon) == 1
    assert not tab.choose_apps_btn.isEnabled()
    tab.on_media_routing_changed(["mpv", "vlc"], False)
    tab.toggle_media_routing()
    assert stub_daemon[-1] == ("set-media-routing", {"apps": ["mpv", "vlc"], "to_media": True})


def test_remove_media_during_edit_does_not_send_a_route(qapp, stub_daemon):
    from gui.media_app_picker import MediaAppPicker
    tab = make_tab()
    tab.on_media_changed(True)
    tab.choose_apps_btn.click()
    picker = tab.findChild(MediaAppPicker)
    picker.entry.setEditText("firefox")
    picker.add_btn.click()
    tab.on_media_changed(False)
    picker.accept()
    assert not stub_daemon
    assert not tab.choose_apps_btn.isEnabled()
    assert "Add Media" in tab.media_route_status.text()


def test_save_does_not_drop_pending_manual_entry(qapp):
    from gui.media_app_picker import MediaAppPicker
    picker = MediaAppPicker([])
    picker.entry.setEditText("bad\x07name")
    picker.accept()
    assert not picker.result()
    picker.entry.setCurrentText("firefox")
    picker.accept()
    assert picker.result()
    assert picker.selected_apps() == ["firefox"]
