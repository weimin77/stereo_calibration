# 在 Windows 上重新打包（需要本机已安装 Python 3.10+，并勾选 Add python.exe to PATH）
# 用法：在仓库根目录双击 build_windows.bat 或执行 powershell -ExecutionPolicy Bypass -File build_windows.ps1
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

$venv = ".venv-build"
$python = Join-Path $venv "Scripts\python.exe"

if (-not (Test-Path $python)) {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        & py -3 -m venv $venv
    } elseif (Get-Command python -ErrorAction SilentlyContinue) {
        & python -m venv $venv
    } else {
        throw "未找到 Python 3，请先安装 Python 3.10+ 并勾选 Add python.exe to PATH"
    }
}

& $python -m pip install --upgrade pip
& $python -m pip install -r requirements-build.txt
& $python -m PyInstaller --noconfirm --clean stereo_calibration.spec
& $python packaging\post_build.py
Write-Host "打包完成: dist\StereoCalibration\StereoCalibration.exe 与 dist\StereoCalibration-Windows-x64.zip"
