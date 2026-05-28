@echo off
REM ============================================================
REM  启动一个带 CDP 调试端口的 Google Chrome 实例。
REM  这个实例的 cookie/登录态会保存在独立的 user-data-dir 里，
REM  不会污染你日常使用的 Chrome 配置。
REM
REM  使用步骤：
REM    1) 双击运行本脚本（首次启动是空白配置，请在里面手动登录目标网站）
REM    2) 保持这个 Chrome 窗口开着
REM    3) 在另一个终端运行: python -m scraper.main <目标URL>
REM ============================================================

setlocal

REM 调试端口，可改。改了之后 config.yaml 里的 cdp_endpoint 也要改。
set "DEBUG_PORT=9222"

REM 独立的 Chrome 用户数据目录（登录态保存在这里）
set "PROFILE_DIR=%USERPROFILE%\StructAIWeb_chrome_profile"

REM 查找 Chrome 可执行文件
set "CHROME_EXE="
if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" (
  set "CHROME_EXE=%ProgramFiles%\Google\Chrome\Application\chrome.exe"
) else if exist "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" (
  set "CHROME_EXE=%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
) else if exist "%LocalAppData%\Google\Chrome\Application\chrome.exe" (
  set "CHROME_EXE=%LocalAppData%\Google\Chrome\Application\chrome.exe"
)

if "%CHROME_EXE%"=="" (
  echo [ERR] 没找到 Chrome 可执行文件。
  echo       请确认 Google Chrome 已安装，或手动改本脚本里的 CHROME_EXE 路径。
  pause
  exit /b 1
)

echo [INFO] Chrome:        %CHROME_EXE%
echo [INFO] Debug port:    %DEBUG_PORT%
echo [INFO] Profile dir:   %PROFILE_DIR%
echo.
echo 启动后请在浏览器里手动登录目标网站，然后保留这个窗口。
echo 在另一个终端运行: python -m scraper.main https://laughchat.cn/home
echo.

start "" "%CHROME_EXE%" --remote-debugging-port=%DEBUG_PORT% --user-data-dir="%PROFILE_DIR%" --no-first-run --no-default-browser-check

endlocal
