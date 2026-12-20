#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线冒烟验收：用临时数据目录启动一份全新服务，走登录与核心只读接口。

不访问外部站点、不下载、不改仓库里的数据：所有运行期文件都落在临时目录。
用法（项目根目录）：
    python scripts/smoke_test.py
退出码 0 = 全部通过。
"""
from __future__ import annotations

import http.cookiejar
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="drama-smoke-"))
    data_dir = tmp / "data"
    out_dir = tmp / "out"
    port = _free_port()
    # 测试用一次性口令：每次运行随机生成，经 ADMIN_PASS 传给临时实例，仓库里不存任何固定口令
    admin_pw = "smoke-" + secrets.token_hex(8)
    env = dict(os.environ)
    env.update({
        "DRAMLYX_DATA": str(data_dir),
        "DRAMLYX_OUT": str(out_dir),
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "LOGIN": "1",
        "ADMIN_PASS": admin_pw,
        "PYTHONIOENCODING": "utf-8",
    })
    for k in ("API_TOKEN", "PROXY", "HTTPS_PROXY", "HTTP_PROXY", "HTTP_PROXY"):
        env.pop(k, None)
    proc = subprocess.Popen(
        [PY, str(ROOT / "pyserver" / "run.py"), "--port", str(port)],
        cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
    )
    base = f"http://127.0.0.1:{port}"
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    checks: list[tuple[str, bool, str]] = []

    def req(path: str, *, method: str = "GET", payload: dict | None = None):
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        r = urllib.request.Request(base + path, data=data, headers=headers, method=method)
        with opener.open(r, timeout=20) as resp:
            body = resp.read().decode("utf-8", "replace")
            return resp.status, body

    def check(name: str, fn) -> None:
        try:
            ok, detail = fn()
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"{type(e).__name__}: {e}"
        checks.append((name, bool(ok), detail))
        print(("PASS  " if ok else "FAIL  ") + name + (f" — {detail}" if detail else ""))

    try:
        # 1) 等待服务起来
        ready = False
        for _ in range(60):
            if proc.poll() is not None:
                break
            try:
                st, body = req("/api/ping")
                if st == 200 and json.loads(body).get("ok"):
                    ready = True
                    break
            except Exception:
                time.sleep(0.25)
        check("服务启动 /api/ping", lambda: (ready, f"port={port}"))

        if not ready:
            out = ""
            if proc.poll() is not None and proc.stdout:
                out = proc.stdout.read()[:1500]
            print("---- 服务输出 ----\n" + out)
            return 1

        def _index():
            st, body = req("/")
            return st == 200 and ("login" in body.lower() or "登录" in body), f"HTTP {st}, {len(body)} bytes"

        check("首页返回登录页", _index)

        def _hint_safe():
            st, body = req("/api/login-info")
            j = json.loads(body)
            return (st == 200 and j.get("first") is True and not j.get("defaultPass")
                    and admin_pw not in body), f"first={j.get('first')} defaultPass={j.get('defaultPass')!r}"

        check("/api/login-info 不回显口令", _hint_safe)

        def _login():
            st, body = req("/api/login", method="POST",
                           payload={"username": "admin", "password": admin_pw})
            j = json.loads(body)
            return st == 200 and j.get("ok") and j.get("user", {}).get("username") == "admin", \
                f"role={j.get('user', {}).get('role')}"

        check("首次管理员登录（ADMIN_PASS）", _login)

        def _me():
            st, body = req("/api/me")
            j = json.loads(body)
            return st == 200 and (j.get("user") or {}).get("username") == "admin", body[:80]

        check("/api/me 会话有效", _me)

        def _channels():
            st, body = req("/api/channels")
            j = json.loads(body)
            ids = {x.get("id") for x in (j.get("items") or [])}
            return st == 200 and {"dramlyx", "narto", "yourchannel"} <= ids, f"channels={sorted(ids)}"

        check("渠道注册表（3 个渠道）", _channels)

        def _hot_status():
            st, body = req("/api/hot-sync?ch=narto&status=1")
            j = json.loads(body)
            return st == 200 and j.get("ok") and j.get("channel") == "narto" and "running" in j, \
                f"running={j.get('running')}"

        check("抓新热状态接口（只读，不触发抓取）", _hot_status)

        def _library():
            st, body = req("/api/library")
            j = json.loads(body)
            return st == 200 and j.get("ok") is True, f"items={len(j.get('items') or [])}"

        check("档案库接口（空库可读）", _library)

        def _settings():
            st, body = req("/api/settings")
            j = json.loads(body)
            return st == 200 and j.get("ok") is not False, body[:80]

        check("/api/settings 可读", _settings)

        def _users_created():
            p = data_dir / "users.json"
            j = json.loads(p.read_text(encoding="utf-8"))
            return p.exists() and j.get("defaultPass") is True and len(j.get("users") or []) == 1, \
                "users.json 已生成，defaultPass=true"

        check("首次运行自动建管理员", _users_created)
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=8)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        shutil.rmtree(tmp, ignore_errors=True)

    failed = [c for c in checks if not c[1]]
    print(f"\n结果：{len(checks) - len(failed)}/{len(checks)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
