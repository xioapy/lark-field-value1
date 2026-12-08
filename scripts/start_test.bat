@echo off
REM Start an isolated test instance on frontend :3003 and backend :8003.
REM This script never cleans or stops the default :3000/:8000 instance.
chcp 65001 >nul

pwsh.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_test.ps1" %*
set RC=%ERRORLEVEL%

echo.
echo ========================================
echo   Test startup script finished (exit code=%RC%).
echo ========================================
pause
