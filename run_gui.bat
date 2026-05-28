@echo off
REM ============================================================
REM  启动 StructAIWeb 桌面应用（Tkinter GUI）
REM
REM  自动查找一个带依赖的 Python 解释器：
REM    1) 项目目录下的 .venv\Scripts\python.exe
REM    2) 当前 PATH 上的 python（如果能 import 我们的依赖）
REM    3) 用户家目录下 Anaconda3/miniconda3 各 env 里的 python
REM
REM  都没找到时提示运行 install.bat 安装依赖。
REM ============================================================

setlocal enabledelayedexpansion
chcp 65001 >nul

set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"
set "PYTHONIOENCODING=utf-8"

set "PY="
set "PROBE=import httpx, playwright, bs4, lxml, yaml, tldextract"

REM ---- 1) 项目 .venv ----
if exist "%SCRIPT_DIR%.venv\Scripts\python.exe" (
  "%SCRIPT_DIR%.venv\Scripts\python.exe" -c "%PROBE%" >nul 2>nul
  if not errorlevel 1 (
    set "PY=%SCRIPT_DIR%.venv\Scripts\python.exe"
  )
)

REM ---- 2) PATH 上的 python ----
if not defined PY (
  for /f "delims=" %%P in ('where python 2^>nul') do (
    if not defined PY (
      "%%P" -c "%PROBE%" >nul 2>nul
      if not errorlevel 1 (
        set "PY=%%P"
      )
    )
  )
)

REM ---- 3) Anaconda / miniconda envs ----
if not defined PY (
  for %%R in (
    "%USERPROFILE%\Anaconda3\envs"
    "%USERPROFILE%\miniconda3\envs"
    "%ProgramData%\Anaconda3\envs"
    "C:\Anaconda3\envs"
    "C:\ProgramData\Anaconda3\envs"
  ) do (
    if exist %%R (
      for /d %%E in ("%%~R\*") do (
        if not defined PY (
          if exist "%%~E\python.exe" (
            "%%~E\python.exe" -c "%PROBE%" >nul 2>nul
            if not errorlevel 1 (
              set "PY=%%~E\python.exe"
            )
          )
        )
      )
    )
  )
)

if not defined PY (
  echo.
  echo [ERR] 未找到包含完整依赖的 Python 解释器。
  echo.
  echo 请先双击运行 install.bat 一键安装依赖；或手动执行：
  echo     python -m venv .venv
  echo     .venv\Scripts\activate
  echo     pip install -r requirements.txt
  echo.
  pause
  exit /b 1
)

echo [INFO] 使用 Python: %PY%
"%PY%" -m scraper.gui

if errorlevel 1 (
  echo.
  echo [ERR] GUI 启动失败。详情见上方报错。
  pause
)

endlocal
