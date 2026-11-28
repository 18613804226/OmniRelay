@echo off
rem ---------------------------------------------------------------
rem  Handshake check: open a real WebSocket and do session_connect,
rem  but NEVER send a prompt. Takes ~3 seconds and costs nothing.
rem  Use it to tell two failures apart:
rem    HANDSHAKE OK      -> token is valid, URL encoding is right
rem    401 Unauthorized  -> the token itself was refused
rem  ASCII only on purpose: Chinese bytes in a .bat break cmd.exe.
rem ---------------------------------------------------------------
setlocal
cd /d "%~dp0.."

rem  Usage:  handshake.bat       -> use the token from quick-auth.json
rem          handshake.bat 1     -> use the token in the Credential Manager
rem  Comparing the two tells you which token is being refused.
if not "%~1"=="" set "QUICK_AUTO_TOKEN=%~1"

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
"%PY%" "%~dp0..\quick_proxy.py" --handshake
echo.
pause
