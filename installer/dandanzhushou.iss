; ============================================================================
; 蛋蛋助手 Windows 安装包脚本（Inno Setup 6+）
;
; 编译：
;   1. python build_windows.py           （生成 dist\蛋蛋助手）
;   2. ISCC.exe installer\dandanzhushou.iss （生成 蛋蛋助手-Setup-x64.exe）
;
; 静默安装（无需用户干预）：
;   蛋蛋助手-Setup-x64.exe /VERYSILENT /SUPPRESSMSGBOXES /NORESTART
; 静默卸载：
;   unins000.exe /VERYSILENT /SUPPRESSMSGBOXES /NORESTART
; ============================================================================

#define MyAppName       "蛋蛋助手"
#define MyAppVersion    "0.1.0"
#define MyAppPublisher  "蛋蛋助手"
#define MyAppExeName    "蛋蛋助手.exe"

[Setup]
AppId={{F3A7C2E1-9D4B-4E62-8A17-9E4F2A17B3D6}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\蛋蛋助手
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
OutputDir=..\installer_output
OutputBaseFilename=蛋蛋助手-Setup-x64
SetupIconFile=..\assets\dandanzhushou.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/ultra64
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
WizardStyle=modern
; 允许普通用户安装，也允许通过命令行提权覆盖（企业静默部署友好）
PrivilegesRequiredOverridesAllowed=dialog commandline
MinVersion=10.0
CloseApplications=yes

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "..\dist\蛋蛋助手\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\卸载 {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#MyAppName}}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; 仅清理程序目录；用户数据（%APPDATA%\蛋蛋助手）由用户自行决定是否删除
Type: filesandordirs; Name: "{app}"
