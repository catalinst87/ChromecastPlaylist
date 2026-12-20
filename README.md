# ChromecastPlaylist

**Cast local videos to your TV.** Build a playlist, pick up where you left off, and control
playback from your phone.

[![Version](assets/badges/version.svg)](src/chromecastplaylist/__init__.py) &nbsp;[![Status: alpha](assets/badges/status.svg)](#project-status) &nbsp;[![Python 3.12 or newer](assets/badges/python.svg)](#requirements) &nbsp;[![Platforms: Linux and Windows](assets/badges/platform.svg)](#flatpak-appimage-and-windows-installer) &nbsp;[![MIT license](assets/badges/license.svg)](LICENSE)

<div align="center">

| | | |
| :--- | :--- | :--- |
| [🚀 **Install**](#-install) | [✨ **Features**](#-features) | [📖 **User guide**](#-user-guide) |
| [📱 **Web interface**](#-web-interface) | [🌐 **Web stream**](#-web-stream) | [🔧 **Troubleshooting**](#-troubleshooting) |
| [💻 **Command line**](#-command-line) | [📡 **Device profiles**](#-create-and-share-a-device-profile) | [🔨 **Development**](#-development) |
| [🧱 **Built with**](#-built-with) | | |

</div>

![ChromecastPlaylist in the dark Glass theme, casting Tears of Steel from the Friday Movie Night playlist](assets/screenshots/desktop-glass-dark.png)

*Glass theme in Dark mode* · [See the Default Light theme](assets/screenshots/desktop-default-light.png)

<a name="project-status"></a>

> [!WARNING]
> **Project status.** This alpha application was built primarily with AI coding agents under human direction and
> review. It has automated tests and has been tested on a first-generation Chromecast.
> Security review has been limited to the project’s own testing and review. Use it on a
> trusted network.

## ✨ Features

### 🎬 Playback

&emsp;✅ **Cast local files** to a Chromecast or other Google Cast receiver, with no media server to set up.\
&emsp;✅ **Automatic compatibility.** The app picks Direct, Remux, or Transcode per file. Click the mode badge to see why.\
&emsp;✅ **Resume** each video where you stopped, or jump back with **Library → Continue**.\
&emsp;✅ **Auto-advance** to the next item, with shuffle and repeat.\
&emsp;✅ **Shutdown timer.** Arm **Shut down after current file** from the desktop or web remote, with a cancellable 30-second countdown.

### 📋 Playlists

&emsp;✅ Multiple playlists, switched from the title dropdown.\
&emsp;✅ Drag to reorder. Drop files or folders onto the window.\
&emsp;✅ Import and export M3U.\
&emsp;✅ Library view with a Continue card.

### 💬 Subtitles and audio

&emsp;✅ Embedded tracks and sidecar files: SRT, ASS, SSA, WebVTT, and VobSub.\
&emsp;✅ Text subtitles stream as WebVTT or burn in. Bitmap tracks (PGS, VobSub) burn in.\
&emsp;✅ Preferred languages, plus subtitle timing and style controls.\
&emsp;✅ Upload a subtitle file from the web remote.

### 📱 Remote control

&emsp;✅ **Phone or browser remote** with a QR code and PIN. Off by default.\
&emsp;✅ Transport, volume, device switching, playlists, and track selection.\
&emsp;✅ Browse only the library folders you allow.

### 🌐 Web stream

&emsp;✅ **Send the video playing in your browser** to the TV with the browser extension (Chrome, Brave, Edge).\
&emsp;✅ Episode list with watched marks, **next episode** loaded by your browser, resume per page.

### 🖥️ Desktop

&emsp;✅ Default and Glass themes, each in System, Light, or Dark.\
&emsp;✅ System tray and MPRIS media keys on Linux.\
&emsp;✅ Keyboard shortcuts for common actions.\
&emsp;✅ Device profiling to test what your Chromecast can play.\
&emsp;✅ Command-line tools: probe, plan, cast, play, and a headless mode.

## 🚀 Install

Start with a local copy of the source tree. Run the commands below from the repository root.
ChromecastPlaylist is Linux-first. A Windows installer recipe is available for testing.

### Requirements

- A Chromecast or another Google Cast video receiver on the same local network as your computer.
- Python 3.12+ and [uv](https://docs.astral.sh/uv/getting-started/installation/) for the source
  and command-line installs below. Flatpak and the Windows installer provide their own Python.
- `ffmpeg` and `ffprobe` 4.4 or newer for source runs, wheels, AppImage, and the Windows
  installer (none of them include FFmpeg). On Debian or Ubuntu, install both with
  `sudo apt install ffmpeg`; on Windows, with `winget install Gyan.FFmpeg`. For software H.264 transcoding, text subtitle
  burn-in, and HDR-to-SDR tone mapping, use a build with `libx264`, `libass`, and `libzimg`
  respectively. If needed, set a custom FFmpeg path in **Settings → Appearance → Advanced**.

### Build from source

```bash
uv sync --locked --no-dev
uv run --locked --no-dev chromecastplaylist
```

[Choose a Chromecast and cast your first video ↓](#first-cast)

### Install as a Linux desktop app

Install into an isolated environment to launch the app from anywhere.

```bash
uv tool install .
chromecastplaylist
```

If you use pipx, run `pipx install .` in place of the first command. If the launcher is outside
your shell's `PATH`, run `uv tool update-shell` (or `pipx ensurepath`) and open a new terminal.
To add a desktop menu entry and icons, run `packaging/linux/install-data.sh ~/.local`.

### Flatpak, AppImage, and Windows installer

**Flatpak** builds locally with `flatpak-builder` and uses the Freedesktop runtime's FFmpeg.

```bash
flatpak remote-add --user --if-not-exists flathub https://flathub.org/repo/flathub.flatpakrepo
flatpak install --user flathub org.freedesktop.Sdk//26.08 org.freedesktop.Platform//26.08
flatpak-builder --user --install --force-clean build-flatpak \
    packaging/flatpak/io.github.chromecastplaylist.ChromecastPlaylist.json
flatpak run io.github.chromecastplaylist.ChromecastPlaylist
```

The runtime supports WebVTT subtitles. Text subtitle burn-in and HDR-to-SDR tone mapping require
filters unavailable in this runtime. Flatpak can read your Videos folder by default. See the
packaging guide for access to other folders, runtime details, and the AppImage build recipe.
[Linux packaging](packaging/docs/linux.md)

**AppImage** is a recipe for Linux x86_64. Running the image requires system FFmpeg and FUSE 2.
[AppImage build steps](packaging/docs/linux.md#how-to-build-the-appimage)

**Windows installer** is a Windows 10/11 x64 recipe, checked on Windows 10 (install, start-up,
scanning and casting to a Chromecast). It uses uv, PyInstaller,
and Inno Setup 6. It does not include FFmpeg: install it with `winget install Gyan.FFmpeg`. The
guide covers prerequisites, build steps, FFmpeg, firewall rules, and the optional long paths
setting. [Windows packaging](packaging/docs/windows.md)

## 📖 User guide

### First cast

1. **Connect.** Click the device button at the top of the desktop app (or press `Ctrl+L`) and
   select your Chromecast. If it is missing, choose **Enter IP address...**.
2. **Add videos.** Use **+ Add** to add files, a folder, or an M3U playlist. You can also drag
   files onto the window.
3. **Play.** Double-click a video. When it finishes, the next item starts automatically.

### Desktop views and keyboard shortcuts

| View or action | Shortcut | What it opens |
| --- | --- | --- |
| Playlist | `Ctrl+1` | Playlist editor and title dropdown |
| Queue | `Ctrl+2` | Playback order, including shuffle and repeat |
| Library | `Ctrl+3` | All playlists, the Continue card, and import actions |
| Web stream | `Ctrl+4` | The video sent from your browser and its episodes |
| Settings | `Ctrl+,` | Playback, Appearance, Network, Web stream, and About |
| Select Chromecast | `Ctrl+L` | Device picker |
| Add files / folder | `Ctrl+O` / `Ctrl+Shift+O` | File or folder picker |
| New playlist / rename | `Ctrl+T` / `F2` | Playlist creation or rename |
| Cycle playlists | `Ctrl+Tab` / `Ctrl+Shift+Tab` | Next or previous playlist |
| Subtitles / audio | `S` / `A` | Track menus. Hold Shift to cycle tracks. |
| Subtitle delay and style | `Ctrl+Shift+S` | Timing and appearance controls |

Open **More (…)** for the File, View, and Tools menus. In **Devices**, add a receiver by IP
or pin a capability profile. In **More (…) → File**, choose immediate shutdown with confirmation
or arm shutdown after the current file, which pauses auto-advance.

### Subtitle formats and file naming

- Put sidecar subtitles next to the video. For `Movie.mkv`, use names such as `Movie.srt`,
  `Movie.en.srt`, or `Movie.en.forced.ass`.
- Supported sidecars include SRT, ASS, SSA, WebVTT, and VobSub (`.sub` with `.idx`).
- Text tracks can stream as WebVTT or be burned into the video when needed. Selecting a
  bitmap track such as PGS or VobSub restarts playback with the subtitles burned in.
  Bitmap tracks require manual selection.
- Use the web remote to upload a subtitle file from another device.

### How it works

![Local videos pass through the computer to the Chromecast. A phone or browser sends controls back to the computer.](assets/screenshots/signal-path.png)

Your Chromecast fetches video from the app's local media server. The selected device profile
determines which playback mode the app uses.

- **Direct** serves the original file when its container and tracks are compatible.
- **Remux** repackages compatible streams into a container the Chromecast accepts.
- **Transcode** converts incompatible audio or video as needed with FFmpeg.

## 📱 Web interface

Use your phone or another browser on the same network to control playback, switch devices,
manage playlists, choose audio and subtitle tracks, or browse library folders you allow.

1. On the desktop, enable **More (…) → Tools → Web interface**. You can also enable it from the
   tray or **Settings → Network → Web interface**.
2. Scan the QR code or open the displayed address on your phone.
3. Enter the displayed PIN. Change or regenerate the PIN from the desktop settings.

![Phone remote showing a playlist, playback progress, transport controls, and volume](assets/screenshots/web-phone-dark.png)

*The phone remote works over your local network without internet access.*

> [!WARNING]
> **Network access.** The web interface is off by default and uses plain HTTP when enabled. Use it on a trusted LAN
> and keep its port private to that network. Anyone with the PIN can control playback and load
> media from your allow-listed library folders.

### Headless mode, network settings, and sessions

```bash
chromecastplaylist serve --web
```

The command saves the enabled setting and prints the address. It prints the PIN when one is
first generated. Pass `--pin DIGITS` with 4–12 digits to set your own, and press `Ctrl+C` to stop.

| Setting | Default or behavior |
| --- | --- |
| **Port** | `8765`. Choose a port outside the media server range. |
| **Listen on** | `0.0.0.0` (all IPv4 interfaces). Set a specific local IP to restrict the listener. |
| **Library folders** | Browsing is limited to the folders you add. Playback controls and existing playlists still work with an empty list. |
| **Sessions** | Sessions last up to 30 days. Sign-out ends the current session. Changing the PIN or switching the remote off ends all sessions. Repeated wrong PINs trigger rate limiting. |

## 🌐 Web stream

Send the video that plays in a browser tab to your TV. The ChromecastPlaylist browser extension
captures the stream the page plays (with its subtitles, title, episode and episode list) and
sends it to the desktop app on the same computer; the app casts it like a local file. When an
episode ends, the extension loads the next one in your browser and the TV plays it. The desktop
**Web stream** view (`Ctrl+4`) and the phone remote's **Web stream** tab show what was sent.

**Install the extension** (Chromium browsers: Chrome, Brave, Edge). It ships with the app:

1. Open **Settings → Web stream** in the desktop app. **Install** shows the extension folder,
   with **Copy** and **Show folder**. The app keeps that folder up to date.
2. Open `brave://extensions` (or `chrome://extensions`, `edge://extensions`) and turn on
   **Developer mode**.
3. Click **Load unpacked** and choose that folder.
4. Pin it: click the puzzle icon in the toolbar, then the pin next to ChromecastPlaylist.

After an app update, click the reload arrow on the extension's card in the extensions page.

**Pair the browser.** Start the desktop app, open the extension's panel and click **Connect**.
The app asks you to allow the browser; allow it only if the app shows the same code as the
panel. One browser is paired at a time; disconnect it in **Settings → Web stream** or from the
panel's **More** menu.

**Send a video.** Play a video on a site, then press **Send to app** on the video (or in the
panel, or press `Alt+Shift+Y`). The extension's switch turns everything off: no buttons on
videos and no watching of video requests.

![A demo video page with the extension's Send to app button in the top-right corner of the playing video](assets/screenshots/extension-send-button.png)

*The **Send to app** button appears on the video while it plays.*

<img src="assets/screenshots/extension-panel.png" width="360" alt="Extension panel, connected: playing on Living Room TV, Starfall Academy season 1 episode 7, a progress bar at 12:34 of 23:40, and episode 8 up next">

*The panel shows what plays on the TV and which episode comes next.*

Keep in mind:

- **The browser must stay open.** The stream comes through your browser's session: the app
  fetches it with the headers the page used, and the next episode loads in your browser. Close
  the browser and the next episode waits until it is open again. Some players start only after
  a click; then the app asks you to press play in your browser.
- **Not supported:** DRM-protected videos (the extension refuses them) and hosts that serve
  their stream only to a real browser. Those play only in the browser.
- **Desktop app only.** `serve` and the other commands do not run the extension listener.
- The extension talks only to the app, on `127.0.0.1` port `8766`, and only after you paired it.

**Privacy.** The app sends nothing anywhere: it only fetches the stream from the site's servers
(as your browser would) and serves it to your Chromecast. Page addresses, stream addresses,
headers and tokens stay in the app's memory and are dropped when the app quits. Resume positions
are saved under a hashed page key; no page address is written to disk. The log and the
diagnostics bundle may name the site's host and the video title, never a page address, token or
cookie. The pairing is stored as a hash of its token.

## 🔧 Troubleshooting

| Symptom | What to check |
| --- | --- |
| **No devices appear** | Put the computer and Chromecast on the same LAN. Guest Wi-Fi and client isolation can block discovery. Allow mDNS or choose **Enter IP address...** with the Chromecast's numeric IP. |
| **TV stays on Loading…** | Allow the Chromecast to reach your computer's media server on TCP `8010`, or the port range in **Settings → Network**. |
| **Phone remote will not open** | Check the live address and **Listen on** setting. Connect the phone to the same LAN and allow TCP `8765` from that subnet if your firewall blocks it. |
| **FFmpeg is missing** | Install both `ffmpeg` and `ffprobe` or set the path in **Settings → Appearance → Advanced**. |
| **Subtitle burn-in or HDR conversion fails** | `transcode_filter_missing` means a required filter is unavailable. Use WebVTT for text subtitles or a system FFmpeg with `libass` for text burn-in and `libzimg` for HDR-to-SDR conversion. |
| **Slow start or high CPU** | Click the mode badge to check why the file is transcoding. Try **Fast** video quality or enable hardware video encoding under **Settings → Playback**. |
| **Stutter or garbled playback** | Check the selected capability profile on the **Devices** page or [profile your receiver](#-create-and-share-a-device-profile). |

### Network ports and firewall examples

| Traffic | Direction | Default port |
| --- | --- | --- |
| mDNS discovery | Multicast on the local network | UDP `5353` |
| Cast control | Computer → Chromecast | TCP `8009` |
| Profile firmware check | Computer → Chromecast | TCP `8008` |
| Media server | Chromecast → computer | TCP `8010` |
| Optional web remote | Phone or browser → computer | TCP `8765` |

For ufw, replace the example IP and subnet with your Chromecast's IP and your LAN subnet.
Open the web port only if you have enabled the web interface.

```bash
sudo ufw allow 5353/udp
sudo ufw allow from 192.0.2.10 to any port 8010 proto tcp
sudo ufw allow from 192.0.2.0/24 to any port 8765 proto tcp
```

On separate VLANs or subnets, add the receiver by IP or use an mDNS reflector for discovery.
The router must allow connections in both directions as listed above. On Windows, the installer
adds inbound rules for the default ports on private and domain networks. Set your home network
to **Private** and update the rules if you change the ports.

### Reporting a bug

1. Reproduce the problem and leave the affected video loaded.
2. Open **More (…) → Tools → Save diagnostics...** and review the ZIP before sharing.
   Media filenames, playlist names, and device names may appear in the bundle.
3. Include the steps to reproduce the issue and the bundle with your report. For a CLI or
   headless run, reproduce with `-v` before the subcommand and attach the log instead.
   [Bug report template](.github/ISSUE_TEMPLATE/bug_report.md)

### Settings, playlists, logs, and cache locations

| Data | Default Linux location |
| --- | --- |
| Settings | `~/.config/chromecastplaylist/config.toml` |
| Device profiles | `~/.config/chromecastplaylist/profiles/` |
| Playlists and resume positions | `~/.local/share/chromecastplaylist/` |
| Logs | `~/.local/state/chromecastplaylist/log/chromecastplaylist.log` |
| Thumbnails and test clips | `~/.cache/chromecastplaylist/` |
| Browser extension folder | `~/.local/share/chromecastplaylist/extension/` |

Flatpak puts its `config`, `data`, and `cache` folders under the app ID in `~/.var/app/`.
Windows uses `%LOCALAPPDATA%\chromecastplaylist`.

## 💻 Command line

Run `chromecastplaylist` without arguments to open the desktop app. From a source checkout,
prefix the commands with `uv run`.

| Subcommand | Purpose |
| --- | --- |
| `devices` | Discover Cast receivers. Add `--host IP` to look at a specific address. |
| `probe FILE` | Inspect the streams in a local media file. |
| `plan --device NAME FILE` | Explain the playback plan. Use `--profile ID` instead of `--device NAME` to plan without a receiver. |
| `cast --device NAME FILE` | Play a single file using Direct or Remux. |
| `play --device NAME FILE...` | Play files sequentially, transcoding when needed. |
| `serve --web` | Start the headless player with the web remote enabled. |
| `profile-device --device NAME` | Test playback support and export a profile. |

`--device` accepts a complete or partial device name. Use `-v` before a subcommand for debug logs.
Run `chromecastplaylist --help` or `chromecastplaylist COMMAND --help` for the full options.

### Global options and exit codes

`--temp-dir PATH` sets the transcode folder. `--temp-cap GIB` sets the transcode cache limit,
which defaults to 20 GiB. Put both options before the subcommand.

| Code | Meaning |
| --- | --- |
| `0` | Success |
| `1` / `2` | Error / command usage error |
| `3` / `4` | No matching device / bad file |
| `5` / `6` / `7` | FFmpeg unavailable / file unplayable / cast error |
| `130` / `143` | Interrupted / terminated |

## 📡 Create and share a device profile

Test which formats your Chromecast can play by watching short clips and confirming picture and
sound for each one. The tool stops current playback before the test. Allow about five minutes.

- On the desktop, select a Chromecast and open **More (…) → Tools → Profile this device...**.
- From the command line, run `chromecastplaylist profile-device --device "Living Room"`. Use
  `--output FILE` to choose where to write the export. See `--help` for timeout and probe options.
- To use the result, place the JSON in the device profiles folder and restart the app. When there
  is one export for a model, the app selects it automatically unless a different profile is pinned.
  [Find the device profiles folder](#settings-playlists-logs-and-cache-locations)
- To share the result, review the JSON and include it with the summary and matrix row in a report.
  The export records the model, firmware, and clip results while omitting the device's friendly
  name and IP address. [Device profile template](.github/ISSUE_TEMPLATE/device_profile.md) ·
  [Device compatibility matrix](assets/docs/device-matrix.md)

## 🔨 Development

```bash
uv sync --locked
uv run python scripts/make_fixtures.py
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run pytest -q -m 'not device and not web'
uv run playwright install chromium
uv run pytest -q -m web
```

Set `QT_QPA_PLATFORM=offscreen` for Qt tests on a headless Linux machine. Real-device tests are
opt-in and require a Chromecast. Windows source builds can install the optional media-key
dependencies with `uv sync --extra windows`.

[Web API](assets/docs/api.md) · [Test media fixtures](tests/fixtures/README.md) ·
[Dependency manifest](pyproject.toml)

## 🧱 Built with

| Component | Role |
| --- | --- |
| [Python](https://github.com/python/cpython) and [PySide6](https://github.com/pyside/pyside-setup) | Application runtime and Qt desktop interface |
| [pychromecast](https://github.com/home-assistant-libs/pychromecast) | Device discovery and Cast control |
| [aiohttp](https://github.com/aio-libs/aiohttp) | Media streaming and web remote |
| [FFmpeg](https://github.com/FFmpeg/FFmpeg) | Media probing, remuxing, and transcoding |
| [pysubs2](https://github.com/tkarabela/pysubs2) and [charset-normalizer](https://github.com/jawah/charset_normalizer) | Subtitle conversion and character encoding |
| [SQLite](https://github.com/sqlite/sqlite) and [platformdirs](https://github.com/tox-dev/platformdirs) | Local state and platform-specific storage paths |
| [segno](https://github.com/heuer/segno) | QR codes for the web remote |
| [dbus-fast](https://github.com/Bluetooth-Devices/dbus-fast) and [pywinrt](https://github.com/pywinrt/pywinrt) | Linux and optional Windows media integration |

## 📄 License

ChromecastPlaylist is released under the MIT license. PySide6 is used as an unmodified library,
and FFmpeg runs as a separate program. [MIT license](LICENSE) ·
[Third-party notices](THIRD_PARTY.md)
