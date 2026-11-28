@echo off
rem ---------------------------------------------------------------
rem  Measure how much context Amazon Quick really reads.
rem  For each size it sends ONE question whose answer is three
rem  marker codes buried at 5% / 50% / 90% of a long log dump.
rem  All three back = that size really reached the model.
rem  ASCII only on purpose (Chinese bytes in a .bat break cmd.exe
rem  parsing after the codepage switch).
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

if not defined QUICK_CTX_SIZES set "QUICK_CTX_SIZES=30000,60000,120000,200000"
echo python      = %PY%
echo sizes       = %QUICK_CTX_SIZES%  (chars; override with QUICK_CTX_SIZES)
echo this sends one real request per size and may take a few minutes.
echo.
"%PY%" "%~dp0..\quick_proxy.py" --ctxprobe
echo.
echo a copy is saved to quick-py\ctxprobe.log
pause
exit /b 0
