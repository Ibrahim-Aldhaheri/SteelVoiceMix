"""Synthetic pactl streams; no live session or playback required."""
import json
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock, call

import pytest

from gui import game_eq as ge

GHOST = 'Ghost of Tsushima'
EXE = r'Z:\Games\GhostOfTsushima.EXE'


def scan(monkeypatch, *streams):
    blocks = []
    for i, (sink, name, binary) in enumerate(streams):
        block = f'Sink Input #{i}\n Sink: {sink}\n Properties:\n'
        for key, value in [('application.name', name), ('application.process.binary', binary)]:
            if value:
                block += f'  {key} = "{value}"\n'
        blocks.append(block)
    responses = ['2\tHeadset\tmodule\n3\tSteelGame\tmodule', '\n'.join(blocks)]
    monkeypatch.setattr(ge.subprocess, 'run', Mock(side_effect=[CompletedProcess([], 0, s) for s in responses]))
    watcher = ge.GameWatcher()
    snapshots = []
    watcher.games_changed.connect(snapshots.append)
    watcher.games_changed.connect(lambda _: watcher.stop())
    monkeypatch.setattr(ge.shutil, 'which', lambda _: 'synthetic')
    watcher.run()
    return snapshots[0]


@pytest.fixture
def manager():
    return ge.GameProfileManager(Mock(), {'auto_game_eq_enabled': True, 'notify_auto_game_eq': False}, {'game': [{'gain': -3.5}]})


def test_ghost_proton_preset_round_trip(manager, monkeypatch):
    original = manager._eq_state['game'].copy()
    bundled = Path(ge.__file__).parent / 'presets/asm/game/Ghost of Tsushima.json'
    bands = json.loads(bundled.read_text())['bands']
    manager.on_games_changed(scan(monkeypatch, (3, 'Wine', EXE)))
    send = manager._daemon.send_command
    assert send.call_args_list == [call('set-eq-channel', channel='game', bands=bands)]
    manager.on_games_changed(scan(monkeypatch))
    assert send.call_count == 1
    manager.on_games_changed(scan(monkeypatch))
    assert send.call_args_list[1:] == [call('set-eq-channel', channel='game', bands=original)]


@pytest.mark.parametrize('name', [None, 'ALSA plug-in [pulseaudio]', 'Wine', 'Steam'])
def test_identity_and_route_stay_together(manager, monkeypatch, name):
    seen = []
    manager.detected_changed.connect(lambda *args: seen.append(args))
    streams = [(2, 'Apex Legends', 'wine64'), (3, name, EXE), (2, name, EXE)]
    for order in (streams, reversed(streams)):
        manager.on_games_changed(scan(monkeypatch, *order))
        assert seen[-1] == ('GhostOfTsushima.EXE', GHOST, True)


def test_extensionless_binary_and_resolved_sink(manager, monkeypatch):
    seen = []
    manager.detected_changed.connect(lambda *args: seen.append(args))
    # The current sink outranks a requested node.target; a substring isn't a route.
    inputs = 'Sink Input #1\n Sink: 4\n application.process.binary = "/games/GHOSTOFTSUSHIMA"\n node.target = "SteelGame"'
    mock = Mock(side_effect=[CompletedProcess([], 0, '4\tNotSteelGame\tmodule'), CompletedProcess([], 0, inputs)])
    monkeypatch.setattr(ge.subprocess, 'run', mock)
    manager.on_games_changed(ge.GameWatcher._scan())
    assert seen == [('GHOSTOFTSUSHIMA', GHOST, False)]
    assert all(c.kwargs['env']['LC_ALL'] == 'C' for c in mock.call_args_list)


@pytest.mark.parametrize('bindings', [[{'game': 'Wine', 'preset': 'Apex Legends'}], {'Wine': 'Apex Legends'}])
def test_friendly_name_binding_wins(manager, monkeypatch, bindings):
    manager._settings['game_eq_bindings'] = bindings
    seen = []
    manager.detected_changed.connect(lambda *args: seen.append(args))
    manager.on_games_changed(scan(monkeypatch, (2, 'Wine', EXE), (3, GHOST, EXE)))
    assert manager.latest_seen()['Wine'] is False
    assert seen == [('Wine', 'Apex Legends', False)]


def test_no_guess_from_browser_or_wrapper(manager, monkeypatch):
    manager.on_games_changed(scan(monkeypatch, (3, 'Firefox', EXE), (3, GHOST, '/bin/firefox'),
                                  (3, 'Wine', 'wine64'), (3, 'Ghost of Tsushima Launcher', 'launcher.exe')))
    manager._daemon.send_command.assert_not_called()


def test_failed_probe_is_not_an_exit_tick(manager, monkeypatch):
    manager.on_games_changed(scan(monkeypatch, (3, GHOST, 'wine64')))
    watcher = ge.GameWatcher()
    watcher.games_changed.connect(manager.on_games_changed)
    def fail(*args, **kwargs):
        watcher.stop()
        raise TimeoutError
    monkeypatch.setattr(ge.subprocess, 'run', fail)
    watcher.run()
    manager.on_games_changed(scan(monkeypatch, (2, 'Wine', 'wine64')))
    manager.reconcile()
    assert manager._daemon.send_command.call_count == 1
    manager.on_games_changed(scan(monkeypatch, (2, 'Wine', 'wine64')))
    assert manager._daemon.send_command.call_count == 2


def test_game_eq_journey(window, monkeypatch, qapp):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QPushButton

    win, _ = window
    eq = win.eq_tab
    win.settings['notify_auto_game_eq'] = False
    win.nav.setCurrentRow(win._page_index['equalizer'])
    qapp.processEvents()
    assert eq.auto_game_toggle.isVisible()
    assert eq.detected_label.text().startswith('Off')
    eq.auto_game_toggle.setFocus()
    QTest.keyClick(eq.auto_game_toggle, Qt.Key.Key_Space)
    assert eq.detected_label.text().startswith('Waiting')
    win.game_eq_manager.on_games_changed(scan(monkeypatch, (3, 'Wine', 'wine64')))
    assert 'No matching preset' in eq.detected_label.text()
    assert 'binding' in eq.detected_label.text()
    bindings = next(b for b in eq.auto_game_card.findChildren(QPushButton) if b.text() == 'Manual bindings')
    QTest.keyClick(bindings, Qt.Key.Key_Space)
    assert eq.bindings_table.isVisible()
    for sink, status in [(2, 'not routed'), (3, 'Selected on SteelGame')]:
        win.game_eq_manager.on_games_changed(scan(monkeypatch, (sink, 'Wine', EXE)))
        assert status in eq.detected_label.text() and GHOST in eq.detected_label.text()
    eq.auto_game_toggle.click()
    assert eq.detected_label.text().startswith('Off')
