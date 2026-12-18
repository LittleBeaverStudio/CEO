; 首席执行官 —— Inno Setup 安装脚本
#define AppName "首席执行官"
#define AppVersion "1.4.4"
#define AppExeName "首席执行官.exe"
#define AppPublisher "小河狸工作室"

[Setup]
AppId={{8C1F2A34-77C8-4E5B-9A0D-2F5B6C7D8E91}}
AppName={#AppName}
; v1.0.7：显示名不带版本号（"首席执行官"），版本与发布者放在下一行，
; 与"小河狸制片厂 / 2.3.0 | 小河狸工作室 | 日期"的形态一致
AppVerName={#AppName}
AppVersion={#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
OutputDir=dist_installer
OutputBaseFilename=首席执行官安装包_v{#AppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest
CloseApplications=yes
CloseApplicationsFilter=*首席执行官*
UninstallDisplayIcon={app}\{#AppExeName}
; v1.0.5：安装包/安装向导也用软件自己的 logo（与 exe、托盘、页面同一份 app.ico）
SetupIconFile=app.ico

[Files]
Source: "dist\{#AppName}\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion
; v1.2.9 桌面 logo 修复：PyInstaller onedir 把 app.ico 放进 _internal/，
; 但 [Icons] 的 IconFilename 指向 {app}\app.ico（根目录）。显式复制一份到根目录，
; 否则快捷方式找不到图标文件 → 桌面显示默认图标 / 空白。
Source: "app.ico"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
; v1.2.8：快捷方式显式指定 app.ico。只依赖 exe 内嵌图标时，Windows 图标缓存
; 会让「固定到任务栏」继续显示旧图标（甚至 Python 图标）。
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"; IconFilename: "{app}\app.ico"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; IconFilename: "{app}\app.ico"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加："

[Run]
Filename: "{sys}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command ""Stop-Process -Name '首席执行官' -Force -ErrorAction SilentlyContinue"""; Flags: runhidden waituntilterminated
Filename: "{app}\{#AppExeName}"; Description: "启动 {#AppName}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; 数据目录 %LOCALAPPDATA%\首席执行官（旧版为 小河狸首席执行官，程序首启自动迁移）由用户自行决定是否删除，安装器不触碰
Type: files; Name: "{app}\*.log"

[Code]
// v1.3.9：安装包升级、商店渠道下发的安装都走这里。
// 按进程名 + 安装目录双重匹配，连同采集子进程/托盘后台一起结束，
// 轮询确认进程真的消失后再覆盖文件，避免报
// “MoveFile 失败；错误代码 5，拒绝访问”。
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
  Script: String;
begin
  Script := '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command "'
    + '$n=''首席执行官''; '
    + '$d=''' + ExpandConstant('{app}') + '''; '
    + '$d=([IO.Path]::GetFullPath($d)).TrimEnd(''\'')+''\''; '
    + 'for($i=0;$i -lt 30;$i++){ '
    + '$p=@(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { $_.Name -eq ($n+''.exe'') -or ($_.ExecutablePath -and $(try { ([IO.Path]::GetFullPath($_.ExecutablePath)).StartsWith($d,[StringComparison]::OrdinalIgnoreCase) } catch { $false })) }); '
    + 'if($p.Count -eq 0){ exit 0 }; '
    + '$p | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; '
    + 'Start-Sleep -Milliseconds 500 }; '
    + 'exit 1"';
  Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
    Script, '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  if ResultCode = 1 then
    Result := '「首席执行官」还在运行，安装程序没法替换程序文件。' + #13#10 + #13#10
      + '请右键系统托盘里的小河狸图标 → 「退出程序」，等两秒后再点「重试」。' + #13#10
      + '如果托盘里没有图标，按 Ctrl+Shift+Esc 打开任务管理器，结束「首席执行官」进程即可。'
  else
    Result := '';
end;

// v1.0.7：不再调用 ie4uinit.exe。
// 32 位安装包访问系统目录会被重定向到 SysWOW64，那里没有这个文件，
// 安装时就弹 "Unable to execute file ... code 2"。
// 改用 shell32 的 SHChangeNotify 通知资源管理器刷新图标缓存，纯 API 调用不会失败。
const
  SHCNE_ASSOCCHANGED = $08000000;
  SHCNF_IDLIST = $0000;

procedure ShellNotify(wEventId: Integer; uFlags: Cardinal; dwItem1, dwItem2: Cardinal);
  external 'SHChangeNotify@shell32.dll stdcall';

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
    ShellNotify(SHCNE_ASSOCCHANGED, SHCNF_IDLIST, 0, 0);
end;
