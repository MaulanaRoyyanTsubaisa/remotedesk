@echo off
rem Cadangan kalau RemoteDesk.exe diblokir kebijakan kantor. Fungsinya sama.
setlocal EnableDelayedExpansion
set "DIR=%~dp0"
set "TOPIC="
set "URL="
for /f "usebackq tokens=1,* delims==" %%a in ("%DIR%RemoteDesk.ini") do (
  if /i "%%a"=="topic" set "TOPIC=%%b"
  if /i "%%a"=="url" set "URL=%%b"
)
if "%URL%"=="" (
  for /f "usebackq delims=" %%u in (`curl.exe -s "https://ntfy.sh/%TOPIC%/raw?poll=1&since=latest"`) do set "URL=%%u"
)
if "%URL%"=="" ( echo Gagal mengambil alamat host. Pastikan PC rumah menyala. & pause & exit /b 1 )
set "B=%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"
if not exist "%B%" set "B=%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"
if not exist "%B%" set "B=%ProgramFiles%\Google\Chrome\Application\chrome.exe"
if not exist "%B%" set "B=%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"
set "EXTRA="
if /i "%URL:~0,7%"=="http://" set "EXTRA=--unsafely-treat-insecure-origin-as-secure=%URL%"
start "" "%B%" --app=%URL% --user-data-dir="%LOCALAPPDATA%\RemoteDesk\profile" --no-first-run --no-default-browser-check --disable-background-timer-throttling --disable-renderer-backgrounding --disable-backgrounding-occluded-windows --autoplay-policy=no-user-gesture-required %EXTRA%
