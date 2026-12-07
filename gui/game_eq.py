"""Auto game-EQ — detect what game is playing on SteelGame and apply
the matching ASM preset, then restore the user's EQ when the game
closes.

Flow:
  1. `GameWatcher` (QThread) polls `pactl list sink-inputs` every 2 s.
     For each sink-input on SteelGame it pulls `application.name` and
     `application.process.binary` and emits the active set.
  2. `GameProfileManager` listens to the watcher's signal. When a new
     game enters the set:
       - Look up `settings["game_eq_bindings"][name]` (manual override).
       - Fall back to fuzzy-matching `name` against the bundled ASM
         preset filenames (`gui/presets/asm/game/*.json`).
       - If we find a match: snapshot the current Game EQ bands and
         send a `set-eq-channel` to the daemon with the preset's bands.
  3. When the last matched game leaves the set, restore the snapshot
     via another `set-eq-channel`.

Failure modes are silent — fuzzy match below the threshold, daemon
disconnected, missing presets — all leave the user's current EQ
untouched. The toggle in Settings is the single source of truth for
whether any of this runs.
"""

from __future__ import annotations

import difflib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QObject, QThread, QTimer, Signal

from .eq_presets import list_bundled_asm_presets, list_presets
from .settings import save as save_settings

log = logging.getLogger(__name__)

# Matching threshold for fuzzy game-name → preset-name. 0.6 = roughly
# "60 % overlap by SequenceMatcher" — generous enough to match
# "Apex" → "Apex Legends" but tight enough to reject unrelated
# names. Tune up if false positives bite.
_FUZZY_THRESHOLD = 0.62

# Poll cadence. 2 s feels live without being a noticeable load — pactl
# list sink-inputs is cheap (~5 ms typical).
_POLL_INTERVAL_MS = 2000

# How many consecutive empty-games ticks we tolerate before firing the
# exit (and thus a chain respawn back to the user's snapshot). Games
# briefly drop their sink-input during loading screens, cutscenes,
# 3D-positional updates, and audio-focus changes; without this grace
# period each transient blip cycles enter→exit→enter and the EQ chain
# respawns every cycle, audibly glitching the sound.
_EXIT_GRACE_TICKS = 2

# Sink whose audio we'd ideally apply the Game EQ to. We *prefer*
# clients on SteelGame, but the watcher does NOT filter to it —
# many users keep their default sink as the headset and never
# manually route games into SteelGame. Filtering would silently
# drop those cases. We still note SteelGame membership in the
# emitted set so the orchestrator can warn when a matched game
# isn't routed where the EQ would actually take effect.
_GAME_SINK = "SteelGame"


def _normalise(name: str) -> str:
    """Lowercase + strip non-alphanumerics so 'Apex Legends' and
    'apex_legends.exe' compare equal-ish under SequenceMatcher."""
    return re.sub(r"[^a-z0-9]+", "", name.lower())


# Cached normalised-name → display-name index for the bundled Game
# presets. The bundle is read-only at runtime (refreshed only by the
# maintainer via scripts/fetch_asm_presets.py), so building it once
# and memoising is safe and keeps the per-scan matcher cheap.
_asm_index_cache: dict[str, str] | None = None


def _bundled_asm_index() -> dict[str, str]:
    """Map normalised display-name → display-name for every bundled
    Game-channel ASM preset.

    Keyed on the preset's *display name* (the JSON `name` field), NOT
    the filename stem. The two diverge whenever the name contains a
    character the filename sanitiser strips (apostrophe, colon, '!',
    '#') — e.g. file ``Baldurs Gate 3.json`` holds name
    ``Baldur's Gate 3``. Returning the real display name is what lets
    the downstream ``find_preset_bands()`` resolve the preset; keying
    on the stem silently broke auto-EQ for ~23 presets."""
    global _asm_index_cache
    if _asm_index_cache is None:
        _asm_index_cache = {
            _normalise(name): name
            for entry in list_bundled_asm_presets("game")
            if (name := entry.get("name"))
        }
    return _asm_index_cache


