@echo off
rem ---------------------------------------------------------------
rem  Inner worker for probe.bat.  ASCII only.
rem  Finds a REAL python.exe. The "python" on PATH is the Microsoft
rem  Store alias stub, which exits without running anything.
rem ---------------------------------------------------------------
setlocal
cd /d "%~dp0.."
set "PYTHONIOENCODING=utf-8"
set "QUICK_AGENT_MODE=smart"
set "QUICK_THINKING=low"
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
if not defined PY if exist "C:\Python311\python.exe" set "PY=C:\Python311\python.exe"

if not defined PY (
  for /f "delims=" %%P in ('where python 2^>nul ^| findstr /v /i "WindowsApps"') do (
    if not defined PY set "PY=%%P"
  )
)

if not defined PY (
  echo [ERROR] python.exe not found.
  echo         Install Python 3.10+ or use the packaged exe.
  exit /b 1
)

echo python = %PY%
echo.
"%PY%" -c "import sys;print('version =',sys.version.split()[0]);print('exe     =',sys.executable)"
if errorlevel 1 (
  echo [ERROR] that interpreter cannot run. 
  exit /b 1
)
echo.

"%PY%" "%~dp0..\quick_proxy.py" --probe
echo.
echo exit code = %ERRORLEVEL%
