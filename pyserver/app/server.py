"""HTTP 层：stdlib 的 ThreadingHTTPServer，接口路径/参数/返回字段与 PowerShell 版一一对应。

零第三方依赖（只用标准库 + ffmpeg），部署到服务器只要拷目录、装 ffmpeg 即可。
"""
from __future__ import annotations

import json
import mimetypes
import os
import socket
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import auth, catalog, channels, config, engine, gone, hotsync, jobs, library_group, net, remote, site, sites, store, tasks, users

COVER_DIR = config.TMP_DIR / "covers"
VIP_CACHE = config.TMP_DIR / "vip-list.json"
_STARTED = time.time()          # 进程启动时刻，`/api/net` 里报 uptime
# 不需要登录就能访问的 GET 接口：登录页要读提示、退出要能点、探活给监控用
_PUBLIC_GET = {"/api/login-info", "/api/logout", "/api/ping", "/api/cover"}
# 封面是公开图片（只代理白名单图床），站点里的 <img> 拿不到登录 cookie，所以放行；
# 不需要登录就能 POST 的接口：只有登录本身
_PUBLIC_POST = {"/api/login"}
_vip = {"page": 0, "total": 89, "items": [], "done": False, "started": 0.0}
_vip_lock = threading.Lock()
_cover_writes = 0


# ---------------- 小工具 ----------------

