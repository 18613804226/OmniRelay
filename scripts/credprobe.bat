@echo off
rem ---------------------------------------------------------------
rem  Credential probe: read-only.
rem  Quick stores its auth JSON in the Windows Credential Manager,
rem  split into _chunk_0..N. This prints the field names so the
rem  proxy can refresh its own token instead of re-capturing with
rem  mitmproxy every 30-60 minutes.
rem  It reads only. Nothing is modified, nothing is sent anywhere.
rem  ASCII only on purpose: Chinese bytes in a .bat break cmd.exe.
rem ---------------------------------------------------------------
setlocal
cd /d "%~dp0.."

set "PYTHONIOENCODING=utf-8"
set "PY="
if exist "%~dp0..\python.exe" set "PY=%~dp0..\python.exe"
if not defined PY (
  for /f "delims=" %%D in ('dir /b /ad /o-n "%LOCALAPPDATA%\Programs\Python" 2^>nul') do (
    if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\%%D\python.exe" (
      set "PY=%LOCALAPPDATA%\Programs\Python\%%D\python.exe"
    )
  )
)
if not defined PY if exist "C:\Python313\python.exe" set "PY=C:\Python313\python.exe"
if not defined PY (
  for /f "delims=" %%P in ('where python 2^>nul') do (
    if not defined PY set "PY=%%P"
  )
)
if not defined PY if exist "C:\Python312\python.exe" set "PY=C:\Python312\python.exe"
if not defined PY (
  for /f "delims=" %%P in ('where python 2^>nul ^| findstr /v /i "WindowsApps"') do (
    if not defined PY set "PY=%%P"
  )
)
if not defined PY (
  echo [ERROR] python.exe not found.
  pause
  exit /b 1
)

echo python = %PY%
echo.
"%PY%" "%~dp0..\quick_proxy.py" --credprobe
echo.
pause
