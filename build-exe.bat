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

echo [1/3] syntax check ...
"%PY%" -m py_compile "%~dp0quick_proxy.py"
if errorlevel 1 (
  echo [ERROR] syntax error, see the line number above.
  pause
  exit /b 1
)
echo       ok

echo.
echo [2/3] installing pyinstaller (skipped when already present) ...
"%PY%" -m pip install --quiet --upgrade pyinstaller
if errorlevel 1 echo [WARN] pip failed - continuing in case pyinstaller already exists.

echo.
echo [3/3] building one-file exe ...
"%PY%" -m PyInstaller --onefile --clean --noconfirm --name quick-proxy --distpath "%~dp0dist" --workpath "build" --specpath "build" "%~dp0quick_proxy.py"
if errorlevel 1 (
  echo [ERROR] build failed.
  pause
  exit /b 1
)

echo.
echo done: dist\quick-proxy.exe
echo put it next to quick-auth.json (or one folder below) and double-click it.
echo.
pause