@lru_cache(maxsize=4)
def _runtime_aliases(channel: str) -> dict[str, str]:
    """Load runtime application name → preset display name map for
    `channel` from gui/presets/runtime_aliases.json. Returns
    case-insensitive lookup dict (lowercased keys). Returns empty
    dict if the file is missing or malformed — fuzzy match still
    runs as fallback either way."""
    path = Path(__file__).resolve().parent / "presets" / "runtime_aliases.json"
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        log.debug("runtime_aliases.json unavailable: %s", e)
        return {}
    raw = data.get(channel)
    if not isinstance(raw, dict):
        return {}
    # Lowercase keys for case-insensitive lookup. Conflicts (rare —
    # only if the JSON itself has two case-variant entries pointing at
    # different presets) take last-write-wins; log a warning so the
    # contributor notices.
    out: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, str):
            continue
        lk = key.lower()
        if lk in out and out[lk] != value:
            log.warning(
                "runtime_aliases.json: %r case-collision picks %r over %r",
                key, value, out[lk],
            )
        out[lk] = value
    return out


def _exact_alias(identity: str) -> str | None:
    aliases = _runtime_aliases("game")
    key = identity.lower()
    return aliases.get(key) or aliases.get(key + ".exe")


def match_asm_preset(game_name: str) -> str | None:
    """Return the display name of the ASM Game preset that matches
    `game_name`, or None if no match.

    Match order:
      1. Exact case-insensitive lookup in runtime_aliases.json. This
         is the explicit-overrides path — used to fix false positives
         (e.g. fuzzy match accidentally picking 'Podcast' for 'Pod')
         and to map runtime names that don't share the preset's
         filename (e.g. `EldenRing.exe` → `Elden Ring`).
      2. Fall back to fuzzy filename match against bundled ASM
         presets (cutoff 0.62). Catches new games we haven't aliased
         yet.

    The returned name is the plain preset display name as it appears
    in the EQ tab dropdown — callers pass it straight to the existing
    apply path."""
    if not game_name:
        return None

    aliases = _runtime_aliases("game")
    explicit = aliases.get(game_name.lower())
    if explicit:
        return explicit

    target = _normalise(game_name)
    if not target:
        return None
    index = _bundled_asm_index()
    matches = difflib.get_close_matches(
        target, list(index), n=1, cutoff=_FUZZY_THRESHOLD
    )
    if not matches:
        return None
    return index[matches[0]]


def find_preset_bands(preset_name: str) -> list[dict] | None:
    """Look up a preset by display name across the three sources
    (built-in / bundled ASM / user). Returns the bands list, or None
    if the name is unknown."""
    presets = list_presets("game")
    for entry in presets:
        if entry.get("name") == preset_name:
            return list(entry.get("bands") or [])
    # Fallback: tolerate display-name/stem drift so a preset name that
    # was stored in the filename-sanitised form (e.g. a manual alias
    # value "Baldurs Gate 3", or persisted runtime state) still
    # resolves to the real preset "Baldur's Gate 3".
    target = _normalise(preset_name)
    if target:
        for entry in presets:
            if _normalise(entry.get("name", "")) == target:
                return list(entry.get("bands") or [])
    return None


# --------------------------------------------------------------- watcher


@dataclass(frozen=True)
class GameStream:
    name: str
    binary: str
    on_game: bool


