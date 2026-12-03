; Inno Setup 6 script for the Windows installer (M9.2.3). Build it after PyInstaller:
;   packaging\windows\build-windows.ps1
; or by hand from the repository root:
;   iscc /DAppVersion=1.0.6 packaging\windows\chromecastplaylist.iss
; Input: dist\ChromecastPlaylist\ (the PyInstaller one-folder build).
; Output: dist\ChromecastPlaylist-<version>-setup.exe

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#define AppName "ChromecastPlaylist"
#define AppExe "ChromecastPlaylist.exe"
#define BuildDir "..\..\dist\ChromecastPlaylist"

; Default ports, the same as the code: core/net.py DEFAULT_PORT_RANGE (media server, which the
; Chromecast fetches from) and core/settings.py DEFAULT_WEB_PORT (web remote). A test checks that
; they match. The rules cover the defaults only: a port changed in the settings needs its own rule.
#define MediaPortFirst 8010
#define MediaPortLast 8010
#define WebPort 8765
#if MediaPortFirst == MediaPortLast
  #define MediaPorts Str(MediaPortFirst)
#else
  #define MediaPorts Str(MediaPortFirst) + "-" + Str(MediaPortLast)
#endif
#define MediaRule "ChromecastPlaylist media server"
#define WebRule "ChromecastPlaylist web remote"
; Private and domain networks only, and only from the local subnet (the Chromecast and the phone
; are on the same LAN). Never public networks.
#define RuleScope "profile=private,domain remoteip=localsubnet"

[Setup]
AppId={{6F3A2C1E-8B5D-4E7A-9C2F-1D4B8E6A0C35}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher=ChromecastPlaylist contributors
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
UninstallDisplayIcon={app}\{#AppExe}
; Firewall rules and the optional LongPathsEnabled setting need administrator rights.
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
LicenseFile=..\..\LICENSE
SetupIconFile=..\..\src\chromecastplaylist\ui\theme\app-icon\app-icon.ico
OutputDir=..\..\dist
OutputBaseFilename={#AppName}-{#AppVersion}-setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "firewall"; Description: "Allow the Chromecast to reach the media server (TCP {#MediaPorts}) and phones to reach the web remote (TCP {#WebPort}), on private networks only"; GroupDescription: "Windows Firewall:"
; Optional and unticked: changes a system-wide setting (docs/decisions.md, 2026-11-24).
Name: "longpaths"; Description: "Enable long path support in Windows (sets LongPathsEnabled = 1 for all programs). Without it, files whose full path is longer than 260 characters may fail to open."; GroupDescription: "Long file paths (optional, affects the whole system):"; Flags: unchecked

[Files]
Source: "{#BuildDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{group}\Licences"; Filename: "{app}\_internal\licenses"
Name: "{group}\{cm:UninstallProgram,{#AppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Registry]
; Only with the "longpaths" task. Not removed on uninstall: other programs may rely on it.
Root: HKLM; Subkey: "SYSTEM\CurrentControlSet\Control\FileSystem"; ValueType: dword; ValueName: "LongPathsEnabled"; ValueData: 1; Tasks: longpaths

[Run]
; Delete first, so a reinstall does not add the rules twice.
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""{#MediaRule}"""; Flags: runhidden waituntilterminated; Tasks: firewall
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""{#MediaRule}"" dir=in action=allow protocol=TCP localport={#MediaPorts} {#RuleScope}"; Flags: runhidden waituntilterminated; StatusMsg: "Adding firewall rules..."; Tasks: firewall
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""{#WebRule}"""; Flags: runhidden waituntilterminated; Tasks: firewall
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""{#WebRule}"" dir=in action=allow protocol=TCP localport={#WebPort} {#RuleScope}"; Flags: runhidden waituntilterminated; Tasks: firewall
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""{#MediaRule}"""; Flags: runhidden waituntilterminated; RunOnceId: "DelMediaRule"
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""{#WebRule}"""; Flags: runhidden waituntilterminated; RunOnceId: "DelWebRule"
