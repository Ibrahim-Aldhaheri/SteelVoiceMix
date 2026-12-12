"""Exercise Settings in the same resizable scroll area as MainWindow."""

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel, QMessageBox, QPushButton, QScrollArea

from gui.tabs.settings import SettingsTab
from gui.widgets import GLOBAL_QSS


def settle(app):
    # Layout requests and scrollbar changes can each post another resize.
    for _ in range(6):
        app.processEvents()


@pytest.fixture
def page(qapp):
    scroll = QScrollArea()
    scroll.setStyleSheet(GLOBAL_QSS)
    tab = SettingsTab({"profiles": {"myProfile": {}},
                       "default_sink_cycle_exclude": ["SteelChat", "SteelHDMI"]},
                      None, None, None)
    tab.global_shortcut_status.setText("Ctrl+Shift+Tab")
    scroll.setWidget(tab)
    scroll.setWidgetResizable(True)
    scroll.resize(1280, 900)
    scroll.show()
    settle(qapp)
    yield scroll, tab
    scroll.close()
    scroll.deleteLater()


def test_independent_stacks(page):
    scroll, tab = page
    left = [tab.position_combo, tab.autostart_toggle, tab.minimize_toggle, tab.profile_combo]
    right = [tab.theme_combo, tab.global_shortcut_status]
    assert left[0].parentWidget().x() != right[0].parentWidget().x()
    for column in (left, right):
        cards = [control.parentWidget().geometry() for control in column]
        for above, below in zip(cards, cards[1:]):
            assert above.left() == below.left()
            assert below.top() - above.bottom() - 1 == 12


def test_manual_fallback_is_optional(page, qapp, monkeypatch):
    scroll, tab = page
    buttons = tab.findChildren(QPushButton)
    copy = next(b for b in buttons if b.text() == "Copy command")
    guide = next(w for w in tab.findChildren(QLabel) if "KDE Plasma" in w.text())
    assert not copy.isVisible() and not guide.isVisible()
    setup = next(b for b in buttons if "system-wide shortcut" in b.text())
    calls = []
    tab.configure_global_shortcut.connect(lambda: calls.append(True))
    setup.click()
    assert calls == [True]
    assert tab.global_shortcut_status.isVisible()
    checks = tab._cycle_exclude_checkboxes.values()
    assert [cb.isChecked() for cb in checks if cb.isVisible()] == [False, True, False, True]
    toggle = next(b for b in buttons if "fallback" in b.text().lower())
    toggle.setFocus()
    QTest.keyClick(toggle, Qt.Key_Space)
    settle(qapp)
    assert guide.isVisible() and copy.isVisible()
    QTest.keyClick(toggle, Qt.Key_Tab)
    assert copy.hasFocus()
    monkeypatch.setattr(QMessageBox, "information", lambda *args: None)
    QTest.keyClick(copy, Qt.Key_Space)
    assert qapp.clipboard().text() == "steelvoicemix-cli sink cycle"


@pytest.mark.parametrize("width, pixels", [(540, 13), (1024, 19), (540, 19), (480, 19)])
def test_reflow_without_clipping(page, qapp, width, pixels):
    scroll, tab = page
    tab.profile_combo.setFocus()
    scroll.resize(width, 640)
    scroll.setStyleSheet(GLOBAL_QSS + f"QWidget {{ font-size: {pixels}px; }}")
    settle(qapp)
    assert tab.profile_combo.hasFocus()
    assert tab.profile_combo.currentText() == "myProfile"
    assert tab.position_combo.parentWidget().x() == tab.theme_combo.parentWidget().x()
    assert scroll.horizontalScrollBar().maximum() == 0
    for button in tab.findChildren(QPushButton):
        if button.isCheckable():
            button.click()
    settle(qapp)
    assert scroll.horizontalScrollBar().maximum() == 0
    for label in tab.findChildren(QLabel):
        if not label.isVisible():
            continue
        if label.wordWrap():
            assert label.height() >= label.heightForWidth(label.width()), label.text()
        else:
            assert label.width() >= label.sizeHint().width(), label.text()
    scroll.resize(1500, 900)
    settle(qapp)
    assert tab.position_combo.parentWidget().x() != tab.theme_combo.parentWidget().x()


def test_tab_order_follows_stacked_cards(page, qapp):
    scroll, tab = page
    scroll.resize(560, 640)
    settle(qapp)
    tab.orient_combo.setFocus()
    QTest.keyClick(tab.orient_combo, Qt.Key_Tab)
    assert tab.autostart_toggle.hasFocus()


def test_scaling_changes_columns_without_resizing(page, qapp):
    scroll, tab = page
    scroll.resize(1024, 640)
    settle(qapp)
    for pixels, wide in [(13, True), (19, False), (13, True)]:
        scroll.setStyleSheet(GLOBAL_QSS + f"QWidget {{ font-size: {pixels}px; }}")
        settle(qapp)
        assert (tab.position_combo.parentWidget().x() != tab.theme_combo.parentWidget().x()) == wide