class GameWatcher(QThread):
    """Publish candidate streams without separating identity from route."""

    games_changed = Signal(object)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self) -> None:  # noqa: D401 — Qt slot signature
        if not shutil.which("pactl"):
            log.warning("pactl not on PATH; auto game-EQ disabled")
            return
        while not self._stop:
            scanned = self._scan()
            # Always emit so the orchestrator's exit-grace counter
            # increments while games stay empty. Earlier change-only
            # emission stalled `_consecutive_empty_ticks` at 1 forever
            # because the empty→empty transitions never fired.
            if scanned is not None:
                self.games_changed.emit(scanned)
            # msleep yields cooperatively so stop() flips promptly
            # rather than after a full 2-second wait.
            for _ in range(_POLL_INTERVAL_MS // 50):
                if self._stop:
                    return
                self.msleep(50)

    # Apps that aren't games but report sink-inputs we don't want to
    # match against. Skip anything whose binary or name lives in
    # this allow-list-of-skips. Browsers are auto-routed to Media
    # via the daemon already; the rest are noisy false positives
    # (system sounds, voice clients, etc).
    _IGNORED_APPS = frozenset({
        "Spotify", "Discord", "WEBRTC VoiceEngine", "Web Content",
        "Steam", "Steam Voice Settings",
        # Our own EQ test-audio playback. pw-cat fuzzy-matches
        # 'Podcast' at SequenceMatcher ratio ~0.67 (shared p/c/a/t
        # characters), which auto-applied the Podcast preset every
        # time the user pressed Play on a noise/sweep clip. Listing
        # the app name as well as the binary defends against
        # PipeWire variants that surface the friendlier name.
        "pw-cat", "PipeWire pw-cat",
        # Browsers — `application.process.binary` is often empty or
        # mangled when the browser is Flatpak / Snap / sandboxed
        # (e.g. "chromium-bwrap"), so the binary-list check from
        # _IGNORED_BINARIES misses. Listing the friendly application
        # .name strings catches them before the fuzzy-match step
        # has a chance to false-positive on a game preset that
        # happens to share characters (e.g. "Chromium" → fuzzy
        # match on a Horizon preset reported in the wild).
        "Chromium", "Chromium Browser",
        "Firefox", "Mozilla Firefox",
        "Chrome", "Google Chrome",
        "Brave", "Brave Browser", "Brave-browser",
        "Vivaldi", "Opera", "Microsoft Edge",
        "Tor Browser", "LibreWolf", "Zen Browser",
        # Other common audio-producing non-game apps the watcher
        # sees on SteelGame when the user hasn't routed selectively.
        "VLC media player", "VLC", "mpv", "MPV",
        "OBS", "OBS Studio",
        "Telegram Desktop", "Vesktop", "WhatsApp",
        "ALSA plug-in [pulseaudio]", "ALSA plug-in",
    })
    _IGNORED_BINARIES = frozenset({
        "firefox", "firefox-bin", "chromium", "chromium-browser",
        "chrome", "google-chrome", "brave", "brave-browser",
        "spotify", "discord", "vesktop", "telegram-desktop",
        "obs", "OBS", "easyeffects", "pavucontrol", "qpwgraph",
        # Audio test / playback tools — they're not games even when
        # they happen to fuzzy-match an ASM preset name.
        "pw-cat", "pw-play", "paplay", "aplay", "ffplay", "mpv",
        "vlc", "mplayer",
    })

    @staticmethod
    def _scan() -> list[GameStream] | None:
        """Read active streams, or return None on probe failure (not an exit).

        Prefer the resolved sink to a requested node.target. Keep off-route
        streams so the UI can explain how to route game audio.
        """
        try:
            sinks = subprocess.run(
                ["pactl", "list", "sinks", "short"],
                capture_output=True, text=True, timeout=3, env={**os.environ, 'LC_ALL': 'C'},
            )
            r = subprocess.run(
                ["pactl", "list", "sink-inputs"],
                capture_output=True, text=True, timeout=4, env={**os.environ, 'LC_ALL': 'C'},
            )
        except Exception as e:
            log.debug("pactl probe failed: %s", e)
            return None
        if r.returncode != 0:
            return None

        # Build sink-id → name map from the short listing.
        # Format: "<id>\t<name>\t<module>\t<format>\t<state>"
        id_to_name: dict[str, str] = {}
        if sinks.returncode == 0:
            for line in sinks.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) >= 2 and parts[0].isdigit():
                    id_to_name[parts[0]] = parts[1]

        out: list[GameStream] = []
        sink_id: str | None = None
        node_target: str | None = None
        app_name: str | None = None
        app_binary: str | None = None

        ignored_apps = {s.lower() for s in GameWatcher._IGNORED_APPS}
        ignored_bins = GameWatcher._IGNORED_BINARIES

        def flush() -> None:
            binary = re.split(r'[\\/]', app_binary or '')[-1]
            name = app_name or binary
            if not name or binary.lower().removesuffix('.exe') in ignored_bins:
                return
            # ALSA wrappers can label a real game's stream. Never lift
            # browser/media/voice exclusions on the strength of a title.
            if name.lower() in ignored_apps:
                wrapper = name.lower() in {'steam', 'alsa plug-in', 'alsa plug-in [pulseaudio]'}
                if not (wrapper and _exact_alias(binary)):
                    return
            sink_name = id_to_name.get(sink_id) if sink_id else None
            on_game = (sink_name or node_target) in {_GAME_SINK, 'SteelGameEQ'}
            # Per-scan log fires every 2 s × per sink-input on
            # SteelGame — easily 90 lines/min with one game running.
            # DEBUG-only so the journal stays readable; bring it back
            # via STEELVOICEMIX_DEBUG=1.
            log.debug(
                "Game-watcher: app=%r binary=%r sink_id=%s sink_name=%r "
                "node_target=%r → on_game=%s",
                app_name, app_binary, sink_id, sink_name,
                node_target, on_game,
            )
            out.append(GameStream(name, binary, on_game))

        for raw in r.stdout.splitlines():
            stripped = raw.strip()
            if stripped.startswith("Sink Input #"):
                flush()
                sink_id = None
                node_target = None
                app_name = None
                app_binary = None
                continue
            if stripped.startswith("Sink:"):
                rest = stripped[5:].strip()
                if rest.isdigit():
                    sink_id = rest
                continue
            if "=" in stripped:
                key, _, value = stripped.partition("=")
                key = key.strip()
                value = value.strip().strip('"')
                if key == "node.target":
                    node_target = value
                elif key == "application.name" and value:
                    app_name = value
                elif key == "application.process.binary" and value:
                    app_binary = value
        flush()
        return out


