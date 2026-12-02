#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Extensible registry for local AI desktop client adapters."""


class ClientAdapter:
    """Base metadata and local status probe for a reverse-proxy client target."""

    id = ''
    name = ''
    kind = 'desktop'
    description = ''
    badge_char = '?'
    accent = 'linear-gradient(135deg,#4f7cff,#8a5cf6)'
    default_models = ()

    def detect(self):
        """Fast local readiness check (must never perform network I/O)."""
        return {'ready': False, 'status': '未知', 'detail': ''}

    def to_provider_entry(self):
        return {
            'id': self.id,
            'type': self.id,
            'kind': self.kind,
            'label': self.name,
            'description': self.description,
            'models': list(self.default_models),
        }


class QuickAdapter(ClientAdapter):
    """Amazon Quick desktop client adapter."""

    id = 'quick'
    name = 'Amazon Quick'
    kind = 'desktop'
    description = 'Amazon Quick 桌面端（Opus / Sonnet / Haiku）'
    badge_char = 'Q'
    accent = 'linear-gradient(135deg,#4f7cff,#8a5cf6)'
    default_models = ('smart', 'balanced', 'fast')

    def detect(self):
        try:
            import qr_auth
        except Exception as e:
            return {'ready': False, 'status': '模块不可用', 'detail': str(e)}

        capture_hit = False
        try:
            capture = qr_auth.read_if_exists(qr_auth.CAPTURE) or qr_auth.read_if_exists(qr_auth.AUTH_FILE)
            capture_hit = bool(qr_auth.grab(capture, 'tenantUrl') and qr_auth.grab(capture, 'wsConnectPath'))
        except Exception:
            capture_hit = False

        cred_hit = False
        try:
            cred = qr_auth._cred_json() or {}
            has_tenant = bool(qr_auth._cred_get(cred, 'tenant_url'))
            has_tok = bool(qr_auth._cred_get(cred, 'access_token') or qr_auth._cred_get(cred, 'refresh_token'))
            cred_hit = has_tenant and has_tok
        except Exception:
            cred_hit = False

        if cred_hit and capture_hit:
            return {'ready': True, 'status': '凭据就绪', 'detail': '已读取本机凭据与抓包会话'}
        if cred_hit:
            return {'ready': True, 'status': '凭据就绪', 'detail': '已从 Windows 凭据管理器读取 Quick 登录态'}
        if capture_hit:
            return {'ready': True, 'status': '凭据就绪', 'detail': '已读取抓包会话配置'}
        return {'ready': False, 'status': '未检测到登录', 'detail': '请先登录 Amazon Quick 桌面端，或运行 capture\\refresh-auth.bat'}


ADAPTERS = [
    QuickAdapter(),
]


def list_adapters():
    return list(ADAPTERS)


def get_adapter(pid):
    for a in ADAPTERS:
        if a.id == pid:
            return a
    return None


def detect_all():
    out = {}
    for a in ADAPTERS:
        try:
            res = a.detect() or {}
        except Exception as e:
            res = {'ready': False, 'status': '检测异常', 'detail': str(e)}
        out[a.id] = {
            'ready': bool(res.get('ready')),
            'status': str(res.get('status') or ''),
            'detail': str(res.get('detail') or ''),
        }
    return out


def builtin_provider_entries():
    return [a.to_provider_entry() for a in ADAPTERS]