def _json_bytes(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _parse_time(v: str) -> datetime | None:
    if not v:
        return None
    s = str(v).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _local_hm(dt: datetime) -> str:
    return dt.astimezone().strftime("%H:%M")


# 整文件媒体（不是 playlist、也不是分片）。narto 有一部分剧只给 direct_play_url 的 .mp4，
# 这类地址既不能喂给 hls.js（manifestParsingError），也不能当分片返回。
_RE_DIRECT_MEDIA = re.compile(r"\.(mp4|m4v|mov|mkv|webm|flv)(\?|$)", re.I)


def _is_direct_media(u: str) -> bool:
    return bool(_RE_DIRECT_MEDIA.search((u or "").split("#")[0]))


class Handler(BaseHTTPRequestHandler):
    server_version = "dramlyx-py/" + config.VERSION
    protocol_version = "HTTP/1.1"

    # ---- 基础输出 ----
    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None,
              length: int | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length if length is not None else len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
            except Exception:
                pass

    def _json(self, obj, code: int = 200, extra: dict | None = None) -> None:
        self._send(code, _json_bytes(obj), "application/json; charset=utf-8", extra)

    def _fail(self, msg: str, code: int = 400) -> None:
        self._json({"ok": False, "msg": msg}, code)

    def _redirect(self, url: str) -> None:
        """302：播放/封面都走跳转，站点那边永远只认我们这一个地址。"""
        self.send_response(302)
        self.send_header("Location", url)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    # ---- 参数 ----
    def _reset_req_state(self) -> None:
        """HTTP/1.1 keep-alive 下同一个 Handler 实例会被多条请求复用，
        实例级缓存（_params/_ch/_chExplicit）必须在每条请求开始时清掉。
        否则第 2 条请求会拿到第 1 条的参数（封面错乱、详情读错条目的根源）。"""
        for attr in ("_params", "_ch", "_chExplicit", "_me"):
            if hasattr(self, attr):
                delattr(self, attr)

    @property
    def params(self) -> dict:
        if not hasattr(self, "_params"):
            q = urllib.parse.urlparse(self.path).query
            self._params = {k: v[0] for k, v in urllib.parse.parse_qs(q, keep_blank_values=True).items()}
        return self._params

    def p(self, name: str) -> str:
        return str(self.params.get(name, "") or "")

    def _token_ok(self) -> bool:
        if not config.API_TOKEN:
            return True
        if self.headers.get("X-Api-Token") == config.API_TOKEN:
            return True
        if self.p("k") == config.API_TOKEN:
            return True
        cookie = self.headers.get("Cookie") or ""
        return ("dramlyx_key=" + config.API_TOKEN) in cookie

    def _sync_key_ok(self) -> bool:
        """短剧平台站点那把同步密钥，能不能当通行证用。

        站点那边是个网页，<video> 发不了自定义头，所以：
        - /api/site/* 用它换播放地址；
        - 换出来的地址指向 /api/hls、/api/cover，这两条也要认它，
          否则设了访问口令的机器上，站里的视频全都 401。
        """
        k = self.headers.get("X-Sync-Key") or self.p("key")
        return sites.check_key(k)

    # ---- 登录 / 会话 ----
    def _cookies(self) -> dict:
        raw = self.headers.get("Cookie") or ""
        out: dict = {}
        for part in raw.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    def _session_user(self) -> dict | None:
        """当前登录用户（每条请求只解一次 cookie）。没登录 / 会话过期都返回 None。"""
        if not hasattr(self, "_me"):
            self._me = users.auth(self._cookies().get(users.COOKIE, ""))
        return self._me

    def _need_login(self) -> None:
        self._json({"ok": False, "needLogin": True, "msg": "登录已过期，请重新登录"}, 401)

    def _need_admin(self) -> dict | None:
        me = self._session_user()
        if not me:
            self._need_login()
            return None
        if me.get("role") != "admin":
            self._json({"ok": False, "needAdmin": True, "msg": "只有管理员能管理用户"}, 403)
            return None
        return me

    def _client_ip(self) -> str:
        ip = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        return ip or self.client_address[0]

    def _login_page(self) -> None:
        """登录页：和首页同一套构建戳，改完刷新就能看到。"""
        if not config.LOGIN_HTML.exists():
            return self._fail("login.html 不存在: " + str(config.LOGIN_HTML), 500)
        data = config.LOGIN_HTML.read_bytes()
        try:
            mt = config.LOGIN_HTML.stat().st_mtime
            data = data.replace(b"__BUILD__", time.strftime("%m-%d %H:%M", time.localtime(mt)).encode())
        except OSError:
            data = data.replace(b"__BUILD__", b"unknown")
        self._send(200, data, "text/html; charset=utf-8",
                   {"Cache-Control": "no-store, must-revalidate", "Pragma": "no-cache"})

    def _base(self) -> str:
        """本机对外地址：优先环境变量，其次反代头，最后拿你访问用的 Host。"""
        if config.env_public_base():
            return config.env_public_base()
        host = self.headers.get("Host") or (str(config.HOST) + ":" + str(config.PORT))
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip() or "http"
        return proto + "://" + host

    # ---- 日志（安静点，别把控制台刷满）----
    def log_message(self, fmt: str, *args) -> None:
        pass

    # ================= 路由 =================
    def do_GET(self) -> None:
        self._reset_req_state()
        path = urllib.parse.urlparse(self.path).path
        try:
            if path == "/" or path == "/index.html":
                return self._index()
            if path in ("/login", "/login.html"):
                # 已经登录还去点登录页 → 直接回首页
                if self._session_user():
                    return self._redirect("/")
                return self._login_page()
            if path == "/favicon.ico":
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if not path.startswith("/api/"):
                return self._fail("not found: " + path, 404)
            # /api/site/* 是站点（短剧平台）来取的只读接口，走同步密钥而不是访问口令；
            # /api/hls、/api/cover 是它们换出来的播放/封面地址，同理要认那把密钥。
            if path.startswith("/api/site/"):
                if not self._sync_key_ok():
                    return self._fail("同步密钥不对（站点设置里的 key 要和启动接收端时的 --key 一致）", 401)
            elif path in ("/api/hls", "/api/cover") and self._sync_key_ok():
                pass
            elif path in _PUBLIC_GET:
                pass
            elif self._session_user():
                pass                       # 登录 cookie 就是通行证
            elif config.API_TOKEN and self._token_ok():
                pass                       # 脚本/自动化可以继续用 ?k= 或 X-Api-Token 直连
            elif not config.LOGIN_REQUIRED and not config.API_TOKEN:
                pass                       # 两道门都关着：维持原来的裸跑模式
            elif config.LOGIN_REQUIRED:
                return self._need_login()
            else:
                return self._fail("需要访问口令（?k= 或 X-Api-Token）", 401)
            self._route(path)
        except site.RateLimited as e:
            self._fail(str(e), 429)
        except site.TokenExpired as e:
            self._fail("TOKEN_EXPIRED::" + str(e), 401)
        except Exception as e:
            self._fail(f"server error: {type(e).__name__}: {e}", 500)

    def _index(self) -> None:
        # 登录门：没登录的人看到的是登录页，不是工具界面。
        # 这里直接返回登录页（而不是 302），刷新不会在地址栏留下跳转痕迹。
        if config.LOGIN_REQUIRED and not self._session_user():
            return self._login_page()
        if not config.INDEX_HTML.exists():
            return self._fail("index.html 不存在: " + str(config.INDEX_HTML), 500)
        data = config.INDEX_HTML.read_bytes()
        # 页脚打个构建戳：前端是单文件、内嵌全部 JS，改了以后如果用户那边还是老行为，
        # 一眼就能看出「页面没刷新」（戳是旧的），不用再猜是代码 bug 还是缓存
        try:
            mt = config.INDEX_HTML.stat().st_mtime
            data = data.replace(b"__BUILD__", time.strftime("%m-%d %H:%M", time.localtime(mt)).encode())
        except OSError:
            data = data.replace(b"__BUILD__", b"unknown")
        # 单页应用的 HTML 里内嵌了全部 JS/CSS：不声明缓存策略的话浏览器会继续用
        # 内存里的旧页面，改完前端「刷新了还是老行为」（2026-12-09 踩过：
        # 链接改成按渠道拼了，用户那边还点出 dramlyx 链接）
        extra = {"Cache-Control": "no-store, must-revalidate", "Pragma": "no-cache"}
        if self.p("k"):
            extra["Set-Cookie"] = f"dramlyx_key={config.API_TOKEN}; Path=/; HttpOnly; SameSite=Lax"
        self._send(200, data, "text/html; charset=utf-8", extra)

    def _route(self, path: str) -> None:
        fn = {
            "/api/ping": self.r_ping,
            "/api/net": self.r_net,
            "/api/channels": self.r_channels,
            # 登录与账号
            "/api/login-info": self.r_login_info,
            "/api/logout": self.r_logout,
            "/api/me": self.r_me,
            "/api/users": self.r_users,
            "/api/auth-get": self.r_auth_get,
            "/api/auth-set": self.r_auth_set,
            "/api/settings": self.r_settings,
            "/api/ls": self.r_ls,
            "/api/mkdir": self.r_mkdir,
            "/api/free": self.r_free,
            "/api/all": self.r_all,
            "/api/catalog": self.r_catalog,
            "/api/catalog-sync": self.r_catalog_sync,
            "/api/hot-sync": self.r_hot_sync,
            "/api/vip-list": self.r_vip_list,
            "/api/cover": self.r_cover,
            "/api/hls": self.r_hls,
            "/api/resolve": self.r_resolve,
            "/api/library": self.r_library,
            "/api/lib-restore": self.r_lib_restore,
            "/api/lib-item": self.r_lib_item,
            "/api/lib-extract": self.r_lib_extract,
            "/api/lib-extract-all": self.r_lib_extract_all,
            "/api/lib-extract-date": self.r_lib_extract_date,
            "/api/lib-stop": self.r_lib_stop,
            "/api/lib-status": self.r_lib_status,
            "/api/lib-del": self.r_lib_del,
            "/api/lib-lang": self.r_lib_lang,
            "/api/lib-download": self.r_lib_download,
            "/api/ep-play": self.r_ep_play,
            "/api/lib-play": self.r_lib_play,
            "/api/lib-local": self.r_lib_local,
            "/api/local-video": self.r_local_video,
            "/api/download": self.r_download,
            "/api/retry": self.r_retry,
            "/api/status": self.r_status,
            "/api/stop": self.r_stop,
            "/api/history": self.r_history,
            "/api/history-clear": self.r_history_clear,
            "/api/open": self.r_open,
            "/api/servers": self.r_servers,
            "/api/server-save": self.r_server_save,
            "/api/server-del": self.r_server_del,
            "/api/server-test": self.r_server_test,
            "/api/upload-status": self.r_upload_status,
            "/api/upload-stop": self.r_upload_stop,
            "/api/remote-status": self.r_remote_status,
            "/api/remote-stop": self.r_remote_stop,
            # 短剧平台（同步到网站）
            "/api/sites": self.r_sites,
            "/api/site-save": self.r_site_save,
            "/api/site-del": self.r_site_del,
            "/api/site-test": self.r_site_test,
            "/api/site-push": self.r_site_push,
            "/api/site-push-all": self.r_site_push_all,
            "/api/site-push-status": self.r_site_push_status,
            "/api/site-push-stop": self.r_site_push_stop,
            "/api/site-report": self.r_site_report,
            # 自动化任务（服务端自带调度器，不依赖外部工具）
            "/api/tasks": self.r_tasks,
            "/api/task-save": self.r_task_save,
            "/api/task-del": self.r_task_del,
            "/api/task-run": self.r_task_run,
            "/api/task-stop": self.r_task_stop,
            "/api/task-logs": self.r_task_logs,
            # 站点侧来取的只读接口（同步密钥鉴权，见 do_GET）
            "/api/site/ping": self.r_api_site_ping,
            "/api/site/dramas": self.r_api_site_dramas,
            "/api/site/drama": self.r_api_site_drama,
            "/api/site/play": self.r_api_site_play,
            "/api/site/cover": self.r_api_site_cover,
        }.get(path)
        if not fn:
            return self._fail("not found: " + path, 404)
        fn()

    # ---------------- 登录 / 用户 ----------------
    def _bool(self, name: str) -> bool:
        v = self.p(name)
        return str(v).strip().lower() in ("1", "true", "yes", "on")

    def _read_body(self) -> dict:
        """读请求体：JSON 优先，退化成表单。超过 1MB 直接当空，避免被塞爆内存。"""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > 1_000_000:
            return {}
        try:
            raw = self.rfile.read(n)
        except Exception:
            return {}
        ct = (self.headers.get("Content-Type") or "").lower()
        if "json" in ct:
            try:
                d = json.loads(raw.decode("utf-8"))
                return d if isinstance(d, dict) else {}
            except Exception:
                return {}
        try:
            q = urllib.parse.parse_qs(raw.decode("utf-8"), keep_blank_values=True)
            return {k: v[0] for k, v in q.items()}
        except Exception:
            return {}

    def do_POST(self) -> None:
        """登录 / 改账号走 POST：口令放请求体，不进地址栏、也不进反代日志。"""
        self._reset_req_state()
        path = urllib.parse.urlparse(self.path).path
        _ = self.params                       # 先把 query 参数建好，再把 body 合进去
        try:
            for k, v in self._read_body().items():
                if isinstance(v, bool):
                    v = "1" if v else "0"
                elif v is None:
                    v = ""
                elif not isinstance(v, (int, float)):
                    v = str(v)
                self._params[str(k)] = v
            if not path.startswith("/api/"):
                return self._fail("not found: " + path, 404)
            if path in _PUBLIC_POST:
                pass
            elif self._session_user():
                pass
            elif config.API_TOKEN and self._token_ok():
                pass
            elif not config.LOGIN_REQUIRED and not config.API_TOKEN:
                pass
            elif config.LOGIN_REQUIRED:
                return self._need_login()
            else:
                return self._fail("需要访问口令（?k= 或 X-Api-Token）", 401)
            fn = {
                "/api/login": self.r_login,
                "/api/logout": self.r_logout,
                "/api/users/create": self.r_user_create,
                "/api/users/update": self.r_user_update,
                "/api/users/delete": self.r_user_delete,
            }.get(path)
            if not fn:
                return self._fail("not found: " + path, 404)
            fn()
        except users.AuthError as e:
            self._fail(str(e))
        except site.RateLimited as e:
            self._fail(str(e), 429)
        except Exception as e:
            self._fail(f"server error: {type(e).__name__}: {e}", 500)

    def r_login_info(self) -> None:
        self._json(users.hint())

    def r_login(self) -> None:
        u = self.p("u") or self.p("username")
        pw = self.p("p") or self.p("password")
        remember = self._bool("remember")
        days = config.SESSION_DAYS if remember else 1
        try:
            r = users.login(u, pw, self._client_ip(), days)
        except users.AuthError as e:
            time.sleep(0.35)                  # 失败也拖一下：脚本猜口令会明显变慢
            return self._json({"ok": False, "msg": str(e)}, 401)
        cookie = (f"{users.COOKIE}={r['token']}; Path=/; HttpOnly; SameSite=Lax; "
                  f"Max-Age={int(days) * 86400}")
        self._json({"ok": True, "user": r["user"], "redirect": "/"}, extra={"Set-Cookie": cookie})

    def r_logout(self) -> None:
        extra = {"Set-Cookie": f"{users.COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"}
        if self.p("json"):
            return self._json({"ok": True}, extra=extra)
        self.send_response(302)
        self.send_header("Location", "/login")
        self.send_header("Content-Length", "0")
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()

    def r_me(self) -> None:
        me = self._session_user()
        if not me:
            # 登录门关着（LOGIN=0）时前端照样要能跑：回 user:null，别丢 401 让页面往登录页跳
            if not config.LOGIN_REQUIRED:
                return self._json({"ok": True, "user": None, "login": False,
                                   "roles": [{"id": k, "name": v} for k, v in users.ROLES.items()]})
            return self._need_login()
        self._json({"ok": True, "user": me, "login": True,
                    "roles": [{"id": k, "name": v} for k, v in users.ROLES.items()]})

    def r_users(self) -> None:
        me = self._need_admin()
        if not me:
            return
        self._json({"ok": True, "me": me, "users": users.list_users(),
                    "roles": [{"id": k, "name": v} for k, v in users.ROLES.items()]})

    def r_user_create(self) -> None:
        me = self._need_admin()
        if not me:
            return
        u = users.create(self.p("username"), self.p("password"), self.p("name"),
                         self.p("role"), me.get("username") or me.get("id"))
        self._json({"ok": True, "user": u, "msg": "已创建 " + u["username"]})

    def r_user_update(self) -> None:
        me = self._need_admin()
        if not me:
            return
        uid = self.p("id")
        fields: dict = {}
        for k in ("username", "name", "role", "password"):
            if k in self.params:
                fields[k] = self.p(k)
        if "disabled" in self.params:
            fields["disabled"] = self._bool("disabled")
        u = users.update(uid, fields, me.get("username") or me.get("id"))
        self._json({"ok": True, "user": u, "msg": "已保存"})

    def r_user_delete(self) -> None:
        me = self._need_admin()
        if not me:
            return
        users.remove(self.p("id"), me.get("id"))
        self._json({"ok": True, "msg": "已删除"})

    # ---------------- 基础 ----------------
    def r_ping(self) -> None:
        self._json({"ok": True, "port": config.PORT, "version": config.VERSION,
                    "serverMode": config.SERVER_MODE})

    def r_net(self) -> None:
        """部署体检（只读，`/api/` 白名单里不需要渠道）。

        GET /api/net            当前出站配置 + 运行环境，不发外部请求
        GET /api/net?probe=1    再现场探一遍三条上游站点 + 一个 CDN（每条最多 8 秒）

        用途：换机器 / 换网络后先打这个，一眼看出「是没配代理」还是「站点挂了」。
        注意 `probe` 会真的发请求，别当探活用；探活请用 `/api/ping`。
        """
        import platform as _platform
        import shutil as _shutil

        ff = config.find_ffmpeg()
        runtime = {
            "python": sys.version.split()[0],
            "impl": _platform.python_implementation(),
            "platform": _platform.platform(),
            "machine": _platform.machine(),
            "hostname": socket.gethostname(),
            "pid": os.getpid(),
            "uptimeSec": int(time.time() - _STARTED),
            "ffmpeg": ff,
            "ffmpegOk": bool(os.path.exists(ff) or _shutil.which(ff)),
            "out": str(config.out_root()) if config.is_configured() else "",
            "outConfigured": config.is_configured(),
            "data": str(config.DATA_DIR),
            "bind": f"{config.HOST}:{config.PORT}",
            "serverMode": config.SERVER_MODE,
        }
        out: dict = {"ok": True, "net": net.info(), "runtime": runtime}

        if self.p("probe") in ("1", "true", "yes"):
            targets: list[tuple[str, str]] = []
            for c in channels.all_channels():
                if getattr(c, "probe_url", ""):
                    targets.append((c.id, c.probe_url))
            # CDN 单独测一条：很多机器「站点能开、视频拉不动」是 CDN 被 QoS
            targets.append(("cdn", "https://v-img.crazymaplestudios.com/"))
            out["probe"] = [dict(net.probe(u, timeout=8.0), channel=cid)
                            for cid, u in targets]
            bad = [p for p in out["probe"] if not p.get("ok")]
            out["verdict"] = ("全部可达" if not bad else
                              "不可达：" + "、".join(p["channel"] for p in bad))
        self._json(out)

    def ch(self):
        """当前请求的渠道：?ch=<id>，缺省回落默认渠道。"""
        if not hasattr(self, "_ch"):
            cid = self.p("ch").strip()
            self._ch = channels.get(cid)
            self._chExplicit = bool(cid) and channels.exists(cid)
        return self._ch

    def r_channels(self) -> None:
        """渠道清单 + 每个渠道在库里的条目数，侧栏用。"""
        try:
            items = store.read_lib_items()
        except Exception:
            items = []
        counts: dict[str, int] = {}
        for x in items:
            counts[store.item_channel(x)] = counts.get(store.item_channel(x), 0) + 1
        out = []
        for c in channels.all_channels():
            info = c.info()
            info["libCount"] = counts.get(c.id, 0)
            out.append(info)
        self._json({"ok": True, "default": channels.DEFAULT, "items": out})

    def r_auth_get(self) -> None:
        c = auth.CREDS
        self._json({"ok": True, "hasToken": bool(c.token), "tokenMasked": c.masked_token(),
                    "exp": c.token_exp(), "email": c.email, "hasPassword": bool(c.password),
                    "hasCookie": bool(c.cookie), "cookieLen": len(c.cookie)})

    def r_auth_set(self) -> None:
        tok = self.p("token").strip()
        em = self.p("email").strip()
        pw = self.p("password")
        ck = self.p("cookie")
        c = auth.CREDS
        if tok:
            if tok.lower().startswith("bearer "):
                tok = tok[7:].strip()
            if not re.match(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$", tok):
                return self._fail("令牌格式不对：应是 eyJhbGci... 开头的三段式 JWT（可连 Bearer 前缀一起粘贴）")
            if not c.save_field("token", tok):
                return self._fail("令牌写入 auth.json 失败")
        if em:
            c.save_field("email", em)
        if pw:
            c.save_field("password", "" if pw == "-CLEAR-" else pw)
        if ck not in (None, ""):
            if ck.strip() == "-CLEAR-":
                c.save_field("cookie", "")
            else:
                v = ck.strip().strip('"').strip("'")
                v = re.sub(r"[\r\n]+", " ", v)
                if "=" not in v:
                    v = "dl_sess=" + v
                c.save_field("cookie", v)
        c.reload()
        self._json({"ok": True, "saved": True})

    def r_settings(self) -> None:
        raw = self.p("outRoot")
        if raw.strip():
            r = store.apply_dir(raw)
            if r == -1:
                return self._fail("目录无效，需要已存在的绝对路径（如 D:\\短剧 或 /data/dramas）")
            return self._json({"ok": True, "outRoot": str(config.out_root()),
                               "default": config.DEFAULT_OUT, "configured": True})
        # 没设置过就返回空串：首次必须由用户自己点「浏览…」选，不替他编一个默认路径
        # （服务器上用 DRAMLYX_OUT 显式指定过的，算已配置，界面会直接显示它）
        self._json({"ok": True, "outRoot": config.effective_out(),
                    "default": config.DEFAULT_OUT, "configured": config.is_configured(),
                    "fromEnv": bool(config.env_out()) and not config.stored_out()})

    def _fs_allowed(self, p: Path) -> bool:
        """设了 FS_ROOTS 时，只允许在这些根目录里浏览/新建（防止远程翻遍文件系统）。"""
        roots = config.FS_ROOTS
        if not roots:
            return True
        try:
            rp = p.resolve()
        except Exception:
            return False
        for r in roots:
            try:
                base = Path(r).expanduser().resolve()
            except Exception:
                continue
            if rp == base or base in rp.parents:
                return True
        return False

    def r_ls(self) -> None:
        # 服务器模式默认关掉浏览（公网上被人拿它翻文件系统不好），内网要用就设 FS_BROWSE=1
        if not config.FS_BROWSE:
            return self._fail("服务器已关闭目录浏览；需要远程选目录请在服务器上设 FS_BROWSE=1 后重启", 501)
        raw = self.p("dir")
        if not raw.strip():
            # 配了 FS_ROOTS 就以它们为起点，不暴露整台机器的盘符
            if config.FS_ROOTS:
                roots = [{"name": str(Path(r).expanduser()), "label": "", "path": str(Path(r).expanduser())}
                         for r in config.FS_ROOTS]
                return self._json({"ok": True, "path": "", "parent": "", "dirs": [], "drives": roots})
            drives = []
            if os.name == "nt":
                # 用 GetLogicalDrives 一次拿位图，别对每个盘符做 Path.exists()：
                # 机器上只要挂过一个掉线的网络盘/光驱，逐个探测会卡好几秒，
                # 表现就是「点浏览转半天」。
                letters = []
                try:
                    import ctypes
                    mask = ctypes.windll.kernel32.GetLogicalDrives()
                    letters = [ch for i, ch in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ") if mask >> i & 1]
                except Exception:
                    letters = [ch for ch in "CDEFGHIJKLMNOPQRSTUVWXYZAB" if Path(ch + ":\\").exists()]
                for ch in letters:
                    drives.append({"name": ch + ":", "label": "", "path": ch + ":\\"})
            else:
                drives.append({"name": "/", "label": "", "path": "/"})
            return self._json({"ok": True, "path": "", "parent": "", "dirs": [], "drives": drives})
        p = Path(raw.strip().strip('"')).expanduser()
        if not p.is_dir():
            return self._fail(f"目录不存在或无法访问: {raw}")
        if not self._fs_allowed(p):
            return self._fail(f"只允许在 {', '.join(config.FS_ROOTS)} 里选择目录", 403)
        dirs = []
        try:
            # os.scandir 直接拿类型，不用每个条目再 stat 一次；
            # 大目录（几百个子文件夹）上比 iterdir + is_dir 快一个量级
            with os.scandir(str(p)) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            dirs.append({"name": e.name, "path": str(p / e.name)})
                    except OSError:
                        continue
        except Exception as e:
            return self._fail(f"读取目录失败: {e}")
        dirs.sort(key=lambda x: x["name"].lower())
        dirs = dirs[:400]
        parent = str(p.parent) if p.parent != p else ""
        # 到根目录了就别给「上一级」，否则会跳出 FS_ROOTS 白名单
        if parent and not self._fs_allowed(Path(parent)):
            parent = ""
        self._json({"ok": True, "path": str(p), "parent": parent, "dirs": dirs, "total": len(dirs)})

    def r_mkdir(self) -> None:
        """在指定目录下新建文件夹（服务器上第一次用，往往还没有目标文件夹可点）。"""
        if not config.FS_BROWSE:
            return self._fail("服务器已关闭目录浏览", 501)
        parent = self.p("dir").strip().strip('"')
        name = self.p("name").strip()
        if not parent or not name:
            return self._fail("缺少 dir / name")
        if "/" in name or "\\" in name or name in (".", ".."):
            return self._fail("文件夹名不能带路径分隔符")
        p = Path(parent).expanduser()
        if not p.is_dir():
            return self._fail("父目录不存在")
        if not self._fs_allowed(p):
            return self._fail("不允许在这个位置新建目录", 403)
        t = p / name
        try:
            t.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            return self._fail(f"新建失败: {e}")
        self._json({"ok": True, "path": str(t)})

    # ---------------- 目录类 ----------------
    def _downloaded_flags(self) -> list[str]:
        return [n for n in store.local_dirs().keys()]

    def r_free(self) -> None:
        ch = self.ch()
        pool = ch.list_free()
        rotate = int(pool.get("rotate") or 60)
        day = str(pool.get("day") or "")
        next_at = _parse_time(pool.get("next_at") or "")
        now = datetime.now(timezone.utc)
        start_local = ""
        next_dt = None
        if next_at:
            next_dt = next_at
            g = 0
            while next_dt <= now and g < 100000:
                next_dt += timedelta(minutes=rotate)
                g += 1
            d0 = _parse_time(day)
            if d0:
                start_local = _local_hm(d0)
        elif day:
            d0 = _parse_time(day)
            if d0:
                next_dt = d0 + timedelta(minutes=rotate)
                g = 0
                while next_dt <= now and g < 100000:
                    next_dt += timedelta(minutes=rotate)
                    g += 1
                start_local = _local_hm(d0)

        dirs = self._downloaded_flags()
        items = []
        for d in (pool.get("items") or []):
            t = str(d.get("title") or "")
            slug = str(d.get("slug") or "")
            items.append({
                "id": str(d.get("id") or ""), "slug": slug, "title": t,
                "cover": str(d.get("cover") or ""), "epCount": int(d.get("epCount") or 0),
                "freeCount": int(d.get("freeCount") or 0), "payMode": str(d.get("payMode") or ""),
                "vip": bool(d.get("vip")),
                "url": str(d.get("url") or "") or ch.drama_url(slug),
                "downloaded": any(n.endswith(t) for n in dirs) if t else False,
            })
        ends_at = int(next_dt.timestamp() * 1000) if next_dt else 0
        now_ms = int(time.time() * 1000)
        self._json({
            "ok": True, "channel": ch.id, "channelName": ch.name,
            "source": pool.get("source") or "ssr", "count": len(items),
            "rotate": rotate, "windowStart": start_local,
            "windowEnd": _local_hm(next_dt) if next_dt else "",
            "endsAt": ends_at, "now": now_ms,
            "stale": bool(ends_at and ends_at - now_ms <= 0), "items": items,
        })

    def r_all(self) -> None:
        sort = self.p("sort")
        if sort not in ("all", "latest", "hot"):
            sort = "all"
        offset = int(self.p("offset")) if self.p("offset").isdigit() else 0
        limit = int(self.p("limit")) if self.p("limit").isdigit() else 48
        limit = max(1, min(96, limit))
        q = self.p("q").strip()
        ch = self.ch()
        # 默认优先用全量快照：一次抓完、全局去过重、分页走本地（毫秒级）。
        # ?src=live 强制打上游，用于快照还没抓过或想确认最新时。
        pj = None
        if self.p("src") != "live":
            pj = catalog.query(ch.id, sort, offset, limit, q)
        from_snap = pj is not None
        if pj is None:
            # 上游只认 latest / hot 两种口径，all（原始顺序）落到上游时用 latest 代替
            pj = ch.list_dramas("latest" if sort == "all" else sort, offset, limit, q)
        dirs = self._downloaded_flags()
        dk = getattr(ch, "date_kind", "publish")
        # 本次「抓新热」新抓到的剧：前端给它们打 NEW 标。
        # 记录只保留最近一批，所以下次抓新热后上一批的 NEW 自动消失。
        fresh = {str(x) for x in ((hotsync.status(ch.id).get("freshSlugs")) or [])}
        items = []
        for d in (pj.get("items") or []):
            t = str(d.get("title") or "")
            slug = str(d.get("slug") or "")
            did = str(d.get("id") or "")
            created = _parse_time(d.get("createdAt") or d.get("created_at") or "")
            items.append({
                "id": did, "slug": slug, "title": t,
                "cover": str(d.get("cover") or ""), "epCount": int(d.get("epCount") or 0),
                "freeCount": int(d.get("freeCount") or 0), "payMode": str(d.get("payMode") or ""),
                "vip": bool(d.get("vip")), "heat": int(d.get("heat") or 0),
                "createdAt": int(d.get("createdAt") or 0)
                             or (int(created.timestamp() * 1000) if created else 0),
                "dateKind": dk,
                # 站点已下架（抓全量时发现上一份快照有、这次站点没有）：灰标 + 置灰封面
                "gone": bool(d.get("goneAt")), "goneAt": int(d.get("goneAt") or 0),
                "hotNew": bool(fresh) and (slug in fresh or did in fresh),
                # 详情页链接必须按「本条所属渠道」拼，前端拿它填解析框。
                # 老快照里没有 url，用渠道模板兜底。
                "url": str(d.get("url") or "") or ch.drama_url(slug),
                "downloaded": any(n.endswith(t) for n in dirs) if t else False,
                "variants": len(d.get("variants") or []),
            })
        self._json({
            "ok": True, "channel": ch.id, "channelName": ch.name,
            "sort": sort, "q": q, "offset": offset, "limit": limit,
            "total": int(pj.get("total") or 0), "hasMore": bool(pj.get("has_more")),
            "totalUnknown": bool(pj.get("total_unknown")),
            "fromSnapshot": from_snap, "snapshot": pj.get("snapshot") or {},
            # 整库有没有热度（不是这一页）：前端据此决定要不要提示「该渠道无热度数据」
            "hasHeat": bool(pj.get("hasHeat")),
            "count": len(items), "now": int(time.time() * 1000), "items": items,
        })

    def r_catalog(self) -> None:
        """各渠道目录快照概况 + 当前抓取进度 + 抓新热的执行状态（前端据此点红/绿灯）。"""
        hot = hotsync.status_all()
        rows = catalog.summary()
        for c in rows:
            c["hot"] = hot.get(c.get("channel")) or {}
        self._json({"ok": True, "channels": rows})

    def r_catalog_sync(self) -> None:
        """启动一次全量抓取（后台线程，前端轮询 /api/catalog 看进度）。"""
        ch = self.ch()
        try:
            r = catalog.sync(ch.id)
        except RuntimeError as e:
            return self._fail(str(e))
        self._json({"ok": True, "channel": ch.id, **r})

    def r_hot_sync(self) -> None:
        """启动一次「抓新热」：只抓热门/新上架的一批，不跑全量、不下片。

        **只读分支 `?status=1`**：只回状态，绝不启动。这个路径 GET 即启动，
        浏览器地址栏一敲、探活脚本一打就会真去抓站（已踩过两次），查状态请带这个参数，
        或者走 `/api/catalog`（它顺带返回三渠道的 hot 状态）。
        """
        ch = self.ch()
        if self.p("status") in ("1", "true", "yes"):
            return self._json({"ok": True, "channel": ch.id,
                               **hotsync.status(ch.id)})
        # Narto 站点 Hot / New 各有 7 页共 300 部，默认给 8 页让采集脚本
        # 靠「不足 24 部就停」自己收尾（以前默认 2 页，漏掉了后面 2/3）
        pages = int(self.p("pages")) if self.p("pages").isdigit() else 8
        try:
            r = hotsync.start(ch.id, pages=max(1, min(20, pages)))
        except RuntimeError as e:
            return self._fail(str(e))
        self._json({"ok": True, "channel": ch.id, **r})

    def r_vip_list(self) -> None:
        ch = self.ch()
        if ch.id != "dramlyx":
            # 「VIP」是 dramlyx 的付费概念，别的渠道没有
            return self._json({"ok": True, "done": True, "progress": 100,
                               "count": 0, "items": [], "unsupported": True})
        force = self.p("force") == "1"
        with _vip_lock:
            if not force:
                cached = self._vip_cache_read()
                if cached is not None:
                    return self._json({"ok": True, "done": True, "progress": 100,
                                       "count": len(cached), "items": cached})
                if _vip["done"]:
                    return self._json({"ok": True, "done": True, "progress": 100,
                                       "count": len(_vip["items"]), "items": _vip["items"]})
            if force or _vip["started"] == 0:
                _vip.update({"page": 0, "total": 89, "items": [], "done": False, "started": time.time()})
            batch = 0
            while _vip["page"] < _vip["total"] and batch < 8:
                off = _vip["page"] * 100
                try:
                    pj = ch.list_dramas("latest", off, 100, "")
                    for d in (pj.get("items") or []):
                        if d.get("vip") or d.get("vip_only"):
                            _vip["items"].append(self._map_vip(d, ch))
                    if not pj.get("has_more"):
                        _vip["total"] = _vip["page"] + 1
                except Exception:
                    pass
                _vip["page"] += 1
                batch += 1
                if _vip["page"] < _vip["total"]:
                    time.sleep(0.55)
            done = _vip["page"] >= _vip["total"]
            if done:
                _vip["done"] = True
                self._vip_cache_write(_vip["items"])
                return self._json({"ok": True, "done": True, "progress": 100,
                                   "count": len(_vip["items"]), "items": _vip["items"]})
            prog = int(100 * _vip["page"] / max(1, _vip["total"]))
            self._json({"ok": True, "done": False, "progress": prog, "page": _vip["page"],
                        "totalPages": _vip["total"], "count": len(_vip["items"])})

    @staticmethod
    def _map_vip(d: dict, ch=None) -> dict:
        ch = ch or channels.get("dramlyx")
        created = _parse_time(d.get("created_at") or "")
        return {"id": str(d.get("id") or ""), "slug": str(d.get("slug") or ""),
                "title": str(d.get("title") or ""), "cover": str(d.get("cover") or ""),
                "epCount": int(d.get("epCount") or 0),
                "createdAt": int(d.get("createdAt") or 0)
                             or (int(created.timestamp() * 1000) if created else 0),
                "heat": int(d.get("heat") or 0)}

    def _vip_cache_read(self) -> list | None:
        try:
            obj = json.loads(VIP_CACHE.read_text(encoding="utf-8"))
            if time.time() * 1000 - float(obj.get("cachedAt") or 0) > 1800000:
                return None
            return obj.get("items") or []
        except Exception:
            return None

    def _vip_cache_write(self, items: list) -> None:
        try:
            VIP_CACHE.parent.mkdir(parents=True, exist_ok=True)
            VIP_CACHE.write_text(json.dumps({"cachedAt": int(time.time() * 1000),
                                             "count": len(items), "items": items},
                                            ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    # ---------------- 媒体代理 ----------------
    def _ch_for_media(self, u: str, *, cover: bool = False):
        """媒体/封面地址该由哪个渠道转发：先按 ?ch=，不匹配就按域名认领。

        档案详情可以切到「另一个渠道」的 tab，但侧栏全局渠道并不跟着变，
        前端因此可能带着另一渠道的 ch 来请求本机代理。直接拿 ?ch= 校验域名，
        会把本来合法的地址判成 bad url（表现为播放黑屏 / 封面裂图）。

        cover=True 时额外认封面白名单：narto 的目录封面外链到一堆上游图床，
        它们不在 media_hosts 里（也不该进，会拿到拉流权限），只在取封面时放行。
        """
        ch = self.ch()
        if u.startswith("https://") and (ch.owns(u) or (cover and ch.covers(u))):
            return ch
        if u.startswith("https://"):
            for c in channels.all_channels():
                if c.owns(u) or (cover and c.covers(u)):
                    return c
        return ch

    def r_cover(self) -> None:
        global _cover_writes
        cid = self.p("id")
        u = self.p("u")
        ch = self._ch_for_media(u, cover=True)
        COVER_DIR.mkdir(parents=True, exist_ok=True)
        cache = COVER_DIR / (re.sub(r"[^0-9a-zA-Z_-]", "", ch.id + "_" + cid) + ".img") if cid else None
        if cache and cache.exists():
            return self._send(200, cache.read_bytes(), "image/jpeg", {"Cache-Control": "max-age=604800"})
        if not (u.startswith("https://") and (ch.owns(u) or ch.covers(u))):
            return self._fail("bad cover url", 400)
        try:
            data = ch.get_bytes(u, accept="image/avif,image/webp,image/*,*/*;q=0.8")
        except Exception as e:
            return self._fail(f"封面读取失败: {e}", 502)
        if cache:
            try:
                cache.write_bytes(data)
                _cover_writes += 1
                if _cover_writes % 40 == 0:
                    self._trim_covers(1200, 900)
            except Exception:
                pass
        self._send(200, data, "image/jpeg", {"Cache-Control": "max-age=604800"})

    @staticmethod
    def _trim_covers(max_n: int, keep: int) -> None:
        try:
            files = sorted(COVER_DIR.glob("*.img"), key=lambda p: p.stat().st_mtime)
            if len(files) <= max_n:
                return
            for p in files[: len(files) - keep]:
                p.unlink(missing_ok=True)
        except Exception:
            pass

    def r_hls(self) -> None:
        u = self.p("u")
        ch = self._ch_for_media(u)
        if not (u.startswith("https://") and ch.owns(u)):
            return self._fail("bad media url", 400)
        # 整文件媒体（narto 有一部分剧只给 direct_play_url 的 .mp4）：
        # 必须按 Range 代理，否则 <video> 拿不到段、拖不动进度；hls.js 更是直接
        # manifestParsingError（它只认 m3u8 文本）
        if _is_direct_media(u):
            return self._proxy_media_file(u, ch)
        try:
            data = ch.get_bytes(u)
        except Exception as e:
            return self._fail(f"媒体读取失败: {e}", 502)
        q = "&ch=" + urllib.parse.quote(ch.id)
        head = data[:200]
        if b"#EXTM3U" in head:
            txt = data.decode("utf-8", "replace")
            lines = []
            for line in txt.splitlines():
                s = line.strip()
                if not s:
                    lines.append("")
                    continue
                if s.startswith("#"):
                    # 改写 KEY/MAP 的 URI 属性到本地代理
                    def repl(m):
                        absu = urllib.parse.urljoin(u, m.group(1))
                        return 'URI="/api/hls?u=' + urllib.parse.quote(absu, safe="") + q + '"'
                    lines.append(re.sub(r'URI="([^"]+)"', repl, line.rstrip("\r")))
                else:
                    absu = urllib.parse.urljoin(u, s)
                    lines.append("/api/hls?u=" + urllib.parse.quote(absu, safe="") + q)
            body = "\n".join(lines).encode()
            return self._send(200, body, "application/vnd.apple.mpegurl", {"Cache-Control": "no-store"})
        ctype = "video/mp2t"
        if re.search(r"\.m4s(\?|$)", u):
            ctype = "video/iso.segment"
        elif re.search(r"\.(key|bin)(\?|$)", u):
            ctype = "application/octet-stream"
        elif re.search(r"\.(mp4|m4v|mov)(\?|$)", u):
            # narto 有一部分剧只给整文件直链，预览走的就是这条；给成 video/mp2t
            # 浏览器会当成 TS 流，<video> 直接不出画
            ctype = "video/mp4"
        self._send(200, data, ctype, {"Cache-Control": "max-age=1800"})

    def _proxy_media_file(self, u: str, ch) -> None:
        """整文件媒体的代理：转发 Range，回 206 + Content-Range。

        不这么做的话 `<video>` 拿到的响应既没有 Accept-Ranges 也没有 206，
        拖动进度条会从头再拉一遍；而把它交给 hls.js 会直接 manifestParsingError。
        """
        rng = self.headers.get("Range") or ""
        m = re.match(r"bytes=(\d*)-(\d*)", rng)
        start, end, partial = 0, None, False
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
            if m.group(2):
                end = int(m.group(2))
            partial = True
        try:
            body, total = ch.media_range(u, start, end)
        except Exception as e:
            return self._fail(f"媒体读取失败: {e}", 502)
        ctype = "video/webm" if re.search(r"\.webm(\?|$)", u, re.I) else "video/mp4"
        if total <= 0:
            # 上游没给总长度：整段回，浏览器按不可拖动处理，但至少能播
            return self._send(200, body, ctype,
                              {"Accept-Ranges": "bytes", "Cache-Control": "no-store"})
        if start >= total:
            return self._fail("range 超出文件长度", 416)
        last = total - 1 if end is None else min(end, total - 1)
        extra = {"Accept-Ranges": "bytes", "Cache-Control": "no-store"}
        code = 200
        if partial or end is not None:
            code = 206
            extra["Content-Range"] = f"bytes {start}-{last}/{total}"
        self._send(code, body, ctype, extra)

    # ---------------- 解析 / 资源库 ----------------
    def r_resolve(self) -> None:
        url = self.p("url")
        if not url.strip():
            return self._fail("missing url")
        if store.apply_dir(self.p("dir")) == -1:
            return self._fail("保存目录无效：需要已存在的绝对路径")
        ch = self.ch()
        key = ch.parse_key(url)
        if not key:
            # 扫描页是跨渠道的：当前渠道认不出这个链接，就让能认出的渠道接
            dch, dkey = channels.detect(url)
            if dch:
                ch, key = dch, dkey
        if not key:
            # 兜底：域名和 slug 对不上时（最典型的就是把 narto 的 slug 拼到了主站域名下
            # ——旧版页面写死链接那会儿的产物），把最后一段路径当裸标识逐个渠道试，
            # 真能解析出剧的才认领，全都不行才报错。
            seg = (url.split("?")[0].split("#")[0].rstrip("/").rsplit("/", 1)[-1] or "").strip()
            for c in channels.all_channels():
                k2 = c.parse_key(seg)
                if not k2:
                    continue
                try:
                    if c.resolve(k2).get("id"):
                        ch, key = c, k2
                        break
                except Exception:
                    continue
        if not key:
            return self._fail("无法从链接识别剧集标识（已试过所有渠道），请检查链接格式")
        try:
            d = ch.resolve(key)
            if not d.get("id"):
                gone.mark(ch.id, key)
                return self._fail(f"剧集不存在: {key}")
            raw = ch.episodes(str(d["id"]))
        except site.RateLimited:
            raise
        except Exception as e:
            # 只有「明确 404 / 上游说没有这部剧」才记成站点下架；
            # 限流 429、401、超时、连接重置都是临时故障，记了会冤枉好剧
            if gone.looks_gone(e):
                gone.mark(ch.id, key)
            return self._fail(f"解析失败: {e}")
        # 能解析出来 = 站点还认这部剧，把之前可能记下的失效销掉（重新上架也能自愈）
        gone.clear(ch.id, key, str(d.get("slug") or ""))
        eps, free_cnt, lock_cnt = [], 0, 0
        for e in raw:
            lk = e.get("locked") is True
            lock_cnt += 1 if lk else 0
            free_cnt += 0 if lk else 1
            if len(eps) < 400:
                eps.append({"seq": int(e.get("seq") or 0), "dur": int(e.get("dur") or 0),
                            "locked": lk, "id": str(e.get("id") or "")})
        title = d.get("title") or key
        self._json({
            "ok": True, "key": key, "id": str(d["id"]), "title": title,
            "channel": ch.id, "channelName": ch.name,
            "cover": str(d.get("cover") or ""), "epCount": int(d.get("epCount") or 0),
            "freeCount": free_cnt, "lockCount": lock_cnt, "payMode": str(d.get("payMode") or ""),
            "synopsis": str(d.get("synopsis") or ""),
            "tags": [t for t in (d.get("tags") or []) if t],
            "categories": [c for c in (d.get("categories") or []) if c],
            # 语种：上游有就用上游（YourChannel 给了 英文/西班牙语/繁体中文…），
            # 没有就按渠道默认（dramlyx/narto 站点根本没有语言字段）
            "lang": str(d.get("lang") or getattr(ch, "default_lang", "EN") or ""),
            "folder": str(store.folder_for(title, channel=ch.id)), "episodes": eps,
        })

    def r_library(self) -> None:
        """按剧名归并的档案列表。每张卡片带 channels[]，前端据此显示渠道数与切换。"""
        raw = store.read_lib_items()
        groups = library_group.build_groups(raw)
        # 档案是跨渠道总览：所有渠道归档的剧都在这里，同名剧合成一张卡片显示渠道数。
        # 因此默认不吃 ?ch=（前端会给每个 /api/ 请求自动带 ch，不能让它把档案切窄）；
        # 需要只看某个渠道时用 ?only=<id>。
        only = self.p("only")
        if only and channels.exists(only):
            narrowed = []
            for g in groups:
                keep = [c for c in g["channels"] if c["channel"] == only]
                if keep:
                    narrowed.append({**g, "channels": keep, "channelCount": len(keep),
                                     "freeCount": sum(c["freeCount"] for c in keep),
                                     "localCount": sum(c["localCount"] for c in keep),
                                     "cover": keep[0]["cover"] or g["cover"]})
            groups = narrowed
        self._json({"ok": True, "count": len(groups), "items": groups,
                    "hasBak": config.LIB_BAK.exists(),
                    "channels": channels.all_info()})

    def r_lib_restore(self) -> None:
        if not config.LIB_BAK.exists():
            return self._fail("没有备份可恢复")
        try:
            obj = json.loads(config.LIB_BAK.read_text(encoding="utf-8-sig") or "{}")
            items = [x for x in (obj.get("items") or []) if isinstance(x, dict)]
            clean = [x for x in items if sum(1 for e in (x.get("episodes") or []) if e.get("hls")) > 0]
            if not items:
                return self._fail("备份是空的，未恢复")
            if not clean:
                return self._fail("备份里没有可用条目，未恢复")
            store.write_lib_items(clean)
            self._json({"ok": True, "count": len(clean), "dropped": len(items) - len(clean)})
        except Exception as e:
            self._fail(f"恢复失败: {e}", 500)

    def r_lib_item(self) -> None:
        """单个渠道条目的详情。附带 `siblings` = 同名剧在其它渠道的条目，供详情页切换。"""
        key = self.p("id")
        ch = self.ch()
        items = store.read_lib_items()
        it = store.find_lib_item(items, key, ch.id)
        if not it:
            # 允许不传 ch：按 id 在任意渠道里找
            it = store.find_lib_item(items, key)
        if not it:
            return self._fail("资源库里没有这部剧")

        grp = library_group.build_groups(items)
        # 按「组里有没有这条」找组，不用 key：同名不同剧会拆成多组（key 带 #2），
        # 拿归一化剧名当 key 会永远命中第一组，siblings 就串到别的剧去了
        me_id = str(it.get("id") or "")
        me_ch = store.item_channel(it)
        group = next((g for g in grp
                      if any(str(c.get("id")) == me_id and c.get("channel") == me_ch
                             for c in g["channels"])), None)
        siblings = [c for c in (group["channels"] if group else []) if c["channel"] != me_ch]

        folder = store.resolve_local_dir(str(it.get("title") or ""), store.item_channel(it))
        have = store.local_seqs(folder)
        now = store.now_ms()
        eps = []
        for e in (it.get("episodes") or []):
            at = int(e.get("at") or 0)
            fresh = bool(e.get("hls")) and at > 0 and at + 8 * 60 * 1000 > now
            eps.append({"seq": int(e.get("seq") or 0), "id": str(e.get("id") or ""),
                        "dur": int(e.get("dur") or 0), "state": str(e.get("state") or ""),
                        "expired": not fresh, "have": int(e.get("seq") or 0) in have})
        me = store.item_channel(it)
        self._json({
            "ok": True, "id": str(it.get("id") or ""), "slug": str(it.get("slug") or ""),
            "channel": me, "channelName": channels.get(me).name,
            "channelColor": channels.get(me).color,
            "title": str(it.get("title") or ""), "synopsis": str(it.get("synopsis") or ""),
            "tags": it.get("tags") or [], "categories": it.get("categories") or [],
            "cover": str(it.get("cover") or ""), "epCount": int(it.get("epCount") or 0),
            "freeCount": len(eps), "lockCount": int(it.get("lockCount") or 0),
            "capturedAt": int(it.get("capturedAt") or 0), "url": str(it.get("url") or ""),
            "folder": str(folder or store.folder_for(str(it.get("title") or ""), channel=me)),
            "localSeqs": have, "episodes": eps,
            "siblings": siblings,
        })

    def r_lib_lang(self) -> None:
        """手动改语种角标。源站 language 字段不可信（很多中文原声剧被标成英文），
        只能让人工兜底：点角标选一下，写回 library 条目。"""
        key = self.p("id").strip()
        ch = self.p("ch").strip()
        lang = self.p("lang").strip().upper()
        if not key:
            return self._fail("missing id")
        if lang and not re.fullmatch(r"[A-Z]{2,4}", lang):
            return self._fail("语种码不合法（2~4 位字母）")
        items = store.read_lib_items()
        hit = 0
        for it in items:
            if ch and store.item_channel(it) != ch:
                continue
            if str(it.get("id")) != key and str(it.get("slug")) != key:
                continue
            it["lang"] = lang
            # 人工点的标 langManual，自动检测（manual=0）不许覆盖人工结果
            if self.p("manual") != "0":
                it["langManual"] = True
            hit += 1
        if not hit:
            return self._fail("资源库里没有这部剧")
        store.write_lib_items(items)
        self._json({"ok": True, "lang": lang, "updated": hit})

    def r_lib_del(self) -> None:
        key = self.p("id")
        if not key:
            return self._fail("missing id")
        ch = self.p("ch").strip()
        items = store.read_lib_items()

        def hit(x) -> bool:
            return str(x.get("id")) == key or str(x.get("slug")) == key

        # 指定渠道就只删这个渠道的条目；不指定则删所有渠道的同 id/slug。
        # 注意方向：kept 要保留「不匹配的」，早期写反成保留匹配项，一点删除会把库清空。
        if ch and channels.exists(ch):
            kept = [x for x in items if not (hit(x) and store.item_channel(x) == ch)]
        else:
            kept = [x for x in items if not hit(x)]
        store.write_lib_items(kept)
        self._json({"ok": True, "removed": len(items) - len(kept), "count": len(kept)})

    # ---------------- 提取 ----------------
    def r_lib_extract(self) -> None:
        url = self.p("url")
        if not url.strip():
            return self._fail("missing url")
        try:
            ex = jobs.start_extract("one", url, channel=self.ch().id)
        except RuntimeError as e:
            return self._fail(str(e))
        self._json({"ok": True, "started": True, "pid": os.getpid(), "mode": "one",
                    "channel": self.ch().id, "jobId": int(ex.started_at * 1000)})

    def r_lib_extract_all(self) -> None:
        force = self.p("force") == "1"
        limit = int(self.p("limit")) if self.p("limit").isdigit() else 0
        try:
            ex = jobs.start_extract("all", force=force, limit=limit, channel=self.ch().id)
        except RuntimeError as e:
            return self._fail(str(e))
        self._json({"ok": True, "started": True, "pid": os.getpid(), "mode": "all",
                    "force": force, "channel": self.ch().id, "jobId": int(ex.started_at * 1000)})

    def r_lib_extract_date(self) -> None:
        """按上架/收录日期一键提取：day=YYYY-MM-DD, sort=latest|hot。
        preview=1 只返回命中数量与预览，不启动任务（前端确认框用）。"""
        ch = self.ch()
        day = self.p("day").strip()
        sort = self.p("sort") if self.p("sort") in ("latest", "hot") else "latest"
        force = self.p("force") == "1"
        limit = int(self.p("limit")) if self.p("limit").isdigit() else 0
        if not day:
            return self._fail("missing day")
        pj = catalog.by_date(ch.id, day, sort, limit)
        if pj is None:
            return self._fail("还没有该渠道的完整目录快照，请先到终端点「抓全量」")
        items = pj.get("items") or []
        keys = [str(x.get("slug") or x.get("id") or "") for x in items]
        keys = [k for k in keys if k]
        label = day + (" · 最热" if sort == "hot" else " · 最新")
        if self.p("preview") == "1":
            return self._json({
                "ok": True, "preview": True, "channel": ch.id,
                "date": day, "dateKind": pj.get("dateKind"), "sort": sort,
                "total": int(pj.get("total") or 0), "picked": len(keys),
                "sample": [str(x.get("title") or "") for x in items[:6]],
            })
        try:
            ex = jobs.start_extract("keys", force=force, channel=ch.id,
                                    keys=keys, label=label)
        except RuntimeError as e:
            return self._fail(str(e))
        self._json({"ok": True, "started": True, "pid": os.getpid(), "mode": "keys",
                    "force": force, "channel": ch.id, "label": label,
                    "picked": len(keys), "jobId": int(ex.started_at * 1000)})

    def r_lib_stop(self) -> None:
        ex = jobs.current_extract()
        if not ex or not ex.running:
            return self._json({"ok": True, "idle": True})
        jobs.stop_extract()
        self._json({"ok": True, "stopping": True})

    def r_lib_status(self) -> None:
        ex = jobs.current_extract()
        if not ex:
            lu = store.read_limit_until()
            return self._json({"ok": True, "idle": True, "limited": lu > 0, "limitedUntil": lu})
        lu = max(ex.limit_until if ex.limit_until > store.now_ms() else 0, store.read_limit_until())
        st = ex.status()
        st["limited"] = lu > 0
        st["limitedUntil"] = lu
        self._json(st)

    # ---------------- 播放 ----------------
    def r_ep_play(self) -> None:
        epId = self.p("epId")
        if not epId:
            return self._fail("missing epId")
        ch = self.ch()
        pr, last_err = None, None
        try:
            pr = ch.play(epId)
        except Exception as e:
            last_err = e
        # 集 id 自带渠道特征（narto 是 `slug|seq`，dramlyx 是 uuid 系），
        # 前端可能带着侧栏渠道来请求别的渠道的剧 —— 当前渠道取不到就按 id 逐个试
        if (pr is None or not pr.get("hls")) and last_err is not None:
            for c in channels.all_channels():
                if c.id == ch.id:
                    continue
                try:
                    p2 = c.play(epId)
                except Exception:
                    continue
                if p2.get("hls"):
                    pr, ch = p2, c
                    break
        if pr is None:
            return self._fail(f"取播放地址失败: {last_err}")
        if not pr["hls"]:
            return self._fail("服务端未授权这一集（需付费或已退出免费池）")
        self._json({"ok": True, "hls": pr["hls"], "anon": pr["anon"],
                    "channel": ch.id, "stream": ch.stream_kind(pr["hls"])})

    def r_lib_play(self) -> None:
        key = self.p("id")
        seq = self.p("seq")
        if not seq.isdigit():
            return self._fail("missing seq")
        ch = self.ch()
        items = store.read_lib_items()
        it = store.find_lib_item(items, key, ch.id) or store.find_lib_item(items, key)
        if not it:
            return self._fail("资源库里没有这部剧")
        ep = next((e for e in (it.get("episodes") or []) if int(e.get("seq") or 0) == int(seq)), None)
        if not ep:
            return self._fail(f"没有第 {seq} 集")
        ch2 = channels.get(store.item_channel(it))
        try:
            pr = ch2.play(str(ep.get("id") or ""))
        except Exception as e:
            return self._fail(f"取播放地址失败: {e}")
        if not pr["hls"]:
            return self._fail("服务端未授权这一集（需付费或登录）")
        self._json({"ok": True, "seq": int(seq), "hls": pr["hls"], "anon": pr["anon"],
                    "channel": ch2.id, "stream": ch2.stream_kind(pr["hls"]),
                    "dur": int(ep.get("dur") or 0), "title": str(it.get("title") or "")})

    def r_lib_local(self) -> None:
        key = self.p("id")
        seq = self.p("seq")
        if not seq.isdigit():
            return self._fail("missing seq")
        f = store.find_local_episode(key, int(seq))
        if not f:
            return self._json({"ok": False})
        self._json({"ok": True,
                    "url": "/api/local-video?id=" + urllib.parse.quote(key) + "&seq=" + seq,
                    "name": f.name, "mb": round(f.stat().st_size / 1048576, 2),
                    "ext": f.suffix})

    def r_local_video(self) -> None:
        key = self.p("id")
        seq = self.p("seq")
        if not seq.isdigit():
            return self._fail("missing seq")
        f = store.find_local_episode(key, int(seq))
        if not f:
            return self._fail("本地没有这一集", 404)
        self._send_file(f)

    def _send_file(self, f: Path) -> None:
        size = f.stat().st_size
        if size <= 0:
            return self._fail("文件为空", 404)
        start, end, partial = 0, size - 1, False
        rng = self.headers.get("Range") or ""
        m = re.match(r"bytes=(\d*)-(\d*)", rng)
        if m:
            if m.group(1):
                start = int(m.group(1))
            if m.group(2):
                end = min(int(m.group(2)), size - 1)
            if start > end:
                start, end = 0, size - 1
            partial = True
        ctype = "video/mp2t" if f.suffix == ".ts" else "video/mp4"
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with open(f, "rb") as fp:
                fp.seek(start)
                remain = end - start + 1
                while remain > 0:
                    chunk = fp.read(min(262144, remain))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remain -= len(chunk)
        except Exception:
            pass      # 用户拖进度条导致连接断开属正常

    # ---------------- 下载 ----------------
    # ---- 远程保存的公共小工具 ----

    def _remote_target(self) -> dict | None:
        """remote=<服务器id>。找不到就返回 None（调用方已经回过错了）。"""
        sid = self.p("remote")
        if not sid:
            return None
        s = remote.get(sid)
        return s or {}

    def _forward(self, srv: dict, params: dict) -> bool:
        """同款程序：任务转过去，让那台机器自己下。成功返回 True。"""
        try:
            job = remote.dispatch_ep404(srv, params)
        except RuntimeError as e:
            self._fail(str(e))
            return False
        self._json({"ok": True, "started": True, "remote": True, "jobId": job["id"],
                    "server": srv.get("name") or "", "serverId": srv.get("id") or "",
                    "msg": f"已交给「{srv.get('name') or '服务器'}」下载"})
        return True

    def _attach_upload(self, srv: dict, job, title: str = "") -> dict | None:
        """普通文件服务器：本地照常下载，下载完（或下完一集）就传上去。"""
        try:
            up = remote.start_upload(srv, Path(job.folder), wait_job=job,
                                     title=title or job.title)
        except RuntimeError as e:
            return {"uploadError": str(e)}
        return {"uploadId": up.id, "uploadServer": srv.get("name") or ""}

    def _attach_sync(self, job, drama_id: str) -> dict | None:
        """同步到网站：文件留在本地，下载完把清单和播放地址推给站点。"""
        sid = self.p("syncSite")
        if not sid:
            return None
        site = sites.get(sid)
        if not site:
            return {"syncError": "找不到这个站点，可能在「网站」页被删掉了"}
        sites.after_download(job, sid, drama_id, self._base())
        return {"syncSite": site.get("name") or "", "syncPending": True}

    def r_download(self) -> None:
        url = self.p("url")
        if not url.strip():
            return self._fail("missing url")
        srv = self._remote_target()
        if srv == {}:
            return self._fail("找不到这台服务器，可能在「服务器」页被删掉了")
        max_n = int(self.p("max")) if self.p("max").isdigit() else 0
        seqs = self.p("seqs")
        if seqs and not re.match(r"^[0-9,]+$", seqs):
            seqs = ""
        force = self.p("force") == "1"
        delogo = self.p("delogo") == "1"
        title = self.p("title")
        total = int(self.p("total")) if self.p("total").isdigit() else 0
        folder = self.p("folder")
        # 同款程序：本地目录对它没意义，直接转发（本地没设目录也能用）
        if srv and str(srv.get("type")) == "ep404":
            return self._forward(srv, {"url": url, "seqs": seqs or "", "max": max_n or "",
                                       "force": "1" if force else "", "delogo": "1" if delogo else "",
                                       "title": title, "total": total or ""})
        if store.apply_dir(self.p("dir")) == -1:
            return self._fail("保存目录无效：需要已存在的绝对路径")
        try:
            ch = self.ch()
            if not ch.parse_key(url):
                # 同 resolve：不走侧栏渠道，按链接自身认领
                dch, _ = channels.detect(url)
                if dch:
                    ch = dch
            job = jobs.start_download("parse", url, title=title,
                                      folder=Path(folder) if folder else None,
                                      seqs=seqs or "all", force=force, max_n=max_n, total=total,
                                      channel=ch.id, delogo=delogo)
        except RuntimeError as e:
            return self._fail(str(e))
        extra = self._attach_upload(srv, job, title) if srv else None
        syn = self._attach_sync(job, "")
        self._json({"ok": True, "started": True, "pid": os.getpid(), "jobId": job.id,
                    "channel": job.channel, "folder": str(job.folder or ""),
                    **(extra or {}), **(syn or {})})

    def r_lib_download(self) -> None:
        key = self.p("id")
        seqs = self.p("seqs") or "all"
        if not key:
            return self._fail("missing id")
        srv = self._remote_target()
        if srv == {}:
            return self._fail("找不到这台服务器，可能在「服务器」页被删掉了")
        force = self.p("force") == "1"
        delogo = self.p("delogo") == "1"
        ch = self.ch()
        items = store.read_lib_items()
        it = store.find_lib_item(items, key, ch.id if getattr(self, "_chExplicit", False) else "") \
            or store.find_lib_item(items, key)
        if not it:
            return self._fail("资源库里没有这部剧")
        ep_ch = store.item_channel(it)
        eps = [e for e in (it.get("episodes") or []) if e.get("hls") or e.get("id")]
        total = len(eps) if seqs == "all" else len(
            [e for e in eps if int(e.get("seq") or 0) in
             {int(t) for t in seqs.split(",") if t.strip().isdigit()}])
        if total == 0:
            return self._fail("没有匹配到要下载的集")
        title = str(it.get("title") or "")
        folder = store.folder_for(title, channel=ep_ch)
        # 同款程序：拿这部剧的原始链接转发过去，让那台机器自己下（不用先下到本地）
        if srv and str(srv.get("type")) == "ep404":
            src = str(it.get("url") or "")
            if not src:
                return self._fail("这部剧没存原始链接，没法交给服务器；请从扫描页用链接下载")
            params = {"url": src, "title": title, "force": "1" if force else "",
                      "delogo": "1" if delogo else "", "total": total, "ch": ep_ch}
            if seqs != "all":
                params["seqs"] = seqs
            return self._forward(srv, params)
        if store.apply_dir(self.p("dir")) == -1:
            return self._fail("保存目录无效：需要已存在的绝对路径")
        try:
            job = jobs.start_download("lib", str(it.get("id") or key), title=title, folder=folder,
                                      seqs=seqs, force=force, total=total, channel=ep_ch,
                                      delogo=delogo)
        except RuntimeError as e:
            return self._fail(str(e))
        extra = self._attach_upload(srv, job, title) if srv else None
        syn = self._attach_sync(job, str(it.get("id") or key))
        self._json({"ok": True, "started": True, "pid": os.getpid(), "total": total,
                    "channel": ep_ch,
                    "folder": str(folder), "title": title, "jobId": job.id,
                    **(extra or {}), **(syn or {})})

    def r_retry(self) -> None:
        rid = self.p("id")
        if not rid:
            return self._fail("missing id")
        rec = next((x for x in store.read_history() if str(x.get("id")) == rid), None)
        if not rec:
            return self._fail("找不到这条下载记录")
        if str(rec.get("status")) == "running":
            return self._fail("该任务还在运行中，不用重试")
        rt = rec.get("retry") or {}
        kind = str(rt.get("kind") or "")
        target = str(rt.get("id") or "")
        url = str(rt.get("url") or "")
        seqs = str(rt.get("seqs") or "all")
        force = rt.get("force") is True
        dir_root = str(rt.get("dir") or "")
        delogo = rt.get("delogo") is True
        ch_id = str(rt.get("ch") or self.p("ch") or channels.DEFAULT)
        if not kind:
            t = str(rec.get("title") or "")
            if str(rec.get("kind")) == "lib":
                it = next((x for x in store.read_lib_items() if str(x.get("title")) == t), None)
                if it:
                    kind, target, seqs = "lib", str(it.get("id")), "all"
            elif t.startswith("http"):
                kind, url = "parse", t
        if not kind:
            return self._fail("这条记录太老、缺重试参数，请从资源库或解析页重新发起下载")
        # 失败集精修：只重下明确「下载出错」的那些集
        msg = str(rec.get("msg") or "")
        if "下载出错" in msg:
            found = []
            for m in re.finditer(r"第(\d{1,4})集", msg):
                n = int(m.group(1))
                if n not in found:
                    found.append(n)
            if found:
                seqs = ",".join(str(n) for n in found)
        srv = self._remote_target()
        if srv == {}:
            return self._fail("找不到这台服务器，可能在「服务器」页被删掉了")
        # 同款程序：直接把它转发过去重下，不用本地先下一遍
        if srv and str(srv.get("type")) == "ep404":
            src = url
            if not src and kind == "lib":
                it0 = store.find_lib_item(store.read_lib_items(), target, ch_id) \
                    or store.find_lib_item(store.read_lib_items(), target)
                src = str((it0 or {}).get("url") or "")
            if not src:
                return self._fail("这条记录没存原始链接，没法交给服务器重试；请重新发起下载")
            params = {"url": src, "title": str(rec.get("title") or ""),
                      "force": "1" if force else "", "delogo": "1" if delogo else "",
                      "max": rt.get("max") or "", "total": int(rec.get("total") or 0) or "",
                      "ch": ch_id}
            if seqs != "all":
                params["seqs"] = seqs
            return self._forward(srv, params)
        try:
            if kind == "lib":
                it = store.find_lib_item(store.read_lib_items(), target, ch_id) \
                    or store.find_lib_item(store.read_lib_items(), target)
                if not it:
                    return self._fail("资源库里已没有这部剧，无法重试")
                title = str(it.get("title") or "")
                eps = [e for e in (it.get("episodes") or []) if e.get("hls") or e.get("id")]
                total = len(eps) if seqs == "all" else len(
                    [e for e in eps if int(e.get("seq") or 0) in
                     {int(t) for t in seqs.split(",") if t.strip().isdigit()}])
                if total == 0:
                    return self._fail("没有匹配到要下载的集")
                folder = (Path(dir_root) if dir_root else config.out_root()) / store.folder_name(
                    title, store.item_channel(it))
                job = jobs.start_download("lib", str(it.get("id") or target), title=title,
                                          folder=folder, seqs=seqs, force=force, total=total,
                                          dir_root=dir_root, channel=store.item_channel(it),
                                          delogo=delogo)
            else:
                title = str(rec.get("title") or "")
                total = int(rec.get("total") or 0)
                folder = Path(str(rec.get("folder"))) if rec.get("folder") else None
                job = jobs.start_download("parse", url, title=title, folder=folder, seqs=seqs,
                                          force=force, max_n=int(rt.get("max") or 0),
                                          total=total, dir_root=dir_root, channel=ch_id,
                                          delogo=delogo)
        except RuntimeError as e:
            return self._fail(str(e))
        extra = self._attach_upload(srv, job, title) if srv else None
        syn = self._attach_sync(job, target if kind == "lib" else "")
        self._json({"ok": True, "started": True, "jobId": job.id, "pid": os.getpid(),
                    "title": title, "folder": str(job.folder or ""),
                    **(extra or {}), **(syn or {})})

    def r_status(self) -> None:
        job = jobs.current_download()
        if not job:
            return self._json({"ok": True, "running": False, "idle": True})
        self._json(job.status())

    def r_stop(self) -> None:
        if jobs.stop_download():
            return self._json({"ok": True, "msg": "stopped"})
        self._json({"ok": True, "msg": "no job"})

    def r_history(self) -> None:
        self._json({"ok": True, "items": store.read_history()})

    def r_history_clear(self) -> None:
        """清空下载日志（只删已结束的，正在跑的留着，结束后照常落库）。"""
        n = store.clear_history()
        self._json({"ok": True, "removed": n, "items": store.read_history()})

    def r_open(self) -> None:
        if config.SERVER_MODE:
            return self._fail("服务器模式已关闭「打开目录」，请用下载页的文件列表或 /api/local-video 播放", 501)
        folder = self.p("folder")
        if not folder.strip():
            job = jobs.current_download()
            folder = str(job.folder) if job and job.folder else ""
            if not folder:
                return self._fail("no folder")
        p = Path(folder)
        if not p.exists():
            return self._fail(f"文件夹不存在: {folder}")
        try:
            if os.name == "nt":
                os.startfile(str(p))            # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", str(p)], stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        except Exception as e:
            return self._fail(f"打开失败: {e}")
        self._json({"ok": True})

    # ---------------- 服务器（保存到远程） ----------------
    def r_servers(self) -> None:
        """列表：口令/密码不回传，只告诉前端「设过没有」。"""
        self._json({"ok": True, "items": remote.public_list(),
                    "types": [{"id": t, "label": remote.TYPE_LABEL.get(t, t)} for t in remote.TYPES]})

    def r_server_save(self) -> None:
        payload = {k: self.p(k) for k in
                   ("id", "name", "type", "url", "token", "host", "port", "user", "pass",
                    "keyFile", "path", "note")}
        # 表单里没改密码/口令就留空 → 保留原值，别把已经存好的密码抹掉
        if self.p("keepSecret") == "1":
            payload["keepSecret"] = True
        item, err = remote.save(payload)
        if not item:
            return self._fail(err or "保存失败")
        self._json({"ok": True, "item": item, "items": remote.public_list()})

    def r_server_del(self) -> None:
        sid = self.p("id")
        if not sid:
            return self._fail("missing id")
        if not remote.delete(sid):
            return self._fail("找不到这台服务器")
        self._json({"ok": True, "items": remote.public_list()})

    def r_server_test(self) -> None:
        """真连一次。表单还没保存也能测：把当前填的参数直接拿去过。"""
        sid = self.p("id")
        if sid and not self.p("host") and not self.p("url"):
            s = remote.get(sid)
            if not s:
                return self._fail("找不到这台服务器")
            return self._json({"ok": True, "result": remote.probe(s)})
        payload = {k: self.p(k) for k in
                   ("id", "name", "type", "url", "token", "host", "port", "user", "pass",
                    "keyFile", "path", "note")}
        if self.p("keepSecret") == "1":
            payload["keepSecret"] = True
        item, err = remote._norm(payload)
        if not item:
            return self._fail(err or "配置不完整")
        self._json({"ok": True, "result": remote.probe(item)})

    def r_upload_status(self) -> None:
        job = remote.current_upload()
        if not job:
            return self._json({"ok": True, "running": False, "idle": True})
        self._json(job.status())

    def r_upload_stop(self) -> None:
        self._json({"ok": True, "stopped": remote.stop_upload()})

    def r_remote_status(self) -> None:
        jobs = remote.remote_list()
        self._json({"ok": True, "items": [{"id": j["id"], "sid": j["sid"], "name": j["name"],
                                           "title": j.get("title") or "",
                                           "status": j.get("status") or {},
                                           "startedAt": j.get("startedAt") or 0,
                                           "finishedAt": j.get("finishedAt") or 0}
                                          for j in jobs]})

    def r_remote_stop(self) -> None:
        rid = self.p("id")
        if not rid:
            return self._fail("missing id")
        self._json({"ok": True, "stopped": remote.stop_remote(rid)})

    # ---------------- 短剧平台（同步到网站）----------------
    def r_sites(self) -> None:
        self._json({"ok": True, "items": sites.public_list(),
                    "brands": [{"id": b, "label": sites.BR_LABEL.get(b, b)} for b in sites.BRANDS],
                    "defaultBrand": sites.BR_DEFAULT})

    def r_site_save(self) -> None:
        payload = {k: self.p(k) for k in ("id", "name", "url", "key", "br", "publicBase", "note")}
        item, err = sites.save(payload)
        if not item:
            return self._fail(err or "保存失败")
        self._json({"ok": True, "item": item, "items": sites.public_list()})

    def r_site_del(self) -> None:
        sid = self.p("id")
        if not sid:
            return self._fail("missing id")
        if not sites.delete(sid):
            return self._fail("找不到这个站点")
        self._json({"ok": True, "items": sites.public_list()})

    def r_site_test(self) -> None:
        """真连一次站点。表单没保存也能测：把当前填的参数直接拿去用。"""
        sid = self.p("id")
        if sid and not self.p("url"):
            s = sites.get(sid)
            if not s:
                return self._fail("找不到这个站点")
            return self._json({"ok": True, "result": sites.probe(s)})
        url = self.p("url")
        if not url:
            return self._fail("填一下站点地址")
        key = self.p("key")
        if not key and sid:
            key = str((sites.get(sid) or {}).get("key") or "")
        br = self.p("br") or str((sites.get(sid) or {}).get("br") or "")
        fake = {"url": url, "key": key or sites.new_key(), "br": br or sites.BR_DEFAULT}
        self._json({"ok": True, "result": sites.probe(fake)})

    def r_site_push(self) -> None:
        sid = self.p("id")
        did = self.p("drama") or self.p("dramaId")
        if not sid or not did:
            return self._fail("missing id/drama")
        self._json(sites.push_drama(sid, did, self._base()))

    def r_site_push_all(self) -> None:
        sid = self.p("id")
        if not sid:
            return self._fail("missing id")
        force = self.p("force") == "1"
        today = self.p("today") == "1"
        job, err = sites.start_all(sid, self._base(), force=force, today_only=today)
        if not job:
            return self._fail(err or "启动失败")
        self._json(job.status())

    def r_site_push_status(self) -> None:
        job = sites.current_all()
        if not job:
            return self._json({"ok": True, "running": False, "idle": True})
        self._json(job.status())

    def r_site_push_stop(self) -> None:
        self._json({"ok": True, "stopped": sites.stop_all()})

    def r_site_report(self) -> None:
        did = self.p("drama") or self.p("dramaId")
        if not did:
            return self._fail("missing drama")
        self._json({"ok": True, "items": sites.record_one(did)})

    # ---- 自动化任务（定时采集 / 日志）----
    def r_tasks(self) -> None:
        """任务列表 + 当前是否在跑 + 调度器是否活着。只读。"""
        self._json(tasks.status())

    def r_task_save(self) -> None:
        """新建或改一个任务。缺 id 就是新建。"""
        payload = {
            "id": self.p("id"), "name": self.p("name"), "kind": self.p("kind"),
            "ch": self.p("ch"), "cmd": self.p("cmd"),
            "pages": self.p("pages"), "workers": self.p("workers"),
            "schedule": {"mode": self.p("mode") or "daily",
                         "at": self.p("at") or "09:00",
                         "minutes": self.p("minutes") or "360"},
        }
        en = self.p("enabled")
        # 前端每次都带 enabled（"1"/"0"）；没带就沿用旧值
        if en != "":
            payload["enabled"] = en not in ("0", "false", "no", "off")
        try:
            item = tasks.save(payload)
        except ValueError as e:
            return self._fail(str(e))
        self._json({"ok": True, "item": item, "items": tasks.public_list()})

    def r_task_del(self) -> None:
        tid = self.p("id")
        if not tid:
            return self._fail("missing id")
        if not tasks.delete(tid):
            return self._fail("找不到这个任务")
        self._json({"ok": True, "items": tasks.public_list()})

    def r_task_run(self) -> None:
        """立即跑一次（手动）。不动计划表，下次定时该跑还跑。"""
        tid = self.p("id")
        if not tid:
            return self._fail("missing id")
        r = tasks.run_now(tid)
        if not r.get("started"):
            return self._json({"ok": True, "started": False, "running": bool(r.get("running")),
                               "msg": r.get("msg") or "没启动起来"})
        self._json({"ok": True, **r})

    def r_task_stop(self) -> None:
        self._json(tasks.stop())

    def r_task_logs(self) -> None:
        """/api/task-logs?id=&run=&tail=
        不给 run 就回最近一次；tail=N 只取末尾 N 行（运行中的实时轮询用）。
        """
        tid = self.p("id")
        if not tid:
            return self._fail("missing id")
        tail = int(self.p("tail")) if self.p("tail").isdigit() else 0
        self._json(tasks.read_log(tid, self.p("run"), tail=tail))

    # ---- 站点来取（同步密钥鉴权）----
    def r_api_site_ping(self) -> None:
        self._json({"ok": True, "site": "ep404-downloader", "version": config.VERSION,
                    "count": len(store.read_lib_items())})

    def r_api_site_dramas(self) -> None:
        limit = int(self.p("limit")) if self.p("limit").isdigit() else 60
        offset = int(self.p("offset")) if self.p("offset").isdigit() else 0
        res = sites.public_dramas(min(limit, 200), max(offset, 0))
        base, key = self._base(), self.p("key")
        for d in res.get("items") or []:
            if d.get("cover"):
                d["cover"] = base + "/api/site/cover?" + urllib.parse.urlencode(
                    {"id": d["id"], "ch": d.get("channel") or "", "key": key})
        self._json(res)

    def r_api_site_drama(self) -> None:
        did = self.p("id") or self.p("drama")
        if not did:
            return self._fail("missing id")
        it = sites.public_drama(did)
        if not it:
            return self._fail("资源库里没有这部剧", 404)
        payload = sites.build_payload(it, self._base(), self.p("key"))
        payload.update({"ok": True})
        self._json(payload)

    def r_api_site_play(self) -> None:
        """站点播放：本地有文件就直传（支持 Range 拖动），没有就现签地址走代理。"""
        did = self.p("id")
        seq = self.p("seq")
        if not did or not seq.isdigit():
            return self._fail("missing id/seq")
        r = sites.resolve_play(did, int(seq))
        if r.get("error"):
            return self._fail(r["error"], 404)
        if r.get("kind") == "local":
            return self._send_file(Path(r["path"]))
        q = urllib.parse.urlencode({"u": r.get("url") or "", "ch": r.get("ch") or "",
                                    "key": self.p("key")})
        self._redirect("/api/hls?" + q)

    def r_api_site_cover(self) -> None:
        did = self.p("id")
        if not did:
            return self._fail("missing id")
        it = sites.public_drama(did)
        cover = str((it or {}).get("cover") or "")
        if not cover:
            return self._fail("这部剧没有封面", 404)
        q = urllib.parse.urlencode({"id": did, "ch": store.item_channel(it),
                                    "u": cover, "key": self.p("key")})
        self._redirect("/api/cover?" + q)


class _QuietServer(ThreadingHTTPServer):
    """客户端提前断连不算错误。

    浏览器切页、headless 截图结束、curl 超时都会把连接直接掐掉，
    stdlib 会为每条这种连接打一整段 Traceback —— 一次调试能刷出几百行，
    真正的问题反而被埋掉。这里只静音「对端已关闭」这一类，其余照常打印。
    """

    daemon_threads = True

    def handle_error(self, request, client_address) -> None:
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def _port_busy(host: str, port: int) -> bool:
    """端口上是否已经有人在应答。

    Windows 的 SO_REUSEADDR 允许两个进程同时 bind 同一端口（还都 bind 成功），
    于是请求被随机分给两边、各自一份内存状态（下载队列/抓取进度对不上），
    排查起来极难。所以在 listen 之前先探一次，撞上就直接退出。
    用 connect 探测而不是 bind 探测：不受残留 TIME_WAIT 影响。
    """
    probe = "127.0.0.1" if host in ("", "0.0.0.0", "::") else host
    try:
        with socket.create_connection((probe, port), timeout=0.6):
            return True
    except OSError:
        return False


def make_server() -> ThreadingHTTPServer:
    config.TMP_DIR.mkdir(parents=True, exist_ok=True)
    srv = _QuietServer((config.HOST, config.PORT), Handler)
    srv.daemon_threads = True
    return srv


def _check_ffmpeg() -> None:
    """启动时确认 ffmpeg 真的能跑。

    服务器上最常见的失败是「装了 python 没装 ffmpeg」：服务能起来、列表也正常，
    一直到点下载才报 `[WinError 2]` / `FileNotFoundError: 'ffmpeg'`，很难往这里想。
    """
    exe = config.find_ffmpeg()
    try:
        p = subprocess.run([exe, "-version"], capture_output=True, timeout=8)
        if p.returncode != 0:
            raise RuntimeError(p.stderr.decode("utf-8", "replace")[:200])
        head = p.stdout.decode("utf-8", "replace").splitlines()[0]
        print(f"          {head[:72]}")
    except Exception as e:
        print(f"  !! 警告：ffmpeg 不可用（{exe}）：{e}")
        print("     能浏览、能解析，但「下载」一定失败。")
        print("     Debian/Ubuntu: apt install -y ffmpeg   RHEL/Alma: dnf install -y ffmpeg")
        print("     或设 FFMPEG_PATH=/usr/local/bin/ffmpeg")


def serve() -> None:
    if _port_busy(config.HOST, config.PORT):
        print()
        print(f"  !! 端口 {config.PORT} 已经有服务在跑，本次启动放弃。")
        print(f"     再起一个会造成「双进程抢端口」：请求被随机分给两边，"
              f"下载队列和抓取进度会各算各的。")
        print(f"     要重启请先停旧进程：")
        print(f"       netstat -ano | findstr LISTENING | findstr \":{config.PORT} \"")
        print(f"       taskkill /F /PID <上面的PID>")
        print(f"     或直接双击根目录的 启动.cmd（它会自动清残留）。")
        print()
        sys.exit(2)
    store.prune_empty_items()
    moved = store.migrate_channels()      # 老库条目补 channel 字段（幂等）
    store.mark_running_as_stopped()
    login = users.ensure()                # 首次运行在这里建 admin / 生成会话密钥
    srv = make_server()
    print()
    print(f"  dramlyx python downloader {config.VERSION}")
    print(f"  open:  http://{config.HOST}:{config.PORT}/")
    print(f"  out:   {config.out_root()}")
    print(f"  data:  {config.DATA_DIR}")
    if config.LOGIN_REQUIRED:
        print(f"  login: 开（{login['users']} 个账号，users.json）")
        if login.get("created"):
            c = login["created"]
            how = "（来自 ADMIN_PASS，仅本次显示）" if c.get("fromEnv") else "（随机生成，仅本次显示）"
            print(f"         首次运行已建管理员：{c['username']} / {c['password']}{how}"
                  f"  ← 请立即登录并在「用户管理」里改掉")
    else:
        print("  login: 关（LOGIN=0）")
    print(f"  ffmpeg:{config.find_ffmpeg()}")
    _check_ffmpeg()
    # 出站代理必须在任何网络请求之前装好，否则首批请求会绕过代理（表现为
    # 「启动后前几秒解析全失败，过一会儿又能用」）
    try:
        net.install()
    except Exception as e:
        print(f"  !! 出站代理配置无效：{e}")
        print("     PROXY 只支持 http:// / https:// / socks5:// / socks5h://")
        print("     例：PROXY=http://127.0.0.1:7890   socks5 需要 pip install PySocks")
        print("     改好配置再重启；只想直连就把 PROXY 整行注释掉。")
        sys.exit(2)
    print(f"  出站:  {net.describe()}")
    if config.PROXY and not net.pick(config.SITE):
        print("  !! 警告：PROXY 已设置但 dramlyx 域名被 NO_PROXY 排除了，请检查配置")
    print(f"  ch:    {', '.join(c.id for c in channels.all_channels())}"
          + (f"  (迁移 {moved} 条老条目 -> dramlyx)" if moved else ""))
    if config.API_TOKEN:
        print("  auth:  需要 ?k=<API_TOKEN> 或 X-Api-Token 头")
    if config.AUTO_SYNC_MINUTES:
        from . import autosync
        autosync.start()
        print(f"  自动同步：每 {config.AUTO_SYNC_MINUTES} 分钟检查一次免费池")
    # 自动化任务调度器：跟服务同生共死，不依赖 WorkBuddy / 系统 cron，
    # 部署到服务器后只要这个进程在跑，任务就按点执行。
    try:
        tasks.start_scheduler()
        _n = len(tasks.status().get("items") or [])
        print(f"  自动化：{_n} 个任务，调度器已启动（每 {tasks.TICK}s 检查一次）")
    except Exception as e:                            # noqa: BLE001
        print(f"  !! 自动化调度器启动失败：{type(e).__name__}: {e}")
    print("  (Ctrl+C 停止)")
    print()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("bye")
    finally:
        srv.server_close()
