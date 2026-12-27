"""User-only control channel. Only status and bounded commands, never events."""

import json
import socket

from . import config as cfg


def call(action, timeout=5.0, **kw):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(timeout)
        conn.connect(str(cfg.CONTROL))
        conn.sendall(json.dumps({"action": action, **kw}).encode() + b"\n")
        with conn.makefile("rb") as f:
            data = f.readline(16 * 1024 * 1024)
        if not data.endswith(b"\n"):
            raise RuntimeError("代理返回不完整，请运行 doctor")
        reply = json.loads(data)
        if reply.get("ok") is False:
            raise RuntimeError(str(reply.get("error") or "代理拒绝请求"))
        return reply


def optional(action="status", **kw):
    try:
        return call(action, **kw)
    except (FileNotFoundError, ConnectionRefusedError):
        return None
