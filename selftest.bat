@echo off
rem ---------------------------------------------------------------
rem  Offline check: syntax + parser assertions. No network needed.
rem  ASCII only on purpose (Chinese text in a .bat breaks cmd.exe).
rem ---------------------------------------------------------------
setlocal
cd /d "%~dp0"
set "PYTHONIOENCODING=utf-8"
set "PY="
if exist "%~dp0python.exe" set "PY=%~dp0python.exe"
if not defined PY (
  for /f "delims=" %%D in ('dir /b /ad /o-n "%LOCALAPPDATA%\Programs\Python" 2^>nul') do (
    if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\%%D\python.exe" (
      set "PY=%LOCALAPPDATA%\Programs\Python\%%D\python.exe"
    )
  )
)
if not defined PY if exist "C:\Python313\python.exe" set "PY=C:\Python313\python.exe"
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
echo [1/2] syntax check ...
"%PY%" -m py_compile "%~dp0quick_proxy.py" "%~dp0qr_runtime.py" "%~dp0qr_common.py" "%~dp0qr_auth.py" "%~dp0qr_diagnostics.py" "%~dp0qr_protocols.py" "%~dp0qr_agents.py" "%~dp0qr_providers.py"
if errorlevel 1 (
  echo [ERROR] syntax error - send me the line number above.
  pause
  exit /b 1
)
echo       ok
echo.
echo [2/2] parser selftest ...
echo.
"%PY%" "%~dp0quick_proxy.py" --selftest
echo.
pause
