@echo off
rem 与 start.bat 配对的停止入口：双击或命令行均可。
rem 实际逻辑在 stop.ps1，这里只做转发并透传参数（如 -KeepWrappers）。
setlocal
cd /d "%~dp0"

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop.ps1" %*
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" (
    echo.
    echo Stop failed with exit code %EXIT_CODE%.
    pause
)

exit /b %EXIT_CODE%
