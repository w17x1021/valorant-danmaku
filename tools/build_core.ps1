# 打包「核心版」：去掉日语 OCR（PaddleOCR）等重型可选依赖，控制在 100MB 以内。
#
# 和 tools/build_exe.ps1 的区别：
# - 排除 paddle / paddlex / cv2 / onnxruntime / pandas / pypdfium2（合计约 550MB）
# - 排除 collect-all 中的相关包
# - 保留核心功能：语音识别（Whisper）、翻译（机翻+大模型）、英/中 OCR（Windows 自带）
#
# 日语 OCR 功能缺失时，程序会提示「缺 PaddleOCR 依赖」，用户可通过安装脚本补齐。

param(
    [string]$Python = "",
    [string]$OutDir = "",
    [switch]$Console
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if (-not $Python) {
    $candidate = Join-Path $root ".venv\Scripts\python.exe"
    if (Test-Path $candidate) { $Python = $candidate } else { $Python = "python" }
}
if (-not $OutDir) { $OutDir = Join-Path $root "build-core" }

Write-Host "Python : $Python"
Write-Host "输出   : $OutDir"
& $Python -c "import PyInstaller, sys; print('PyInstaller', PyInstaller.__version__, '| Python', sys.version.split()[0])"
if ($LASTEXITCODE -ne 0) { throw "PyInstaller 没装：先运行 $Python -m pip install pyinstaller" }

$mode = if ($Console) { "--console" } else { "--windowed" }
$dist = Join-Path $OutDir "dist"
$work = Join-Path $OutDir "work"

# 核心包需要 collect-all（有数据文件/动态导入/原生 DLL）
$collectAll = @(
    "ctranslate2", "faster_whisper", "tokenizers",
    "soundcard", "av", "huggingface_hub",
    "cffi", "pycparser", "certifi"
)

# 单文件模块用 hidden-import（collect-all 收不到单文件）
$hiddenImports = @(
    "sounddevice", "typing_extensions", "numpy", "PIL"
)

# 明确排除的重型可选包（只排真正不需要的）
# 注意：cffi/typing_extensions/pycparser 是 soundcard/ctranslate2 的必需依赖，不能排
$excludes = @(
    "paddle", "paddlex", "paddleocr", "cv2", "opencv-python",
    "onnxruntime", "pandas", "pypdfium2", "pypdfium2_raw",
    "pytest", "matplotlib", "IPython", "torch", "scipy",
    "PaddleOCR", "shapely", "pyclipper", "pydantic", "pydantic_core",
    "cryptography", "hf_xet", "frozenlist", "yarl", "multidict",
    "aiohttp", "aiosignal", "aiohappyeyeballs", "propcache",
    "bcrypt"
)

$cliArgs = @(
    "-m", "PyInstaller",
    "--noconfirm",
    $mode,
    "--onedir",
    "--name", "ValorantDanmaku",
    "--distpath", $dist,
    "--workpath", $work,
    "--specpath", $OutDir,
    "--icon", (Join-Path $root "assets\app.ico"),
    "--add-data", "$root\assets;assets",
    "--add-data", "$root\app\ocr\ocr_worker.ps1;app\ocr",
    "--collect-submodules", "app"
)
foreach ($pkg in $collectAll) { $cliArgs += @("--collect-all", $pkg) }
foreach ($pkg in $hiddenImports) { $cliArgs += @("--hidden-import", $pkg) }
foreach ($pkg in $excludes) { $cliArgs += @("--exclude-module", $pkg) }
$cliArgs += (Join-Path $root "run.pyw")

Write-Host ""
Write-Host "开始打包核心版（排除日语 OCR 等重型依赖）..." -ForegroundColor Cyan
& $Python @cliArgs
if ($LASTEXITCODE -ne 0) { throw "PyInstaller 失败，退出码 $LASTEXITCODE" }

$exe = Join-Path $dist "ValorantDanmaku\ValorantDanmaku.exe"
if (-not (Test-Path $exe)) { throw "没找到 $exe" }

$size = [math]::Round((Get-ChildItem (Split-Path $exe) -Recurse -File |
                       Measure-Object -Sum Length).Sum / 1MB, 0)
Write-Host ""
Write-Host "核心版打包完成：$exe" -ForegroundColor Green
Write-Host "整包大小：$size MB"
