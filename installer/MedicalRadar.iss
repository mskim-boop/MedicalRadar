; MedicalRadar: hub + dashboard in one installer. Built by installer/build_installer.py
; (ISCC /DStage=<staged files> /DAppVersion=<version>).
#ifndef Stage
  #error Build with installer/build_installer.py
#endif

[Setup]
AppId={{6D3C2A57-0E4B-4F2B-9B8C-2E7B1A6F4D21}
AppName=MedicalRadar
AppVersion={#AppVersion}
AppVerName=MedicalRadar {#AppVersion}
AppPublisher=JCOMS
DefaultDirName=C:\JCOMS\MedicalRadar
DefaultGroupName=MedicalRadar
DisableProgramGroupPage=yes
PrivilegesRequired=admin
; /CURRENTUSER installs without firewall rules (only for testing the installer itself)
PrivilegesRequiredOverridesAllowed=commandline
UsedUserAreasWarning=no
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
#ifdef TestBuild
OutputBaseFilename=MedicalRadar-Setup-{#AppVersion}-TEST-no-hub-start
#else
OutputBaseFilename=MedicalRadar-Setup-{#AppVersion}
#endif
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\dashboard\rhc_monitor_v2.exe
UninstallDisplayName=MedicalRadar (허브 + 대시보드)
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "korean"; MessagesFile: "compiler:Languages\Korean.isl"

[Dirs]
; the hub runs as the signed-in user and the dashboard updates itself: both write under {app}
Name: "{app}"; Permissions: users-modify
Name: "{app}\hub\data"; Flags: uninsneveruninstall
Name: "{app}\hub\data\profiles"; Flags: uninsneveruninstall
Name: "{app}\hub\key"; Flags: uninsneveruninstall
Name: "{app}\hub\logs"; Flags: uninsneveruninstall

[Files]
Source: "{#Stage}\hub\*"; DestDir: "{app}\hub"; Flags: recursesubdirs createallsubdirs ignoreversion
Source: "{#Stage}\dashboard\*"; DestDir: "{app}\dashboard"; Flags: recursesubdirs createallsubdirs ignoreversion
Source: "{#Stage}\BUILD.txt"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autodesktop}\MedicalRadar 대시보드"; Filename: "{app}\dashboard\rhc_monitor_v2.exe"; WorkingDir: "{app}\dashboard"
Name: "{group}\MedicalRadar 대시보드"; Filename: "{app}\dashboard\rhc_monitor_v2.exe"; WorkingDir: "{app}\dashboard"
Name: "{group}\허브 상태 확인"; Filename: "{app}\hub\check-hub.bat"; WorkingDir: "{app}\hub"
Name: "{group}\허브 켜기"; Filename: "{sys}\wscript.exe"; Parameters: """{app}\hub\start-hub-hidden.vbs"""; WorkingDir: "{app}\hub"
Name: "{group}\허브 끄기"; Filename: "{app}\hub\stop-hub.bat"; WorkingDir: "{app}\hub"
Name: "{group}\허브 기록 폴더"; Filename: "{app}\hub\logs"
Name: "{group}\MedicalRadar 제거"; Filename: "{uninstallexe}"
Name: "{autostartup}\MedicalRadar 허브"; Filename: "{sys}\wscript.exe"; Parameters: """{app}\hub\start-hub-hidden.vbs"""; WorkingDir: "{app}\hub"

[Run]
#ifndef TestBuild
Filename: "{sys}\wscript.exe"; Parameters: """{app}\hub\start-hub-hidden.vbs"""; WorkingDir: "{app}\hub"; StatusMsg: "허브를 켭니다..."; Flags: runasoriginaluser nowait
#endif
Filename: "{app}\dashboard\rhc_monitor_v2.exe"; WorkingDir: "{app}\dashboard"; Description: "대시보드 실행"; Flags: postinstall nowait skipifsilent runasoriginaluser

[UninstallRun]
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\hub\hub-control.ps1"" -Action stop -HubDir ""{app}\hub"""; Flags: runhidden waituntilterminated; RunOnceId: "StopHub"
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""MedicalRadar hub modules"""; Flags: runhidden; RunOnceId: "FwModules"
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""MedicalRadar hub discovery"""; Flags: runhidden; RunOnceId: "FwDiscovery"
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""MedicalRadar hub API"""; Flags: runhidden; RunOnceId: "FwApi"

[UninstallDelete]
Type: files; Name: "{app}\hub\hub-args.txt"
Type: filesandordirs; Name: "{app}\hub\app"
Type: filesandordirs; Name: "{app}\hub\python"
Type: filesandordirs; Name: "{app}\dashboard"

[Code]
var
  RemotePage: TInputQueryWizardPage;
  KeyPage: TInputFileWizardPage;

function HubDir: String;
begin
  Result := ExpandConstant('{app}\hub');
end;

function KeyFile: String;
begin
  Result := HubDir + '\key\com3-wifi.key';
end;

procedure InitializeWizard;
begin
  RemotePage := CreateInputQueryPage(wpSelectDir, '다른 PC의 대시보드',
    '이 PC 말고 다른 PC에서도 대시보드를 쓰나요?',
    '쓰는 PC의 IP 주소를 쉼표로 구분해 적으세요 (예: 192.168.0.6). 비워 두면 이 PC의 대시보드만 허브에 접속합니다.' + #13#10#13#10 +
    '다른 PC의 대시보드는 https://<이 PC의 IP>:8770 주소와 접속 코드로 연결합니다. 접속 코드는 허브가 처음 켜질 때 ' +
    '<설치 폴더>\hub\data\api-tls\dashboard-access-code.txt 에 만들어집니다.');
  RemotePage.Add('허용할 IP 주소:', False);
  RemotePage.Values[0] := GetPreviousData('AllowIPs', '');

  KeyPage := CreateInputFilePage(RemotePage.ID, '모듈 보안 키',
    '모듈과 허브가 함께 쓰는 보안 키 파일을 고르세요.',
    '처음 설치할 때만 필요합니다. 키가 없으면 모듈이 허브에 연결되지 않습니다. ' +
    '키 파일은 설치 파일에 들어 있지 않으며, 고른 파일이 <설치 폴더>\hub\key\com3-wifi.key 로 복사됩니다.');
  KeyPage.Add('키 파일:', '키 파일 (*.key)|*.key|모든 파일|*.*', '.key');
end;

procedure RegisterPreviousData(PreviousDataKey: Integer);
begin
  SetPreviousData(PreviousDataKey, 'AllowIPs', RemotePage.Values[0]);
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  Result := (PageID = KeyPage.ID) and FileExists(KeyFile);
end;

function CleanIPs(Value: String): String;
begin
  Result := Value;
  StringChangeEx(Result, ' ', '', True);
  StringChangeEx(Result, ';', ',', True);
  while (Length(Result) > 0) and (Result[Length(Result)] = ',') do
    Delete(Result, Length(Result), 1);
end;

function ValidIPs(Value: String): Boolean;
var
  I: Integer;
begin
  Result := True;
  for I := 1 to Length(Value) do
    if Pos(Value[I], '0123456789.,') = 0 then
      Result := False;
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  Result := True;
  if CurPageID = RemotePage.ID then begin
    RemotePage.Values[0] := CleanIPs(RemotePage.Values[0]);
    if not ValidIPs(RemotePage.Values[0]) then begin
      MsgBox('IP 주소는 숫자와 점으로, 여러 개는 쉼표로 구분해 적어 주세요.', mbError, MB_OK);
      Result := False;
    end;
  end;
  if (CurPageID = KeyPage.ID) and (KeyPage.Values[0] = '') then
    Result := MsgBox('키 파일 없이 설치할까요?' + #13#10 + '나중에 키 파일을 ' + KeyFile +
                     ' 로 넣고 허브를 다시 켜야 모듈이 연결됩니다.', mbConfirmation, MB_YESNO) = IDYES;
  if (CurPageID = KeyPage.ID) and (KeyPage.Values[0] <> '') and not FileExists(KeyPage.Values[0]) then begin
    MsgBox('키 파일을 찾을 수 없습니다.', mbError, MB_OK);
    Result := False;
  end;
end;

function PowerShell(Command: String): Integer;
begin
  if not Exec('powershell.exe', '-NoProfile -ExecutionPolicy Bypass -Command "' + Command + '"', '',
              SW_HIDE, ewWaitUntilTerminated, Result) then
    Result := -1;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Code: Integer;
begin
  Result := '';
  // an older copy of this hub: stop it so its files can be replaced
  if FileExists(HubDir + '\hub-control.ps1') then
    Exec('powershell.exe', '-NoProfile -ExecutionPolicy Bypass -File "' + HubDir + '\hub-control.ps1" -Action stop -HubDir "' +
         HubDir + '"', '', SW_HIDE, ewWaitUntilTerminated, Code);
  // another hub (e.g. C:\JCOMS\MedicalRadarHub) would fight over the module port and the modules
  if PowerShell('if (Get-NetTCPConnection -LocalPort 55011 -State Listen -ErrorAction SilentlyContinue) { exit 3 }') = 3 then
    Result := '이 PC에서 다른 MedicalRadar 허브가 이미 실행 중입니다 (TCP 55011 사용 중, 예: C:\JCOMS\MedicalRadarHub).' + #13#10 +
              '그 허브를 끄고 시작 프로그램에서 뺀 뒤 다시 설치하세요. 허브 두 개가 같은 모듈을 받으면 연결이 끊깁니다.';
end;

procedure Firewall(Name, Arguments: String);
var
  Code: Integer;
begin
  Exec(ExpandConstant('{sys}\netsh.exe'), 'advfirewall firewall delete rule name="' + Name + '"', '', SW_HIDE,
       ewWaitUntilTerminated, Code);
  if Arguments <> '' then
    Exec(ExpandConstant('{sys}\netsh.exe'), 'advfirewall firewall add rule name="' + Name + '" dir=in action=allow ' + Arguments,
         '', SW_HIDE, ewWaitUntilTerminated, Code);
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  IPs, Args, Settings: String;
begin
  if CurStep <> ssPostInstall then
    exit;
  if (KeyPage.Values[0] <> '') and not FileExists(KeyFile) then
    if not FileCopy(KeyPage.Values[0], KeyFile, True) then
      MsgBox('키 파일을 복사하지 못했습니다. ' + KeyFile + ' 로 직접 넣어 주세요.', mbError, MB_OK);

  IPs := RemotePage.Values[0];
  Args := '--keep-days 7';
  if IPs <> '' then
    Args := Args + ' --api-bind 0.0.0.0 --api-allow ' + IPs;
  SaveStringToFile(HubDir + '\hub-args.txt', Args, False);

  Firewall('MedicalRadar hub modules', 'protocol=TCP localport=55011 remoteip=localsubnet');
  Firewall('MedicalRadar hub discovery', 'protocol=UDP localport=55012 remoteip=localsubnet');
  if IPs <> '' then
    Firewall('MedicalRadar hub API', 'protocol=TCP localport=8770 remoteip=' + IPs)
  else
    Firewall('MedicalRadar hub API', '');

  // first run of the dashboard on this PC: connect it to this hub
  Settings := ExpandConstant('{localappdata}\Incare24V2\monitor-settings.json');
  if not FileExists(Settings) then begin
    ForceDirectories(ExtractFileDir(Settings));
    SaveStringToFile(Settings, '{"version":1,"heart":[60,70,85,94],"breath":[10,15,25,30],"floors":{},' +
                     '"hub":"http://127.0.0.1:8770"}', False);
  end;
end;
