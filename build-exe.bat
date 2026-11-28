@echo off
rem ---------------------------------------------------------------
rem  Build a single-file quick-proxy.exe with PyInstaller.
rem  Output: dist\quick-proxy.exe
rem  ASCII only on purpose.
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

echo [1/4] syntax check ...
"%PY%" -m py_compile "%~dp0quick_proxy.py" "%~dp0qr_runtime.py" "%~dp0qr_common.py" "%~dp0qr_auth.py" "%~dp0qr_magpie.py" "%~dp0qr_ws.py" "%~dp0qr_workspace.py" "%~dp0qr_diagnostics.py" "%~dp0qr_protocols.py" "%~dp0qr_agents.py" "%~dp0qr_providers.py" "%~dp0qr_icons.py" "%~dp0qr_ui.py"
if errorlevel 1 (
  echo [ERROR] syntax error, see the line number above.
  pause
  exit /b 1
)
echo       ok

echo.
echo [2/4] installing pyinstaller (skipped when already present) ...
"%PY%" -m pip install --quiet --upgrade pyinstaller pywebview pythonnet
if errorlevel 1 echo [WARN] pip failed - continuing in case pyinstaller already exists.

echo.
echo [3/4] building quick-proxy.exe (server) ...
"%PY%" -m PyInstaller --onefile --clean --noconfirm --name quick-proxy --distpath "%~dp0dist" --workpath "build" --specpath "build" "%~dp0quick_proxy.py"
if errorlevel 1 (
  echo [ERROR] server build failed.
  pause
  exit /b 1
)

echo.
echo [4/4] building quick-ui.exe (config panel, no console) ...
"%PY%" -m PyInstaller --onefile --noconsole --icon "%~dp0assets\quick-ui.ico" --collect-all webview --collect-all pythonnet --hidden-import clr --clean --noconfirm --name quick-ui --distpath "%~dp0dist" --workpath "build" --specpath "build" "%~dp0qr_ui.py"
if errorlevel 1 (
  echo [ERROR] ui build failed.
  pause
  exit /b 1
)

echo.
echo done: dist\quick-proxy.exe  +  dist\quick-ui.exe
echo put both in the same folder; double-click quick-ui.exe for the config panel.
echo quick-proxy.exe with no args also opens the panel; the panel launches it with --server.
echo the panel needs no python on the target pc.
echo.
pause