# ----------------------------------------------------- profile manager


class GameProfileManager(QObject):
    """Orchestrator that turns watcher events into EQ swaps. Keeps a
    snapshot of the user's pre-game Game-channel bands so the close-
    of-game restore returns to exactly that state — not 'flat', not
    a different preset the user happened to have selected before."""

    # Signal: (game_name, preset_name, on_steel_game). preset_name
    # is None when nothing matched. on_steel_game is False when the
    # detected game isn't routed to SteelGame — the EQ won't take
    # effect until the user moves the stream. UI listens to this
    # to render the live "Currently detected" status line.
    detected_changed = Signal(str, object, bool)

    # Signal: applied preset name, or empty string when no auto
    # preset is currently engaged (snapshot restored). The EQ tab
    # listens to lock the Game-channel controls and surface the
    # active preset in a banner.
    applied_changed = Signal(str)

    # Signal: bands list that the EQ tab should immediately load
    # into its visible state. Emitted alongside applied_changed so
    # the UI updates instantly without waiting for the daemon's
    # eq-bands-changed broadcast roundtrip — preset name AND the
    # actual band values land at the same time.
    bands_to_load = Signal(list)

    def __init__(
        self,
        daemon_client,
        settings: dict,
        eq_state: dict[str, list[dict]],
        parent=None,
    ):
        """`eq_state` is a reference to the EqualizerTab's
        `_bands_by_channel`, used as a live mirror of the daemon's
        per-channel EQ. We read from it at game-start time to take
        the snapshot; we never mutate it (the daemon's broadcast
        events do that)."""
        super().__init__(parent)
        self._daemon = daemon_client
        self._settings = settings
        self._eq_state = eq_state
        # Rehydrate any persisted snapshot from a prior session — used
        # when the GUI is restarted (or the system suspended) before
        # the watcher's exit grace fired and consumed it. Without
        # this, a "close game → suspend immediately" pattern left the
        # daemon's persisted Game EQ stuck on the auto-applied game
        # preset with nothing to restore from on resume.
        persisted_snapshot = settings.get("auto_game_eq_snapshot_bands") or []
        persisted_active = settings.get("auto_game_eq_active_preset") or ""
        self._snapshot_bands: list[dict] | None = (
            list(persisted_snapshot) if persisted_snapshot else None
        )
        self._active_preset: str | None = persisted_active or None
        # On rehydration the daemon may have restarted in between and
        # dropped the auto-applied EQ. Force a re-push the first time
        # the stream selection confirms the same preset is still wanted —
        # without this, `target == self._active_preset` short-circuits
        # _reconcile and the daemon's flat EQ never gets the bands.
        self._rehydrated_needs_reapply: bool = bool(persisted_active)
        self._streams: list[GameStream] = []
        self._last_seen: dict[str, bool] = {}
        # Counts consecutive watcher ticks where no candidate-game
        # client was seen. Used to gate _exit so a transient empty
        # tick (loading screen, cutscene, audio refocus) doesn't
        # respawn the EQ chain unnecessarily.
        self._consecutive_empty_ticks: int = 0
        # Last reconciler-input tuple we logged. Per-tick logs only
        # fire on a change vs this snapshot.
        self._last_reconcile_snapshot: tuple | None = None
        if self._snapshot_bands is not None:
            log.info(
                "Auto game-EQ: rehydrated stale session — preset=%r, "
                "snapshot bands=%d. Will restore on first empty watcher "
                "tick.",
                self._active_preset,
                len(self._snapshot_bands),
            )

    def latest_seen(self) -> dict[str, bool]:
        """Snapshot of the most recent watcher tick. Used by the
        Settings UI to populate the manual-binding dropdown with
        currently-active app names so the user picks the exact
        string PipeWire reports rather than typing it."""
        return dict(self._last_seen)

    def on_games_changed(self, streams: list[GameStream]) -> None:
        self._streams = streams
        self._last_seen = {}
        for stream in streams:
            self._last_seen[stream.name] = self._last_seen.get(stream.name, False) or stream.on_game
        self._reconcile(tick=True)

    def reconcile(self) -> None:
        """Public re-entry point. Called when the toggle flips so
        the manager re-evaluates state immediately (the watcher's
        next tick is up to 2 s away)."""
        self._reconcile()

    def _reconcile(self, tick: bool = False) -> None:
        """Use one stream decision for both the status and the Game bands."""
        auto_on = self._settings.get("auto_game_eq_enabled", False)
        name, target, routed = self._select_stream()
        self.detected_changed.emit(name, target, routed)
        # Track consecutive empty-games ticks so we can grace-period
        # the exit. A single empty tick (game's sink-input disappeared
        # for half a second during a cutscene) shouldn't trigger a
        # chain respawn — that's the audible "jamming" the user
        # reported when game audio shifts position. Reset to 0 on
        # any tick where we DID match a game. A failed poll is not a tick.
        if target:
            self._consecutive_empty_ticks = 0
        elif tick:
            self._consecutive_empty_ticks += 1
        # Reconcile snapshot — only logged when something the
        # reconciler actually decides on changes. Per-tick spam
        # (every 2 s on a quiet desktop) drowned out other logs
        # the user was tailing for unrelated debugging. The
        # transitions themselves (_enter / _switch / _exit) still
        # log at INFO.
        snapshot = (
            bool(auto_on),
            name, target, routed,
            self._active_preset,
            # Bucket empty_ticks so a steadily-growing counter on a
            # quiet desktop doesn't keep firing the log either.
            self._consecutive_empty_ticks // 30,
        )
        if snapshot != self._last_reconcile_snapshot:
            log.debug(
                "Auto game-EQ reconcile: auto_on=%s games=%s active_preset=%r "
                "empty_ticks=%d",
                auto_on, name, self._active_preset,
                self._consecutive_empty_ticks,
            )
            self._last_reconcile_snapshot = snapshot
        if not auto_on:
            if self._active_preset is not None:
                self._exit()
            return
        if target:
            if self._active_preset is None:
                self._enter(name, target)
            elif target != self._active_preset:
                self._switch(name, target)
            elif self._rehydrated_needs_reapply:
                self._reapply(name)
            self._rehydrated_needs_reapply = False
        else:
            # Grace period: only declare the games gone after
            # _EXIT_GRACE_TICKS consecutive empty ticks. Until then,
            # the active preset stays put — sink-input blips during
            # loading screens / cutscenes don't cycle enter→exit→enter
            # and the EQ chain doesn't respawn on every blip.
            if (
                self._active_preset is not None
                and self._consecutive_empty_ticks >= _EXIT_GRACE_TICKS
            ):
                self._exit()

    # ---------------------------------------------------- transitions

    def _select_stream(self) -> tuple[str, str | None, bool]:
        """Ordered manual overrides, exact identities, then friendly-name guesses."""
        streams = sorted(self._streams, key=lambda s: (not s.on_game, s.name, s.binary))
        bindings = self._settings.get("game_eq_bindings") or []
        if isinstance(bindings, dict):
            bindings = [{'game': k, 'preset': v} for k, v in sorted(bindings.items())]
        for entry in bindings:
            if isinstance(entry, dict) and entry.get('preset'):
                for s in streams:
                    if entry.get('game') == s.name:
                        return s.name, entry['preset'], s.on_game
        for s in streams:
            for identity in (s.binary, re.split(r'[\\/]', s.name)[-1]):
                preset = _exact_alias(identity)
                if preset:
                    return identity, preset, s.on_game
        for s in streams:
            label = re.split(r'[\\/]', s.name)[-1].lower().removesuffix('.exe')
            if (label.startswith(('wine', 'proton', 'alsa plug-in', 'steam')) or
                    'launcher' in label or s.name == s.binary):
                continue
            preset = match_asm_preset(s.name)
            if preset:
                return s.name, preset, s.on_game
        if streams:
            return streams[0].name, None, streams[0].on_game
        return '', None, False

    def _apply_preset(
        self, preset_name: str, bands: list, game_label: str
    ) -> None:
        """Push bands to the daemon, sync GUI signals, fire toast.
        Shared by _enter / _switch / _reapply."""
        self._daemon.send_command(
            "set-eq-channel", channel="game", bands=bands,
        )
        self.bands_to_load.emit(bands)
        self.applied_changed.emit(preset_name)

        self._notify(
            f"{game_label} → {preset_name}" if game_label else preset_name
        )

    def _enter(self, name, preset_name) -> None:
        log.info("Auto game-EQ enter: game=%s → preset=%r", name, preset_name)
        if not preset_name:
            return
        bands = find_preset_bands(preset_name)
        if not bands:
            log.warning(
                "Auto game-EQ: preset %r matched but find_preset_bands "
                "returned no bands — preset list source mismatch?",
                preset_name,
            )
            return
        # Snapshot the user's current Game EQ before we overwrite it.
        snapshot = self._eq_state.get("game")
        if isinstance(snapshot, list):
            self._snapshot_bands = deepcopy(snapshot)
        else:
            self._snapshot_bands = None
        # Capture the pre-game preset name so the exit notification
        # can say what we're restoring back to. The orchestrator only
        # sees an opaque snapshot of bands; the EQ tab tracks the
        # named preset and we read it through the same settings dict
        # that the EQ tab persists to.
        self._pre_active_preset = self._settings.get(
            "auto_game_eq_pre_preset", ""
        ) or self._active_preset_at_enter()
        self._settings["auto_game_eq_pre_preset"] = self._pre_active_preset
        self._active_preset = preset_name
        self._persist_runtime_state()
        log.info(
            "Auto game-EQ: sending set-eq-channel game with %d bands "
            "(first band: %s)",
            len(bands), bands[0] if bands else None,
        )
        self._apply_preset(preset_name, bands, name)

    def _switch(self, name, new_preset) -> None:
        if new_preset == self._active_preset or new_preset is None:
            return
        bands = find_preset_bands(new_preset)
        if not bands:
            return
        log.info(
            "Auto game-EQ: switching from %r to %r (games=%s)",
            self._active_preset, new_preset, name,
        )
        self._active_preset = new_preset
        self._persist_runtime_state()
        self._apply_preset(new_preset, bands, name)

    def _reapply(self, name) -> None:
        """Re-push the active preset's bands to the daemon without
        re-snapshotting. Triggered when the GUI rehydrates a prior
        session whose daemon may have lost the EQ across a restart."""
        preset_name = self._active_preset
        if not preset_name:
            return
        bands = find_preset_bands(preset_name)
        if not bands:
            log.warning(
                "Auto game-EQ: rehydrated preset %r no longer resolvable; "
                "skipping reapply",
                preset_name,
            )
            return
        log.info(
            "Auto game-EQ: re-applying rehydrated preset %r (daemon may "
            "have lost it across a restart)",
            preset_name,
        )
        self._apply_preset(preset_name, bands, name)

    def _exit(self) -> None:
        if self._snapshot_bands is None:
            self._active_preset = None
            self._settings["auto_game_eq_pre_preset"] = ""
            self._persist_runtime_state()
            self.applied_changed.emit("")
            return
        log.info("Auto game-EQ: restoring user's pre-game Game EQ")
        snapshot = self._snapshot_bands
        self._daemon.send_command(
            "set-eq-channel", channel="game",
            bands=snapshot,
        )
        self.bands_to_load.emit(snapshot)
        # Notification: name what we're restoring to so the user
        # gets confirmation that their pre-game tuning is back, not
        # just "EQ changed".
        pre = self._settings.get("auto_game_eq_pre_preset", "") or "default"
        self._notify(f"Restored: {pre}")
        self._snapshot_bands = None
        self._active_preset = None
        self._settings["auto_game_eq_pre_preset"] = ""
        self._persist_runtime_state()
        self.applied_changed.emit("")

    def _active_preset_at_enter(self) -> str:
        """Try to read the user's currently-selected named preset from
        settings.json — the EQ tab persists the active per-channel
        preset under `eq_active_preset_by_channel` (best-effort key
        name; fallback to empty string)."""
        active = self._settings.get("eq_active_preset_by_channel") or {}
        if isinstance(active, dict):
            return str(active.get("game", ""))
        return ""

    def _notify(self, body: str) -> None:
        """Emit a desktop notification via notify-send when the user
        has Auto Game-EQ notifications enabled. Same transport the
        Rust daemon uses for connect/disconnect — surfaces in the
        system notification centre, not a transient Qt toast."""
        if not self._settings.get("notify_auto_game_eq", True):
            return
        if not shutil.which("notify-send"):
            return
        try:
            subprocess.Popen(
                [
                    "notify-send",
                    "--app-name=SteelVoiceMix",
                    "--icon=steelvoicemix",
                    "--expire-time=4000",
                    # `--` terminates option parsing: `body` embeds an
                    # attacker-controllable PipeWire application.name, so
                    # without this a name beginning with '-' would be
                    # parsed as a notify-send flag.
                    "--",
                    "Auto EQ",
                    body,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as e:
            log.debug("notify-send failed: %s", e)

    def _persist_runtime_state(self) -> None:
        """Mirror the in-memory snapshot/active-preset to settings.json
        so a GUI restart (or a suspend that lets the watcher's exit
        grace expire after an unexpected GUI restart) can pick up
        where we left off and still restore the user's pre-game EQ.

        Cheap — settings.save is a small JSON write — and only fires
        on the rare _enter / _switch / _exit transitions, never per
        watcher tick."""
        self._settings["auto_game_eq_active_preset"] = self._active_preset or ""
        self._settings["auto_game_eq_snapshot_bands"] = (
            list(self._snapshot_bands) if self._snapshot_bands else []
        )
        try:
            save_settings(self._settings)
        except Exception as e:  # don't crash the auto-EQ flow on a settings I/O blip
            log.warning("Auto game-EQ: persist runtime state failed: %s", e)
