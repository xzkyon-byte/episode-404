"""登录凭据：与 PowerShell 版共用同一个 auth.json。

token 有效期约 2 年，但**任何一次重新登录都会立刻作废旧令牌**，所以服务器上必须配
email+password：401 时自动登录换新令牌并落盘，任务不中断。
"""
from __future__ import annotations

import base64
import json
import os
import threading
import time
import urllib.request

from . import config, net


def _load_raw() -> dict:
    try:
        return json.loads(config.AUTH_FILE.read_text(encoding="utf-8-sig") or "{}") or {}
    except Exception:
        return {}


class Creds:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        raw = _load_raw()
        self.token = str(raw.get("token") or "")
        self.email = str(raw.get("email") or "")
        self.password = str(raw.get("password") or "")
        self.cookie = str(raw.get("cookie") or "")

    # ---- 保存 ----
    def save_field(self, field: str, value: str) -> bool:
        raw = _load_raw()
        raw[field] = value
        try:
            config.DATA_DIR.mkdir(parents=True, exist_ok=True)
            tmp = config.AUTH_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, config.AUTH_FILE)
        except Exception:
            return False
        with self._lock:
            setattr(self, field, value)
        return True

    def reload(self) -> None:
        raw = _load_raw()
        with self._lock:
            self.token = str(raw.get("token") or "")
            self.email = str(raw.get("email") or "")
            self.password = str(raw.get("password") or "")
            self.cookie = str(raw.get("cookie") or "")

    # ---- 展示 ----
    def masked_token(self) -> str:
        t = self.token
        if len(t) > 40:
            return t[:24] + "…" + t[-10:]
        return t

    def token_exp(self) -> str:
        try:
            payload = self.token.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            obj = json.loads(base64.urlsafe_b64decode(payload))
            exp = int(obj.get("exp") or 0)
            if exp:
                return time.strftime("%Y-%m-%d %H:%M", time.localtime(exp))
        except Exception:
            pass
        return ""

    # ---- 自动重登 ----
    def relogin(self) -> bool:
        """用 email+password 换新令牌；成功则写回 auth.json。"""
        email, pw = self.email, self.password
        if not email or not pw:
            return False
        body = json.dumps({"email": email, "password": pw}).encode()
        req = urllib.request.Request(
            config.SITE + "/api/auth/login", data=body, method="POST",
            headers={"User-Agent": config.UA, "Content-Type": "application/json"},
        )
        try:
            with net.urlopen(req, timeout=30) as r:
                obj = json.loads(r.read().decode("utf-8", "replace"))
        except Exception:
            return False
        tok = str(obj.get("token") or "")
        if not tok:
            return False
        self.save_field("token", tok)
        return True


CREDS = Creds()
