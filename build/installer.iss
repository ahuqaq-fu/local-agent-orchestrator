; Inno Setup 安装向导脚本：流水线协同（Windows 免环境原生桌面安装版）
; 使用方法：先运行 python build/build_windows.py 生成 dist\LocalAgentOrchestrator\，再用 Inno Setup 编译本脚本。

#define MyAppName "流水线协同"
#define MyAppEnName "LocalAgentOrchestrator"
#define MyAppVersion "1.0.0"
#define MyAppPublisher "流水线协同"
#define MyAppExeName "LocalAgentOrchestrator.exe"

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
OutputBaseFilename=LocalAgentOrchestrator-Setup-v{#MyAppVersion}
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
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; AppUserModelID: "LocalAgentOrchestrator.PipelineCollab.Desktop"
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; AppUserModelID: "LocalAgentOrchestrator.PipelineCollab.Desktop"
Name: "{group}\卸载 {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon; AppUserModelID: "LocalAgentOrchestrator.PipelineCollab.Desktop"

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "立即启动 {#MyAppName}"; Flags: nowait postinstall skipifsilent
