@echo off
REM ============================================================
REM  一键安装：在项目目录创建 .venv 虚拟环境并安装依赖。
REM
REM  要求：系统已安装 Python 3.8 或更新版本，并加入 PATH。
REM ============================================================

setlocal enabledelayedexpansion
chcp 65001 >nul

set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

REM ---- 找一个可用的引导 Python（任意版本均可，主要用来创建 venv） ----
set "BOOT_PY="
for %%P in (python.exe python3.exe) do (
  if not defined BOOT_PY (
    where %%P >nul 2>nul
    if not errorlevel 1 set "BOOT_PY=%%P"
  )
)

if not defined BOOT_PY (
  echo [ERR] 未找到 python.exe。请先安装 Python 3.8+ 并加入 PATH:
  echo       https://www.python.org/downloads/
  pause
  exit /b 1
)

REM ---- 检查 Python 版本是否 ≥ 3.8 ----
for /f "tokens=2 delims=. " %%V in ('%BOOT_PY% -c "import sys; print(sys.version_info[0], sys.version_info[1])"') do (
  set "PY_MINOR=%%V"
)
%BOOT_PY% -c "import sys; sys.exit(0 if sys.version_info >= (3,8) else 1)"
if errorlevel 1 (
  echo [ERR] 当前 Python 版本太低（需要 3.8+）。
  %BOOT_PY% --version
  echo 请安装 Python 3.10 或更高版本：https://www.python.org/downloads/
  pause
  exit /b 1
)

%BOOT_PY% --version

echo.
echo [INFO] 在 .venv 创建虚拟环境 ...
%BOOT_PY% -m venv .venv
if not exist ".venv\Scripts\python.exe" (
  echo [ERR] 虚拟环境创建失败。
  pause
  exit /b 1
)

echo.
echo [INFO] 升级 pip ...
".venv\Scripts\python.exe" -m pip install --upgrade pip

echo.
echo [INFO] 安装项目依赖（requirements.txt）...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
  echo [ERR] 依赖安装失败。
  pause
  exit /b 1
)

echo.
echo [INFO] 安装 Playwright 自带浏览器（chromium，备用）...
".venv\Scripts\python.exe" -m playwright install chromium

echo.
echo [OK] 全部安装完成。现在可以双击 run_gui.bat 启动 GUI。
pause
endlocal
