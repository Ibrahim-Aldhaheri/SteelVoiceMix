"""Consent-based desktop shortcut using the XDG GlobalShortcuts portal."""
from uuid import uuid4

from PySide6.QtCore import QObject, Signal

try:
    from gi.repository import Gio, GLib
except ImportError:  # Optional on installations without desktop integration.
    Gio = GLib = None

from .settings import APP_NAME

REGISTRY = 'org.freedesktop.host.portal.Registry'
BUS = 'org.freedesktop.portal.Desktop'
ROOT = '/org/freedesktop/portal/desktop'
IFACE = 'org.freedesktop.portal.GlobalShortcuts'
REQUEST = 'org.freedesktop.portal.Request'
SESSION = 'org.freedesktop.portal.Session'
ACTION = 'cycle-default-output'


def _token():
    return 'svm_' + uuid4().hex


class GlobalCycleShortcut(QObject):
    status = Signal(str)
    activated = Signal()
    bound = Signal(bool)

    def __init__(self, parent=None, *, connection=None):
        super().__init__(parent)
        self._bus = connection
        self._registration_done = False
        self._registering = False
        self._session = None
        self._request_path = None
        self._request_sub = 0
        self._subs = []
        self._generation = 0
        self._active = False

    def _call(self, path, iface, method, params, callback=None):
        self._bus.call(BUS, path, iface, method, params, None,
                       Gio.DBusCallFlags.NO_AUTO_START if method == 'Close' else Gio.DBusCallFlags.NONE,
                       -1, None, callback)

    def _handle(self, kind, token):
        sender = self._bus.get_unique_name()[1:].replace('.', '_')
        return f'{ROOT}/{kind}/{sender}/{token}'

    def _request(self, method, signature, args, options, done):
        token = _token()
        opts = {k: GLib.Variant('s', v) for k, v in dict(options, handle_token=token).items()}
        expected = self._handle('request', token)
        self._request_path = expected
        generation = self._generation

        completed = False
        session = self._session

        def response(bus, sender, path, iface, member, params):
            nonlocal completed
            if generation != self._generation or path != self._request_path:
                return
            completed = True
            self._end_request()
            code, results = params.unpack()
            if not code:
                done(results)
            else:
                self.close()
                if code == 1:
                    self.status.emit(self.tr('Shortcut request cancelled.'))
                    self.bound.emit(False)
                else:
                    self.status.emit(self.tr('The desktop could not complete the shortcut request.'))

        def subscribe(path):
            return self._bus.signal_subscribe(BUS, REQUEST, 'Response', path, None, 0, response)

        def replied(bus, result):
            try:
                actual, = bus.call_finish(result).unpack()
            except GLib.Error as exc:
                if generation == self._generation and self._request_path == expected:
                    self._end_request()
                    self.close()
                    self.status.emit(str(exc))
                    if Gio.DBusError.get_remote_error(exc) == 'org.freedesktop.portal.Error.NotAllowed':
                        self.bound.emit(False)
                return
            if generation != self._generation and not completed:
                # Early Close may have reached the service before object export.
                self._call(actual, REQUEST, 'Close', None)
                if method == 'CreateSession':
                    self._call(session, SESSION, 'Close', None)
                return
            if generation == self._generation and self._request_path == expected and actual != expected:
                self._end_request()
                self._request_path = actual
                self._request_sub = subscribe(actual)

        self._request_sub = subscribe(expected)
        self._call(ROOT, IFACE, method, GLib.Variant(signature, (*args, opts)), replied)

    def _end_request(self):
        if self._request_sub:
            self._bus.signal_unsubscribe(self._request_sub)
        self._request_sub = 0
        self._request_path = None

    def restore(self):
        self._start(False)

    def configure(self):
        self._start(True)

    def _start(self, interactive):
        if Gio is None:
            self.status.emit(self.tr('Global shortcuts require Python Gio.'))
            return
        if self._bus is None:
            try:
                self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            except GLib.Error as exc:
                self.status.emit(str(exc))
                return
        if self._request_path or self._registering:
            return
        if self._active:
            if interactive:
                self._configure_existing()
            return
        self._subs.append(self._bus.signal_subscribe(
            'org.freedesktop.DBus', 'org.freedesktop.DBus', 'NameOwnerChanged',
            '/org/freedesktop/DBus', BUS, 0, self._owner_changed))
        self._interactive = interactive
        if self._registration_done:
            self._create_session()
            return

        # A systemd user service has no app-*.scope to identify it. Register
        # the installed desktop basename on this Gio peer before its first
        # portal request; Qt's desktopFileName does not identify a Gio sender.
        generation = self._generation
        self._registering = True

        def registered(bus, result):
            try:
                bus.call_finish(result)
            except GLib.Error:
                # Old portals lack Registry; a desktop launch may also already
                # have an identity. CreateSession remains the permission gate.
                pass
            if generation != self._generation:
                return
            self._registering = False
            self._registration_done = True
            self._create_session()

        self._call(ROOT, REGISTRY, 'Register', GLib.Variant('(sa{sv})', (APP_NAME, {})), registered)

    def _create_session(self):
        session_token = _token()
        # Allow close() to release even a just-created, not-yet-reported session.
        self._session = self._handle('session', session_token)
        self._request('CreateSession', '(a{sv})', (), {'session_handle_token': session_token}, self._created)

    def _owner_changed(self, bus, sender, path, iface, member, params):
        _, old, new = params.unpack()
        if old and old != new:
            self._registration_done = False
            self._end_request()
            self._session = None
            self.close()
            self.status.emit(self.tr('The desktop shortcut service stopped.'))

    def _configure_existing(self):
        generation = self._generation

        def replied(bus, result):
            try:
                bus.call_finish(result)
            except GLib.Error as exc:
                if generation != self._generation:
                    return
                if Gio.DBusError.get_remote_error(exc) == 'org.freedesktop.DBus.Error.UnknownMethod':
                    self.status.emit(self.tr('Change this shortcut in your desktop keyboard settings.'))
                else:
                    self.status.emit(str(exc))

        self._call(ROOT, IFACE, 'ConfigureShortcuts', GLib.Variant('(osa{sv})', (self._session, '', {})), replied)

    def _created(self, results):
        self._session = results['session_handle']
        self._subs.append(self._bus.signal_subscribe(BUS, IFACE, 'Activated', ROOT, None, 0, self._activated))
        self._subs.append(self._bus.signal_subscribe(BUS, IFACE, 'ShortcutsChanged', ROOT, None, 0, self._changed))
        self._subs.append(self._bus.signal_subscribe(BUS, SESSION, 'Closed', self._session, None, 0, self._closed))
        if not self._interactive:
            self._request('ListShortcuts', '(oa{sv})', (self._session,), {}, self._listed)
            return
        shortcut = (ACTION, {'description': GLib.Variant('s', self.tr('Cycle default audio output'))})
        self._request('BindShortcuts', '(oa(sa{sv})sa{sv})', (self._session, [shortcut], ''), {}, self._listed)

    def _activated(self, bus, sender, path, iface, member, params):
        session, action, _, _ = params.unpack()
        if self._active and session == self._session and action == ACTION:
            self.activated.emit()

    def _closed(self, bus, sender, path, iface, member, params):
        if path == self._session:
            self._session = None
            self.close()
            self.status.emit(self.tr('The desktop closed the shortcut session.'))

    def _changed(self, bus, sender, path, iface, member, params):
        session, shortcuts = params.unpack()
        if session == self._session and not self._request_path:
            self._listed({'shortcuts': shortcuts})

    def _listed(self, results):
        shortcut = dict(results['shortcuts']).get(ACTION)
        self._active = shortcut is not None
        if self._active:
            self.status.emit(shortcut.get('trigger_description') or self.tr('Shortcut registered.'))
        else:
            self.close()
            self.status.emit(self.tr('No output shortcut is registered.'))
        self.bound.emit(self._active)

    def close(self):
        self._generation += 1
        self._registering = False
        for sub in self._subs:
            self._bus.signal_unsubscribe(sub)
        self._subs.clear()
        if self._request_path:
            self._call(self._request_path, REQUEST, 'Close', None)
        if self._session:
            self._call(self._session, SESSION, 'Close', None)
        self._end_request()
        self._active = False
        self._session = None
