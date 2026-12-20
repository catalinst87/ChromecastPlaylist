# Windows packaging

Build a standalone application folder and an Inno Setup installer for Windows 10 or 11 x64.

[Project README](../../README.md) · [Prerequisites](#prerequisites) · [Build](#build) · [FFmpeg](#ffmpeg) · [Verify](#verify-on-windows) · [Linux guide](linux.md)

> **Verification status.** The installer has been built and checked on Windows 10: installation,
> start-up, folder scanning and casting to a Chromecast work, and no console windows appear.
> Windows 11 has not been checked yet. [Packaging tests](../../tests/test_windows_packaging.py)

## Prerequisites

- **uv** to create the Python environment and run PyInstaller 6.
  [Install uv](https://docs.astral.sh/uv/getting-started/installation/)
- **Inno Setup 6** with `ISCC.exe` on `PATH` or in its default installation directory under
  `Program Files (x86)`. [Inno Setup](https://jrsoftware.org/isinfo.php)

The build needs no FFmpeg: the installer does not include it. Users install FFmpeg themselves
(see [FFmpeg](#ffmpeg)).

## Build

In PowerShell, open the repository root.

```powershell
powershell.exe -ExecutionPolicy Bypass -File .\packaging\windows\build-windows.ps1
```

The script builds the application folder with PyInstaller and passes the application version
to Inno Setup. [Build script](../windows/build-windows.ps1)

| Output | Location |
| --- | --- |
| Desktop launcher | `dist\ChromecastPlaylist\ChromecastPlaylist.exe` |
| Command-line launcher | `dist\ChromecastPlaylist\chromecastplaylist-cli.exe` |
| Bundled runtime and licences | `dist\ChromecastPlaylist\_internal\` |
| Installer | `dist\ChromecastPlaylist-<version>-setup.exe` |

## FFmpeg

The app needs `ffmpeg` and `ffprobe` 4.4 or newer, with `libass`, `libzimg`, and `libx264` for
text subtitle burn-in, HDR-to-SDR tone mapping, and software H.264 transcoding. The installer does
not include them. Install them with winget, then restart the app (a running app does not see the
new `PATH`):

```powershell
winget install Gyan.FFmpeg
```

Or download a build yourself ([Gyan builds](https://www.gyan.dev/ffmpeg/builds/) ·
[BtbN builds](https://github.com/BtbN/FFmpeg-Builds/releases)) and set the path to `ffmpeg.exe`
in **Settings → Appearance → Advanced**. When FFmpeg is missing, the app shows the same advice.

From a source checkout you can check an FFmpeg install for everything the app needs. The check
verifies the minimum version, required filters and encoder, prints the detected licence and ends
with `ok` on success.

```powershell
$ffmpegBin = Split-Path (Get-Command ffmpeg.exe).Source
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

1. **Check the bundle before installing.** With FFmpeg installed (see [FFmpeg](#ffmpeg)), run
   these commands with a local video. Confirm `dist\ChromecastPlaylist\_internal\` contains no
   `ffmpeg.exe` or `ffprobe.exe`. With FFmpeg off `PATH`, `probe` should fail with the
   `winget install Gyan.FFmpeg` advice.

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
LGPL-3.0. It does not include FFmpeg, so it carries no FFmpeg licence or source obligation; the
FFmpeg a user installs comes with its own licence. The `_internal\licenses\` directory holds the
license texts and notices. Python package licences are included in their `*.dist-info`
directories. [Bundled notice](../windows/NOTICE.txt) · [Project licence](../../LICENSE)

## Build files

| File | Role |
| --- | --- |
| [PyInstaller spec](../windows/chromecastplaylist.spec) | Packages the GUI, CLI, Qt, web UI and notices (no FFmpeg) |
| [Launcher](../windows/launcher.py) | Starts the application |
| [Inno Setup definition](../windows/chromecastplaylist.iss) | Configures installation, shortcuts, firewall rules and long paths |
| [FFmpeg checker](../../scripts/check_ffmpeg_build.py) | Checks an installed FFmpeg: versions, filters, encoder and build configuration |
