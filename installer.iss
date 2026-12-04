; 瓦罗兰特翻译助手 V1.1 安装包脚本（Inno Setup 6）
; 编译：ISCC.exe installer.iss
;
; 核心版（93MB）：不含日语 OCR（PaddleOCR），用户需要时在程序内下载。
; 所有功能选项保留，缺组件时程序会引导用户安装。

#define AppName "瓦罗兰特翻译助手"
#define AppNameEn "ValorantDanmaku"
#define AppVer "1.1"
#define AppExe "ValorantDanmaku.exe"
; 核心版构建输出目录
#define SourceDir "build-core\dist\ValorantDanmaku"

[Setup]
AppId={{8E4C1B27-6B3A-4F55-9C2E-2D7E8E1A5C10}
AppName={#AppName}
AppVersion={#AppVer}
AppPublisher={#AppName}
DefaultDirName={autopf}\{#AppNameEn}
DefaultGroupName={#AppName}
OutputDir=dist_installer
OutputBaseFilename={#AppName}-Setup-{#AppVer}
UninstallDisplayIcon={app}\{#AppExe}
SetupIconFile=assets\app.ico
WizardImageFile=assets\wizard_image.bmp
WizardSmallImageFile=assets\wizard_small.bmp
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
DisableDirPage=no
DisableProgramGroupPage=no
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
DisableWelcomePage=no

[Languages]
; Inno Setup 6 默认安装没有中文语言包，向导用英文；程序界面本身是中文

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; \
    Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; Description: "立即启动 {#AppName}"; \
    Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}\logs"
Type: filesandordirs; Name: "{app}\cache"
Type: filesandordirs; Name: "{app}\models"
Type: filesandordirs; Name: "{app}\cuda"
