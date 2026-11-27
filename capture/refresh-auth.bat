@echo off
rem ---------------------------------------------------------------
rem  Capture one real WebSocket handshake and write quick-auth.json.
rem
rem  You only need this ONCE (and again after the token has been dead
rem  for more than an hour while Quick was closed). With QUICK_AUTO_TOKEN=1
rem  the proxy reads the token straight from the Windows Credential Manager,
rem  so day-to-day use never touches this script.
rem
rem  Requires mitmproxy:  pip install mitmproxy
rem  ASCII only on purpose - Chinese bytes in a .bat make cmd.exe mis-seek.
rem ---------------------------------------------------------------
setlocal EnableDelayedExpansion
cd /d "%~dp0"
set "ROOT=%~dp0.."
set "CAPTURE=%~dp0capture_quick.py"
set "AUTH=%ROOT%\quick-auth.json"
set "REGKEY=HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings"

rem locate mitmdump: PATH first, then the Scripts folder of any python we can find
set "MITM="
for /f "delims=" %%M in ('where mitmdump 2^>nul') do if not defined MITM set "MITM=%%M"
if not defined MITM (
  for /f "delims=" %%P in ('where python 2^>nul ^| findstr /v /i "WindowsApps"') do (
    if not defined MITM for %%I in ("%%P") do (
      if exist "%%~dpIScripts\mitmdump.exe" set "MITM=%%~dpIScripts\mitmdump.exe"
    )
  )
)

echo ==================================================
echo   [0/3] checking mitmproxy
echo ==================================================
if not defined MITM (
  echo [ERROR] mitmdump.exe not found.
  echo         pip install mitmproxy
  echo         then run this again ^(or add Python\Scripts to PATH^).
  goto END
)
echo mitmdump = %MITM%
if not exist "%CAPTURE%" (
  echo [ERROR] capture_quick.py not found next to this script.
  goto END
)

echo.
echo ==================================================
echo   [1/3] Windows proxy -^> 127.0.0.1:8888
echo ==================================================
reg add "%REGKEY%" /v ProxyEnable /t REG_DWORD /d 1 /f >nul
reg add "%REGKEY%" /v ProxyServer /t REG_SZ /d "127.0.0.1:8888" /f >nul
reg add "%REGKEY%" /v ProxyOverride /t REG_SZ /d "<local>;127.0.0.1;localhost;10.*;172.16.*;172.17.*;172.18.*;172.19.*;172.20.*;172.21.*;172.22.*;172.23.*;172.24.*;172.25.*;172.26.*;172.27.*;172.28.*;172.29.*;172.30.*;172.31.*;192.168.*" /f >nul

echo.
echo ==================================================
echo   [2/3] capture bridge (mitmdump on 8888)
echo ==================================================
netstat -an | findstr /c:"127.0.0.1:8888" | findstr /i "LISTENING" >nul
if not errorlevel 1 (
  echo already running - reusing it.
  goto WAITCREDS
)
taskkill /FI "WINDOWTITLE eq QuickCapture" /T /F >nul 2>&1
start "QuickCapture" /MIN "%MITM%" -s "%CAPTURE%" --listen-port 8888
timeout /t 3 >nul
netstat -an | findstr /c:"127.0.0.1:8888" >nul
if errorlevel 1 (
  echo [WARN] port 8888 did not open.
  echo        Restore the minimized QuickCapture window and read its error.
  goto END
)
echo capture started on 8888.

:WAITCREDS
echo.
echo ==================================================
echo   [3/3] waiting for a fresh token
echo ==================================================
echo.
echo   The token is only captured when the app opens a NEW websocket,
echo   so simply typing may not be enough:
echo.
echo     1. Quit the app completely (tray icon - right click - Quit)
echo     2. Start it again
echo     3. Send any message (even "hi")
echo.
echo   That handshake rewrites quick-auth.json with a valid token.
echo.
echo   Waiting up to 180 seconds ...
echo.
powershell -NoProfile -ExecutionPolicy Bypass -Command "$p='%AUTH%'; if(Test-Path $p){ $t0=(Get-Item $p).LastWriteTimeUtc } else { $t0=[datetime]::MinValue }; $d=(Get-Date).AddSeconds(180); while((Get-Date) -lt $d){ Start-Sleep -Milliseconds 700; if((Get-Item $p).LastWriteTimeUtc -ne $t0){ exit 0 } }; exit 1"
if errorlevel 1 (
  echo.
  echo [TIMEOUT] quick-auth.json was not updated.
  echo   - is the app really sending a message? try again, then re-run
  echo   - if it shows a login screen, sign in first
  goto END
)

echo.
powershell -NoProfile -Command "$t=Get-Content '%AUTH%' -Raw; if($t -match 'token=([A-Za-z0-9_\-]{10})'){ Write-Host ('NEW credentials captured. token starts with ' + $matches[1]) } else { Write-Host 'NEW credentials captured.' }"
echo.
echo ==================================================
echo   DONE. Now double-click  selftest.bat  then  start.bat
echo ==================================================
echo.
echo   Keep the minimized QuickCapture window alive while you work, or
echo   set QUICK_AUTO_TOKEN=1 (default) and close it - the proxy then
echo   renews the token from the Credential Manager the app keeps fresh.
echo.
echo   To turn the Windows proxy off later:
echo     reg add "%REGKEY%" /v ProxyEnable /t REG_DWORD /d 0 /f
echo.

:END
pause
