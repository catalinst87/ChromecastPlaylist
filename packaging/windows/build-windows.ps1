# Build the Windows app folder and installer (M9.2). Run on Windows 10/11 x64 from anywhere:
#   powershell -ExecutionPolicy Bypass -File packaging\windows\build-windows.ps1 -FfmpegDir C:\ffmpeg\bin
# Needs: uv, Inno Setup 6 (iscc.exe on PATH or in its default folder), and an ffmpeg build you
# downloaded yourself (this script downloads no binaries). FfmpegDir must hold ffmpeg.exe and
# ffprobe.exe; the build's LICENSE/COPYING file must be in that folder or its parent.
# Steps: check the ffmpeg build (libass, libzimg, libx264), PyInstaller one-folder build, installer.
param(
    [Parameter(Mandatory = $true)][string]$FfmpegDir
)
$ErrorActionPreference = "Stop"
$root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location $root

uv run python scripts/check_ffmpeg_build.py --ffmpeg (Join-Path $FfmpegDir "ffmpeg.exe") --ffprobe (Join-Path $FfmpegDir "ffprobe.exe")
if ($LASTEXITCODE -ne 0) { throw "The ffmpeg build lacks a feature the app needs (see above)." }

$env:FFMPEG_DIR = (Resolve-Path $FfmpegDir).Path
uv run --extra windows --with "pyinstaller>=6.10,<7" pyinstaller --noconfirm --clean --distpath dist --workpath build\windows packaging\windows\chromecastplaylist.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed." }

$version = (Select-String -Path src\chromecastplaylist\__init__.py -Pattern '^__version__ = "(.+)"$').Matches[0].Groups[1].Value
$iscc = (Get-Command iscc.exe -ErrorAction SilentlyContinue).Source
if (-not $iscc) { $iscc = Join-Path ${env:ProgramFiles(x86)} "Inno Setup 6\ISCC.exe" }
& $iscc "/DAppVersion=$version" packaging\windows\chromecastplaylist.iss
if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed." }
Write-Host "built dist\ChromecastPlaylist-$version-setup.exe"
