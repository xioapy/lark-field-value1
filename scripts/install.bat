@echo off
chcp 65001 >nul

echo ========================================
echo   飞书参数字段管理系统 - 安装依赖
echo ========================================

REM 检查 uv 是否安装
where uv >nul 2>&1
if %errorlevel% neq 0 (
    echo [错误] 未找到 uv，请先安装: https://github.com/astral-sh/uv
    echo.
    echo 安装命令:
    echo   powershell -c "irm https://astral.sh/uv/install.ps1 | iex"
    pause
    exit /b 1
)

echo.
echo [1/2] 安装后端依赖...
cd /d "%~dp0..\backend"
if not exist "pyproject.toml" (
    echo [错误] 未找到 backend/pyproject.toml
    pause
    exit /b 1
)
call uv sync

if %errorlevel% neq 0 (
    echo [错误] 后端依赖安装失败
    pause
    exit /b 1
)

echo.
echo [2/2] 安装前端依赖...
cd /d "%~dp0..\frontend"
if not exist "package.json" (
    echo [错误] 未找到 frontend/package.json
    pause
    exit /b 1
)
call npm install

if %errorlevel% neq 0 (
    echo [错误] 前端依赖安装失败
    pause
    exit /b 1
)

echo.
echo ========================================
echo   依赖安装完成！
echo ========================================
echo.
echo 下一步: 运行 scripts\start.bat 启动服务
echo.
pause
