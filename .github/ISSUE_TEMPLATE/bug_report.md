---
name: Bug report
about: Something does not work. Please attach the diagnostics bundle.
title: ""
labels: bug
---

<!--
Thank you for reporting. Please do not paste IP addresses, device names, PINs or full paths
of your files here. The diagnostics bundle masks most of them for you.
-->

## What happened

<!-- What you did, what you expected, what happened instead. Quote error messages exactly,
including the code in brackets, for example (transcode_filter_missing). -->

## Steps to reproduce

1.
2.
3.

## Diagnostics bundle (required)

<!--
Desktop app: right after the problem, while the file is still loaded, choose
More (...) > Tools > Save diagnostics... and attach the zip to this issue.

The zip holds versions, the app state, the play plan and ffmpeg command, the ffprobe data of
the current file, the device model and profile, and the logs. Tokens, PINs and IPv4 addresses
are masked, your home folder reads ~ and the folders of your files read <dir>. File names,
playlist names and device names can still appear: look through it before you attach it.

No desktop app (the `serve` command or another command)? Run it again with -v and attach the
log file instead: ~/.local/state/chromecastplaylist/log/chromecastplaylist.log
(Flatpak: under ~/.var/app/io.github.chromecastplaylist.ChromecastPlaylist/).
-->

- [ ] I attached the diagnostics bundle (or the log file, if there is no desktop app).

## Setup

- App version (`chromecastplaylist --version`):
- Package: pipx / uv tool / Flatpak / AppImage / Windows installer / source checkout
- Operating system and version:
- Chromecast model (and firmware, if known):
- ffmpeg version (`ffmpeg -version`, first line):
- Front end where it happened: desktop app / web interface (which browser) / command line
- Network: same network as the Chromecast? VLANs, guest Wi-Fi, firewall (ufw, firewalld, other)?

## Anything else

<!-- Does it happen with every file or only one? If only one: `chromecastplaylist probe FILE`
output helps (remove the folder from the path). -->
