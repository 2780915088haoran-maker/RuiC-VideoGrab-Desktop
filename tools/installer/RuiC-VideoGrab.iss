#define AppName "RuiC VideoGrab"
#define AppVersion "1.8.20"
#define AppExe "RuiC-VideoGrab.exe"
#define WebSetup "MicrosoftEdgeWebview2Setup.exe"

[Setup]
AppId={{9B9103D7-6ACE-4D08-9832-D01A55BD225A}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
VersionInfoVersion={#AppVersion}.0
VersionInfoProductName={#AppName}
VersionInfoDescription={#AppName} 安装程序
DefaultDirName={localappdata}\Programs\{#AppName}
DefaultGroupName={#AppName}
DisableDirPage=no
DisableProgramGroupPage=yes
AllowNoIcons=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
WizardStyle=modern
SetupIconFile=..\..\assets\desktop.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
UninstallFilesDir={app}\uninstall
SetupMutex=RuiC.VideoGrab.9B9103D7.Setup
CloseApplications=no
RestartApplications=no
ChangesAssociations=no
OutputBaseFilename=RuiC-VideoGrab-Setup-{#AppVersion}-x64
Compression=lzma2/normal
LZMANumBlockThreads=2
SolidCompression=yes
DiskSpanning=no

[Languages]
Name: "zh_CN"; MessagesFile: "{#Dependencies}\ChineseSimplified.isl"

[Messages]
SetupWindowTitle=%1 安装向导
SelectDirDesc=安装位置
SelectDirLabel3=软件和下载的作品将存放在所选目录。请选择有足够空间且可以写入的位置。
SelectDirBrowseLabel=点击“浏览”选择其他位置，点击“下一步”继续。
FinishedHeadingLabel=安装完成
FinishedLabel=[name] 已准备就绪。可在“设置”中查看作品的保存位置。
ConfirmUninstall=要卸载 %1 吗？%n%n已下载的作品、任务、登录配置和日志会保留在安装目录中。
UninstalledAll=%1 已卸载。已下载的作品和本机数据已保留。

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "快捷方式"

[Files]
Source: "{#Dependencies}\{#WebSetup}"; Flags: dontcopy
Source: "{#Payload}\{#AppExe}"; DestDir: "{app}"; Flags: ignoreversion solidbreak
Source: "{#Payload}\_internal\*"; Excludes: "debug.log"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "使用说明.txt"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"
Name: "{userdesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"; Description: "启动 {#AppName}"; Flags: nowait postinstall skipifsilent

[Code]
const
  WebKey = 'SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';

function HasWebView2: Boolean;
var
  Version: String;
begin
  Result := (RegQueryStringValue(HKLM32, WebKey, 'pv', Version) and
             (Version <> '') and (Version <> '0.0.0.0')) or
            (RegQueryStringValue(HKCU, WebKey, 'pv', Version) and
             (Version <> '') and (Version <> '0.0.0.0'));
end;

function ProgramBusy: Boolean;
var
  Exe: String;
  Stream: TFileStream;
begin
  Result := False;
  Exe := ExpandConstant('{app}\{#AppExe}');
  if not FileExists(Exe) then Exit;
  try
    Stream := TFileStream.Create(Exe, fmOpenReadWrite or fmShareDenyNone);
    Stream.Free;
  except
    Result := True;
  end;
end;

function TargetError: String;
begin
  Result := '';
  if (FileExists(ExpandConstant('{app}\{#AppExe}')) or
      DirExists(ExpandConstant('{app}\_internal'))) and
     not FileExists(ExpandConstant('{app}\uninstall\unins000.exe')) then
    Result := '该目录已有便携版或其他程序。请选择新目录，保留原来的软件和作品。'
  else if ProgramBusy then
    Result := '安装目录中的程序正在运行或无法写入。请先退出该版本，确认目录可写后再继续。';
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  Problem: String;
begin
  Result := True;
  if CurPageID = wpSelectDir then begin
    Problem := TargetError;
    Result := Problem = '';
    if not Result then SuppressibleMsgBox(Problem, mbError, MB_OK, IDOK);
  end;
end;

procedure InitializeWizard;
begin
  if not HasWebView2 then
    WizardForm.SelectDirLabel.Caption := '此电脑需要 WebView2。安装时将联网从微软获取运行组件。请为软件和下载的作品选择可写入的位置。';
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Code: Integer;
begin
  Result := TargetError;
  if (Result <> '') or HasWebView2 then Exit;
  WizardForm.PreparingLabel.Caption := '正在安装 Microsoft Edge WebView2，请保持网络连接…';
  ExtractTemporaryFile('{#WebSetup}');
  if not Exec(ExpandConstant('{tmp}\{#WebSetup}'), '/silent /install', '', SW_HIDE, ewWaitUntilTerminated, Code)
     or not HasWebView2 then
    Result := 'WebView2 尚未安装。请检查网络连接，或从微软官网安装 WebView2 运行时后重试。';
end;

function InitializeUninstall: Boolean;
begin
  Result := not ProgramBusy;
  if not Result then
    SuppressibleMsgBox('请先退出此目录中的 RuiC VideoGrab，再执行卸载。', mbError, MB_OK, IDOK);
end;
