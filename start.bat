@echo off
rem ---------------------------------------------------------------
rem  Quick reverse proxy (python)   ASCII only on purpose:
rem  Chinese text inside a .bat breaks cmd.exe parsing on a GBK
rem  console (that is what made the window flash and close).
rem
rem  Kilo Code -> provider Custom (OpenAI Compatible)
rem               base url http://127.0.0.1:8767/v1
rem  Keep this window open while you use Kilo.
rem ---------------------------------------------------------------
setlocal
cd /d "%~dp0"

rem Listen address: 127.0.0.1 = this machine only, 0.0.0.0 = reachable from
rem other LAN devices (allow the port through Windows Firewall first).
if not defined QUICK_WS_HOST      set "QUICK_WS_HOST=127.0.0.1"
if not defined QUICK_WS_PORT      set "QUICK_WS_PORT=8767"
if not defined QUICK_WS_TIMEOUT   set "QUICK_WS_TIMEOUT=300000"
if not defined QUICK_MAX_PROMPT   set "QUICK_MAX_PROMPT=64000"
if not defined QUICK_CTX_CHARS    set "QUICK_CTX_CHARS=48000"
if not defined QUICK_FILE_CHARS   set "QUICK_FILE_CHARS=36000"
if not defined QUICK_MAX_FILES    set "QUICK_MAX_FILES=3"
if not defined QUICK_AGENT_MODE   set "QUICK_AGENT_MODE=smart"
if not defined QUICK_THINKING     set "QUICK_THINKING=medium"
rem Point this at the repo the agent should work in: the first turn then inlines
rem the most relevant files, and the proxy can auto-read files the model asks for.
rem Leave it unset and the model gets no files - it just asks the user to paste
rem code, which dead-ends the turn.
if not defined QUICK_WORKSPACE set "QUICK_WORKSPACE=D:\personal\ai-agent-server"
if not defined QUICK_NO_INJECT    set "QUICK_NO_INJECT=0"
rem What /v1/models reports to Kilo. 'auto' = use the window the server itself
rem reports (turn_usage says 1000000), capped at 200000. A small number makes
rem Kilo condense early, which rewrites the history and breaks incremental
rem sending (new thread, images uploaded again).
if not defined QUICK_CONTEXT_TOKENS set "QUICK_CONTEXT_TOKENS=auto"
if not defined QUICK_MAX_BYTES        set "QUICK_MAX_BYTES=60000"
rem context compression: over the 64 KB limit the proxy summarises instead of
rem truncating. 0 = turn it off (then clip_prompt cuts as a last resort).
if not defined QUICK_COMPRESS         set "QUICK_COMPRESS=1"
if not defined QUICK_COMPRESS_CHUNK   set "QUICK_COMPRESS_CHUNK=40000"
if not defined QUICK_COMPRESS_ROUNDS  set "QUICK_COMPRESS_ROUNDS=3"
rem History size that triggers ONE compaction into a fresh thread. It used to be
rem 200000, which is far below the real limit (the server reports 1000000
rem tokens), so a normal task hit it every few turns: summary + new thread +
rem images re-uploaded + prompt cache dropped. 1.2 MB of text is ~350k tokens.
if not defined QUICK_HIST_CHARS       set "QUICK_HIST_CHARS=1200000"
rem --- incremental sending -------------------------------------------------
rem Only the NEW part of each turn goes over the wire; the Quick thread keeps
rem the rest server-side. This is what stops the model repeating itself and
rem makes each turn fast. QUICK_DELTA=0 sends the whole history every turn
rem again (the old behaviour).
if not defined QUICK_HIST_KEEP        set "QUICK_HIST_KEEP=24000"
rem 1 = send only the new part of each turn (needs the server to keep the
rem thread; verify once with deltaprobe.bat). 0 = old full-history resend.
if not defined QUICK_DELTA            set "QUICK_DELTA=1"
rem Reuse one WebSocket for the whole thread (skips TLS+handshake and the
rem session_sync replay per turn). Anything that goes wrong falls back to a
rem fresh socket, so it is safe; set 0 for the old connect-per-turn behaviour.
if not defined QUICK_KEEPALIVE        set "QUICK_KEEPALIVE=1"
rem How many files the first turn may read while ranking them (I/O bound).
if not defined QUICK_RANK_SCAN        set "QUICK_RANK_SCAN=160"
rem 1 = take the access token from the Windows Credential Manager instead of
rem the 1-hour snapshot in quick-auth.json. The Quick app refreshes that blob
rem itself, so the proxy keeps working without mitmproxy and without needing
rem the refresh endpoint (which still answers 401 for us).
rem 0 = always use the token in the capture (old behaviour, expires in ~1h).
if not defined QUICK_AUTO_TOKEN       set "QUICK_AUTO_TOKEN=1"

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

echo python    = %PY%
echo host      = %QUICK_WS_HOST%
echo port      = %QUICK_WS_PORT%
echo workspace = %QUICK_WORKSPACE% (empty = no file inlining, model uses read)
echo inject    = %QUICK_NO_INJECT%   (0 = on, 1 = off)
echo context   = %QUICK_CONTEXT_TOKENS% (auto = use the window the server reports)
echo.

echo [1/2] syntax check ...
"%PY%" -m py_compile "%~dp0quick_proxy.py" "%~dp0qr_runtime.py" "%~dp0qr_common.py" "%~dp0qr_auth.py" "%~dp0qr_magpie.py" "%~dp0qr_ws.py" "%~dp0qr_workspace.py" "%~dp0qr_diagnostics.py" "%~dp0qr_protocols.py" "%~dp0qr_agents.py" "%~dp0qr_providers.py"
if errorlevel 1 (
  echo.
  echo [ERROR] one of the .py files has a syntax error - note the line number above.
  pause
  exit /b 1
)
echo       ok

echo.
echo [2/2] starting proxy ...
echo.
"%PY%" "%~dp0quick_proxy.py" --server
echo.
echo proxy stopped.
pause
