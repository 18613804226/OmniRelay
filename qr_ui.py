#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""quickrelay 图形界面（HTML 版，界面参考 Magpie 的分页 + 列表行）。

纯标准库：内置一个只绑定 127.0.0.1 的 HTTP 服务，页面用 HTML/CSS/JS 渲染，
优先用 Edge/Chrome 的应用模式弹独立窗口。界面负责改配置、管理供应商、
启停中继子进程、看日志和用量；中继本身仍是 quick_proxy.py / quick-proxy.exe。
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import qr_adapters
import qr_common
import qr_icons
import qr_providers

BASE = (os.path.dirname(sys.executable)
        if getattr(sys, 'frozen', False)
        else os.path.dirname(os.path.abspath(__file__)))
SETTINGS = qr_common.state_path('quick-ui.json')
STATS_FILE = qr_common.state_path('quick-stats.json')
REQUESTS_FILE = qr_common.state_path('quick-requests.jsonl')

FIELDS = [
    ('QUICK_WS_HOST', '监听地址', '127.0.0.1', '127.0.0.1 = 仅本机；0.0.0.0 = 局域网可访问（改完需重启中继，局域网访问需放行防火墙）'),
    ('QUICK_WS_PORT', '监听端口', '8767', 'base URL: http://127.0.0.1:<端口>/v1'),
    ('QUICK_AGENT_MODE', '默认模型', 'smart', '请求里的 model 优先；smart / balanced / fast（改完需重启中继生效）'),
    ('QUICK_THINKING', '思考强度', 'medium', 'low / medium / high'),
    ('QUICK_WS_TIMEOUT', '单轮超时', '300000', '超时后发送 stop_generation'),
    ('QUICK_MAX_BYTES', '单帧软上限', '60000', '服务端硬限 64 KB，留壳位'),
    ('QUICK_HIST_CHARS', '历史压缩触发', '1200000', '超过才压缩历史'),
    ('QUICK_WORKSPACE', '内联工作目录', '', '留空 = 模型用自己的 read 工具'),
]
TOGGLES = [
    ('QUICK_DELTA', '增量发送', '每轮只发新增', True),
    ('QUICK_AUTO_TOKEN', '自动凭据', '凭据管理器读令牌', True),
    ('QUICK_KEEPALIVE', '复用 WebSocket', '省握手和历史回放', True),
    ('QUICK_REASONING', '转发思考过程', '流式输出 reasoning_content', True),
    ('QUICK_TEXT_ATTACH', '超长文本走附件', '超 64KB 自动上传 txt 附件免截断', True),
    ('QUICK_DIRECT_CHAT', '直聊模式', '关闭才看得到截图/文本附件（开启更简短）', False),
]
DEFAULTS = {k: d for k, _, d, _ in FIELDS}
DEFAULTS.update({k: d for k, _, _, d in TOGGLES})

_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
_NEW_GROUP = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
VERSION = qr_common.APP_VERSION
ICO_B64 = qr_icons.ICO_B64
PNG192 = qr_icons.PNG192
PNG512 = qr_icons.PNG512

CTRL_PORT = 8797


def _listener_pids(port):
    try:
        out = subprocess.run(
            ['netstat', '-ano', '-p', 'tcp'],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding='utf-8',
            errors='replace', creationflags=_NO_WINDOW).stdout
    except Exception:
        return []
    pids = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper() == 'TCP' \
                and parts[3].upper() == 'LISTENING' \
                and parts[1].endswith(':' + str(port)):
            if parts[4].isdigit() and int(parts[4]) != os.getpid():
                pids.add(parts[4])
    return sorted(pids)


def _kill_listener(port):
    killed = []
    for pid in _listener_pids(port):
        try:
            subprocess.run(
                ['taskkill', '/F', '/PID', pid],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW)
            killed.append(pid)
        except Exception:
            pass
    return killed


def _http_json(url, timeout=0.8):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode('utf-8', 'replace'))
    except Exception:
        return None


def _msg_box(text):
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, text, 'quickrelay', 0x10)
    except Exception:
        print(text)


def _server_cmd():
    if getattr(sys, 'frozen', False):
        if os.path.basename(sys.executable).lower() == 'quick-ui.exe':
            exe = os.path.join(BASE, 'quick-proxy.exe')
            return [exe, '--server'] if os.path.exists(exe) else []
        return [sys.executable, '--server']
    return [sys.executable, os.path.join(BASE, 'quick_proxy.py'), '--server']


class _UIServer(ThreadingHTTPServer):
    allow_reuse_address = False


