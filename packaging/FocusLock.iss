; Builds FocusLockSetup.exe: one download that installs the app, its background service and shortcuts.
; Built by .github/workflows/build.yml:  ISCC /DAppVersion=1.2.3 packaging\FocusLock.iss
#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{8F0C1E7A-4B2D-4C1E-9A3F-6D5E2B1C0F11}
AppName=Focus Lock
AppVersion={#AppVersion}
AppVerName=Focus Lock {#AppVersion}
AppPublisher=Focus Lock
AppPublisherURL=https://github.com/MegaIndian/focus-lock
DefaultDirName={autopf}\Focus Lock
DisableProgramGroupPage=yes
DisableDirPage=yes
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\dist
OutputBaseFilename=FocusLockSetup
SetupIconFile=focuslock.ico
UninstallDisplayIcon={app}\FocusLock.exe
UninstallDisplayName=Focus Lock
WizardStyle=modern
Compression=lzma2
SolidCompression=yes
CloseApplications=no

[Tasks]
Name: "desktopicon"; Description: "Put a Focus Lock shortcut on the desktop"; GroupDescription: "Shortcuts:"

[Files]
Source: "..\dist\FocusLock\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{autoprograms}\Focus Lock"; Filename: "{app}\FocusLock.exe"; Parameters: "ui"
Name: "{autodesktop}\Focus Lock"; Filename: "{app}\FocusLock.exe"; Parameters: "ui"; Tasks: desktopicon

[Run]
Filename: "{app}\FocusLock.exe"; Parameters: "install"; StatusMsg: "Starting the Focus Lock service..."; Flags: runhidden waituntilterminated
Filename: "{app}\FocusLock.exe"; Parameters: "ui"; Description: "Open Focus Lock"; Flags: postinstall nowait skipifsilent runasoriginaluser

[UninstallRun]
; Unblocks every site, removes the service and the guard, keeps the session log and config.
Filename: "{app}\FocusLock.exe"; Parameters: "uninstall"; Flags: runhidden waituntilterminated; RunOnceId: "FocusLockUninstall"
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM FocusLock.exe /T"; Flags: runhidden waituntilterminated; RunOnceId: "FocusLockKill"

[Code]
procedure StopRunning();
var
  Code: Integer;
begin
  { An update: stop the service, the guard and any open window so their files can be replaced.
    Sites stay blocked meanwhile (hosts file); the new service picks the session up again. }
  Exec(ExpandConstant('{sys}\schtasks.exe'), '/End /TN "Focus Lock"', '', SW_HIDE, ewWaitUntilTerminated, Code);
  Exec(ExpandConstant('{sys}\schtasks.exe'), '/End /TN "Focus Lock Guard"', '', SW_HIDE, ewWaitUntilTerminated, Code);
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM FocusLock.exe /T', '', SW_HIDE, ewWaitUntilTerminated, Code);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  StopRunning();
  Result := '';
end;
