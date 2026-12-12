# SteelVoiceMix

> [!WARNING]
> **This independent project is not affiliated with SteelSeries. Use hardware controls at your own risk.**

Use the **SteelSeries Arctis Nova Pro Wireless** base station’s ChatMix dial on Linux. Turn the dial to balance a game against voice chat without leaving the game. SteelVoiceMix uses PipeWire and runs as a user service. Fedora KDE is the primary supported desktop.

[Install on Fedora](#install-on-fedora) · [Set up audio](#set-up-audio) · [Releases](https://github.com/Ibrahim-Aldhaheri/SteelVoiceMix/releases) · [Report a problem](https://github.com/Ibrahim-Aldhaheri/SteelVoiceMix/issues)

![SteelVoiceMix Home showing headset battery, Game and Chat levels, and active sound features](screenshots/main-window.png)

## Install on Fedora

Connect the base station over USB. Install the stable package and start both user services, without `sudo` for the `systemctl` commands:

```bash
sudo dnf copr enable abokhalil/steelvoicemix
sudo dnf install steelvoicemix
systemctl --user daemon-reload
systemctl --user enable --now steelvoicemix steelvoicemix-gui
```

Already installed? Run `sudo dnf upgrade --refresh steelvoicemix`. Restart the services when you can briefly interrupt audio:

```bash
systemctl --user restart steelvoicemix steelvoicemix-gui
```

## Set up audio

1. In your desktop’s sound settings, set **SteelGame** as the default output. Games, music and browsers will follow it unless you assign them elsewhere.
2. Choose **SteelChat** as the output in Discord or your voice app. Start a call and play game audio, then turn the ChatMix dial. The overlay shows both levels.
3. To keep music independent of the dial, open **Sinks → Add Media** and select **SteelMedia** for the player in your desktop mixer. **Advanced routing and volume** can also route supported browsers and media players automatically.

![ChatMix volume overlay](screenshots/dial-overlay.png)

### Switch just your browser between Game and Media

Keep **SteelGame** as the default. In **Sinks**, click **Add Media** if needed. If you enabled automatic routing for all browsers and players, turn it off under **Advanced routing and volume** first.

1. Play something in the browser, open **Choose apps**, check the browser and save. You can also add an idle app by executable name.
2. Click **Switch to Media** or use **Set up Media shortcut** to assign a separate desktop shortcut. Leave the GUI running in the tray for the shortcut.
3. Press the same shortcut again to return to **Game**. This affects all matching audio streams, including new tabs, not the system default. The app list and routing choice survive a restart.

### Tune each output

In **Equalizer**, choose a channel and a preset or adjust the ten bands. The daemon saves each channel’s settings across restarts. **Auto Game EQ** can switch presets for detected games, including games running through Proton.

![Equalizer showing the Game channel, Auto Game EQ and the band controls](screenshots/equalizer.png)

### Set up virtual surround

In **Surround**, choose the built-in profile or a compatible HRIR WAV file. Enable virtual surround and send the game’s audio to **SteelSurround**. Select a speaker on the map or by name, then use **Test speaker** to check its level. The map adjusts levels, not speaker positions.

![Surround with the front-right speaker selected and controls for level, mute, solo and test](screenshots/surround.png)

### Cycle outputs from the keyboard

Go to **Settings → Default-sink Cycle Shortcut → Set up system-wide shortcut**. Choose a key combination in your desktop’s permission dialog. Keep the GUI running, either open or in the tray. The shortcut changes the **system default**, not just one application.

The order is **Game → Chat → Media → HDMI**. Unavailable and excluded outputs are skipped. If your desktop lacks the GlobalShortcuts portal, use **Copy command** to bind `steelvoicemix-cli sink cycle` in desktop settings instead. Use only one method per key combination.

![Settings showing shortcut setup, output exclusions, startup and overlay preferences](screenshots/settings.png)

### Microphone and base station

Use **Microphone** to check your voice and configure processing. **Deck** keeps hardware writes off until you explicitly enable them. The Home page distinguishes the background service connection from headset availability.

## Switch release channels

Both COPR repositories provide `steelvoicemix`. Enable only one at a time. To test a beta from stable:

```bash
sudo dnf copr disable abokhalil/steelvoicemix
sudo dnf copr enable abokhalil/steelvoicemix-dev
sudo dnf distro-sync --refresh steelvoicemix
```

To return to stable:

```bash
sudo dnf copr disable abokhalil/steelvoicemix-dev
sudo dnf copr enable abokhalil/steelvoicemix
sudo dnf distro-sync --refresh steelvoicemix
```

## Troubleshooting

If the outputs are missing, check the USB connection and the daemon log first. If the shortcut picker is unavailable, check the GUI service and make sure your desktop provides the XDG GlobalShortcuts portal and Python Gio.

```bash
systemctl --user status steelvoicemix steelvoicemix-gui
journalctl --user -u steelvoicemix -u steelvoicemix-gui -b -n 80
```

## Build from source

The Rust daemon handles USB HID, PipeWire routing and settings. The optional PySide6 GUI connects through `$XDG_RUNTIME_DIR/steelvoicemix.sock`. Install the build dependencies for your distribution, then use the source installer instead of the RPM.

### Build Dependencies

```bash
# Fedora
sudo dnf install cargo hidapi-devel pulseaudio-utils libnotify

# Ubuntu/Debian
sudo apt install cargo libhidapi-dev pulseaudio-utils libnotify-bin
```

### From source

```bash
git clone https://github.com/Ibrahim-Aldhaheri/SteelVoiceMix.git
cd SteelVoiceMix
./install.sh
```

The install script will:
1. Check runtime dependencies (fails if `pw-loopback` is missing)
2. Build the Rust binary with `cargo build --release`
3. Install udev rules for non-root HID access
4. Install the binary to `~/.local/bin/`
5. Enable the systemd user service

**Headless install (no GUI, tray, or overlay)** — for GNOME without tray extensions, Sway/i3, or servers:

```bash
./install.sh --no-gui
```

Only the daemon, systemd service, and udev rule get installed. The ChatMix dial still works end-to-end; you manage audio routing from your DE's audio settings or `pavucontrol`.

For the GUI, install PySide6. For global shortcuts, also install PyGObject and your desktop’s portal backend. Use `DEBUG=1 ./install.sh` to diagnose installation problems.

## Development

Run `scripts/check.sh` for the Rust build, tests, Clippy, GUI tests and translation validation. Install PySide6, pytest, Python Gio and `dbus-daemon` for full GUI and portal coverage.

The screenshots above are real Qt views with simulated headset readings. To regenerate them without a headset, the capture script uses temporary settings and disables the daemon and update checks:

```bash
python3 scripts/capture-gui-screenshots.py
```

## Uninstall

For the RPM, run `sudo dnf remove steelvoicemix`. For a source installation, run `./uninstall.sh` from the checkout.

## Acknowledgments

SteelVoiceMix builds on the work of three upstream projects whose protocol
decoding, sink-routing patterns, and feature designs informed this codebase:

- [**nova-chatmix-linux**](https://github.com/Dymstro/nova-chatmix-linux) by **Dymstro** — reverse-engineered the SteelSeries Arctis Nova Pro Wireless USB HID protocol. Without their work, none of the Linux-side ChatMix tooling for this device would exist.
- [**Linux-Arctis-Manager**](https://github.com/elegos/Linux-Arctis-Manager) by **elegos** — the original open-source Linux ChatMix *manager* for the SteelSeries Arctis line. The HID command set, ChatMix dial decoding, and the `module-null-sink` + `module-loopback` virtual-sink pattern all originate from this project.
- [**Arctis Sound Manager**](https://github.com/loteran/Arctis-Sound-Manager) by **loteran** — a comprehensive fork of Linux-Arctis-Manager that pioneered the multi-channel mixer (Game / Chat / Media / HDMI), parametric EQ, OLED weather widget, and the HeSuVi-based spatial audio pipeline. SteelVoiceMix's multi-channel and OLED enhancements were designed with reference to ASM.

## License

[GPL-3.0-only](LICENSE).

SteelVoiceMix is licensed under the GNU General Public License, version 3,
in alignment with the broader Linux audio ecosystem (PipeWire is LGPL,
JACK is LGPL, the GNU userland is mostly GPL) and the upstream projects
whose work made this possible (Linux-Arctis-Manager and Arctis Sound
Manager are both GPL-3.0). If you fork or build on this code, your
derivative work must also be GPL-3.0-compatible.