@echo off
rem ---------------------------------------------------------------
rem  Token 401 diagnosis.
rem  tokenrefresh.bat answered 401 invalid_client ("Invalid client
rem  secret provided"). That has three very different causes, so this
rem  prints them apart:
rem    1. raw shape of every credential entry (length / encoding / JSON)
rem    2. the assembled JSON, with client_id / secret / refresh lengths
rem    3. one request per region and per encoding, so the region that
rem       says "Invalid client id" instead of "secret" stands out
rem  Read-only except for the one refresh attempt it makes.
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
"%PY%" "%~dp0..\quick_proxy.py" --tokendebug
echo.
pause
