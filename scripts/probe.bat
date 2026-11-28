@echo off
rem ---------------------------------------------------------------
rem  Quick proxy / connectivity probe  (ASCII only on purpose:
rem  a batch file holding Chinese bytes makes cmd.exe mis-seek
rem  after a codepage switch and the window closes instantly)
rem
rem  This only TESTS one round trip. It does NOT listen on 8767.
rem  When it passes it offers to start the real proxy for you.
rem ---------------------------------------------------------------
cd /d "%~dp0.."
echo === probe wrapper === > "%~dp0probe.log"
echo cwd = %CD% >> "%~dp0probe.log"
echo time = %TIME% >> "%~dp0probe.log"
echo.
echo Sending a real question to Amazon Quick now.
echo Live output is below, and a copy is saved to probe.log
echo ------------------------------------------------------------------
call "%~dp0_run_probe.bat"
set "RC=%ERRORLEVEL%"
echo ------------------------------------------------------------------
echo.
if not "%RC%"=="0" goto FAILED

echo PROBE PASSED - the Quick link itself is fine.
echo.
set /p "GO=Start the real proxy on port 8767 now so Kilo can connect? [y/N]: "
if /i not "%GO%"=="y" goto NOAUTO
echo.
echo Launching start.bat - KEEP THIS WINDOW OPEN while you use Kilo.
echo.
call "%~dp0..\start.bat"
goto END

:NOAUTO
echo.
echo Fine. Double-click  start.bat  when you are ready.
pause
goto END

:FAILED
echo Probe failed. Read the output above, or open probe.log
pause

:END
exit /b 0
