# 在 Windows 上重新打包（需要本机已安装 Python 3.10+，并勾选 Add python.exe to PATH）
# 用法：在仓库根目录双击 build_windows.bat 或执行 powershell -ExecutionPolicy Bypass -File build_windows.ps1
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

function Assert-ExitCode {
    param([string]$Step)
    if ($LASTEXITCODE -ne 0) {
        $code = $LASTEXITCODE
        Write-Host "[错误] $Step 失败（退出码 $code），已中止打包。" -ForegroundColor Red
        exit $code
    }
}

$venv = ".venv-build"
$python = Join-Path $venv "Scripts\python.exe"

if (-not (Test-Path $python)) {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        & py -3 -m venv $venv
        Assert-ExitCode "创建虚拟环境 (py -3 -m venv)"
    } elseif (Get-Command python -ErrorAction SilentlyContinue) {
        & python -m venv $venv
        Assert-ExitCode "创建虚拟环境 (python -m venv)"
    } else {
        Write-Host "[错误] 未找到 Python 3，请先安装 Python 3.10+ 并勾选 Add python.exe to PATH" -ForegroundColor Red
        exit 1
    }
}

if (-not (Test-Path $python)) {
    Write-Host "[错误] 虚拟环境创建失败：未找到 $python" -ForegroundColor Red
    exit 1
}

& $python -m pip install --upgrade pip
Assert-ExitCode "升级 pip"
& $python -m pip install -r requirements-build.txt
Assert-ExitCode "安装构建依赖"
& $python -m PyInstaller --noconfirm --clean stereo_calibration.spec
Assert-ExitCode "PyInstaller 打包"
& $python packaging\post_build.py
Assert-ExitCode "生成发行压缩包"

Write-Host "打包完成: dist\StereoCalibration\StereoCalibration.exe 与 dist\StereoCalibration-Windows-x64.zip"
exit 0
