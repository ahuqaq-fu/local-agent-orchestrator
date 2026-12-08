; Inno Setup 安装向导脚本：mobirail（Windows 免环境原生桌面安装版）
; 使用方法：先运行 python build/build_windows.py 生成 dist\mobirail\，再用 Inno Setup 编译本脚本。

#define MyAppName "mobirail"
#define MyAppEnName "mobirail"
; 单一版本真相源位于 app/config.py -> APP_VERSION（打包前请保持与此一致，或通过 ISCC /DMyAppVersion=... 传入）
#ifndef MyAppVersion
  #define MyAppVersion "1.0.1"
#endif
#define MyAppPublisher "mobirail"
#define MyAppExeName "mobirail.exe"

[Setup]
AppId={{8F6A3C2E-7D4B-4E91-9A12-34B8D7E5C109}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
; 支持安装到 Program Files 或任意含中文与空格路径（用户数据自动写入 %LOCALAPPDATA%\LocalAgentOrchestrator\data）
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
AllowNoIcons=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=..\dist\installer
OutputBaseFilename=mobirail-Setup-v{#MyAppVersion}
SetupIconFile=..\assets\app_icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
DisableProgramGroupPage=yes

[Languages]
Name: "chinesesimp"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式(&D)"; GroupDescription: "附加任务："

[Files]
Source: "..\dist\{#MyAppEnName}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; AppUserModelID: "MobiRail.Desktop.App"
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; AppUserModelID: "MobiRail.Desktop.App"
Name: "{group}\卸载 {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon; AppUserModelID: "MobiRail.Desktop.App"

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "立即启动 {#MyAppName}"; Flags: nowait postinstall skipifsilent
