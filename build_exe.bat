@echo off
REM ============================================================
REM  打包 selftest 工具为单文件 exe
REM  产物：dist\SlimeVR-SelfTest.exe（可拷到任意目录，双击自动刷同目录 firmware.bin）
REM  注意：auto_selftest.py 已内嵌 selftest_flash / selftest_ui，单文件自包含。
REM ============================================================
setlocal
cd /d "%~dp0"

echo [1/3] 检查/安装 PyInstaller...
python -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    python -m pip install pyinstaller || goto :fail
)

echo [2/3] 打包（esptool + 单文件入口，onefile）...
python -m PyInstaller --noconfirm --clean --onefile --name "SlimeVR-SelfTest" ^
    --collect-all esptool ^
    --hidden-import serial ^
    --hidden-import serial.tools.list_ports ^
    tools\auto_selftest.py
if errorlevel 1 goto :fail

echo [3/3] 完成！
echo 产物: dist\SlimeVR-SelfTest.exe
echo 用法: 把 exe 和 firmware.bin 放同一目录，双击 exe 即可（自动开浏览器显示结果）
exit /b 0

:fail
echo 打包失败！请检查 PyInstaller 安装或 Python 环境。
exit /b 1
