"""Exercise the production client against a portal on a disposable dbus-daemon."""
import shutil
import subprocess
import time

import pytest
from PySide6.QtCore import QEventLoop, QTimer

gi = pytest.importorskip('gi')
from gi.repository import Gio, GLib

NAME = 'org.freedesktop.portal.Desktop'
ROOT = '/org/freedesktop/portal/desktop'
IFACE = 'org.freedesktop.portal.GlobalShortcuts'
REQ = 'org.freedesktop.portal.Request'
SESSION = 'org.freedesktop.portal.Session'
ACTION = 'cycle-default-output'
V = GLib.Variant


def interface(name, methods):
    xml = '<node><interface name="%s">' % name
    for method, inputs, outputs in methods:
        xml += '<method name="%s">' % method
        for direction, args in [('in', inputs), ('out', outputs)]:
            for arg in args:
                xml += '<arg type="%s" direction="%s"/>' % (arg, direction)
        xml += '</method>'
    return Gio.DBusNodeInfo.new_for_xml(xml + '</interface></node>').interfaces[0]


def wait(check):
    end = time.monotonic() + 2
    while not check() and time.monotonic() < end:
        loop = QEventLoop()
        QTimer.singleShot(5, loop.quit)
        loop.exec()
    assert check()


class Portal:
    def __init__(self, service):
        self.service = service
        self.calls = []
        self.closed = []
        self.session = None
        self.response = 0
        self.ids = [ACTION]
        self.objects = []
        self.registered = []
        self.require_id = False
        self.export(ROOT, interface(IFACE, [
            ('CreateSession', ['a{sv}'], ['o']),
            ('ListShortcuts', ['o', 'a{sv}'], ['o']),
            ('BindShortcuts', ['o', 'a(sa{sv})', 's', 'a{sv}'], ['o']),
            ('ConfigureShortcuts', ['o', 's', 'a{sv}'], []),
        ]))

    def export(self, path, iface):
        self.objects.append(self.service.register_object(path, iface, self.call, None, None))

    def call(self, conn, sender, path, iface, method, params, invocation):
        args = params.unpack()
        self.calls.append((method, args))
        if method == 'Register':
            self.registered.append((sender, args))
            return invocation.return_value(None)
        if self.require_id and (sender, ('steelvoicemix', {})) not in self.registered:
            return invocation.return_dbus_error('org.freedesktop.portal.Error.NotAllowed',
                                                'An app id is required')
        if method == 'Close':
            self.closed.append(path)
            return invocation.return_value(None)
        if method == 'ConfigureShortcuts':
            if getattr(self, 'v1', False):
                return invocation.return_dbus_error('org.freedesktop.DBus.Error.UnknownMethod', 'not supported')
            return invocation.return_value(None)
        if getattr(self, 'error', None):
            return invocation.return_dbus_error(self.error, 'unavailable')
        prefix = sender[1:].replace('.', '_') + '/'
        opts = args[-1]
        self.request = f'{ROOT}/request/{prefix}' + opts['handle_token']
        self.export(self.request, interface(REQ, [('Close', [], [])]))
        if method == 'CreateSession':
            self.session = f'{ROOT}/session/{prefix}' + opts['session_handle_token']
            self.export(self.session, interface(SESSION, [('Close', [], [])]))
            code, result = 0, {'session_handle': V('s', self.session)}
        else:
            code = self.response
            result = {'shortcuts': V('a(sa{sv})', [(i, {'trigger_description': V('s', 'Meta+P')}) for i in self.ids])}
        # Deliberately send the signal BEFORE the method reply.
        if code is not None:
            conn.emit_signal(sender, self.request, REQ, 'Response', V('(ua{sv})', (code, result)))
        invocation.return_value(V('(o)', (self.request,)))


@pytest.fixture
def wire(qapp):
    if not shutil.which('dbus-daemon'):
        pytest.skip('private bus requires dbus-daemon')
    with subprocess.Popen(['dbus-daemon', '--session', '--nofork', '--print-address=1'], stdout=subprocess.PIPE, text=True) as daemon:
        address = daemon.stdout.readline().strip()
        flags = Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
        connections = []
        try:
            for _ in range(2):
                connections.append(Gio.DBusConnection.new_for_address_sync(address, flags, None, None))
            server, client = connections
            server.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus', 'RequestName', V('(su)', (NAME, 0)), None, 0, 1000, None)
            portal = Portal(server)
            from gui.global_shortcut import GlobalCycleShortcut
            obj = GlobalCycleShortcut(connection=client)
            events = []
            obj.bound.connect(events.append)
            try:
                yield portal, obj, events
            finally:
                obj.close()
        finally:
            for conn in connections:
                conn.close_sync(None)
            daemon.terminate()


