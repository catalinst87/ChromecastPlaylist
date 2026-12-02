# Windows packaging

Build a standalone application folder and an Inno Setup installer for Windows 10 or 11 x64.

[Project README](../../README.md) · [Prerequisites](#prerequisites) · [Build](#build) · [Verify](#verify-on-windows) · [Linux guide](linux.md)

> **Verification status.** This is an untested Windows recipe. The project checked the installer
> configuration and exercised the PyInstaller spec with mocks on Linux. A Windows build and
> device test are still pending. [Packaging tests](../../tests/test_windows_packaging.py)

## Prerequisites

- **uv** to create the Python environment and run PyInstaller 6.
  [Install uv](https://docs.astral.sh/uv/getting-started/installation/)
- **Inno Setup 6** with `ISCC.exe` on `PATH` or in its default installation directory under
  `Program Files (x86)`. [Inno Setup](https://jrsoftware.org/isinfo.php)
- **FFmpeg 4.4 or newer** for Windows x64, with `libass`, `libzimg`, and `libx264`. Obtain
  a GPL build and extract both `ffmpeg.exe` and `ffprobe.exe` into the same folder. Keep its
  `LICENSE` or `COPYING` in that folder or its parent. [BtbN builds](https://github.com/BtbN/FFmpeg-Builds/releases) ·
  [Gyan builds](https://www.gyan.dev/ffmpeg/builds/)

## Build

In PowerShell, open the repository root. Change the example path to the folder containing
`ffmpeg.exe` and `ffprobe.exe`.

```powershell
$ffmpegBin = 'C:\ffmpeg\bin'
powershell.exe -ExecutionPolicy Bypass -File .\packaging\windows\build-windows.ps1 -FfmpegDir "$ffmpegBin"
```

The script checks FFmpeg, builds the application folder with PyInstaller, and passes the
application version to Inno Setup. [Build script](../windows/build-windows.ps1)

| Output | Location |
| --- | --- |
| Desktop launcher | `dist\ChromecastPlaylist\ChromecastPlaylist.exe` |
| Command-line launcher | `dist\ChromecastPlaylist\chromecastplaylist-cli.exe` |
| Bundled runtime and licences | `dist\ChromecastPlaylist\_internal\` |
| Installer | `dist\ChromecastPlaylist-<version>-setup.exe` |

### Check FFmpeg separately

Use this command to validate the binaries before a full build. The check verifies the minimum
version, required filters and encoder, and rejects builds configured with `--enable-nonfree`.
It prints the detected licence and ends with `ok` on success.

```powershell
uv run python scripts/check_ffmpeg_build.py `
  --ffmpeg (Join-Path $ffmpegBin 'ffmpeg.exe') `
  --ffprobe (Join-Path $ffmpegBin 'ffprobe.exe')
```

## Install and configure

Run the generated installer with administrator rights. It installs per machine under
`Program Files\ChromecastPlaylist` and adds Start menu shortcuts for the app, licences and
uninstaller. The desktop shortcut is optional.

### Firewall rules

The **Windows Firewall** task is selected by default. It adds inbound TCP rules scoped to
the local subnet on **Private** and **Domain** networks.

| Rule | Port | Purpose |
| --- | --- | --- |
| ChromecastPlaylist media server | `8010` | Lets the Chromecast fetch media from the computer |
| ChromecastPlaylist web remote | `8765` | Lets phones and browsers connect when the remote is enabled |

Use the Private profile for your trusted home network. If you change ports in the app, update
the firewall rules to use the new ports. The uninstaller removes both rules.

### Long file paths

The optional **Long file paths** task sets the system-wide `LongPathsEnabled` value to `1`. Enable
it if you need to open files with full paths longer than 260 characters. Uninstalling leaves the
setting in place because other applications may depend on it. For a silent install, select
the task explicitly with `/TASKS="firewall,longpaths"` if you want both tasks.

### Media keys

The installer build includes the optional `windows` extra for Windows media controls
(SMTC). If you run from source, install those dependencies with `uv sync --extra windows`.

## Verify on Windows

1. **Check the bundle before installing.** With host FFmpeg off `PATH`, run these commands
   with a local video. `probe` should work using the bundled binaries.

   ```powershell
   $cli = '.\dist\ChromecastPlaylist\chromecastplaylist-cli.exe'
   & $cli --version
   & $cli probe "$env:USERPROFILE\Videos\example.mp4"
   ```

2. **Install on a clean Windows machine or VM.** Confirm the Start menu entries and the inbound
   firewall rules. Check that the rules use the default ports and are limited to the local
   subnet on Private and Domain networks.

   ```powershell
   netsh advfirewall firewall show rule name="ChromecastPlaylist media server" verbose
   netsh advfirewall firewall show rule name="ChromecastPlaylist web remote" verbose
   ```

3. **Cast with a real device.** Play a file that needs transcoding, such as HEVC on a receiver
   without HEVC support. Test a file with ASS subtitles configured for burn-in.
4. **Try the media keys.** Check play/pause, next, previous, and seeking from the Windows media
   controls while a file is playing.
5. **Uninstall.** Confirm both firewall rules are removed. If you enabled long paths, confirm
   the system setting remains enabled.

## Distribution and licences

ChromecastPlaylist is MIT-licensed. The bundle ships replaceable PySide6/Qt libraries under
LGPL-3.0 and FFmpeg as a separate GPL executable. The `_internal\licenses\` directory holds
the license texts and notices, along with the exact FFmpeg version and build configuration.
Python package licences are included in their `*.dist-info` directories.

When publishing the installer, publish the bundled FFmpeg build's complete corresponding
source alongside it, including compiled-in libraries and build scripts, as described in
the bundled source offer. [Bundled notice](../windows/NOTICE.txt) · [Project licence](../../LICENSE)

## Build files

| File | Role |
| --- | --- |
| [PyInstaller spec](../windows/chromecastplaylist.spec) | Packages the GUI, CLI, Qt, web UI, FFmpeg and notices |
| [Launcher](../windows/launcher.py) | Starts the application |
| [FFmpeg runtime hook](../windows/rth_bundled_ffmpeg.py) | Puts the bundled FFmpeg folder first on `PATH` |
| [Inno Setup definition](../windows/chromecastplaylist.iss) | Configures installation, shortcuts, firewall rules and long paths |
| [FFmpeg checker](../../scripts/check_ffmpeg_build.py) | Checks versions, filters, encoder and build configuration |