class State:
    def __init__(self):
        self.proc = None
        self.lock = threading.Lock()
        self.lines = deque(maxlen=3000)
        self.log_seq = 0
        self.log_gen = 0
        self._req_cache = {'sig': None, 'rows': []}
        self.cfg = dict(DEFAULTS)
        self.load()

    def load(self):
        try:
            with open(SETTINGS, 'r', encoding='utf-8') as f:
                data = json.load(f)
            for k, v in data.items():
                if k in self.cfg:
                    self.cfg[k] = v
        except Exception:
            pass

    def save(self, cfg=None):
        if cfg:
            for k in self.cfg:
                if k in cfg:
                    self.cfg[k] = cfg[k]
        try:
            with open(SETTINGS, 'w', encoding='utf-8') as f:
                json.dump(self.cfg, f, ensure_ascii=False, indent=1)
        except Exception:
            pass

    def env(self):
        env = dict(os.environ)
        if getattr(sys, 'frozen', False):
            for k in list(env):
                if k == '_MEIPASS2' or k.startswith('_PYI_'):
                    env.pop(k, None)
            env['PYINSTALLER_RESET_ENVIRONMENT'] = '1'
        for k, v in self.cfg.items():
            if v is None:
                continue
            env[k] = ('1' if v else '0') if isinstance(v, bool) else str(v)
        env['PYTHONIOENCODING'] = 'utf-8'
        return env

    def log(self, text):
        with self.lock:
            self.log_seq += 1
            self.lines.append((self.log_seq, text))

    def log_slice(self, since=None, gen=None):
        with self.lock:
            cur_seq = self.log_seq
            cur_gen = self.log_gen
            if since is None:
                return {'text': ''.join(t for _, t in self.lines), 'seq': cur_seq, 'gen': cur_gen}
            first_seq = self.lines[0][0] if self.lines else cur_seq + 1
            reset = (gen != cur_gen) or (since > cur_seq) or (bool(self.lines) and since < first_seq - 1)
            if reset:
                chunks = [t for _, t in self.lines]
            else:
                chunks = [t for s, t in self.lines if s > since]
            return {'seq': cur_seq, 'gen': cur_gen, 'reset': reset, 'chunks': chunks}

    def clear_log(self):
        with self.lock:
            self.lines.clear()
            self.log_gen += 1
            self.log_seq = 0

    def _ws_port(self):
        try:
            return int(str(self.cfg.get('QUICK_WS_PORT') or 8767).strip())
        except Exception:
            return 8767

    def _ws_host(self):
        # 探测用地址：绑定 0.0.0.0 时仍走本机回环，绑定具体 IP 时连那个 IP。
        h = str(self.cfg.get('QUICK_WS_HOST') or '127.0.0.1').strip()
        return h if h and h not in ('0.0.0.0', '::') else '127.0.0.1'

    def _port_busy(self, port):
        import socket as _socket
        s = _socket.socket()
        s.settimeout(0.4)
        try:
            s.connect((self._ws_host(), port))
            return True
        except Exception:
            return False
        finally:
            s.close()

    def _kill_port(self, port):
        """结束所有正在监听该端口的进程（清掉历史遗留的孤儿服务）。"""
        for pid in _kill_listener(port):
            self.log('>> 已结束占用端口 %d 的进程 pid %s\n' % (port, pid))

    def spawn(self, args, tag):
        cmd = _server_cmd()
        if not cmd:
            self.log('!! 找不到 quick_proxy.py / quick-proxy.exe\n')
            return False
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.log('>> 已在运行（pid %d）\n' % self.proc.pid)
                return False
        if not args:
            port = self._ws_port()
            if self._port_busy(port):
                self.log('!! 端口 %d 已被占用（可能是旧的 quick-proxy / python 服务）。\n'
                         '   点「停止中继」清理，或在任务管理器结束它。\n' % port)
                return False
        try:
            proc = subprocess.Popen(
                cmd + args, env=self.env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding='utf-8', errors='replace', bufsize=1,
                creationflags=_NO_WINDOW | _NEW_GROUP)
        except Exception as e:
            self.log('!! 启动失败: %s\n' % e)
            return False
        with self.lock:
            self.proc = proc
        self.log('>> %s %s\n' % (tag, ' '.join(args) or '(server)'))
        threading.Thread(target=self._reader, args=(proc,), daemon=True).start()
        return True

    def _reader(self, proc):
        try:
            for line in proc.stdout:
                self.log(line)
        except Exception:
            pass
        self.log('>> 进程退出 (code %s)\n' % proc.poll())

    def stop(self):
        with self.lock:
            proc = self.proc
            self.proc = None
        port = self._ws_port()
        if proc and proc.poll() is None:
            self.log('>> 停止子进程 pid %d\n' % proc.pid)
            try:
                if os.name == 'nt':
                    # onefile exe 是「引导进程 + 真正干活的子进程」，只 terminate
                    # 父进程会留下孤儿服务继续占端口，所以 /T 连整棵进程树一起杀。
                    subprocess.run(['taskkill', '/F', '/T', '/PID', str(proc.pid)],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW)
                else:
                    proc.kill()
            except Exception as e:
                self.log('!! 停止失败: %s\n' % e)
            try:
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        # 再兜底清掉仍占着端口的进程（历史遗留的孤儿 python/quick-proxy）
        if os.name == 'nt' and self._port_busy(port):
            self._kill_port(port)
        return True

    def stats(self):
        port = str(self.cfg.get('QUICK_WS_PORT') or '8767')
        try:
            with urllib.request.urlopen('http://%s:%s/v1/stats' % (self._ws_host(), port), timeout=0.6) as r:
                return json.loads(r.read().decode('utf-8', 'replace'))
        except Exception:
            pass
        try:
            with open(STATS_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return {}

    def running(self):
        with self.lock:
            return bool(self.proc and self.proc.poll() is None)

    def requests(self, n=50):
        try:
            st = os.stat(REQUESTS_FILE)
            sig = (st.st_mtime_ns, st.st_size)
        except Exception:
            return []
        with self.lock:
            if self._req_cache['sig'] == sig:
                return self._req_cache['rows'][-max(1, n):]
        rows = []
        try:
            with open(REQUESTS_FILE, 'r', encoding='utf-8') as f:
                tail = deque(f, maxlen=500)
            for line in tail:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        pass
        except Exception:
            pass
        with self.lock:
            self._req_cache = {'sig': sig, 'rows': rows}
        return rows[-max(1, n):]

    def providers(self):
        return qr_providers.load()

    def providers_public(self):
        data = qr_providers.load()
        detected = qr_adapters.detect_all()
        out = dict(data)
        out['default'] = qr_providers.active_provider(data).get('id') or 'quick'
        masked = []
        for p in data.get('providers') or []:
            item = dict(p)
            ad = qr_adapters.get_adapter(item.get('id'))
            if ad is not None:
                item['kind'] = ad.kind
                item['name'] = ad.name
                item['description'] = ad.description
                item['badge_char'] = ad.badge_char
                item['accent'] = ad.accent
                item['detect'] = detected.get(ad.id) or {'ready': False, 'status': '未知', 'detail': ''}
                if not item.get('models'):
                    item['models'] = list(ad.default_models)
                item['has_key'] = bool(item['detect'].get('ready'))
                item['key_count'] = 1 if item['has_key'] else 0
            else:
                item['kind'] = 'openai'
                has_key = bool(item.get('key'))
                key_count = 1 if has_key else 0
                if 'key' in item:
                    item['key'] = ''
                if isinstance(item.get('accounts'), list):
                    accs = item['accounts']
                    non_empty = [a for a in accs if bool((a or {}).get('key'))]
                    has_key = has_key or bool(non_empty)
                    key_count = len(non_empty) if accs else key_count
                    item['accounts'] = [{'has_key': bool((a or {}).get('key'))} for a in accs]
                item['has_key'] = has_key
                item['key_count'] = key_count
            masked.append(item)
        out['providers'] = masked
        return out

    def add_provider(self, p):
        pid = str(p.get('id') or '').strip()
        if not pid:
            raise ValueError('供应商 id 不能为空')
        data = qr_providers.load()
        old = next((x for x in data['providers'] if x.get('id') == pid), {})
        entry = dict(old)
        entry.update({'id': pid, 'type': p.get('type') or 'openai',
                      'base_url': (p.get('base_url') or '').strip()})
        raw_key = str(p.get('key') or '')
        keys = [k.strip() for k in re.split(r'[,，;\r\n]+', raw_key) if k.strip()]
        if len(keys) == 1:
            entry['key'] = keys[0]
            entry.pop('accounts', None)
        elif len(keys) > 1:
            entry['accounts'] = [{'key': k} for k in keys]
            entry.pop('key', None)
        elif isinstance(p.get('accounts'), list) and p['accounts']:
            entry['accounts'] = p['accounts']
            entry.pop('key', None)
        if isinstance(p.get('models'), list):
            entry['models'] = [m for m in p['models'] if m]
        entry.setdefault('enabled', True)
        data['providers'] = [x for x in data['providers'] if x.get('id') != pid] + [entry]
        qr_providers.save(data)
        return entry

    def set_default_provider(self, pid):
        pid = str(pid or '').strip()
        data = qr_providers.load()
        target = next((x for x in data['providers'] if x.get('id') == pid), None)
        if target is None:
            raise ValueError('unknown provider: ' + pid)
        if target.get('enabled') is False:
            raise ValueError('provider is disabled: ' + pid)
        data['default'] = pid
        qr_providers.save(data)
        return pid

    def toggle_provider(self, pid, enabled):
        data = qr_providers.load()
        for x in data['providers']:
            if x.get('id') == pid:
                x['enabled'] = bool(enabled)
                if not enabled and data.get('default') == pid:
                    data['default'] = 'quick'
                qr_providers.save(data)
                return x
        raise ValueError('unknown provider: ' + str(pid))

    def del_provider(self, pid):
        data = qr_providers.load()
        data['providers'] = [x for x in data['providers'] if x.get('id') != pid]
        if data.get('default') == pid:
            data['default'] = 'quick'
        qr_providers.save(data)


STATE = State()

PAGE = r'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>OmniRelay v%VERSION%</title>
<link rel="icon" type="image/x-icon" href="/favicon.ico">
<link rel="manifest" href="/manifest.json">
<meta name="theme-color" content="#4f7cff">
<style>
:root{--bg:#f5f6f8;--card:#fff;--ink:#1f2430;--muted:#667085;--line:#e6e8ec;--accent:#4f7cff;
  --ok:#1f9d55;--warn:#b54708;--err:#b42318;--log:#0f1420;--logink:#d6e0f5;--ts:#5f6f8f;
  --shadow:0 1px 2px rgba(16,24,40,.05);--track:#d5dae5;--dot:#c3c9d6;
  color-scheme:light}
body.dark{--bg:#0d1220;--card:#161d2c;--ink:#e6eaf3;--muted:#8b95a7;--line:#273043;
  --accent:#5b8bff;--ok:#3ddc84;--warn:#ffb86b;--err:#ff8a8a;--log:#0a0f1a;--logink:#d6e0f5;
  --ts:#4f5f7f;--shadow:0 1px 2px rgba(0,0,0,.3);--track:#39425a;--dot:#4a5470;
  color-scheme:dark}
*{box-sizing:border-box}
::selection{background:rgba(79,124,255,.28)}
::-webkit-scrollbar{width:10px;height:10px}
::-webkit-scrollbar-thumb{background:rgba(102,112,133,.35);border-radius:6px}
::-webkit-scrollbar-thumb:hover{background:rgba(102,112,133,.55)}
::-webkit-scrollbar-track{background:transparent}
html,body{height:100%}
body{margin:0;font:14px/1.6 "Segoe UI Variable Text","Segoe UI","Microsoft YaHei UI",
  "Microsoft YaHei",Inter,"PingFang SC","Noto Sans SC",system-ui,sans-serif;color:var(--ink);
  background:var(--bg);height:100%;overflow:hidden;-webkit-font-smoothing:antialiased;
  text-rendering:optimizeLegibility;font-optical-sizing:auto;font-synthesis:none;
  letter-spacing:.005em}
.wrap{max-width:1120px;margin:0 auto;padding:12px 20px 30px;height:100%;display:flex;
  flex-direction:column;min-height:0}
section{flex:1;min-height:0;overflow-y:auto}
#tab-overview{display:flex;flex-direction:column;overflow:hidden}
#tab-overview[hidden]{display:none}
#tab-overview .logwrap{flex:1;height:auto;min-height:120px}
.topbar{display:flex;align-items:center;gap:12px;padding:8px 4px 10px}
nav.tabs{display:flex;gap:2px;margin-left:0}
nav.tabs button{border:0;background:transparent;color:var(--muted);font:600 13px inherit;padding:7px 12px;
  border-radius:8px;cursor:pointer;height:auto}
nav.tabs button.on{background:var(--card);color:var(--ink);box-shadow:var(--shadow)}
.spacer{flex:1}
.iconbtn{border:1px solid var(--line);background:var(--card);color:var(--muted);border-radius:9px;
  padding:6px 9px;font:12px inherit;cursor:pointer;height:auto}
.iconbtn.theme{width:32px;height:30px;padding:0;display:grid;place-items:center;color:var(--ink)}
.iconbtn.theme svg{width:16px;height:16px;display:block}
.iconbtn.theme .ico-sun{display:none}
body.dark .iconbtn.theme .ico-moon{display:none}
body.dark .iconbtn.theme .ico-sun{display:block}
.pill{display:inline-flex;align-items:center;gap:7px;padding:5px 11px;border-radius:999px;
  background:var(--card);border:1px solid var(--line);font-size:12px;color:var(--muted)}
.dot{width:8px;height:8px;border-radius:50%;background:var(--dot)}
.dot.on{background:var(--ok);animation:pulse 1.6s infinite}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(31,157,85,.35)}70%{box-shadow:0 0 0 7px rgba(31,157,85,0)}100%{box-shadow:0 0 0 0 rgba(31,157,85,0)}}
section[hidden]{display:none}
.panel{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px 20px;
  box-shadow:var(--shadow);margin-bottom:14px}
