"""远程保存目标（「保存到服务器」）。

一台「服务器」有四种玩法，参数各不一样，但界面只暴露必填的那几个：

  ep404   同款程序（另一台跑着本项目的机器）
          参数：地址、访问口令(可选)、远端保存目录(可选)
          做法：把下载任务转发过去，那台机器自己从片源下到自己的盘上
                —— 不占本地带宽，也不用来回倒文件

  sftp    SSH/SFTP（Linux VPS、群晖、宝塔面板那类）
          参数：主机、端口、用户名、密码或私钥、远端目录
          做法：本地下载完成后逐个文件上传（需要 paramiko；没装会给出明确提示）

  webdav  WebDAV（Nextcloud、坚果云、alist、群晖 WebDAV Server、nginx dav）
          参数：地址、用户名、密码、远端目录
          做法：同上，纯标准库 HTTP PUT

  ftp     FTP / FTPS
          参数：主机、端口、用户名、密码、远端目录
          做法：同上，纯标准库 ftplib

配置文件：<DATA_DIR>/servers.json（和 settings.json 同一个目录）
"""
from __future__ import annotations

import base64
import ftplib
import io
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import config

SERVERS_FILE = config.DATA_DIR / "servers.json"
TYPES = ("ep404", "sftp", "webdav", "ftp")
TYPE_LABEL = {"ep404": "同款程序", "sftp": "SFTP", "webdav": "WebDAV", "ftp": "FTP"}

# 上传时忽略的临时文件/目录（下载中的分片、系统垃圾）
SKIP_SUFFIX = {".part", ".tmp", ".download", ".crdownload", ".ts.part"}
SKIP_NAMES = {"thumbs.db", "desktop.ini", ".ds_store"}

_lock = threading.RLock()


# ---------------------------------------------------------------- 配置存取
def _blank(v) -> bool:
    return v is None or str(v).strip() == ""


def read_servers() -> list[dict]:
    if not SERVERS_FILE.exists():
        return []
    try:
        d = json.loads(SERVERS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []
    items = d.get("items") if isinstance(d, dict) else d
    return [x for x in (items or []) if isinstance(x, dict) and x.get("id")]


def _write(items: list[dict]) -> None:
    try:
        SERVERS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SERVERS_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"items": items}, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(SERVERS_FILE)
    except Exception:
        pass


def get(sid: str) -> dict | None:
    for x in read_servers():
        if str(x.get("id")) == str(sid):
            return x
    return None


def public_list() -> list[dict]:
    """给界面看的列表：口令/密码不回传，只回「有没有设」。"""
    out = []
    for s in read_servers():
        out.append(public_one(s))
    return out


def public_one(s: dict) -> dict:
    d = {k: v for k, v in s.items() if k not in ("token", "pass")}
    d["hasToken"] = not _blank(s.get("token"))
    d["hasPass"] = not _blank(s.get("pass"))
    d["typeLabel"] = TYPE_LABEL.get(str(s.get("type")), str(s.get("type") or ""))
    return d


