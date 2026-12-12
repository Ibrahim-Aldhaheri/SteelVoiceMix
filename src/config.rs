//! Persistent daemon state (separate from the GUI's settings.json).
//!
//! Stored at `$XDG_CONFIG_HOME/steelvoicemix/daemon.json`. Owned
//! exclusively by the Rust daemon — the Python GUI signals its
//! preferences over the socket instead of touching this file.

use std::fs;
use std::io::Write;
use std::path::PathBuf;

use serde::{Deserialize, Serialize};

use crate::protocol::{
    AncMode, EqState, MicGain, MicState, PmShutdown, VolumeBoostState, WirelessMode,
};

/// What the daemon remembers across restarts. Most fields default to
/// "off" so a fresh install doesn't surprise users with extra output
/// devices. The exception is `surround_enabled`, which is on by
/// default — see its field comment.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DaemonState {
    #[serde(default)]
    pub media_sink_enabled: bool,
    #[serde(default)]
    pub hdmi_sink_enabled: bool,
    /// When true, the routing thread auto-moves browser/media-player
    /// sink-inputs to SteelMedia (so they bypass the ChatMix dial).
    /// Off by default — opt-in to avoid surprising users.
    #[serde(default)]
    pub auto_route_browsers: bool,
    #[serde(default)]
    pub media_apps: Vec<String>,
    #[serde(default)]
    pub media_to_media: bool,
    /// When true, EQ filter chains are inserted on Game + Chat at
    /// startup. Toggling this re-runs the loopback-swap dance.
    /// Default ON — most users coming in from Sonar / EasyEffects
    /// expect EQ-out-of-the-box; the GUI's preset combo lets them
    /// pick a tuning right away. The chain at flat-bands is a
    /// no-op cost-wise.
    #[serde(default = "default_true")]
    pub eq_enabled: bool,
    /// Full per-band EQ state for both channels. Each channel carries
    /// 10 `EqBand`s (freq / Q / gain / type / enabled). Default = flat
    /// passthrough at standard graphic-EQ frequencies. Preset JSONs in
    /// the `parametricEQ.filter1..filter10` shape map directly here.
    #[serde(default, alias = "eq_gains")]
    pub eq_state: EqState,
    /// Whether the SteelSurround virtual 7.1 sink + HRIR convolver
    /// chain is loaded. ON by default — anyone running this app has an
    /// Arctis Nova Pro Wireless and will benefit from binaural surround
    /// out of the box. The GUI auto-applies the bundled HRIR file
    /// (gui/data/hrir/EAC_Default.wav) on first launch so this flag
    /// has something to bind to. Users who don't want it can disable
    /// it from the Surround tab.
    #[serde(default = "default_surround_enabled")]
    pub surround_enabled: bool,
    /// Path to the user-supplied HRIR WAV (HeSuVi-style 14-channel).
    /// `None` until the user picks a file via the GUI; surround can't
    /// be enabled while this is `None`.
    #[serde(default)]
    pub surround_hrir_path: Option<PathBuf>,
    /// Microphone capture-side processing state (noise gate, NR, AI
    /// NC). Each feature persists independently; daemon spawns one
    /// LADSPA filter chain covering whichever combination is on.
    #[serde(default)]
    pub mic_state: MicState,
    /// One-shot migration marker: when False on startup, the daemon
    /// overwrites `mic_state` with MicState::default() (which enables
    /// the noise gate at strength 60 — the Arctis Nova Pro is hot)
    /// and flips this to True. Pre-existing user configs that have
    /// never touched the mic features get the new sensible defaults
    /// once; users who later disable the gate stay disabled across
    /// restarts.
    #[serde(default)]
    pub mic_default_applied: bool,
    /// Headset hardware sidetone level (0..=128, normalised; daemon
    /// maps to the device's 4-step internal setting). Persisted so
    /// the daemon can restore it on reconnect — the headset's EEPROM
    /// already remembers across power cycles, but we re-send on each
    /// connect to handle the case where the user switched between
    /// machines.
    #[serde(default = "default_sidetone_level")]
    pub sidetone_level: u8,
    /// Whether the daemon emits desktop notifications via notify-send
    /// on connect/disconnect events. Defaults true (consistent with
    /// the legacy --no-notify CLI flag's "off-only" semantics).
    #[serde(default = "default_notifications_enabled")]
    pub notifications_enabled: bool,
    /// Per-channel digital volume boost. Disabled by default on every
    /// channel. When enabled, the daemon multiplies the chatmix-derived
    /// volume by `multiplier_pct / 100` before passing to pactl.
    #[serde(default)]
    pub volume_boost: VolumeBoostState,
    /// Last-known chatmix dial position. Persisted so a daemon restart
    /// (systemd, crash, suspend-then-failed-resume) doesn't reset the
    /// sinks to 100%/100% just because the wireless firmware's
    /// dial-query reply is hit-or-miss. Wired up via:
    ///   - written on every HidEvent::ChatMix event in the mixer,
    ///   - re-read on startup and used as MixerState's initial value
    ///     (fallback for resolve_initial_dial when get_chatmix is silent).
    ///
    /// Defaults to 50/50 — a balanced split — for first-run installs.
    #[serde(default = "default_chatmix_half")]
    pub game_vol: u8,
    #[serde(default = "default_chatmix_half")]
    pub chat_vol: u8,
    /// Base-station OLED brightness, 1..=10. Re-applied to the
    /// device on every connect — the headset firmware does NOT
    /// remember this across power cycles, so the daemon must push
    /// it after each reconnect.
    #[serde(default = "default_oled_brightness")]
    pub oled_brightness: u8,
    /// Headset ANC mode (off / transparent / on). Re-applied on
    /// every reconnect.
    #[serde(default)]
    pub anc_mode: AncMode,
    /// Transparent-mode intensity level (1..=10). Re-applied on
    /// every reconnect.
    #[serde(default = "default_anc_transparent_level")]
    pub anc_transparent_level: u8,
    /// 2.4 GHz wireless mode. Re-applied on every reconnect, but the
    /// daemon compares-and-skips when it would re-write the same
    /// value to avoid bouncing the wireless link unnecessarily.
    #[serde(default)]
    pub wireless_mode: WirelessMode,
    /// Audio gain (Low/High). Re-applied on every reconnect.
    #[serde(default)]
    pub mic_gain: MicGain,
    /// Mic volume 1..=10 (1 = mute, 10 = 100%).
    #[serde(default = "default_mic_level")]
    pub mic_volume: u8,
    /// Mic-mute LED brightness 1..=10.
    #[serde(default = "default_mic_level")]
    pub mic_led_brightness: u8,
    /// Auto power-off timer (matches SteelSeries GG default of 30m).
    #[serde(default)]
    pub pm_shutdown: PmShutdown,
    /// Master switch for whether the daemon writes deck-side settings
    /// (OLED brightness, ANC, wireless mode, mic gain/volume/LED,
    /// sidetone) to the device. When false, the daemon stays in
    /// pure-observer mode — reads state from the device for the GUI
    /// but never pushes back. Defaults to false so a fresh install
    /// can't silently override settings the user configured via
    /// SteelSeries GG, headset hardware buttons, or another tool.
    /// Existing users on the dev channel have to flip this on once
    /// after upgrade to keep the old behaviour.
    #[serde(default)]
    pub deck_control_enabled: bool,
}

