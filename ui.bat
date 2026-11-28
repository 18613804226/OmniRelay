@echo off
rem ---------------------------------------------------------------
rem  Launch the quickrelay config panel (qr_ui.py). ASCII only.
rem ---------------------------------------------------------------
setlocal
cd /d "%~dp0"
set "PY="
if exist "%~dp0pythonw.exe" set "PY=%~dp0pythonw.exe"
if not defined PY if exist "%~dp0python.exe" set "PY=%~dp0python.exe"
if not defined PY (
  for /f "delims=" %%D in ('dir /b /ad /o-n "%LOCALAPPDATA%\Programs\Python" 2^>nul') do (
    if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\%%D\pythonw.exe" (
      set "PY=%LOCALAPPDATA%\Programs\Python\%%D\pythonw.exe"
    )
  )
)
if not defined PY (
  for /f "delims=" %%P in ('where pythonw 2^>nul ^| findstr /v /i "WindowsApps"') do (
    if not defined PY set "PY=%%P"
  )
)
if not defined PY (
  for /f "delims=" %%P in ('where python 2^>nul ^| findstr /v /i "WindowsApps"') do (
    if not defined PY set "PY=%%P"
  )
)
if not defined PY (
  echo [ERROR] pythonw.exe / python.exe not found.
  pause
  exit /b 1
)
start "" "%PY%" "%~dp0qr_ui.py"
