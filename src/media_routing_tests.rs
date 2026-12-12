use super::*;
use serde_json::{json, Value};
use std::fs;
use std::time::Duration;

#[test]
fn media_routing_rejects_invalid_apps_and_targets() {
    for apps in [
        json!([" "]),
        json!(["a\nb"]),
        json!(["x".repeat(257)]),
        json!(vec!["x"; 129]),
    ] {
        assert!(serde_json::from_value::<ClientCommand>(json!({
            "cmd":"set-media-routing","apps":apps,"to_media":true
        }))
        .is_err());
    }
    assert!(serde_json::from_value::<ClientCommand>(json!({
        "cmd":"set-media-routing","apps":[],"to_media":true,"target":"other"
    }))
    .is_err());
}

// Isolate daemon.json and all audio commands from the machine running cargo test.
#[test]
fn media_routing_socket() {
    if std::env::var_os("SVM_ROUTER_CHILD").is_none() {
        let dir = std::env::temp_dir().join(format!("svm-router-{}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        let status = std::process::Command::new(std::env::current_exe().unwrap())
            .args(["--exact", "media_routing_tests::media_routing_socket"])
            .current_dir(&dir)
            .env_clear()
            .env("SVM_ROUTER_CHILD", "1")
            .env("XDG_CONFIG_HOME", &dir)
            .env("PATH", &dir)
            .status()
            .unwrap();
        fs::remove_dir_all(dir).unwrap();
        assert!(status.success());
        return;
    }
    assert_eq!(
        std::env::var_os("PATH"),
        Some(std::env::current_dir().unwrap().into())
    );
    let state = Arc::new(Mutex::new(MixerState::new(
        true,
        false,
        true,
        vec![],
        false,
        false,
        EqState::default(),
        false,
        None,
        Default::default(),
        0,
        true,
        Default::default(),
        50,
        50,
        8,
        AncMode::Off,
        5,
        WirelessMode::Speed,
        MicGain::High,
        10,
        10,
        PmShutdown::ThirtyMinutes,
        false,
    )));
    let sinks = Arc::new(Mutex::new(SinkManager::new(
        true,
        false,
        false,
        EqState::default(),
        false,
        None,
        Default::default(),
    )));
    use std::os::unix::fs::PermissionsExt;
    fs::write("pactl", r#"#!/bin/sh
case "$*" in
    'list short sinks') printf '1\tSteelGame\n'; if [ -f media ]; then printf '2\tSteelMedia\n'; fi;;
    '-f json list sink-inputs')
        if [ -f hold ]; then
            : > started
            while [ -f hold ]; do /bin/sleep 0.01; done
        fi
        /bin/cat inputs;;
    *) printf '%s\n' "$*" >> moves;;
esac
"#).unwrap();
    fs::set_permissions("pactl", fs::Permissions::from_mode(0o700)).unwrap();
    fs::write("media", "").unwrap();
    fs::write("inputs", r#"[
        {"index":9,"sink":1,"properties":{"application.process.binary":"firefox"}},
        {"index":10,"sink":1,"properties":{"application.process.binary":"Player"}},
        {"index":11,"sink":1,"properties":{"application.process.binary":"player","application.name":"Player"}},
        {"index":12,"sink":1,"properties":{"application.process.binary":"Player-extra"}}
    ]"#).unwrap();
    let running = Arc::new(AtomicBool::new(true));
    let router = spawn_router(state.clone(), running.clone());
    let (tx, rx) = std::sync::mpsc::channel();
    let (server, client) = UnixStream::pair().unwrap();
    client
        .set_read_timeout(Some(Duration::from_secs(2)))
        .unwrap();
    thread::spawn(move || {
        handle_client(
            server,
            state,
            Arc::new(Mutex::new(vec![tx])),
            sinks,
            router,
            running,
        )
    });
    let mut client = BufReader::new(client);
    let mut send = |command: Value| -> Value {
        writeln!(client.get_mut(), "{command}\n{{\"cmd\":\"status\"}}").unwrap();
        let mut line = String::new();
        client.read_line(&mut line).unwrap();
        serde_json::from_str(&line).unwrap()
    };
    let wait_moves = |expected: &str| {
        for _ in 0..100 {
            if fs::read_to_string("moves").unwrap_or_default() == expected {
                return;
            }
            thread::sleep(Duration::from_millis(15));
        }
        assert_eq!(fs::read_to_string("moves").unwrap_or_default(), expected);
    };
    // A persisted legacy rule still works until explicitly replaced.
    wait_moves("move-sink-input 9 SteelMedia\n");
    fs::write("moves", "").unwrap();
    let status = send(json!({"cmd":"set-media-routing", "apps":["Player"], "to_media":true}));
    assert_eq!(status["auto_route_browsers"], false);
    assert_eq!(status["media_apps"], json!(["Player"]));
    assert_eq!(status["media_to_media"], true);
    let events: Vec<_> = rx
        .try_iter()
        .map(|e| serde_json::to_value(e).unwrap())
        .collect();
    assert!(events.contains(&json!({"event":"auto-route-browsers-changed","enabled":false})));
    assert!(events.contains(
        &json!({"event":"media-routing-changed","media_apps":["Player"],"media_to_media":true})
    ));
    wait_moves("move-sink-input 10 SteelMedia\n");
    fs::write(
        "inputs",
        r#"[
        {"index":10,"sink":2,"properties":{"application.process.binary":"Player"}},
        {"index":13,"sink":1,"properties":{"application.name":"Player"}},
        {"index":14,"sink":1,"properties":{"application.process.binary":"firefox"}}
    ]"#,
    )
    .unwrap();
    wait_moves("move-sink-input 10 SteelMedia\nmove-sink-input 13 SteelMedia\n");
    let saved = config::load();
    assert_eq!(saved.media_apps, ["Player"]);
    assert!(saved.media_to_media && !saved.auto_route_browsers);
    config::save(&config::DaemonState {
        auto_route_browsers: true,
        ..saved
    });
    assert!(!config::load().auto_route_browsers);
    fs::write("moves", "").unwrap();
    fs::write(
        "inputs",
        r#"[
        {"index":10,"sink":2,"properties":{"application.process.binary":"Player"}},
        {"index":13,"sink":9,"properties":{"application.name":"Player"}},
        {"index":14,"sink":2,"properties":{"application.process.binary":"firefox"}}
    ]"#,
    )
    .unwrap();
    send(json!({"cmd":"set-media-routing","apps":["Player"],"to_media":false}));
    wait_moves("move-sink-input 10 SteelGame\n");
    fs::write(
        "inputs",
        r#"[
        {"index":20,"sink":2,"properties":{"application.name":"Player"}}
    ]"#,
    )
    .unwrap();
    wait_moves("move-sink-input 10 SteelGame\nmove-sink-input 20 SteelGame\n");
    fs::remove_file("media").unwrap();
    fs::write("moves", "").unwrap();
    fs::write(
        "inputs",
        r#"[{"index":30,"sink":1,"properties":{"application.name":"Player"}}]"#,
    )
    .unwrap();
    send(json!({"cmd":"set-media-routing","apps":["Player"],"to_media":true}));
    thread::sleep(Duration::from_millis(600));
    assert_eq!(fs::read_to_string("moves").unwrap(), "");
    fs::write("media", "").unwrap();
    wait_moves("move-sink-input 30 SteelMedia\n");
    fs::write(
        "inputs",
        r#"[
        {"index":30,"sink":2,"properties":{"application.name":"Player"}},
        {"index":31,"sink":2,"properties":{"application.name":"Other"}}
    ]"#,
    )
    .unwrap();
    send(json!({"cmd":"set-media-routing","apps":[],"to_media":true}));
    wait_moves("move-sink-input 30 SteelMedia\nmove-sink-input 30 SteelGame\n");
    fs::write(
        "inputs",
        r#"[
        {"index":40,"sink":1,"properties":{"application.process.binary":"firefox"}},
        {"index":41,"sink":1,"properties":{"application.name":"Player"}}
    ]"#,
    )
    .unwrap();
    fs::write("moves", "").unwrap();
    fs::write("hold", "").unwrap();
    let status = send(json!({"cmd":"set-auto-route-browsers", "enabled":true}));
    assert_eq!(status["auto_route_browsers"], true);
    assert_eq!(status["media_apps"], json!([]));
    assert_eq!(status["media_to_media"], false);
    for _ in 0..100 {
        if std::path::Path::new("started").exists() {
            break;
        }
        thread::sleep(Duration::from_millis(10));
    }
    assert!(std::path::Path::new("started").exists());
    send(json!({"cmd":"set-media-routing","apps":["Player"],"to_media":true}));
    fs::remove_file("hold").unwrap();
    wait_moves("move-sink-input 41 SteelMedia\n");
    let status = send(json!({"cmd":"reset-state"}));
    assert_eq!(status["media_apps"], json!([]));
    assert_eq!(status["media_to_media"], false);
    assert!(config::load().media_apps.is_empty());
}
