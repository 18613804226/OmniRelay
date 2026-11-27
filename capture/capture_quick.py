# -*- coding: utf-8 -*-
"""mitmproxy addon: capture Quick session + decoded chat frames.

Output:
  captured-session.json  probe data, rebuilt from scratch on every start
  quick-auth.json        tenantUrl / jwt / wsConnectPath, PERSISTED across restarts

Keeping auth in its own file is what makes the proxy survive a mitmdump restart:
the capture file is recreated empty, but the auth file still holds the last good
credentials.
"""

import base64
import json
import os

from mitmproxy import http

HERE = os.path.dirname(os.path.abspath(__file__))
# Keep the captured files in the repo root (one level up) so quick_proxy.py finds
# them with its own "next to the script" lookup, no matter where it is launched
# from. When this file sits next to the proxy, HERE is the root already.
ROOT = os.path.dirname(HERE) if os.path.basename(HERE).lower() == "capture" else HERE
OUT = os.path.join(ROOT, "captured-session.json")
AUTH = os.path.join(ROOT, "quick-auth.json")

NOISE = (
    "telemetry", "metric", "usage", "config", "feature_flag",
    "admin_control", "notification", "diagnostic", "log", "presence",
)

CHAT_TYPES = (
    "user_message", "user_messages", "edit_message",
    "tool_approval", "approval_decision", "stop_generation",
    "session_connect", "federate_status",
)

AUTH_KEYS = ("tenantUrl", "jwt", "wsConnectPath", "wsHost", "token", "outpostId",
             "workingSessionId", "replayContext")

state = {
    "requests": [],
    "wsFrames": [],
    "chatFrames": [],
    "allClientFrames": [],
    "uploads": [],
}


def _atomic_write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _save():
    _atomic_write(OUT, json.dumps(state, ensure_ascii=False, indent=2, default=str))


def _save_auth():
    data = {k: state[k] for k in AUTH_KEYS if state.get(k)}
    if not data:
        return
    data["savedAt"] = state.get("savedAt")
    try:
        _atomic_write(AUTH, json.dumps(data, ensure_ascii=False, indent=2))
    except Exception:
        pass


def _load_auth():
    try:
        with open(AUTH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return
    for k in AUTH_KEYS:
        if data.get(k) and not state.get(k):
            state[k] = data[k]


_load_auth()


def _is_quick_host(host):
    return "plato.ai.aws.dev" in host or "quick.aws" in host


def _interesting(path):
    low = (path or "").lower()
    return not any(word in low for word in NOISE)


def _qs(path, name):
    try:
        from urllib.parse import parse_qs, urlparse
        vals = parse_qs(urlparse(path or "").query).get(name)
        return vals[0] if vals else None
    except Exception:
        return None


def _learn_auth(provider):
    """Store whatever identity info we can see and persist it."""
    state["savedAt"] = provider
    _save_auth()


def request(flow: http.HTTPFlow):
    host = flow.request.host

    # S3 presigned PUT/POST uploads (image attachments).
    if "amazonaws.com" in host and flow.request.method in ("PUT", "POST") and not _is_quick_host(host):
        state["uploads"].append({
            "method": flow.request.method,
            "host": host,
            "path": flow.request.path[:1200],
            "contentType": flow.request.headers.get("Content-Type", ""),
            "contentLength": flow.request.headers.get("Content-Length", ""),
        })
        state["uploads"] = state["uploads"][-20:]
        _save()
        return

    if not _is_quick_host(host):
        return
    auth = flow.request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        state["tenantUrl"] = "https://" + host
        state["wsHost"] = host
        state["jwt"] = auth.split(" ", 1)[1]
        state["lastPath"] = flow.request.path
        state["lastMethod"] = flow.request.method
        _learn_auth("http-bearer")

    inner_path = None
    inner_body = None
    if (flow.request.path or "").endswith("/integration/quick-work/qbs-event"):
        try:
            payload = json.loads(flow.request.text or "{}")
            agent = (payload.get("eventBody") or {}).get("invokeAgent") or {}
            inner_path = agent.get("path")
            inner_body = agent.get("body")
        except Exception:
            pass

    if (flow.request.path or "").endswith("/integration/quick-work/qbs-event") and not inner_path:
        return
    path_to_record = "/" + str(inner_path).lstrip("/") if inner_path else flow.request.path

    if path_to_record and _interesting(path_to_record):
        item = {"path": path_to_record, "method": flow.request.method, "host": host}
        if inner_body is not None:
            item["body"] = inner_body if isinstance(inner_body, dict) else {"value": inner_body}
        elif flow.request.text:
            item["rawBody"] = flow.request.text[:6000]
        state["apiPath"] = path_to_record
        state["requests"].append(item)
        state["requests"] = state["requests"][-40:]
    _save()


def websocket_start(flow):
    """The WS handshake carries the identity even when no HTTP call happens.

    Without this hook a restarted mitmdump sees only frames and no bearer token,
    which is exactly how the proxy ended up demanding tenantUrl it could not find.
    """
    host = flow.request.host
    if not _is_quick_host(host):
        return
    path_q = flow.request.path or ""
    if "/streaming/" in path_q:
        state["wsConnectPath"] = path_q
        state["wsHost"] = host
        if not state.get("tenantUrl"):
            state["tenantUrl"] = "https://" + host
        tok = _qs(path_q, "token")
        if tok:
            state["token"] = tok
        for name in ("outpostId", "workingSessionId", "replayContext"):
            val = _qs(path_q, name)
            if val:
                state[name] = val

    auth = flow.request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        state["tenantUrl"] = "https://" + host
        state["wsHost"] = host
        state["jwt"] = auth.split(" ", 1)[1]
    if not state.get("jwt"):
        cookie = flow.request.headers.get("Cookie", "")
        if "jwt=" in cookie:
            try:
                state["jwt"] = cookie.split("jwt=", 1)[1].split(";", 1)[0]
            except Exception:
                pass

    _learn_auth("ws-handshake")
    _save()


def _decode_client_frame(text):
    try:
        outer = json.loads(text)
        raw = outer.get("payload", {}).get("payload")
        if not raw:
            return None
        decoded = base64.b64decode(raw).decode("utf-8", "replace")
        return json.loads(decoded)
    except Exception:
        return None


def websocket_message(flow):
    ws = getattr(flow, "websocket", None)
    if ws is None or not ws.messages:
        return
    host = flow.request.host
    if not _is_quick_host(host):
        return

    if "/streaming/" in (flow.request.path or "") and not state.get("wsConnectPath"):
        state["wsConnectPath"] = flow.request.path
        state["wsHost"] = host

    try:
        message = ws.messages[-1]
        payload = message.content
        if isinstance(payload, bytes):
            payload = payload.decode("utf-8", "replace")

        if message.from_client:
            decoded = _decode_client_frame(payload)
            if decoded:
                state["allClientFrames"].append({
                    "type": decoded.get("type"),
                    "payload": decoded.get("payload"),
                })
                state["allClientFrames"] = state["allClientFrames"][-80:]
            if decoded and decoded.get("type") in CHAT_TYPES:
                state["chatFrames"].append(decoded)
                state["chatFrames"] = state["chatFrames"][-20:]
                _save()
        else:
            # Only keep the frame type: dumping raw binary event-stream bytes made
            # this file 30 KB and rewrote it every 2 seconds for keepalives.
            inner = _decode_client_frame(payload)
            state["wsFrames"].append({
                "host": host,
                "type": (inner or {}).get("type") or "binary",
                "at": None,
            })
            state["wsFrames"] = state["wsFrames"][-20:]
    except Exception:
        pass
