; The Windows installer, made with Inno Setup 6 by scripts/build_windows_app.py, which names the folder of the finished
; app (App), its version (Version) and where the installer goes (Out).
;
; It installs for the person who runs it and asks for no administrator rights, so the app can later replace itself. An
; administrator can install it for everybody, or without any window:
;     Sovereign-AI-Workforce-Setup.exe /ALLUSERS /VERYSILENT /NORESTART

#define Name "Sovereign AI Workforce"
#define Home "https://github.com/habdelqader001/sovereign-ai-workforce"

[Setup]
; Windows recognises an installed copy by this: never change it
AppId={{8A9D6AE4-FB12-4521-904A-C15D047A17F0}
AppName={#Name}
AppVersion={#Version}
AppVerName={#Name}
AppPublisher={#Name}
AppPublisherURL={#Home}
AppSupportURL={#Home}/blob/main/docs/troubleshooting.md
AppUpdatesURL={#Home}/releases
VersionInfoVersion={#Version}.0
VersionInfoDescription={#Name} Setup
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=commandline
MinVersion=10.0.17763
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
DefaultDirName={autopf}\{#Name}
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableReadyPage=yes
ShowLanguageDialog=no
WizardStyle=modern dynamic
SetupIconFile=app.ico
WizardSmallImageFile=small.png
WizardSmallImageFileDynamicDark=small.png
WizardImageFile=side.png
WizardImageFileDynamicDark=side.png
UninstallDisplayIcon={app}\{#Name}.exe
UninstallDisplayName={#Name}
SetupMutex=ai.sovereign.workforce.setup
SetupLogging=yes
Compression=lzma2/max
SolidCompression=yes
OutputDir={#Out}
OutputBaseFilename=Sovereign-AI-Workforce-Setup
#ifdef Sign
SignTool=app
SignedUninstaller=yes
#endif

[Messages]
; one page before and one after, in the words of the app
WizardSelectTasks=Install {#Name}
SelectTasksDesc=For your account on this PC. No administrator rights are needed.
SelectTasksLabel2=The app finds your NVIDIA DGX Spark on this network, sets it up and opens its dashboard in your browser. Everything it needs comes with it.
FinishedHeadingLabel={#Name} is installed
FinishedLabelNoIcons=Its icon is next to the clock, behind the arrow ^ there: it shows which Spark is connected, and opens or quits the dashboard. The app is also in the Start menu.
FinishedLabel=Its icon is next to the clock, behind the arrow ^ there: it shows which Spark is connected, and opens or quits the dashboard. The app is also in the Start menu.
ClickFinish=

[Tasks]
Name: desktopicon; Description: "Create a &desktop shortcut"; Flags: unchecked

[InstallDelete]
; what an earlier version left would otherwise stay among the files of this one
Type: filesandordirs; Name: "{app}\app"
Type: filesandordirs; Name: "{app}\python"
Type: filesandordirs; Name: "{app}\openssh"

[Files]
Source: "{#App}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#Name}"; Filename: "{app}\{#Name}.exe"; WorkingDir: "{sys}"; Comment: "Open the dashboard of your DGX Spark"
Name: "{autodesktop}\{#Name}"; Filename: "{app}\{#Name}.exe"; WorkingDir: "{sys}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#Name}.exe"; Description: "Open {#Name}"; WorkingDir: "{sys}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{app}\{#Name}.exe"; Parameters: "--quit"; Flags: runhidden; RunOnceId: "Quit"

[UninstallDelete]
; an update replaces the app's folder by itself, so not everything in it is on the installer's own list
Type: filesandordirs; Name: "{app}\app"
Type: filesandordirs; Name: "{app}\python"
Type: filesandordirs; Name: "{app}\openssh"
Type: files; Name: "{app}\build.json"
Type: dirifempty; Name: "{app}"

[Code]
function RunApp(Parameters: String): Boolean;
var
  Code: Integer;
  AppFile: String;
begin
  AppFile := ExpandConstant('{app}\{#Name}.exe');
  Result := not FileExists(AppFile) or (Exec(AppFile, Parameters, ExpandConstant('{sys}'), SW_HIDE, ewWaitUntilTerminated, Code) and (Code = 0));
end;

procedure CurPageChanged(Page: Integer);
begin
  if Page = wpSelectTasks then
    WizardForm.NextButton.Caption := SetupMessage(msgButtonInstall);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  if not RunApp('--quit') then
    Result := '{#Name} is still open. Right-click its icon next to the clock, choose Quit, and try again.';
end;

procedure CurUninstallStepChanged(Step: TUninstallStep);
begin
  if (Step = usUninstall) and not UninstallSilent then
    if MsgBox('Do you also want to remove what the app saved on this computer: the list of your Sparks and the keys to sign in to them?' + #13#10#13#10 +
              'Your Sparks and what is on them stay as they are.', mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
      if not RunApp('--forget') then
        MsgBox('Not everything could be removed. What the app saved is in this folder, and the keys are in Windows Credential Manager, under names that begin with "ai.sovereign.workforce":' + #13#10#13#10 +
               ExpandConstant('{localappdata}\{#Name}'), mbInformation, MB_OK);
end;