@pytest.mark.parametrize('interactive', [True, False])
def test_service_launch_requires_desktop_identity(wire, interactive):
    # A service launch lacks the desktop app scope used for automatic detection.
    p, obj, bound = wire
    p.require_id = True
    p.export(ROOT, interface('org.freedesktop.host.portal.Registry', [
        ('Register', ['s', 'a{sv}'], []),
    ]))
    messages = []
    obj.status.connect(messages.append)
    (obj.configure if interactive else obj.restore)()
    wait(lambda: messages)
    assert bound == [True], messages
    obj.close()
    obj.configure()
    wait(lambda: len(bound) == 2)
    assert bound == [True, True] and len(p.registered) == 1


def test_explicit_setup_binds_requested_action(wire):
    p, obj, bound = wire
    obj.configure()
    wait(lambda: bound == [True])
    methods = dict(p.calls)
    assert methods['BindShortcuts'][0] == p.session
    assert [s[0] for s in methods['BindShortcuts'][1]] == [ACTION]
    assert methods['BindShortcuts'][1][0][1]['description'] == 'Cycle default audio output'


@pytest.mark.parametrize('ids', [[ACTION], ['other'], []])
def test_restore_lists_only(wire, ids):
    p, obj, bound = wire
    p.ids = ids
    obj.restore()
    wait(lambda: bool(bound))
    assert bound == [ACTION in ids]
    assert [m for m, _ in p.calls if m != 'Close'] == ['CreateSession', 'ListShortcuts']


@pytest.mark.parametrize('code, expected', [(1, [False]), (2, [])])
def test_cancel_vs_unspecified_failure(wire, code, expected):
    p, obj, bound = wire
    messages = []
    obj.status.connect(messages.append)
    p.response = code
    obj.configure()
    wait(lambda: p.session in p.closed)
    assert bound == expected
    assert messages


def test_activation_only_for_approved_session_and_action(wire):
    p, obj, bound = wire
    active = []
    obj.activated.connect(lambda: active.append(True))
    obj.configure()
    wait(lambda: bound)
    for conn, path, sid, action in [(p.service, ROOT, '/', ACTION), (p.service, ROOT, p.session, 'other'),
                                    (p.service, '/elsewhere', p.session, ACTION), (obj._bus, ROOT, p.session, ACTION),
                                    (p.service, ROOT, p.session, ACTION)]:
        conn.emit_signal(None, path, IFACE, 'Activated', V('(osta{sv})', (sid, action, 0, {})))
    wait(lambda: active)
    assert active == [True]


def test_reconfigure_preserves_binding_and_observes_changes(wire):
    p, obj, bound = wire
    obj.restore()
    wait(lambda: bound)
    session = p.session
    obj.configure()
    wait(lambda: any(m == 'ConfigureShortcuts' for m, _ in p.calls))
    assert p.session == session
    assert not any(m == 'BindShortcuts' for m, _ in p.calls)
    p.service.emit_signal(None, ROOT, IFACE, 'ShortcutsChanged', V('(oa(sa{sv}))', (session, [])))
    wait(lambda: bound == [True, False])


def test_close_pending_ends_interaction_and_ignores_late_completion(wire):
    p, obj, bound = wire
    p.response = None
    obj.configure()
    wait(lambda: any(m == 'BindShortcuts' for m, _ in p.calls))
    old_request, old_session = p.request, p.session
    obj.close()
    wait(lambda: {old_request, old_session} <= set(p.closed))
    p.service.emit_signal(None, old_request, REQ, 'Response', V('(ua{sv})', (0, {'shortcuts': V('a(sa{sv})', [])})))
    p.response = 0
    obj.configure()
    wait(lambda: bound)
    assert bound == [True]
    assert old_session != p.session