fn default_chatmix_half() -> u8 {
    50
}

fn default_surround_enabled() -> bool {
    true
}

fn default_sidetone_level() -> u8 {
    0
}

fn default_notifications_enabled() -> bool {
    true
}

fn default_oled_brightness() -> u8 {
    // Matches SteelSeries GG / ASM default for the Nova Pro Wireless.
    // Verified against ASM `settings.py:94`.
    8
}

fn default_anc_transparent_level() -> u8 {
    5
}

fn default_mic_level() -> u8 {
    10
}

fn default_true() -> bool {
    true
}

impl Default for DaemonState {
    fn default() -> Self {
        DaemonState {
            media_sink_enabled: false,
            hdmi_sink_enabled: false,
            auto_route_browsers: false,
            media_apps: Vec::new(),
            media_to_media: false,
            eq_enabled: true,
            eq_state: EqState::default(),
            surround_enabled: default_surround_enabled(),
            surround_hrir_path: None,
            mic_state: MicState::default(),
            mic_default_applied: true,
            sidetone_level: default_sidetone_level(),
            notifications_enabled: default_notifications_enabled(),
            volume_boost: VolumeBoostState::default(),
            game_vol: default_chatmix_half(),
            chat_vol: default_chatmix_half(),
            oled_brightness: default_oled_brightness(),
            anc_mode: AncMode::Off,
            anc_transparent_level: default_anc_transparent_level(),
            wireless_mode: WirelessMode::Speed,
            mic_gain: MicGain::High,
            mic_volume: default_mic_level(),
            mic_led_brightness: default_mic_level(),
            pm_shutdown: PmShutdown::ThirtyMinutes,
            deck_control_enabled: false,
        }
    }
}

