# Build the Windows app folder and installer (M9.2). Run on Windows 10/11 x64 from anywhere:
#   powershell -ExecutionPolicy Bypass -File packaging\windows\build-windows.ps1
# Needs: uv and Inno Setup 6 (iscc.exe on PATH or in its default folder). This script downloads
# no binaries. ffmpeg is not bundled (BF8): users install it themselves, so the build needs none.
# Steps: PyInstaller one-folder build, installer.
$ErrorActionPreference = "Stop"
$root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location $root

uv run --extra windows --with "pyinstaller>=6.10,<7" pyinstaller --noconfirm --clean --distpath dist --workpath build\windows packaging\windows\chromecastplaylist.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed." }

$version = (Select-String -Path src\chromecastplaylist\__init__.py -Pattern '^__version__ = "(.+)"$').Matches[0].Groups[1].Value
$iscc = (Get-Command iscc.exe -ErrorAction SilentlyContinue).Source
if (-not $iscc) { $iscc = Join-Path ${env:ProgramFiles(x86)} "Inno Setup 6\ISCC.exe" }
& $iscc "/DAppVersion=$version" packaging\windows\chromecastplaylist.iss
if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed." }
Write-Host "built dist\ChromecastPlaylist-$version-setup.exe"
