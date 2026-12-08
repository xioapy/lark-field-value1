@echo off
REM Force Windows console to UTF-8 so cmd /K child windows can render
REM Chinese product banners without garbage characters. Must use ASCII
REM file encoding (no BOM) so cmd.exe does not mis-parse the leading '@'.
chcp 65001 >nul

REM Compatibility shim: hand off to start.ps1 (frontend + backend only,
REM no E2E / Lark sync / Playwright).
REM NOTE: do NOT use `start /WAIT` -- the `start` builtin detaches stdout
REM from the current console, so the user would see the FINAL banner
REM silently disappear and assume nothing started.
REM Instead we call PowerShell 7 directly, which keeps stdout attached
REM to the launching cmd window.
pwsh.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" %*
set RC=%ERRORLEVEL%

echo.
echo ========================================
echo   Startup script finished (exit code=%RC%). Run scripts\stop.bat to stop services.
echo ========================================
pause
