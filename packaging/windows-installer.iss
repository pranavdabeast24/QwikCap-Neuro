; Windows installer for QwikCap (Inno Setup 6).
; Build the app first (build_desktop.py), then:
;   iscc /DAppVersion=1.2.0 /DSourceDir=dist\windows\QwikCap /DOutputDir=dist packaging\windows-installer.iss
; Installs for the current user only, so no administrator rights are needed.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef SourceDir
  #define SourceDir "..\dist\windows\QwikCap"
#endif
#ifndef OutputDir
  #define OutputDir "..\dist"
#endif

[Setup]
AppId={{6E0C7B7A-3F1E-4C55-9B7E-2B1F5A9D4C31}
AppName=QwikCap
AppVersion={#AppVersion}
AppPublisher=QwikCap
DefaultDirName={localappdata}\Programs\QwikCap
DefaultGroupName=QwikCap
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputDir}
OutputBaseFilename=QwikCap-Windows-x64-Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\QwikCap.exe
; Settings and the correction log live in %LOCALAPPDATA%\QwikCap and are kept on uninstall.

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\QwikCap"; Filename: "{app}\QwikCap.exe"
Name: "{autodesktop}\QwikCap"; Filename: "{app}\QwikCap.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\QwikCap.exe"; Description: "Open QwikCap"; Flags: nowait postinstall skipifsilent
