@echo off
chcp 65001 >nul

echo ========================================
echo   停止飞书参数字段管理系统服务
echo ========================================

pwsh.exe -NoProfile -File "%~dp0clean_ports.ps1"

echo.
echo 服务已停止
pause
