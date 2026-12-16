; Inno Setup script for the Windows installer (MacBridge-Setup.exe).
; Build the app first (python -m PyInstaller --noconfirm packaging/windows.spec),
; then:  iscc /DAppVersion=1.0.0 packaging\windows-installer.iss
#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif

[Setup]
AppId={{CE5670BF-94F9-4B7B-99C9-7F18E2617684}
AppName=MacBridge
AppVersion={#AppVersion}
AppPublisher=MacBridge
AppPublisherURL=https://github.com/PoisonousMarkers/macbridge
DefaultDirName={autopf}\MacBridge
DisableProgramGroupPage=yes
; Installs for the current user, without an administrator prompt.
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\dist
OutputBaseFilename=MacBridge-Setup
SetupIconFile=..\macbridge.ico
UninstallDisplayIcon={app}\MacBridge.exe
UninstallDisplayName=MacBridge
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
LicenseFile=..\LICENSE

[Tasks]
Name: "desktopicon"; Description: "Put MacBridge on the Desktop"

[Files]
Source: "..\dist\MacBridge\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Icons]
; The same app id the program sets for itself: one taskbar button for all of it.
Name: "{autoprograms}\MacBridge"; Filename: "{app}\MacBridge.exe"; AppUserModelID: "MacBridge.App"
Name: "{autodesktop}\MacBridge"; Filename: "{app}\MacBridge.exe"; AppUserModelID: "MacBridge.App"; Tasks: desktopicon

[Run]
Filename: "{app}\MacBridge.exe"; Description: "Open MacBridge"; Flags: nowait postinstall skipifsilent
; An update started from inside MacBridge runs silently: reopen it afterwards.
Filename: "{app}\MacBridge.exe"; Flags: nowait; Check: WizardSilent