#[test]
fn media_routing_survives_restart_and_old_configs() {
    for (json, apps, to_media) in [
        (r#"{"auto_route_browsers":true}"#, vec![], false),
        (r#"{"media_apps":["Firefox"],"media_to_media":true}"#, vec!["Firefox"], true),
    ] {
        let state: DaemonState = serde_json::from_str(json).unwrap();
        let saved = serde_json::to_value(state).unwrap();
        assert_eq!(saved["media_apps"], serde_json::json!(apps));
        assert_eq!(saved["media_to_media"], to_media);
        assert_eq!(saved["auto_route_browsers"], !to_media);
    }
}

fn state_path() -> Option<PathBuf> {
    let base = std::env::var_os("XDG_CONFIG_HOME")
        .map(PathBuf::from)
        .or_else(|| {
            std::env::var_os("HOME").map(|h| PathBuf::from(h).join(".config"))
        })?;
    Some(base.join("steelvoicemix").join("daemon.json"))
}

/// Load saved state, falling back to defaults if the file is missing or
/// malformed. Never panics.
pub fn load() -> DaemonState {
    let Some(path) = state_path() else {
        return DaemonState::default();
    };
    let Ok(contents) = fs::read_to_string(&path) else {
        return DaemonState::default();
    };
    let mut state: DaemonState = serde_json::from_str(&contents).unwrap_or_default();
    if !state.media_apps.is_empty() || state.media_to_media {
        state.auto_route_browsers = false;
    }
    if !crate::protocol::valid_media_apps(&state.media_apps) {
        state.media_apps.clear();
        state.media_to_media = false;
    }
    state
}

/// Write state to disk atomically (tmp + rename). Best effort — we only
/// log on failure so a broken home dir doesn't take down the daemon.
pub fn save(state: &DaemonState) {
    let Some(path) = state_path() else {
        log::warn!("No config directory available; skipping daemon state save");
        return;
    };
    if let Some(parent) = path.parent() {
        if let Err(e) = fs::create_dir_all(parent) {
            log::warn!("Could not create {}: {e}", parent.display());
            return;
        }
    }

    let json = match serde_json::to_string_pretty(state) {
        Ok(s) => s,
        Err(e) => {
            log::warn!("Could not serialize daemon state: {e}");
            return;
        }
    };

    let tmp = path.with_extension("json.tmp");
    let write_result = fs::File::create(&tmp).and_then(|mut f| {
        f.write_all(json.as_bytes())?;
        f.write_all(b"\n")
    });
    if let Err(e) = write_result {
        log::warn!("Could not write {}: {e}", tmp.display());
        return;
    }
    if let Err(e) = fs::rename(&tmp, &path) {
        log::warn!("Could not rename {} -> {}: {e}", tmp.display(), path.display());
    }
}