def _norm(data: dict) -> tuple[dict | None, str]:
    """校验并规整一条服务器配置。返回 (item, 错误)。"""
    sid = str(data.get("id") or "").strip()
    typ = str(data.get("type") or "ep404").strip()
    if typ not in TYPES:
        return None, "未知的服务器类型：" + typ
    name = str(data.get("name") or "").strip() or ("未命名服务器")
    old = get(sid) if sid else None

    item = dict(old or {})
    item.update({
        "id": sid or ("srv_" + os.urandom(4).hex()),
        "name": name,
        "type": typ,
        "note": str(data.get("note") or "").strip(),
        "enabled": True,
    })
    if not old:
        item["createdAt"] = int(time.time() * 1000)

    if typ == "ep404":
        url = str(data.get("url") or "").strip().rstrip("/")
        if not url:
            return None, "填一下服务器地址，如 http://1.2.3.4:8787"
        if not url.startswith(("http://", "https://")):
            url = "http://" + url
        item["url"] = url
        # 口令/目录为空表示「不设 / 用服务器自己的设置」；表单留空且原来有值就保留原值
        tk = data.get("token")
        if tk is None:
            pass
        elif str(tk).strip() == "" and data.get("keepSecret"):
            pass
        else:
            item["token"] = str(tk).strip()
        item["path"] = str(data.get("path") or "").strip()
    elif typ in ("sftp", "ftp"):
        host = str(data.get("host") or "").strip()
        if not host:
            return None, "填一下主机地址（IP 或域名）"
        item["host"] = host
        item["port"] = int(data.get("port") or (22 if typ == "sftp" else 21))
        item["user"] = str(data.get("user") or ("root" if typ == "sftp" else "anonymous")).strip()
        pw = data.get("pass")
        if pw is None or (str(pw).strip() == "" and data.get("keepSecret")):
            pass
        else:
            item["pass"] = str(pw)
        item["keyFile"] = str(data.get("keyFile") or "").strip()
        item["path"] = str(data.get("path") or "").strip()
        if typ == "sftp" and _blank(item.get("pass")) and _blank(item.get("keyFile")):
            return None, "SFTP 需要密码或私钥文件其中一个"
    elif typ == "webdav":
        url = str(data.get("url") or "").strip().rstrip("/")
        if not url:
            return None, "填一下 WebDAV 地址，如 https://nas.local/dav"
        if not url.startswith(("http://", "https://")):
            url = "http://" + url
        item["url"] = url
        item["user"] = str(data.get("user") or "").strip()
        pw = data.get("pass")
        if pw is None or (str(pw).strip() == "" and data.get("keepSecret")):
            pass
        else:
            item["pass"] = str(pw)
        item["path"] = str(data.get("path") or "").strip()
    return item, ""


def save(data: dict) -> tuple[dict | None, str]:
    item, err = _norm(data)
    if not item:
        return None, err
    with _lock:
        items = read_servers()
        for i, x in enumerate(items):
            if str(x.get("id")) == item["id"]:
                items[i] = item
                break
        else:
            items.append(item)
        _write(items)
    return public_one(item), ""


def delete(sid: str) -> bool:
    with _lock:
        items = read_servers()
        keep = [x for x in items if str(x.get("id")) != str(sid)]
        if len(keep) == len(items):
            return False
        _write(keep)
    return True


