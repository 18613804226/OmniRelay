@echo off
rem ---------------------------------------------------------------
rem  Delta probe: 2 real turns against Quick.
rem  Turn 1 asks the model to remember 4821.
rem  Turn 2 sends ONLY "what was that number" with no history.
rem  If it answers 4821, Quick keeps the thread server-side and the
rem  proxy may send only the new part of each turn (QUICK_DELTA=1).
rem  If not, set QUICK_DELTA=0 in start.bat.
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
"%PY%" "%~dp0..\quick_proxy.py" --deltaprobe
echo.
pause
