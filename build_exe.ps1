# ============================================================
#  打包 selftest 工具为单文件 exe
#  产物：dist\SlimeVR-SelfTest.exe（可拷到任意目录，双击自动刷同目录 firmware.bin）
#  注意：auto_selftest.py 已内嵌 selftest_flash / selftest_ui，单文件自包含。
#  用法：.\build_exe.ps1
# ============================================================
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

Write-Host "[1/3] 检查/安装 PyInstaller..."
python -m PyInstaller --version 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    python -m pip install pyinstaller
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller 安装失败" }
}

Write-Host "[2/3] 打包（esptool + 单文件入口，onefile）..."
python -m PyInstaller --noconfirm --clean --onefile --name "SlimeVR-SelfTest" `
    --collect-all esptool `
    --hidden-import serial `
    --hidden-import serial.tools.list_ports `
    tools\auto_selftest.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller 打包失败" }

Write-Host "[3/3] 完成！"
Write-Host "产物: dist\SlimeVR-SelfTest.exe"
Write-Host "用法: 把 exe 和 firmware.bin 放同一目录，双击 exe 即可（自动开浏览器显示结果）"
exit 0