# ---------------------------------------------------------------- HTTP 小工具
def _req(url: str, *, method: str = "GET", data=None, headers=None, timeout: float = 8.0,
         auth: tuple[str, str] | None = None) -> tuple[int, bytes]:
    h = {"User-Agent": "Episode404/remote", "Accept": "*/*"}
    if headers:
        h.update(headers)
    if auth:
        raw = f"{auth[0]}:{auth[1]}".encode("utf-8")
        h["Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        try:
            body = e.read()
        except Exception:
            body = b""
        return e.code, body


def _json_of(body: bytes) -> dict:
    try:
        d = json.loads(body.decode("utf-8", "replace"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _auth_pair(server: dict) -> tuple[str, str] | None:
    u = str(server.get("user") or "")
    p = str(server.get("pass") or "")
    if not u and not p:
        return None
    return (u, p)


def _qseg(url: str) -> str:
    """URL 里的中文/空格/括号都编码掉。

    剧名目录常带空格（"剧名 Test"），直接拼进 URL 会被 urllib 拒收：
    InvalidURL: URL can't contain control characters。
    """
    parts = urllib.parse.urlsplit(url)
    segs = [urllib.parse.quote(s) for s in parts.path.split("/") if s]
    return parts.scheme + "://" + parts.netloc + ("/" + "/".join(segs) if segs else "")


# ---------------------------------------------------------------- 连接测试
def probe(server: dict) -> dict:
    """真连一次，别只验证字段格式（多半是地址写错/口令不对/端口没开）。"""
    typ = str(server.get("type") or "")
    if typ == "ep404":
        base = str(server.get("url") or "").rstrip("/")
        if not base:
            return {"ok": False, "msg": "还没填地址"}
        q = "/api/ping"
        if server.get("token"):
            q += "?k=" + urllib.parse.quote(str(server.get("token")))
        try:
            code, body = _req(base + q, timeout=8)
        except Exception as e:
            why = getattr(e, "reason", None) or type(e).__name__
            return {"ok": False, "msg": f"连不上 {base}：{why}"}
        j = _json_of(body)
        if code != 200 or not j.get("ok"):
            if code == 401:
                return {"ok": False, "msg": "口令不对（服务器上设了 API_TOKEN）"}
            return {"ok": False, "msg": f"服务器返回 {code}：{(j.get('msg') or '不是本程序的接口')}"}
        info = {"ok": True, "msg": "连接正常", "version": j.get("version") or "",
                "port": j.get("port") or 0}
        # 顺手问一下它的保存目录，界面上能直接看到文件会落在哪
        try:
            q2 = "/api/settings"
            if server.get("token"):
                q2 += "?k=" + urllib.parse.quote(str(server.get("token")))
            c2, b2 = _req(base + q2, timeout=8)
            s = _json_of(b2)
            if c2 == 200 and s.get("ok"):
                info["outRoot"] = s.get("outRoot") or ""
                info["configured"] = bool(s.get("configured"))
        except Exception:
            pass
        return info

    if typ == "sftp":
        try:
            import paramiko
        except Exception:
            return {"ok": False, "msg": "这台机器没装 paramiko，SFTP 不能用：pip install paramiko"}
        host = str(server.get("host") or "")
        port = int(server.get("port") or 22)
        cli = None
        try:
            cli = paramiko.SSHClient()
            cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            kw = {"hostname": host, "port": port, "username": str(server.get("user") or ""),
                  "timeout": 8, "banner_timeout": 8, "auth_timeout": 8,
                  "look_for_keys": False, "allow_agent": False}
            if server.get("keyFile"):
                kw["key_filename"] = str(server.get("keyFile"))
            else:
                kw["password"] = str(server.get("pass") or "")
            cli.connect(**kw)
            sftp = cli.open_sftp()
            remote = str(server.get("path") or ".") or "."
            try:
                sftp.stat(remote)
                exists = True
            except IOError:
                exists = False
            sftp.close()
            return {"ok": True, "msg": "连接正常" + ("" if exists else "；远端目录还不存在，保存时会自动建"),
                    "exists": exists, "path": remote}
        except Exception as e:
            return {"ok": False, "msg": f"连接失败：{type(e).__name__}: {e}"}
        finally:
            try:
                if cli:
                    cli.close()
            except Exception:
                pass

    if typ == "webdav":
        url = str(server.get("url") or "").rstrip("/")
        remote = str(server.get("path") or "").strip()
        target = _qseg(url + ("/" + remote.strip("/") if remote else ""))
        try:
            code, body = _req(target, method="PROPFIND", headers={"Depth": "0",
                                                                 "Content-Type": "application/xml"},
                              auth=_auth_pair(server), timeout=8)
        except Exception as e:
            return {"ok": False, "msg": f"连不上：{type(e).__name__}"}
        if code in (200, 207):
            return {"ok": True, "msg": "连接正常", "path": remote}
        if code in (301, 302):
            return {"ok": False, "msg": "地址被重定向了，试试末尾加/去掉斜杠，或换成 https"}
        if code in (401, 403):
            return {"ok": False, "msg": "用户名或密码不对"}
        if code == 404:
            return {"ok": True, "msg": "连接正常；远端目录还不存在，保存时会自动建", "exists": False}
        return {"ok": False, "msg": f"服务器返回 {code}"}

    if typ == "ftp":
        host = str(server.get("host") or "")
        port = int(server.get("port") or 21)
        try:
            f = ftplib.FTP()
            f.connect(host, port, timeout=8)
            f.login(str(server.get("user") or "anonymous"), str(server.get("pass") or ""))
            remote = str(server.get("path") or "").strip() or "/"
            try:
                f.cwd(remote)
                exists = True
            except Exception:
                exists = False
            f.quit()
            return {"ok": True, "msg": "连接正常" + ("" if exists else "；远端目录还不存在，保存时会自动建"),
                    "exists": exists, "path": remote}
        except Exception as e:
            return {"ok": False, "msg": f"连接失败：{type(e).__name__}: {e}"}
    return {"ok": False, "msg": "未知类型"}


# ---------------------------------------------------------------- 上传（本地下载完再传）
class UploadJob:
    """把本地下载好的文件逐个传到远程。下载还在跑时边下边传，下完再补最后一批。"""

    def __init__(self, server: dict, folder: Path, *, wait_job=None, files: list[Path] | None = None,
                 title: str = ""):
        self.id = os.urandom(5).hex()
        self.sid = str(server.get("id") or "")
        self.name = str(server.get("name") or "")
        self.type = str(server.get("type") or "")
        self.server = server
        self.folder = Path(folder)
        self.title = title or self.folder.name
        self.files = [Path(x) for x in (files or [])]
        self.wait_job = wait_job
        self.started_at = time.time()
        self.running = True
        self.stopped = False
        self.ok = 0
        self.fail = 0
        self.done = 0
        self.total = 0          # 已知要传的个数（下完才知道准确值）
        self.bytes = 0          # 已上传字节
        self.live = 0           # 当前文件已传 + 已传完
        self.msg = "准备上传"
        self.log: list[str] = []
        self._seen: set[str] = set()
        self._speed = 0.0
        self._last_at = 0.0
        self._last_b = 0
        self._lock = threading.Lock()

    # ---- 状态 ----
    def status(self) -> dict:
        now = time.time()
        if self._last_at <= 0:
            self._last_b, self._last_at = self.live, now
        dt = now - self._last_at
        if dt >= 0.6:
            v = max(0.0, (self.live - self._last_b) / dt)
            self._speed = v if v > 0 else self._speed * 0.5
            self._last_b, self._last_at = self.live, now
        return {
            "ok": True, "id": self.id, "sid": self.sid, "name": self.name, "type": self.type,
            "running": self.running, "msg": self.msg, "title": self.title,
            "done": self.ok, "total": self.total, "fail": self.fail,
            "bytes": self.live, "speed": round(self._speed, 1),
            "folder": str(self.folder), "log": self.log[-40:],
        }

    def say(self, line: str) -> None:
        with self._lock:
            self.log.append(line)
            if len(self.log) > 300:
                del self.log[:100]

    def stop(self) -> None:
        self.stopped = True
        self.say("stop    : 收到停止指令，当前文件传完就停")

    # ---- 主流程 ----
    def run(self) -> None:
        try:
            self._connect()
            while True:
                self._sweep()
                if self.stopped:
                    self.msg = "已停止"
                    break
                wj = self.wait_job
                if wj is not None and getattr(wj, "running", False):
                    time.sleep(2.0)
                    continue
                # 下载结束：再扫一遍兜底，然后收工
                self._sweep(final=True)
                self.msg = f"上传完成：{self.ok} 个文件" + (f"，{self.fail} 个失败" if self.fail else "")
                break
        except Exception as e:
            self.msg = f"上传中断：{type(e).__name__}: {e}"
            self.say("error   : " + self.msg)
        finally:
            self.running = False
            self._close()

    def _connect(self) -> None:
        self.msg = "正在连接 " + (self.name or self.sid)
        r = probe(self.server)
        if not r.get("ok"):
            raise RuntimeError(r.get("msg") or "连接失败")
        self._ensure_base()

    def _ensure_base(self) -> None:
        base = str(self.server.get("path") or "").strip()
        typ = self.type
        if typ == "sftp":
            self._sftp = self._open_sftp()
            self._mkdirs(self._sftp, base)
        elif typ == "ftp":
            self._ftp = self._open_ftp()
            self._cd(self._ftp, base)
        elif typ == "webdav":
            self._dav_base = str(self.server.get("url") or "").rstrip("/")
            p = base.strip("/")
            if p:
                self._dav_base += "/" + p
            # 和 SFTP/FTP 一样落在「远端目录/剧名/」下，避免一堆剧的文件平铺在一起
            self._dav_base += "/" + str(self.folder.name or "").strip("/")
            self._mkcol_all(self._dav_base)
    # ---- 扫描 + 逐个上传 ----
    def _pending(self) -> list[Path]:
        out = []
        if self.files:
            for f in self.files:
                if f.is_file() and f.name not in self._seen:
                    out.append(f)
            return out
        if not self.folder.exists():
            return out
        try:
            for p in sorted(self.folder.iterdir()):
                if not p.is_file():
                    continue
                n = p.name
                if n.lower() in SKIP_NAMES or n in self._seen:
                    continue
                if n.lower().endswith(tuple(SKIP_SUFFIX)):
                    continue
                # 还在写的文件先别碰：两秒内大小没变的才算写完
                try:
                    s1 = p.stat().st_size
                    if s1 <= 0:
                        continue
                    time.sleep(0.05)
                    if p.stat().st_size != s1:
                        continue
                except OSError:
                    continue
                out.append(p)
        except OSError:
            pass
        return out

    def _sweep(self, final: bool = False) -> None:
        for f in self._pending():
            if self.stopped:
                return
            self._seen.add(f.name)
            try:
                size = f.stat().st_size
            except OSError:
                continue
            self.total = max(self.total, self.ok + 1)
            self.msg = f"上传 {f.name}"
            self.say(f"put     : {f.name}  ({size / 1048576:.1f} MB)")
            try:
                self._put(f, size)
                self.ok += 1
                self.done = self.ok
            except Exception as e:
                self.fail += 1
                self.say(f"error   : {f.name} → {type(e).__name__}: {e}")
                self.msg = f"{f.name} 上传失败：{type(e).__name__}"
        if final:
            self.total = self.ok + self.fail

    def _put(self, path: Path, size: int) -> None:
        if self.type == "sftp":
            cli = self._sftp
            base = str(self.server.get("path") or "").strip()
            remote_dir = self._join(base, self.folder.name)
            self._mkdirs(cli, remote_dir)
            remote = self._join(remote_dir, path.name)
            sent = {"n": 0}
            def cb(done, total):
                sent["n"] = done
                self.live = self._base_bytes + done
            cli.put(str(path), remote, callback=cb)
            self._base_bytes += size
            self.live = self._base_bytes
            return

        if self.type == "webdav":
            self._mkcol_all(self._dav_base)
            url = _qseg(self._dav_base + "/" + path.name)
            with open(path, "rb") as fh:
                reader = _CountingReader(fh, self, size)
                code, body = _req(url, method="PUT", data=reader,
                                  headers={"Content-Length": str(size),
                                           "Content-Type": "application/octet-stream"},
                                  auth=_auth_pair(self.server), timeout=120)
            if code not in (200, 201, 204):
                raise RuntimeError(f"HTTP {code} {body[:120]!r}")
            self.live = self._base_bytes + size
            self._base_bytes += size
            return

        if self.type == "ftp":
            base = str(self.server.get("path") or "").strip()
            target = self._join(base, self.folder.name)
            self._cd_make(self._ftp, target)
            with open(path, "rb") as fh:
                reader = _CountingReader(fh, self, size)
                self._ftp.storbinary("STOR " + path.name, reader, blocksize=1 << 20)
            self.live = self._base_bytes + size
            self._base_bytes += size
            return

        raise RuntimeError("未知类型 " + self.type)

    # 已传完的字节累计（供速度/进度用）
    _base_bytes = 0

    # ---- 各协议连接 ----
    def _open_sftp(self):
        import paramiko
        cli = paramiko.SSHClient()
        cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        kw = {"hostname": str(self.server.get("host") or ""),
              "port": int(self.server.get("port") or 22),
              "username": str(self.server.get("user") or ""),
              "timeout": 15, "banner_timeout": 15, "auth_timeout": 15,
              "look_for_keys": False, "allow_agent": False}
        if self.server.get("keyFile"):
            kw["key_filename"] = str(self.server.get("keyFile"))
        else:
            kw["password"] = str(self.server.get("pass") or "")
        cli.connect(**kw)
        self._ssh = cli
        return cli.open_sftp()

    def _open_ftp(self):
        f = ftplib.FTP()
        f.connect(str(self.server.get("host") or ""), int(self.server.get("port") or 21), timeout=15)
        f.login(str(self.server.get("user") or "anonymous"), str(self.server.get("pass") or ""))
        try:
            f.set_pasv(True)
        except Exception:
            pass
        return f

    @staticmethod
    def _join(a: str, b: str) -> str:
        a = (a or "").strip().rstrip("/")
        b = (b or "").strip().strip("/")
        if not b:
            return a or "."
        return (a + "/" + b) if a else b

    def _mkdirs(self, sftp, path: str) -> None:
        """远端目录按段建，已存在就跳过。"""
        p = (path or "").strip()
        if p in ("", ".", "/"):
            return
        is_abs = p.startswith("/")
        cur = "/" if is_abs else ""
        for seg in p.strip("/").split("/"):
            if not seg:
                continue
            cur = (cur + seg) if cur.endswith("/") or cur == "" else (cur + "/" + seg)
            try:
                sftp.stat(cur)
            except IOError:
                try:
                    sftp.mkdir(cur)
                except IOError:
                    pass

    def _mkcol_all(self, url: str) -> None:
        """WebDAV 建目录：从主机根开始逐段 MKCOL，已存在会返回 405，忽略。"""
        parts = urllib.parse.urlsplit(url)
        segs = [s for s in parts.path.split("/") if s]
        cur = parts.scheme + "://" + parts.netloc
        for s in segs:
            cur += "/" + urllib.parse.quote(s)
            try:
                code, _ = _req(cur, method="MKCOL", auth=_auth_pair(self.server), timeout=10)
                if code in (201, 200, 204, 301, 302):
                    continue
                if code in (405, 409):
                    continue
                if code in (401, 403):
                    raise RuntimeError("WebDAV 没有写权限")
            except RuntimeError:
                raise
            except Exception:
                continue

    def _cd(self, ftp, path: str) -> None:
        p = (path or "").strip()
        if p:
            ftp.cwd(p)

    def _cd_make(self, ftp, path: str) -> None:
        """FTP 进目录，缺哪级建哪级。"""
        p = (path or "").strip()
        if not p:
            return
        if p.startswith("/"):
            try:
                ftp.cwd("/")
            except Exception:
                pass
        for seg in p.strip("/").split("/"):
            if not seg:
                continue
            try:
                ftp.cwd(seg)
            except Exception:
                ftp.mkd(seg)
                ftp.cwd(seg)

    def _close(self) -> None:
        for attr in ("_sftp", "_ssh", "_ftp"):
            obj = getattr(self, attr, None)
            if obj is None:
                continue
            try:
                obj.close()
            except Exception:
                pass


class _CountingReader:
    """包一层文件对象：上传时把已读字节数报给 UploadJob，用来算速度和进度。"""

    def __init__(self, fh, job: UploadJob, size: int):
        self._fh = fh
        self._job = job
        self._size = size
        self._start = job._base_bytes

    def read(self, n=-1):
        data = self._fh.read(n)
        self._job.live = self._start + self._fh.tell()
        return data

    def __len__(self):
        return self._size


# 当前上传任务（同一时间只跑一个，避免几个任务抢同一个远端目录）
_upload: UploadJob | None = None
_up_lock = threading.RLock()


def current_upload() -> UploadJob | None:
    with _up_lock:
        return _upload


def start_upload(server: dict, folder: Path, *, wait_job=None, files=None, title: str = "") -> UploadJob:
    global _upload
    with _up_lock:
        if _upload is not None and _upload.running:
            raise RuntimeError("已有上传任务在进行：" + (_upload.title or _upload.id))
        job = UploadJob(server, folder, wait_job=wait_job, files=files, title=title)
        _upload = job
    t = threading.Thread(target=job.run, name="upload-" + job.id, daemon=True)
    t.start()
    return job


def stop_upload() -> bool:
    job = current_upload()
    if job and job.running:
        job.stop()
        return True
    return False


# ---------------------------------------------------------------- 转发到同款程序
_remote_jobs: dict[str, dict] = {}
_remote_lock = threading.RLock()


def dispatch_ep404(server: dict, params: dict) -> dict:
    """把下载任务丢给那台机器，让它自己下。返回 {jobId,...}。"""
    base = str(server.get("url") or "").rstrip("/")
    q = dict(params)
    q.pop("remote", None)
    q.pop("dir", None)          # 本地目录对它没意义
    q["k"] = str(server.get("token") or "")
    if server.get("path"):
        q["dir"] = str(server.get("path"))
    url = base + "/api/download?" + urllib.parse.urlencode({k: v for k, v in q.items() if v not in (None, "")})
    try:
        code, body = _req(url, timeout=25)
    except Exception as e:
        raise RuntimeError(f"连不上 {base}：{type(e).__name__}")
    j = _json_of(body)
    if code != 200 or not j.get("ok"):
        msg = j.get("msg") or f"服务器返回 {code}"
        if code == 401:
            msg = "口令不对（目标服务器设了 API_TOKEN）"
        raise RuntimeError("目标服务器拒绝了这个任务：" + str(msg))
    job = {
        "id": os.urandom(5).hex(),
        "sid": str(server.get("id") or ""),
        "name": str(server.get("name") or ""),
        "remoteJobId": str(j.get("jobId") or ""),
        "title": str(params.get("title") or ""),
        "url": base,
        "startedAt": int(time.time() * 1000),
        "status": {"running": True, "msg": "已提交，远端开始下载"},
        "finishedAt": 0,
    }
    with _remote_lock:
        _remote_jobs[job["id"]] = job
    _ensure_poller()
    return job


def remote_list() -> list[dict]:
    with _remote_lock:
        items = list(_remote_jobs.values())
    # 结束超过 10 分钟的就不显示了
    now = time.time() * 1000
    return [j for j in items if not j.get("finishedAt") or now - j["finishedAt"] < 600000]


def stop_remote(rid: str) -> bool:
    with _remote_lock:
        j = _remote_jobs.get(str(rid))
        server = get(str(j.get("sid"))) if j else None
    if not j:
        return False
    if not server:
        return False
    base = str(server.get("url") or "").rstrip("/")
    q = "?k=" + urllib.parse.quote(str(server.get("token") or ""))
    try:
        _req(base + "/api/stop" + q, timeout=8)
        return True
    except Exception:
        return False


_poller_started = False


def _ensure_poller() -> None:
    global _poller_started
    with _remote_lock:
        if _poller_started:
            return
        _poller_started = True
    threading.Thread(target=_poll_loop, name="remote-poll", daemon=True).start()


def _poll_loop() -> None:
    """每 3 秒问一次远端进度，本地下载卡片就能显示「服务器：已下 12/30 集」。"""
    while True:
        try:
            with _remote_lock:
                jobs = [j for j in _remote_jobs.values() if j["status"].get("running")]
            for j in jobs:
                server = get(str(j.get("sid")))
                if not server:
                    j["status"] = {"running": False, "msg": "服务器配置已被删除"}
                    j["finishedAt"] = int(time.time() * 1000)
                    continue
                base = str(server.get("url") or "").rstrip("/")
                q = "/api/status?k=" + urllib.parse.quote(str(server.get("token") or ""))
                try:
                    code, body = _req(base + q, timeout=10)
                    s = _json_of(body)
                except Exception:
                    j["status"] = {"running": True, "msg": "与服务器失联，稍后重试"}
                    continue
                if code != 200:
                    continue
                running = bool(s.get("running"))
                j["status"] = s
                if not running:
                    j["finishedAt"] = int(time.time() * 1000)
        except Exception:
            pass
        time.sleep(3.0)
