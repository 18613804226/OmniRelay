@echo off
rem ---------------------------------------------------------------
rem  Build a single-file OmniRelay.exe with PyInstaller.
rem  Output: dist\OmniRelay.exe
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
"%PY%" -m py_compile "%~dp0quick_proxy.py" "%~dp0qr_runtime.py" "%~dp0qr_common.py" "%~dp0qr_auth.py" "%~dp0qr_magpie.py" "%~dp0qr_ws.py" "%~dp0qr_workspace.py" "%~dp0qr_diagnostics.py" "%~dp0qr_protocols.py" "%~dp0qr_agents.py" "%~dp0qr_providers.py" "%~dp0qr_adapters.py" "%~dp0qr_icons.py" "%~dp0qr_ui.py"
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
echo [3/4] generating Windows version info ...
"%PY%" "%~dp0scripts\make_version_info.py" --out "%~dp0build\version_info.txt"
if errorlevel 1 (
  echo [ERROR] failed to generate version info.
  pause
  exit /b 1
)

echo.
echo [4/4] building dist\OmniRelay.exe ...
"%PY%" -m PyInstaller --onefile --noconsole --icon "%~dp0assets\quick-ui.ico" --version-file "%~dp0build\version_info.txt" --collect-all webview --collect-all pythonnet --hidden-import clr --hidden-import qr_ui --hidden-import qr_diagnostics --clean --noconfirm --name OmniRelay --distpath "%~dp0dist" --workpath "build" --specpath "build" "%~dp0quick_proxy.py"
if errorlevel 1 (
  echo [ERROR] build failed.
  pause
  exit /b 1
)

echo.
echo done: dist\OmniRelay.exe
echo double-click OmniRelay.exe for the config panel; it launches itself with --server.
echo OmniRelay.exe --server / --selftest / --probe work from CLI as well.
echo the exe needs no python on the target pc.
echo.
pause