.panel h2{font-size:12px;margin:0 0 12px;color:var(--muted);font-weight:700;letter-spacing:.6px;
  text-transform:uppercase}
.listrow{display:flex;align-items:center;gap:14px;padding:12px 4px}
.listrow + .listrow{border-top:1px solid var(--line)}
.ico{width:38px;height:38px;border-radius:11px;display:grid;place-items:center;font-weight:700;color:#fff;
  background:linear-gradient(135deg,var(--accent),#8a5cf6);flex:none}
.listrow .meta{flex:1;min-width:0}
.listrow .name{font-size:14px;font-weight:600;color:var(--ink);font-family:"Segoe UI Variable Display","Segoe UI","Microsoft YaHei UI",sans-serif}
.listrow .ver{font-size:11px;font-weight:500;color:var(--muted);margin-left:6px;padding:1px 6px;border:1px solid var(--line);border-radius:999px;vertical-align:middle}
.listrow .sub{font-size:12px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.badge{font-size:11px;color:var(--muted);border:1px solid var(--line);padding:3px 8px;border-radius:999px}
.badge.ok{color:var(--ok);border-color:rgba(31,157,85,.3)}
button{border:0;border-radius:9px;height:34px;padding:0 13px;font-family:inherit;font-size:12.5px;
  font-weight:600;cursor:pointer;background:var(--card);color:var(--ink);box-shadow:inset 0 0 0 1px var(--line);
  transition:.15s}
button:hover{filter:brightness(.98)}
button.primary{background:linear-gradient(135deg,var(--accent),#6b93ff);color:#fff;box-shadow:none}
button.danger{background:#e5484d;color:#fff;box-shadow:none}
button.warn{background:#fff4e5;color:#b54708;box-shadow:inset 0 0 0 1px #f5c98a}
body.dark button.warn{background:rgba(255,184,107,.13);color:#ffc785;box-shadow:inset 0 0 0 1px rgba(255,184,107,.32)}
button:disabled{opacity:.55;cursor:not-allowed}
button:active:not(:disabled){transform:scale(.94);filter:brightness(.93)}
button.busy{pointer-events:none;opacity:.85}
.spin{display:inline-block;width:11px;height:11px;border:2px solid rgba(255,255,255,.35);
  border-top-color:#fff;border-radius:50%;animation:rot .7s linear infinite;vertical-align:-1px;margin-right:6px}
@keyframes rot{to{transform:rotate(360deg)}}
.cards{display:grid;grid-template-columns:repeat(6,1fr);gap:8px}
.card{background:var(--bg);border:1px solid var(--line);border-radius:11px;padding:8px 10px}
.card .k{color:var(--muted);font-size:10.5px}
.card .v{font-size:16.5px;font-weight:650;color:var(--accent);font-variant-numeric:tabular-nums;font-family:"Segoe UI Variable Display","Segoe UI","Microsoft YaHei UI",sans-serif}
.cards.off{opacity:.5}
.fgrid{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.field label{display:block;color:#475467;font-size:13px;font-weight:600;margin-bottom:6px}
body.dark .field label{color:#aab4c8}
.inp{position:relative}
.inp input{width:100%;height:38px;padding:0 30px 0 10px;border:1px solid var(--line);border-radius:9px;
  background:var(--bg);color:var(--ink);font-size:14px;outline:none}
.inp input:focus{border-color:var(--accent);box-shadow:0 0 0 3px rgba(79,124,255,.14)}
.inp input.bad{border-color:var(--err);box-shadow:0 0 0 3px rgba(180,35,24,.12)}
.unit{position:absolute;right:9px;top:50%;transform:translateY(-50%);color:var(--muted);font-size:11px}
.hint{color:#8a94a6;font-size:12px;margin-top:4px}
body.dark .hint{color:#98a2b3}
.conv{color:var(--accent);font-size:11px;margin-top:1px}
details.adv{margin-top:20px;border-top:1px solid var(--line);padding-top:14px}
details.adv summary{cursor:pointer;color:#475467;font-size:13px;font-weight:600;list-style:none}
body.dark details.adv summary{color:#aab4c8}
details.adv summary::-webkit-details-marker{display:none}
details.adv summary:before{content:'▸ ';color:var(--muted)}
details.adv[open] summary:before{content:'▾ '}
.sumhint{color:var(--muted);font-weight:400;font-size:12px;margin-left:6px}
details.adv .fgrid{margin-top:12px}
.seg{display:flex;width:100%;border:1px solid var(--line);border-radius:9px;overflow:hidden;background:var(--bg)}
.seg button{flex:1;border:0;background:transparent;box-shadow:none;padding:0;height:36px;font-size:13px;color:var(--muted)}
.seg button.on{background:var(--accent);color:#fff;font-weight:600}
.seg button:hover{transform:none;filter:none}
.opts{margin-top:2px}
.opt{display:flex;justify-content:space-between;align-items:center;padding:12px 0;gap:14px}
.opt + .opt{border-top:1px solid var(--line)}
.opt .name{font-size:13px;font-weight:600;color:#2b3345}
body.dark .opt .name{color:#dbe2f0}
.opt .desc{font-size:12px;color:#8a94a6;margin-top:2px}
.switch{display:inline-flex;align-items:center;cursor:pointer;flex:none}
.switch input{display:none}
.track{width:36px;height:20px;border-radius:999px;background:var(--track);position:relative;transition:.15s}
.track:after{content:'';position:absolute;width:16px;height:16px;border-radius:50%;background:#fff;top:2px;left:2px;transition:.15s}
.switch input:checked + .track{background:var(--accent)}
.switch input:checked + .track:after{left:18px}
.actions{display:flex;flex-direction:column;gap:12px;margin-top:20px}
.actions button.primary{width:100%}
.diag{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.diagtitle{font-size:11px;color:var(--muted);font-weight:700;letter-spacing:.6px;text-transform:uppercase}
.logwrap{background:var(--log);border:0;border-radius:14px;padding:10px 12px;display:flex;flex-direction:column;
  height:calc(100vh - 330px);min-height:320px;position:relative}
.bar{display:flex;gap:6px;align-items:center;margin-bottom:8px;flex-wrap:wrap}
.bar .t{color:#8fa3c8;font-size:11px;letter-spacing:.5px;text-transform:uppercase}
.bar .sp{flex:1}
.bar button{background:#1b2436;color:#9fb0d0;box-shadow:none;height:28px;font-size:11px;padding:0 9px}
.bar button:hover{background:#243049;color:#d6e0f5}
.bar button.quit{background:transparent;color:#ff8a8a}
.bar .auto{display:inline-flex;align-items:center;gap:5px;color:#8fa3c8;font-size:11px}
#log{flex:1;overflow:auto;white-space:pre-wrap;word-break:break-word;color:var(--logink);
  font:12px/1.6 "Cascadia Code","JetBrains Mono",ui-monospace,Consolas,monospace;margin:0}
#log .ts{color:var(--ts)} #log .warn{color:#ffc46b} #log .err{color:#ff8a8a}
#ph{position:absolute;left:14px;top:46px;color:#5f6f8f;font:12px ui-monospace,Consolas,monospace}
.reqlist{margin-top:10px;font-size:11.5px;color:var(--muted);font-variant-numeric:tabular-nums}
.reqlist div{padding:2px 0;border-top:1px dashed var(--line);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.provider-form{display:grid;grid-template-columns:1fr 1.4fr 1fr 1fr auto;gap:8px;margin-top:12px;align-items:end}
.prov-head{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:6px}
.prov-search{height:32px;border:1px solid var(--line);border-radius:9px;background:var(--bg);
  padding:0 10px;font-size:12px;color:var(--ink);outline:none;width:200px}
.chev{background:transparent;box-shadow:none;color:var(--muted);font-size:17px;padding:0 6px;height:28px}
.provdetail{padding:2px 4px 12px 66px;color:var(--muted);font-size:12px;line-height:1.75}
.provdetail code{background:var(--bg);border:1px solid var(--line);padding:1px 5px;border-radius:5px}
.provider-form .field label{font-size:12px}
.provider-form .inp input{height:34px}
.prov-btns{display:flex;gap:6px;align-items:center}
.presets{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin:12px 0 4px}
.presets .plbl{font-size:11.5px;color:var(--muted);margin-right:2px}
.preset{height:26px;padding:0 10px;font-size:11.5px;font-weight:500;border-radius:999px;background:var(--bg);color:var(--ink)}
.preset:hover{box-shadow:inset 0 0 0 1px var(--accent);color:var(--accent)}
.badge.def{color:var(--accent);border-color:rgba(79,124,255,.35);background:rgba(79,124,255,.08)}
.prov-acts{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px}
.prov-acts button{height:28px;font-size:11.5px;padding:0 10px}
.prov-acts-top{display:flex;gap:8px;align-items:center}
.prov-acts-top button{height:30px;font-size:12px;padding:0 11px}
.listrow.active{background:rgba(79,124,255,.06);border-left:3px solid var(--accent);padding-left:10px;border-radius:10px}
body.dark .listrow.active{background:rgba(91,139,255,.11)}
.active-pill{color:var(--ok);border-color:rgba(31,157,85,.4);background:rgba(31,157,85,.09);font-weight:600}
.switch-btn{height:30px;font-size:12px;padding:0 12px}
.custom-api-box{margin-top:14px;padding-top:12px;border-top:1px dashed var(--line)}
.badge.warn{color:var(--warn);border-color:rgba(181,71,8,.35)}
.mchip{display:inline-block;cursor:pointer;margin:2px 4px 2px 0;padding:1px 7px;border-radius:6px;background:var(--bg);border:1px solid var(--line);font:11.5px ui-monospace,Consolas,monospace;color:var(--ink)}
.mchip:hover{border-color:var(--accent);color:var(--accent)}
table.req{width:100%;border-collapse:collapse;font-size:12px;font-variant-numeric:tabular-nums}
table.req th{text-align:left;color:var(--muted);font-weight:600;font-size:11px;padding:6px 4px;border-bottom:1px solid var(--line)}
table.req td{padding:6px 4px;border-bottom:1px solid var(--line);color:var(--ink)}
.muted{color:var(--muted)}
.usage{color:var(--muted);font-size:12px;line-height:1.8}
.usage code{background:rgba(79,124,255,.1);color:var(--accent);padding:1px 6px;border-radius:5px;font-size:11.5px}
.usage .cp{height:26px;font-size:11px;padding:0 8px}
.modal{position:fixed;inset:0;background:rgba(15,20,32,.45);backdrop-filter:blur(3px);display:grid;
  place-items:center;z-index:50}
.modal[hidden]{display:none}
.modal-card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:20px 22px;
  width:min(390px,90vw);box-shadow:0 24px 60px rgba(0,0,0,.28);animation:pop .16s ease}
@keyframes pop{from{transform:scale(.96);opacity:0}to{transform:scale(1);opacity:1}}
.warnicon{width:38px;height:38px;border-radius:12px;background:#fff4e5;color:#b54708;display:grid;
  place-items:center;font-weight:700;font-size:20px;margin-bottom:10px}
body.dark .warnicon{background:rgba(255,184,107,.14);color:#ffc785}
.modal-card h3{margin:0 0 6px;font-size:15px}
.modal-card p{margin:0;color:var(--muted);font-size:12.5px;line-height:1.65}
.modal-btns{display:flex;justify-content:flex-end;gap:8px;margin-top:16px}
@media(max-width:900px){.cards{grid-template-columns:repeat(3,1fr)}.fgrid,.provider-form{grid-template-columns:1fr}}
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <nav class="tabs">
      <button data-tab="overview" class="on">概览</button>
      <button data-tab="config">配置</button>
      <button data-tab="providers">客户端</button>
      <button data-tab="usage">用量</button>
      <button data-tab="help">说明</button>
    </nav>
    <div class="spacer"></div>
    <div class="pill"><span class="dot" id="dot"></span><span id="status">未启动</span></div>
    <button class="iconbtn theme" id="btnTheme" title="切换明暗主题" aria-label="切换明暗主题">
      <svg class="ico-moon" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor"
        stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
        <path d="M21 13.1A8.6 8.6 0 1 1 10.9 3a6.7 6.7 0 0 0 10.1 10.1z"/></svg>
      <svg class="ico-sun" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor"
        stroke-width="1.8" stroke-linecap="round">
        <circle cx="12" cy="12" r="4.1"/>
        <path d="M12 2.6v2.1M12 19.3v2.1M2.6 12h2.1M19.3 12h2.1M5 5l1.5 1.5M17.5 17.5L19 19M19 5l-1.5 1.5M6.5 17.5L5 19"/></svg>
    </button>
  </div>

  <section id="tab-overview">
    <div class="panel">
      <div class="listrow">
        <img class="ico" src="/icon-192.png" alt="OmniRelay" style="background:transparent">
        <div class="meta">
          <div class="name">OmniRelay <span class="ver">v%VERSION%</span></div>
          <div class="sub" id="ovSub">本地 OpenAI 兼容中继 · 未启动</div>
        </div>
        <span class="badge" id="ovBadge">离线</span>
        <button class="primary js-toggle">启动中继</button>
      </div>
    </div>
    <div class="panel">
      <h2>用量</h2>
      <div class="cards" id="cards"></div>
      <div class="reqlist" id="reqlist"></div>
    </div>
    <div class="panel logwrap">
      <div class="bar">
        <span class="t">运行日志</span><span class="sp"></span>
        <label class="auto"><input type="checkbox" id="autoScroll" checked>自动滚动</label>
        <button id="btnCopy">复制</button>
        <button id="btnClear">清空</button>
        <button id="btnQuit" class="quit">退出界面</button>
      </div>
      <pre id="log"></pre>
      <div id="ph">等待启动…</div>
    </div>
  </section>

  <section id="tab-config" hidden>
    <div class="panel">
      <h2>基础</h2>
      <div class="fgrid" id="baseFields"></div>
      <h2 style="margin-top:24px">选项</h2>
      <div class="opts" id="switches"></div>
      <details class="adv">
        <summary>高级 <span class="sumhint">超时 · 帧上限 · 压缩 · 工作目录</span></summary>
        <div class="fgrid" id="advFields"></div>
      </details>
      <div class="actions">
        <div class="hint" style="margin-top:0">修改任意配置或开关后，需重启中继（停止 → 启动中继）才会保存并生效。</div>
        <button class="primary js-toggle">启动中继</button>
        <div class="diag">
          <span class="diagtitle">诊断</span>
          <button id="btnSelf">离线自检</button>
          <button id="btnHs">握手探针</button>
          <button id="btnProbe" class="warn">真实提问 ⚠耗额度</button>
        </div>
      </div>
    </div>
  </section>

  <section id="tab-providers" hidden>
    <div class="panel">
      <div class="prov-head">
        <h2 style="margin:0">反代客户端</h2>
        <div class="prov-acts-top">
          <button id="btnProvRefresh">刷新状态</button>
          <button id="btnShowAddApi">+ 添加自定义 API</button>
        </div>
      </div>
      <div id="providers"></div>
      <div class="custom-api-box" id="customApiBox" hidden>
        <div class="presets" id="provPresets"></div>
        <div class="provider-form">
          <div class="field"><label>id</label><div class="inp"><input id="provId" placeholder="deepseek"></div></div>
          <div class="field"><label>base_url</label><div class="inp"><input id="provBase" placeholder="https://api.deepseek.com/v1"></div></div>
          <div class="field"><label>模型（逗号分隔，可空）</label><div class="inp"><input id="provModels" placeholder="deepseek-chat,deepseek-reasoner"></div></div>
          <div class="field"><label>Key（多号逗号隔开，可空）</label><div class="inp"><input id="provKey" type="password" placeholder="sk-...（多个用逗号隔开自动轮询）"></div></div>
          <div class="prov-btns"><button class="primary" id="btnProvAdd" disabled>保存</button><button id="btnProvCancel">取消</button></div>
        </div>
        <div class="hint" style="margin-top:8px">点上方预设一键填充；多 Key 用逗号隔开自动轮询；保存后在上方点「切换到它」即可反代。</div>
      </div>
      <div class="hint" style="margin-top:10px">单选切换：同一时间只反代「当前反代」那一个客户端；切换后立即生效，编码 Agent 无需修改地址和配置。</div>
    </div>
  </section>

  <section id="tab-usage" hidden>
    <div class="panel">
      <h2>请求历史</h2>
      <table class="req" id="reqtable">
        <thead><tr><th>时间</th><th>模型</th><th>模式</th><th>输入</th><th>输出</th><th>缓存</th><th>耗时</th><th>状态</th></tr></thead>
        <tbody></tbody>
      </table>
      <div class="hint" id="reqEmpty">暂无请求。</div>
    </div>
  </section>

  <section id="tab-help" hidden>
    <div class="panel">
      <h2>兼容与用法</h2>
      <div class="usage">
        任何支持「自定义 base URL + API Key」的 OpenAI 兼容客户端都能接：Kilo Code、Cline、
        Roo Code、Continue 等。<br>
        base URL：<code id="baseurl">http://127.0.0.1:8767/v1</code>
        <button class="cp" id="btnCopyUrl">复制</button><br>
        监听地址设为 <code>0.0.0.0</code> 时，局域网其他设备把上面的 <code>127.0.0.1</code> 换成本机局域网 IP（如 <code>192.168.x.x</code>）再访问，并放行本机防火墙对应端口。<br>
        API Key：任意非空；model：<code>smart</code> / <code>balanced</code> / <code>fast</code>。<br><br>
        多协议：<code>/v1/messages</code>（Anthropic）、<code>/v1/responses</code>、
        <code>/v1beta/models/…:generateContent</code>（Gemini）。<br>
        一键写配置：<code>python quick_proxy.py --setup-agent kilo|cline</code>。<br><br>
        非标准客户端：任何 POST 路径都会尝试解析；认不出的请求记录到
        <code>quick-client.jsonl</code>。
        <div class="hint" style="margin-top:10px">
          界面版本 <b id="verText">-</b> · 中继 pid <b id="srvPid">-</b>
        </div>
      </div>
    </div>
  </section>
</div>

<div class="modal" id="modal" hidden>
  <div class="modal-card">
    <div class="warnicon">!</div>
    <h3 id="mTitle">确认</h3>
    <p id="mText"></p>
    <div class="modal-btns">
      <button id="mCancel">取消</button>
      <button id="mOk" class="warn">确定</button>
    </div>
  </div>
</div>
<script>
const FIELDS = %FIELDS%;
const TOGGLES = %TOGGLES%;
const UNITS = {QUICK_WS_TIMEOUT:'ms', QUICK_MAX_BYTES:'字节', QUICK_HIST_CHARS:'字符'};
const BASE_KEYS = ['QUICK_WS_HOST','QUICK_WS_PORT','QUICK_AGENT_MODE'];
const $ = s => document.querySelector(s);
const $$ = s => Array.from(document.querySelectorAll(s));
let cfg = {}, logSeq = 0, logGen = -1, autoScroll = true, running = false, busy = false;

function esc(s){return String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function fmtBytes(v){v=Number(v)||0; if(v<1024) return v+' B'; if(v<1048576) return (v/1024).toFixed(1)+' KB'; return (v/1048576).toFixed(2)+' MB';}
function fmtTime(ts){return new Date((ts||0)*1000).toTimeString().slice(0,5);}
function shortModel(m){return String(m||'').replace(/^(?:us|eu|global)\.(?:anthropic|amazon)\./i,'').replace(/^anthropic\./i,'');}
function cachePct(r,w){r=Number(r)||0; w=Number(w)||0; const t=r+w; return t>0?Math.round((r*100)/t)+'%':'';}
function conv(k,v){
  if(k==='QUICK_WS_TIMEOUT'){const n=Number(v); return n>=1000?'≈ '+(n/1000).toFixed(n%1000?1:0)+' 秒':'';}
  if(k==='QUICK_MAX_BYTES'){const n=Number(v); return n>=1024?'≈ '+(n/1024).toFixed(1)+' KB':'';}
  if(k==='QUICK_HIST_CHARS'){const n=Number(v); return n>=1048576?'≈ '+(n/1048576).toFixed(1)+' MB':'';}
  return '';
}

/* ---- tabs ---- */
$$('nav.tabs button').forEach(b => b.onclick = () => {
  $$('nav.tabs button').forEach(x => x.classList.toggle('on', x === b));
  $$('section').forEach(s => s.hidden = s.id !== 'tab-' + b.dataset.tab);
  if(b.dataset.tab === 'usage') loadRequests();
  if(b.dataset.tab === 'providers') loadProviders();
});

/* ---- stats ---- */
const SPECS = [['requests','请求数'],['prompt_tokens','输入 tokens'],['completion_tokens','输出 tokens'],
  ['context_window','上下文窗口'],['sent_bytes','已发送'],['threads','线程数']];
$('#cards').innerHTML = SPECS.map(([k,l]) => `<div class="card"><div class="k">${l}</div><div class="v" data-stat="${k}">0</div></div>`).join('');

/* ---- config ---- */
function fieldHtml(f){
  const [k,label,def,hint] = f, v = cfg[k] ?? def, unit = UNITS[k] || '';
  return `<div class="field"><label>${label}</label>
    <div class="inp"><input data-k="${k}" value="${esc(v)}" ${k==='QUICK_WS_PORT'?'inputmode="numeric"':''}>
      ${unit?`<span class="unit">${unit}</span>`:''}</div>
    ${hint?`<div class="hint">${hint}</div>`:''}
    <div class="conv" id="conv_${k}">${conv(k,v)}</div></div>`;
}
function render(){
  const base = FIELDS.filter(f => BASE_KEYS.includes(f[0]));
  const adv = FIELDS.filter(f => !BASE_KEYS.includes(f[0]) && f[0] !== 'QUICK_THINKING');
  $('#baseFields').innerHTML = base.map(fieldHtml).join('') + `
    <div class="field"><label>思考强度</label>
      <div class="seg" id="segThink">${['low','medium','high'].map(x =>
        `<button data-v="${x}" class="${(cfg.QUICK_THINKING||'medium')===x?'on':''}">${x}</button>`).join('')}</div>
      <div class="hint">影响 Quick 的思考预算</div></div>`;
  $('#advFields').innerHTML = adv.map(fieldHtml).join('');
  $('#switches').innerHTML = TOGGLES.map(([k,label,desc,def]) => `
    <div class="opt"><div><div class="name">${label}</div><div class="desc">${desc}</div></div>
      <label class="switch"><input type="checkbox" data-k="${k}" ${(cfg[k] ?? def)?'checked':''}>
      <span class="track"></span></label></div>`).join('');
  $$('#baseFields input,#advFields input').forEach(i => {
    i.oninput = () => { cfg[i.dataset.k] = i.value; const c = $('#conv_'+i.dataset.k); if(c) c.textContent = conv(i.dataset.k, i.value); updateBaseUrl(); };
  });
  $$('#switches input').forEach(i => i.onchange = () => cfg[i.dataset.k] = i.checked);
  $$('#segThink button').forEach(b => b.onclick = () => {
    cfg.QUICK_THINKING = b.dataset.v;
    $$('#segThink button').forEach(x => x.classList.toggle('on', x === b));
  });
  updateBaseUrl();
}
function displayHost(){
  const h = String(cfg.QUICK_WS_HOST || '127.0.0.1').trim();
  return (!h || h === '0.0.0.0' || h === '::') ? '127.0.0.1' : h;
}
function updateBaseUrl(){
  const p = cfg.QUICK_WS_PORT || '8767';
  $('#baseurl').textContent = 'http://' + displayHost() + ':' + p + '/v1';
}

/* ---- log ---- */
function fmtLine(s){
  let cls = '';
  if(/ERROR|!!|Traceback|失败|Exception/.test(s)) cls = 'err';
  else if(/WARN|警告|MISSING|skipped|not found/i.test(s)) cls = 'warn';
  const t = s.match(/^(\d{4}-\d\d-\d\dT[\d:.]+Z|\d\d:\d\d:\d\d)/);
  if(t) return `<span class="ts">${esc(t[1])}</span>` + esc(s.slice(t[1].length));
  if(cls) return `<span class="${cls}">${esc(s)}</span>`;
  return esc(s);
}
function renderLog(text){
  const el = $('#log');
  const atEnd = el.scrollTop + el.clientHeight >= el.scrollHeight - 40;
  const lines = text ? text.replace(/\n$/, '').split('\n') : [];
  el.innerHTML = lines.map(fmtLine).join('\n');
  $('#ph').style.display = lines.length ? 'none' : 'block';
  if(autoScroll && atEnd) el.scrollTop = el.scrollHeight;
}
let logTail = '';
function appendLogChunks(chunks){
  if(!chunks || !chunks.length) return;
  const el = $('#log');
  const atEnd = el.scrollTop + el.clientHeight >= el.scrollHeight - 40;
  const combined = logTail + chunks.join('');
  const parts = combined.split('\n');
  logTail = parts.pop();
  if(parts.length){
    const html = parts.map(fmtLine).join('\n') + '\n';
    el.insertAdjacentHTML('beforeend', html);
    while(el.childNodes.length > 6000) el.removeChild(el.firstChild);
    $('#ph').style.display = 'none';
  }
  if(autoScroll && atEnd) el.scrollTop = el.scrollHeight;
}

async function api(path, body){
  const r = await fetch(path, body === undefined ? {} : {
    method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
  return r.json();
}

/* ---- providers ---- */
const PROV_PRESETS = [
  {name:'DeepSeek', id:'deepseek', base_url:'https://api.deepseek.com/v1', models:'deepseek-chat,deepseek-reasoner'},
  {name:'OpenRouter', id:'openrouter', base_url:'https://openrouter.ai/api/v1', models:'anthropic/claude-sonnet-4,openai/gpt-4.1'},
  {name:'硅基流动', id:'siliconflow', base_url:'https://api.siliconflow.cn/v1', models:'deepseek-ai/DeepSeek-V3,Qwen/Qwen2.5-Coder-32B-Instruct'},
  {name:'智谱 GLM', id:'zhipu', base_url:'https://open.bigmodel.cn/api/paas/v4', models:'glm-4.5,glm-4.5-air'},
  {name:'阿里百炼', id:'dashscope', base_url:'https://dashscope.aliyuncs.com/compatible-mode/v1', models:'qwen-max,qwen-coder-plus'},
  {name:'Ollama 本地', id:'ollama', base_url:'http://127.0.0.1:11434/v1', models:'qwen2.5-coder:7b'},
  {name:'自定义', id:'', base_url:'', models:''},
];
const KEY_PH_DEFAULT = 'sk-...（多个用逗号隔开自动轮询）';
let provData = [], provDefault = 'quick', editingProvId = '';
$('#provPresets').innerHTML = '<span class="plbl">一键预设：</span>'
  + PROV_PRESETS.map((pr, i) => `<button type="button" class="preset" data-preset="${i}">${esc(pr.name)}</button>`).join('');
function resetProvForm(keepOpen){
  editingProvId = '';
  $('#provId').readOnly = false;
  ['provId','provBase','provKey','provModels'].forEach(id => $('#'+id).value = '');
  $('#provKey').placeholder = KEY_PH_DEFAULT;
  $('#btnProvAdd').textContent = '保存';
  if(!keepOpen) $('#customApiBox').hidden = true;
  updProvBtn();
}
$$('#provPresets [data-preset]').forEach(b => b.onclick = () => {
  const pr = PROV_PRESETS[Number(b.dataset.preset)];
  resetProvForm(true);
  $('#customApiBox').hidden = false;
  $('#provId').value = pr.id;
  $('#provBase').value = pr.base_url;
  $('#provModels').value = pr.models;
  updProvBtn();
  $(pr.id ? '#provKey' : '#provId').focus();
});
$('#btnShowAddApi').onclick = () => {
  const box = $('#customApiBox');
  if(!box.hidden && !editingProvId){ box.hidden = true; return; }
  resetProvForm(true);
  box.hidden = false;
  $('#provId').focus();
};
$('#btnProvRefresh').onclick = loadProviders;
$('#btnProvCancel').onclick = () => resetProvForm(false);
async function loadProviders(){
  const d = await api('/api/providers');
  provData = d.providers || [];
  provDefault = d.default || 'quick';
  renderProviders();
}
function renderProviders(){
  $('#providers').innerHTML = provData.map(p => {
    const isDesktop = (p.kind === 'desktop') || (p.type !== 'openai');
    const isActive = p.id === provDefault;
    const modelsList = p.models || [];
    const kc = Number(p.key_count || 0);
    let sub = '', statusBadge = '';
    if(isDesktop){
      const dt = p.detect || {};
      const ready = !!dt.ready;
      sub = (p.description || '本地桌面客户端') + (modelsList.length ? (' · 模型 ' + modelsList.join(' / ')) : '');
      statusBadge = `<span class="badge ${ready?'ok':'warn'}">${esc(dt.status || (ready?'凭据就绪':'未检测到登录'))}</span>`;
    }else{
      const keyInfo = kc > 1 ? ('已配置 ' + kc + ' 个 key（轮询）')
        : ((kc === 1 || p.has_key || p.key) ? '已配置 key' : '未设置 key');
      sub = '自定义 API · ' + (modelsList.length ? (modelsList.length + ' 个模型') : '未填模型') + ' · ' + keyInfo;
      statusBadge = `<span class="badge">${esc('API')}</span>`;
    }
    const avatarBg = p.accent || (isDesktop ? 'linear-gradient(135deg,#4f7cff,#8a5cf6)' : 'linear-gradient(135deg,#1f9d55,#5bd08a)');
    const avatarTxt = esc(p.badge_char || String(p.id||'?')[0].toUpperCase());
    const dispName = esc(p.name || p.label || p.id);
    const modelHtml = modelsList.length
      ? modelsList.map(m => `<span class="mchip" data-copy="${esc(m)}" title="点击复制 ${esc(m)}">${esc(m)}</span>`).join('')
      : '<code>未填（沿用客户端请求 model）</code>';
    const detailHtml = isDesktop
      ? `状态说明：<code>${esc((p.detect && p.detect.detail) || '-')}</code><br>支持模型：${modelHtml}`
      : `base_url：<code>${esc(p.base_url || '-')}</code><br>模型（点击复制）：${modelHtml}
         <div class="prov-acts">
           <button data-edit="${esc(p.id)}">编辑</button>
           <button data-del="${esc(p.id)}">删除</button>
         </div>`;
    return `<div class="listrow ${isActive?'active':''}">
      <div class="ico" style="background:${avatarBg}">${avatarTxt}</div>
      <div class="meta"><div class="name">${dispName}</div><div class="sub">${esc(sub)}</div></div>
      ${statusBadge}
      ${isActive ? '<span class="badge active-pill">● 当前反代</span>' : `<button class="primary switch-btn" data-def="${esc(p.id)}">切换到它</button>`}
      <button class="chev" data-exp="${esc(p.id)}">›</button>
    </div>
    <div class="provdetail" hidden>${detailHtml}</div>`;
  }).join('') || '<div class="hint">暂无可用客户端。</div>';
  $$('#providers [data-exp]').forEach(b => b.onclick = () => {
    const d = b.closest('.listrow').nextElementSibling; if(d) d.hidden = !d.hidden;
  });
  $$('#providers [data-copy]').forEach(c => c.onclick = () => {
    const val = c.dataset.copy;
    if(navigator.clipboard) navigator.clipboard.writeText(val);
    const old = c.textContent; c.textContent = '已复制';
    setTimeout(() => { c.textContent = old; }, 900);
  });
  $$('#providers [data-def]').forEach(b => b.onclick = async () => {
    const r = await api('/api/providers/default', {id: b.dataset.def});
    if(r.ok){ loadProviders(); refresh(); }
    else alert(r.error || '切换失败');
  });
  $$('#providers [data-edit]').forEach(b => b.onclick = () => {
    const p = provData.find(x => x.id === b.dataset.edit); if(!p) return;
    editingProvId = p.id;
    $('#customApiBox').hidden = false;
    $('#provId').value = p.id;
    $('#provId').readOnly = true;
    $('#provBase').value = p.base_url || '';
    $('#provModels').value = (p.models || []).join(', ');
    $('#provKey').value = '';
    $('#provKey').placeholder = '留空保留现有 Key，填写将覆盖';
    $('#btnProvAdd').textContent = '保存';
    updProvBtn();
    $('#customApiBox').scrollIntoView({behavior:'smooth', block:'nearest'});
    $('#provBase').focus();
  });
  $$('#providers [data-del]').forEach(b => b.onclick = async () => {
    if(await askConfirm('删除自定义 API', '确认删除 ' + b.dataset.del + '？', '删除')){
      if(editingProvId === b.dataset.del) resetProvForm(false);
      await api('/api/providers/delete', {id: b.dataset.del}); loadProviders(); refresh();
    }
  });
}
$('#btnProvAdd').onclick = async () => {
  const p = {id: $('#provId').value.trim(), base_url: $('#provBase').value.trim(),
             key: $('#provKey').value.trim(), type:'openai',
             models: $('#provModels').value.split(/[,，]/).map(s => s.trim()).filter(Boolean)};
  if(!p.id || !p.base_url){ alert('id 和 base_url 必填'); return; }
  const r = await api('/api/providers', p);
  if(r.ok){
    resetProvForm(false); loadProviders();
  }
  else alert(r.error || '保存失败');
};
function updProvBtn(){
  const ok = !!$('#provId').value.trim() && !!$('#provBase').value.trim();
  $('#btnProvAdd').disabled = !ok;
}
['provId','provBase'].forEach(id => $('#'+id).oninput = updProvBtn);
updProvBtn();

/* ---- requests ---- */
async function loadRequests(){
  const d = await api('/api/requests');
  const rows = (d.requests||[]).slice().reverse();
  $('#reqtable tbody').innerHTML = rows.map(x => {
    const shown = shortModel(x.resolved_model || x.model || '');
    const tip = x.resolved_model && x.resolved_model !== x.model ? ` title="${esc(x.resolved_model)}"` : '';
    const pct = cachePct(x.cache_read_tokens, x.cache_write_tokens);
    return `<tr>
      <td class="muted">${fmtTime(x.ts)}</td><td${tip}>${esc(shown)}</td><td>${esc(x.mode||'')}</td>
      <td>${x.prompt_tokens||0}</td><td>${x.completion_tokens||0}</td><td class="muted">${pct||'-'}</td>
      <td>${((x.duration_ms||0)/1000).toFixed(1)}s</td><td>${x.status||''}</td></tr>`;
  }).join('');
  $('#reqEmpty').style.display = rows.length ? 'none' : 'block';
}

/* ---- start / stop ---- */
async function refresh(){
  try{
    const s = await api('/api/stats');
    $$('[data-stat]').forEach(el => {
      const k = el.dataset.stat; let v = s[k] || 0;
      if(k === 'sent_bytes') v = fmtBytes(v);
      else if(v) v = Number(v).toLocaleString();
      el.textContent = v;
    });
    const r = await api('/api/running');
    running = !!r.running;
    $('#status').textContent = running ? ('运行中 · pid ' + (r.pid||'')) : '未启动';
    $('#dot').classList.toggle('on', running);
    $('#cards').classList.toggle('off', !running);
    const rm = s.resolved_model ? (' · 模型 ' + shortModel(s.resolved_model)) : '';
    const cp = cachePct(s.cache_read_tokens, s.cache_write_tokens);
    const ch = cp ? (' · 缓存命中 ' + cp) : '';
    const bindH = String(cfg.QUICK_WS_HOST || '127.0.0.1').trim() || '127.0.0.1';
    const bindNote = (bindH === '0.0.0.0' || bindH === '::') ? ' · 监听 ' + bindH + '（局域网用本机 IP 访问）' : '';
    $('#ovSub').textContent = '当前反代：' + (r.active_target || 'Amazon Quick') + ' · ' + (running ? ('运行中 http://' + displayHost() + ':' + (cfg.QUICK_WS_PORT||'8767') + '/v1' + bindNote + rm + ch) : '未启动');
    $('#ovBadge').textContent = running ? '在线' : '离线';
    $('#ovBadge').classList.toggle('ok', running);
    $('#srvPid').textContent = running ? String(r.pid || '-') : '-';
    if(r.version) $('#verText').textContent = r.version;
    if(!busy) $$('.js-toggle').forEach(b => { b.textContent = running ? '停止' : '启动中继'; b.classList.toggle('danger', running); b.classList.toggle('primary', !running); });
    try{
      const rq = await api('/api/requests');
      $('#reqlist').innerHTML = (rq.requests||[]).slice(-5).reverse().map(x => {
        const m = shortModel(x.resolved_model || x.model || '');
        const pct = cachePct(x.cache_read_tokens, x.cache_write_tokens);
        return `<div>${fmtTime(x.ts)} ${esc(m)} ↑${x.prompt_tokens||0} ↓${x.completion_tokens||0}${pct?' 缓存'+pct:''} ${((x.duration_ms||0)/1000).toFixed(1)}s</div>`;
      }).join('');
    }catch(e){}
  }catch(e){}
  try{
    const l = await api('/api/log?since=' + logSeq + '&gen=' + logGen);
    if(l.reset){
      logTail = '';
      renderLog((l.chunks || []).join(''));
    }else if(l.chunks && l.chunks.length){
      appendLogChunks(l.chunks);
    }
    if(typeof l.seq === 'number') logSeq = l.seq;
    if(typeof l.gen === 'number') logGen = l.gen;
  }catch(e){}
  setTimeout(refresh, 1000);
}

function setToggleBusy(on, text){
  busy = on;
  $$('.js-toggle').forEach(b => {
    b.disabled = on;
    b.classList.toggle('busy', on);
    if(on) b.innerHTML = '<span class="spin"></span>' + text;
  });
}
async function waitState(wantRun, timeout){
  const t0 = Date.now();
  while(Date.now() - t0 < timeout){
    try{
      const r = await api('/api/running');
      running = !!r.running;
      if(running === wantRun) return true;
    }catch(e){}
    await new Promise(s => setTimeout(s, 250));
  }
  return false;
}
async function toggleServer(){
  if(busy) return;
  if(running){
    if(!(await askConfirm('停止中继', '这会关闭本地中继进程，正在进行的对话会中断。', '停止'))) return;
    setToggleBusy(true, '停止中…');
    try{
      const r = await api('/api/stop', {});
      if(r && r.port_busy){
        alert('中继进程已结束，但端口 ' + r.port + ' 仍被其他进程占用。\n请用任务管理器结束占用该端口的进程，或改一个端口再启动。');
      }
    }catch(e){ alert('停止请求失败：' + e); }
    await waitState(false, 5000);
    setToggleBusy(false);
    return;
  }
  const p = String(cfg.QUICK_WS_PORT || '').trim();
  const ok = /^\d+$/.test(p) && +p >= 1 && +p <= 65535;
  const inp = document.querySelector('[data-k="QUICK_WS_PORT"]');
  if(inp) inp.classList.toggle('bad', !ok);
  if(!ok){ if(inp) inp.focus(); return; }
  const h = String(cfg.QUICK_WS_HOST || '').trim();
  const hInp = document.querySelector('[data-k="QUICK_WS_HOST"]');
  const hOk = !h || /^[^\s\/]+$/.test(h);
  if(hInp) hInp.classList.toggle('bad', !hOk);
  if(!hOk){ if(hInp) hInp.focus(); return; }
  setToggleBusy(true, '启动中…');
  await api('/api/config', cfg);
  const r = await api('/api/start', cfg);
  if(r && r.ok === false) alert('启动失败：端口 ' + p + ' 已被占用。先点「停止」或在任务管理器结束旧进程。');
  await waitState(true, 8000);
  setToggleBusy(false);
}
$$('.js-toggle').forEach(b => b.onclick = toggleServer);

$('#btnSelf').onclick = () => api('/api/probe', {flag:'--selftest'});
$('#btnHs').onclick = () => api('/api/probe', {flag:'--handshake'});
$('#btnProbe').onclick = async () => {
    if(await askConfirm('真实提问会消耗额度', '这会向 Quick 发送一条真实消息并消耗少量额度，仅用于验证整条链路是否正常。', '确定提问'))
    api('/api/probe', {flag:'--probe'});
};
$('#btnClear').onclick = () => api('/api/clearlog', {}).then(() => { logSeq = 0; logGen += 1; logTail = ''; renderLog(''); });
$('#btnCopy').onclick = () => navigator.clipboard.writeText($('#log').innerText);
$('#btnCopyUrl').onclick = () => navigator.clipboard.writeText($('#baseurl').textContent);
$('#autoScroll').onchange = e => autoScroll = e.target.checked;
$('#btnQuit').onclick = async () => { await api('/api/quit', {}); window.close(); };
/* 注意：不能在 beforeunload 里自动退出服务——F5 刷新也会触发，
   会把 UI 服务误杀。关闭窗口留着服务没坏处：下次启动同版本会直接复用并打开窗口。 */

/* ---- modal ---- */
let confirmResolve = null;
function askConfirm(title, text, ok){
  $('#mTitle').textContent = title || '确认';
  $('#mText').textContent = text || '';
  $('#mOk').textContent = ok || '确定';
  return new Promise(r => { confirmResolve = r; $('#modal').hidden = false; $('#mCancel').focus(); });
}
function closeConfirm(v){
  $('#modal').hidden = true;
  if(confirmResolve){ confirmResolve(v); confirmResolve = null; }
}
$('#mCancel').onclick = () => closeConfirm(false);
$('#mOk').onclick = () => closeConfirm(true);
document.addEventListener('keydown', e => { if(e.key === 'Escape' && !$('#modal').hidden) closeConfirm(false); });

/* ---- theme ---- */
const savedTheme = localStorage.getItem('qr-theme');
if(savedTheme === 'dark') document.body.classList.add('dark');
$('#btnTheme').onclick = () => {
  document.body.classList.toggle('dark');
  localStorage.setItem('qr-theme', document.body.classList.contains('dark') ? 'dark' : 'light');
};

(async () => {
  const c = await api('/api/config');
  cfg = Object.assign({}, c); render(); refresh(); loadProviders();
  if('serviceWorker' in navigator){ navigator.serviceWorker.register('/sw.js').catch(() => {}); }
})();
</script>
</body>
</html>'''


def _page():
    return (PAGE
            .replace('%VERSION%', VERSION)
            .replace('%FIELDS%', json.dumps([[k, label, d, hint] for k, label, d, hint in FIELDS],
                                            ensure_ascii=False))
            .replace('%TOGGLES%', json.dumps([[k, label, desc, d] for k, label, desc, d in TOGGLES],
                                             ensure_ascii=False)))


class Handler(BaseHTTPRequestHandler):
    server_version = 'quickrelay-ui'

    def log_message(self, fmt, *args):
        pass

    def _send(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _html(self):
        body = _page().encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _body(self):
        try:
            n = int(self.headers.get('Content-Length') or 0)
        except Exception:
            n = 0
        raw = self.rfile.read(n) if n else b''
        try:
            return json.loads(raw.decode('utf-8', 'replace') or '{}')
        except Exception:
            return {}

    def _local_ok(self, check_origin=False):
        host = (self.headers.get('Host') or '').strip().lower()
        if host and not (host.startswith('127.0.0.1:') or host.startswith('localhost:')
                         or host in ('127.0.0.1', 'localhost')):
            return False
        if check_origin:
            origin = (self.headers.get('Origin') or '').strip().lower()
            if origin and not (origin.startswith('http://127.0.0.1:')
                               or origin.startswith('http://localhost:')
                               or origin in ('http://127.0.0.1', 'http://localhost')):
                return False
        return True

    def do_GET(self):
        if not self._local_ok():
            return self._send({'error': 'forbidden'}, 403)
        u = urlsplit(self.path)
        path = u.path
        if path in ('/', '/index.html'):
            return self._html()
        if path in ('/favicon.ico', '/icon-192.png', '/icon-512.png'):
            import base64
            if path == '/favicon.ico':
                ctype, body = 'image/x-icon', base64.b64decode(ICO_B64)
            else:
                ctype = 'image/png'
                body = base64.b64decode(PNG192 if path == '/icon-192.png' else PNG512)
            self.send_response(200)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'max-age=86400')
            self.end_headers()
            try:
                self.wfile.write(body)
            except Exception:
                pass
            return
        if path == '/sw.js':
            body = (b"self.addEventListener('install',e=>self.skipWaiting());"
                    b"self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));"
                    b"self.addEventListener('fetch',e=>{});")
            self.send_response(200)
            self.send_header('Content-Type', 'application/javascript; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            try:
                self.wfile.write(body)
            except Exception:
                pass
            return
        if path == '/manifest.json':
            return self._send({
                'id': '/', 'name': 'OmniRelay', 'short_name': 'OmniRelay',
                'start_url': '/', 'scope': '/', 'display': 'standalone',
                'background_color': '#0d1220', 'theme_color': '#4f7cff',
                'icons': [
                    {'src': '/icon-192.png', 'sizes': '192x192', 'type': 'image/png'},
                    {'src': '/icon-512.png', 'sizes': '512x512', 'type': 'image/png',
                     'purpose': 'any'},
                ]})
        if path == '/api/config':
            return self._send(STATE.cfg)
        if path == '/api/stats':
            return self._send(STATE.stats())
        if path == '/api/providers':
            return self._send(STATE.providers_public())
        if path == '/api/version':
            return self._send({'version': VERSION, 'pid': os.getpid()})
        if path == '/api/running':
            with STATE.lock:
                proc = STATE.proc
            run = bool(proc and proc.poll() is None)
            port = STATE._ws_port()
            act = qr_providers.active_provider()
            ad = qr_adapters.get_adapter(act.get('id'))
            active_name = ad.name if ad else (act.get('label') or act.get('id') or 'Amazon Quick')
            return self._send({'running': run, 'pid': (proc.pid if run else 0),
                               'port_busy': True if run else STATE._port_busy(port),
                               'port': port, 'version': VERSION,
                               'active_target': active_name})
        if path == '/api/log':
            qs = parse_qs(u.query)
            if 'since' in qs:
                try:
                    since = int(qs['since'][0])
                except Exception:
                    since = 0
                try:
                    gen = int(qs['gen'][0]) if 'gen' in qs else None
                except Exception:
                    gen = None
                return self._send(STATE.log_slice(since=since, gen=gen))
            return self._send(STATE.log_slice())
        if path == '/api/requests':
            return self._send({'requests': STATE.requests(50)})
        return self._send({'error': 'not found'}, 404)

    def do_POST(self):
        if not self._local_ok(check_origin=True):
            return self._send({'error': 'forbidden'}, 403)
        if self.path == '/api/config':
            STATE.save(self._body())
            return self._send({'ok': True})
        if self.path == '/api/start':
            STATE.save(self._body())
            return self._send({'ok': STATE.spawn([], 'server')})
        if self.path == '/api/stop':
            ok = STATE.stop()
            port = STATE._ws_port()
            for _ in range(15):
                if not STATE._port_busy(port):
                    break
                time.sleep(0.2)
            else:
                STATE._kill_port(port)
                time.sleep(0.3)
            return self._send({'ok': ok, 'port': port,
                               'port_busy': STATE._port_busy(port)})
        if self.path == '/api/probe':
            flag = str(self._body().get('flag') or '--selftest')
            return self._send({'ok': STATE.spawn([flag], 'probe')})
        if self.path == '/api/clearlog':
            STATE.clear_log()
            return self._send({'ok': True})
        if self.path == '/api/providers':
            try:
                return self._send({'ok': True, 'provider': STATE.add_provider(self._body())})
            except Exception as e:
                return self._send({'ok': False, 'error': str(e)}, 400)
        if self.path == '/api/providers/delete':
            try:
                STATE.del_provider(str(self._body().get('id') or ''))
                return self._send({'ok': True})
            except Exception as e:
                return self._send({'ok': False, 'error': str(e)}, 400)
        if self.path == '/api/providers/toggle':
            b = self._body()
            try:
                return self._send({'ok': True, 'provider': STATE.toggle_provider(
                    str(b.get('id') or ''), bool(b.get('enabled')))})
            except Exception as e:
                return self._send({'ok': False, 'error': str(e)}, 400)
        if self.path == '/api/providers/default':
            try:
                return self._send({'ok': True, 'default': STATE.set_default_provider(
                    str(self._body().get('id') or ''))})
            except Exception as e:
                return self._send({'ok': False, 'error': str(e)}, 400)
        if self.path == '/api/quit':
            self._send({'ok': True})

            def _bye():
                win = _NATIVE.get('window')
                if win is not None:
                    try:
                        win.destroy()
                    except Exception:
                        pass
                try:
                    self.server.shutdown()
                except Exception:
                    pass

            threading.Thread(target=_bye, daemon=True).start()
            return
        return self._send({'error': 'not found'}, 404)


_NATIVE = {'window': None}


def _native_app(url):
    """用系统 WebView2 起原生窗口：窗口属于本进程，任务栏/标题栏图标就是本 exe 的。
    返回 True 表示窗口已正常关闭；pywebview 不可用时返回 False（走浏览器兜底）。"""
    try:
        import webview
    except Exception as e:
        print('pywebview 不可用，回退浏览器窗口: %s' % e)
        return False
    try:
        win = webview.create_window('OmniRelay v%s' % VERSION, url, width=1040, height=780,
                                    min_size=(900, 620), background_color='#0d1220')
        _NATIVE['window'] = win
        webview.start()
        _NATIVE['window'] = None
        return True
    except Exception as e:
        print('原生窗口启动失败，回退浏览器窗口: %s' % e)
        return False


def _open_app(url):
    pf = [os.environ.get('PROGRAMFILES', r'C:\Program Files'),
          os.environ.get('PROGRAMFILES(X86)', r'C:\Program Files (x86)'),
          os.environ.get('LOCALAPPDATA', '')]
    rel = [r'Microsoft\Edge\Application\msedge.exe',
           r'Google\Chrome\Application\chrome.exe']
    for base in pf:
        if not base:
            continue
        for r in rel:
            exe = os.path.join(base, r)
            if os.path.exists(exe):
                try:
                    subprocess.Popen([exe, '--app=' + url, '--window-size=1040,780'],
                                     creationflags=_NO_WINDOW)
                    return True
                except Exception:
                    pass
    try:
        webbrowser.open(url)
        return True
    except Exception:
        return False


def _kill_other_instances():
    """仅双 exe 旧模式（quick-ui.exe）按进程名结束其它界面实例；
    单 exe（OmniRelay.exe）界面与 --server 子进程同名，改走控制端口接管。"""
    if not getattr(sys, 'frozen', False):
        return
    if os.path.basename(sys.executable).lower() != 'quick-ui.exe':
        return
    try:
        out = subprocess.run(
            ['tasklist', '/FI', 'IMAGENAME eq quick-ui.exe', '/FO', 'CSV', '/NH'],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding='utf-8',
            errors='replace', creationflags=_NO_WINDOW).stdout
    except Exception:
        return
    for line in out.splitlines():
        parts = line.replace('"', '').split(',')
        if len(parts) >= 2 and parts[1].strip().isdigit():
            pid = int(parts[1].strip())
            if pid != os.getpid():
                try:
                    subprocess.run(
                        ['taskkill', '/F', '/PID', str(pid)],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW)
                except Exception:
                    pass


def main():
    _kill_other_instances()
    port = int(os.environ.get('QUICK_UI_PORT') or CTRL_PORT)
    try:
        httpd = _UIServer(('127.0.0.1', port), Handler)
    except OSError:
        info = _http_json('http://127.0.0.1:%d/api/version' % port)
        if info and info.get('version') == VERSION:
            # 同一版本已经在跑，直接打开旧界面，避免开一堆窗口
            try:
                _open_app('http://127.0.0.1:%d/' % port)
            except Exception:
                pass
            return
        # 旧版本实例：结束它再接管，防止用户对着旧代码点按钮
        _kill_listener(port)
        time.sleep(0.6)
        try:
            httpd = _UIServer(('127.0.0.1', port), Handler)
        except OSError as e:
            _msg_box('端口 %d 被占用，界面无法启动：%s\n请结束占用该端口的进程后重试。'
                     % (port, e))
            return
    url = 'http://127.0.0.1:%d/' % httpd.server_address[1]
    print('quickrelay 界面: ' + url)
    print('关闭：点窗口右上角关闭按钮（或页面里的「退出界面」）')
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        if not _native_app(url):
            # 兜底：没有 WebView2 / pywebview 时用浏览器应用窗口
            try:
                _open_app(url)
            except Exception:
                pass
            while thread.is_alive():
                thread.join(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            httpd.shutdown()
        except Exception:
            pass
        STATE.stop()
        httpd.server_close()


if __name__ == '__main__':
    main()