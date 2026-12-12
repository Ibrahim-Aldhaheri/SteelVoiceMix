//! Poll PulseAudio sink inputs on a dedicated worker. Socket updates wake it
//! immediately; a bounded notification channel coalesces rapid changes. Only
//! copy policy under the mixer lock, never hold it across pactl calls.

use std::collections::HashSet;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::thread;
use std::time::Duration;

use log::{debug, info, warn};
use serde::Deserialize;

use crate::audio::{GAME_SINK, MEDIA_SINK};
use crate::lockext::LockExt;
use crate::mixer::MixerState;

/// Legacy opt-in only. Never extend the explicit selection with this list.
const DEFAULT_MATCH_BINARIES: &[&str] = &[
    "firefox",
    "firefox-bin",
    "chromium",
    "chromium-browser",
    "brave",
    "brave-browser",
    "librewolf",
    "vivaldi",
    "google-chrome",
    "chrome",
    "mpv",
    "vlc",
    "haruna",
    "celluloid",
    "smplayer",
];

const POLL_INTERVAL: Duration = Duration::from_secs(5);

/// Subset of pactl's JSON sink-input output we actually need.
#[derive(Debug, Deserialize)]
struct SinkInput {
    index: u32,
    sink: u32,
    properties: SinkInputProps,
}

#[derive(Debug, Deserialize)]
struct SinkInputProps {
    #[serde(rename = "application.process.binary", default)]
    process_binary: Option<String>,
    #[serde(rename = "application.name", default)]
    name: Option<String>,
}

pub type RouterWake = mpsc::SyncSender<()>;

pub fn spawn_router(state: Arc<Mutex<MixerState>>, running: Arc<AtomicBool>) -> RouterWake {
    let (wake, updates) = mpsc::sync_channel(1);
    let mut previous = state.lock_or_recover().media_apps.clone();
    thread::spawn(move || {
        let mut seen = HashSet::new();
        while running.load(Ordering::Relaxed) {
            let (legacy, apps, to_media) = {
                let st = state.lock_or_recover();
                (
                    st.auto_route_browsers,
                    st.media_apps.clone(),
                    st.media_to_media,
                )
            };
            if !legacy {
                seen.clear();
            }
            if legacy || !apps.is_empty() || !previous.is_empty() {
                // A slow pactl listing can straddle an explicit policy switch.
                // Never apply a stale browser rule to the returned snapshot.
                let current = || {
                    let st = state.lock_or_recover();
                    st.auto_route_browsers == legacy
                        && st.media_apps == apps
                        && st.media_to_media == to_media
                };
                match scan_and_route(legacy, &apps, to_media, &previous, &mut seen, current) {
                    Ok(()) => previous.clone_from(&apps),
                    Err(e) => debug!("auto-route scan error: {e}"),
                }
            }
            let interval = if apps.is_empty() && previous.is_empty() {
                POLL_INTERVAL
            } else {
                Duration::from_millis(500)
            };
            if matches!(
                updates.recv_timeout(interval),
                Err(mpsc::RecvTimeoutError::Disconnected)
            ) {
                break;
            }
        }
    });
    wake
}

fn scan_and_route(
    legacy: bool,
    apps: &[String],
    to_media: bool,
    previous: &[String],
    seen: &mut HashSet<u32>,
    current: impl Fn() -> bool,
) -> Result<(), String> {
    let (media, game_exists) = routing_sinks()?;
    let Some(media) = media else { return Ok(()) };
    let inputs = list_sink_inputs()?;
    if legacy {
        seen.retain(|id| inputs.iter().any(|input| input.index == *id));
    }
    let mut retry = false;
    for input in inputs {
        let binary = input
            .properties
            .process_binary
            .as_deref()
            .filter(|b| !b.is_empty());
        let Some(id) = binary.or(input.properties.name.as_deref()) else {
            continue;
        };
        let selected = apps.iter().any(|app| app == id);
        let browser = legacy
            && binary.is_some_and(|name| {
                DEFAULT_MATCH_BINARIES
                    .iter()
                    .any(|b| name.eq_ignore_ascii_case(b))
            });
        // Legacy routing acts only on first sight so manual overrides stick.
        if browser && !seen.insert(input.index) {
            continue;
        }
        let target = if browser || (selected && to_media) {
            if input.sink == media {
                continue;
            }
            MEDIA_SINK
        } else if input.sink == media && (selected || previous.iter().any(|app| app == id)) {
            // Reconcile deselections once, never take an app off another device.
            if !game_exists {
                retry = true;
                continue;
            }
            GAME_SINK
        } else {
            continue;
        };
        if !current() {
            return Err("routing policy changed during scan".into());
        }
        info!("Auto-routing sink-input #{} to {}", input.index, target);
        if let Err(e) = move_sink_input(input.index, target) {
            warn!("Failed to move stream #{}: {e}", input.index);
            retry |= target == GAME_SINK;
        }
    }
    if retry {
        return Err("Game routing incomplete".into());
    }
    Ok(())
}

fn list_sink_inputs() -> Result<Vec<SinkInput>, String> {
    let output = Command::new("pactl")
        .args(["-f", "json", "list", "sink-inputs"])
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .output()
        .map_err(|e| format!("spawn pactl: {e}"))?;
    if !output.status.success() {
        return Err("pactl list sink-inputs returned non-zero".into());
    }
    serde_json::from_slice::<Vec<SinkInput>>(&output.stdout).map_err(|e| format!("parse json: {e}"))
}

fn routing_sinks() -> Result<(Option<u32>, bool), String> {
    let output = Command::new("pactl")
        .args(["list", "short", "sinks"])
        .output()
        .map_err(|e| format!("spawn pactl: {e}"))?;
    if !output.status.success() {
        return Err("pactl list short sinks returned non-zero".into());
    }
    let mut media = None;
    let mut game_exists = false;
    for line in String::from_utf8_lossy(&output.stdout).lines() {
        let mut fields = line.split_whitespace();
        let index = fields.next().and_then(|n| n.parse().ok());
        match fields.next() {
            Some(MEDIA_SINK) => media = index,
            Some(GAME_SINK) => game_exists = index.is_some(),
            _ => {}
        }
    }
    Ok((media, game_exists))
}

fn move_sink_input(input_id: u32, sink_name: &str) -> Result<(), String> {
    let status = Command::new("pactl")
        .args(["move-sink-input", &input_id.to_string(), sink_name])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .map_err(|e| format!("spawn pactl move: {e}"))?;
    if !status.success() {
        return Err("pactl move-sink-input returned non-zero".into());
    }
    Ok(())
}