def test_v1_reconfigure_explains_desktop_settings_without_losing_binding(wire):
    p, obj, bound = wire
    p.v1 = True
    obj.restore()
    wait(lambda: bound)
    messages = []
    obj.status.connect(messages.append)
    obj.configure()
    wait(lambda: any('settings' in s.lower() for s in messages))
    assert bound == [True]
    assert p.closed == []


def test_session_closed_can_be_restored_without_overwriting_opt_in(wire):
    p, obj, bound = wire
    obj.restore()
    wait(lambda: bound)
    messages = []
    obj.status.connect(messages.append)
    p.service.emit_signal(None, p.session, SESSION, 'Closed', V('(a{sv})', ({},)))
    wait(lambda: messages)
    obj.restore()
    wait(lambda: bound == [True, True])


def test_reports_desktop_assigned_trigger(wire):
    p, obj, bound = wire
    messages = []
    obj.status.connect(messages.append)
    obj.configure()
    wait(lambda: bound)
    assert any('Meta+P' in s for s in messages)


@pytest.mark.parametrize('error, expected', [('org.freedesktop.portal.Error.NotAllowed', [False]),
                                            ('org.freedesktop.DBus.Error.ServiceUnknown', [])])
def test_explicit_permission_denial_vs_transport_failure(wire, error, expected):
    p, obj, bound = wire
    messages = []
    obj.status.connect(messages.append)
    p.error = error
    obj.restore()
    wait(lambda: messages)
    assert bound == expected


def test_close_during_registration_never_opens_picker(wire):
    p, obj, bound = wire
    p.export(ROOT, interface('org.freedesktop.host.portal.Registry', [
        ('Register', ['s', 'a{sv}'], []),
    ]))
    obj.configure()
    obj.close()
    wait(lambda: p.registered)
    obj.restore()
    wait(lambda: bound)
    assert [m for m, _ in p.calls if m != 'Register'] == ['CreateSession', 'ListShortcuts']


def test_close_immediately_after_create_releases_new_session(wire):
    p, obj, bound = wire
    # Start at the session boundary, after the registry handshake.
    obj._registration_done = True
    obj.configure()
    obj.close()
    wait(lambda: p.session and p.session in p.closed)
    assert bound == []
    assert not any(m == 'BindShortcuts' for m, _ in p.calls)


def test_portal_exit_finishes_pending_request_without_revoking_opt_in(wire):
    p, obj, bound = wire
    p.response = None
    messages = []
    obj.status.connect(messages.append)
    obj.configure()
    wait(lambda: any(m == 'BindShortcuts' for m, _ in p.calls))
    p.service.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus', 'ReleaseName',
                        V('(s)', (NAME,)), None, 0, 1000, None)
    wait(lambda: messages)
    assert bound == []

MEDIA = 'toggle-media-routing'


def test_media_setup_keeps_existing_cycle_and_routes_only_its_own_key(wire):
    p, obj, bound = wire
    obj.restore()
    wait(lambda: bound)
    p.ids = [ACTION, MEDIA]
    seen = []
    obj.activated.connect(lambda: seen.append('cycle'))
    obj.media_activated.connect(lambda: seen.append('media'))
    obj.configure_media()
    wait(lambda: len(bound) == 2)
    request = dict(p.calls)['BindShortcuts'][1]
    assert [s[0] for s in request] == [ACTION, MEDIA]
    for key in (MEDIA, ACTION):
        p.service.emit_signal(None, ROOT, IFACE, 'Activated', V('(osta{sv})', (p.session, key, 1, {})))
    wait(lambda: len(seen) == 2)
    assert seen == ['media', 'cycle']
    obj.configure_media()
    wait(lambda: any(m == 'ConfigureShortcuts' for m, _ in p.calls))


def test_media_only_does_not_request_or_activate_cycle(wire):
    p, obj, bound = wire
    p.ids = [MEDIA]
    seen = []
    obj.activated.connect(lambda: seen.append('cycle'))
    obj.media_activated.connect(lambda: seen.append('media'))
    obj.configure_media()
    wait(lambda: bound)
    assert bound == [False]
    assert [s[0] for s in dict(p.calls)['BindShortcuts'][1]] == [MEDIA]
    for key in (ACTION, MEDIA):
        p.service.emit_signal(None, ROOT, IFACE, 'Activated', V('(osta{sv})', (p.session, key, 1, {})))
    wait(lambda: seen)
    assert seen == ['media']
