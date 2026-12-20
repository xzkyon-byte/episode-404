"""站点协议层（dramlyx）。

三条硬规则（都是踩过的坑，别改）：
1. `/api/*` 全局限流：最小间隔 600ms，超 120 次/60 秒会 429（error code 1015）并封 10 分钟；
2. 播放地址**匿名优先**：匿名签发 AES-128 加密清晰流，带令牌反而可能拿到明文模糊诱饵流；
3. 签名地址 10 分钟过期，排队久的集**下载前必须现场续期**。
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import config, net, store
from .auth import CREDS

_lim_lock = threading.Lock()
_last_call = 0.0


class RateLimited(Exception):
    def __init__(self, wait: int = 600):
        super().__init__(f"站点限流（429），约 {wait} 秒后解封")
        self.wait = wait


class TokenExpired(Exception):
    pass


class SiteError(Exception):
    pass


def _throttle() -> None:
    global _last_call
    with _lim_lock:
        now = time.time()
        wait = config.API_INTERVAL - (now - _last_call)
        if wait > 0:
            time.sleep(wait)
        _last_call = time.time()


def _headers(url: str, auth: bool) -> dict:
    h = {"User-Agent": config.UA, "Accept": "application/json, text/plain, */*"}
    if auth and url.startswith(config.SITE + "/api/") and CREDS.token:
        h["Authorization"] = "Bearer " + CREDS.token
    if CREDS.cookie and (url.startswith(config.SITE) or "media.dramlyx.com" in url):
        h["Cookie"] = CREDS.cookie
    return h


def _fetch(url: str, *, auth: bool = True, throttle: bool = True,
           timeout: int = 40, retry_401: bool = True) -> bytes:
    """返回响应字节；429 → RateLimited，401 → 自动重登后重试一次。"""
    if throttle:
        _throttle()
    req = urllib.request.Request(url, headers=_headers(url, auth))
    try:
        with net.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        code = int(e.code)
        if code == 429:
            wait = 600
            try:
                wait = int(e.headers.get("Retry-After") or 600)
            except Exception:
                pass
            store.save_limit_until(store.now_ms() + wait * 1000)
            raise RateLimited(wait)
        if code == 401:
            if retry_401 and CREDS.relogin():
                return _fetch(url, auth=auth, throttle=False, timeout=timeout, retry_401=False)
            raise TokenExpired(
                "登录令牌失效（401）且自动重登未生效：请在「凭据」里重新填令牌，"
                "或填 email+password 让程序自己换"
            )
        raise SiteError(f"HTTP {code} {url[:120]}")
    except Exception as e:
        raise SiteError(f"{type(e).__name__}: {e}")


def get_json(url: str, *, auth: bool = True) -> Any:
    body = _fetch(url, auth=auth)
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except Exception as e:
        raise SiteError(f"响应不是 JSON：{e}")


def get_json_anon(url: str) -> Any | None:
    """匿名取 JSON（不带 Authorization），失败返回 None。"""
    try:
        return json.loads(_fetch(url, auth=False).decode("utf-8", "replace"))
    except Exception:
        return None


def get_bytes(url: str, *, accept: str = "*/*", auth: bool = False, timeout: int = 60) -> bytes:
    """媒体域名：媒体网关对非本站 Origin 403，但对无 Origin 的服务端请求放行。"""
    headers = {"User-Agent": config.UA, "Accept": accept}
    if CREDS.cookie:
        headers["Cookie"] = CREDS.cookie
    req = urllib.request.Request(url, headers=headers)
    with net.urlopen(req, timeout=timeout) as r:
        return r.read()


# ---------------- 剧集 / 列表 ----------------

_ID_RE = re.compile(r"drama-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_SLUG_RE = re.compile(r"\b(d-[0-9a-zA-Z]{3,})\b")


def parse_key(url: str) -> str | None:
    m = _ID_RE.search(url or "")
    if m:
        return m.group(0)
    m2 = _SLUG_RE.search(url or "")
    return m2.group(1) if m2 else None


def title_of(d: dict) -> str:
    t = ((d.get("title_i18n") or {}).get("en") or "").strip()
    if not t:
        t = ((d.get("title_i18n") or {}).get("zh") or "").strip()
    return t or str(d.get("slug") or "")


def synopsis_of(d: dict) -> str:
    """简介文案。两种入参都要认：

    - 上游原始详情：文案在 `desc_i18n` 里；
    - `Channel.resolve()` 的产物：已经算好放在 `synopsis`，**没有** `desc_i18n`。

    以前只认后者以外的 `desc_i18n`，于是 `jobs.write_desc` 兜底取简介那条路
    永远是空的（"站点未提供"），而上游其实有 600 多字——别再改回只读 i18n。
    """
    if isinstance(d.get("synopsis"), str) and d["synopsis"].strip():
        return d["synopsis"].strip()
    dsc = d.get("desc_i18n") or {}
    if not isinstance(dsc, dict):
        return ""
    return str(dsc.get("en") or dsc.get("zh") or "").strip()


def drama(key: str) -> dict:
    return get_json(f"{config.SITE}/api/dramas/{urllib.parse.quote(key)}")


def episodes(drama_id: str) -> list[dict]:
    raw = get_json(f"{config.SITE}/api/dramas/{drama_id}/episodes")
    return raw if isinstance(raw, list) else []


def list_dramas(sort: str = "latest", offset: int = 0, limit: int = 48, q: str = "") -> dict:
    url = (f"{config.SITE}/api/dramas?sort={sort}&offset={offset}&limit={limit}"
           f"&cb={int(time.time()*1000)}")
    if q:
        url += "&q=" + urllib.parse.quote(q)
    return get_json(url)


def free_pool() -> dict:
    """免费池：/free 的 SSR 里 dramas 现已恒空，真实列表在 /api/free-pool。"""
    out = {"items": [], "day": "", "rotate": 60, "source": "ssr", "next_at": None}
    try:
        cb = int(time.time() * 1000)
        html = _fetch(f"{config.SITE}/free?cb={cb}").decode("utf-8", "replace")
        m = re.search(r'<script type="application/json" id="ssr-data">([\s\S]*?)</script>', html)
        if m:
            ssr = json.loads(m.group(1))
            out["items"] = ssr.get("dramas") or []
            out["day"] = str(ssr.get("day") or "")
            if str(ssr.get("rotate") or "").isdigit():
                out["rotate"] = int(ssr["rotate"])
    except Exception:
        pass
    if not out["items"]:
        pj = get_json(f"{config.SITE}/api/free-pool?cb={int(time.time()*1000)}")
        out["items"] = pj.get("items") or []
        out["day"] = str(pj.get("day") or "")
        out["source"] = "free-pool"
        if str(pj.get("rotate_minutes") or "").isdigit():
            out["rotate"] = int(pj["rotate_minutes"])
        out["next_at"] = pj.get("next_at")
    return out


# ---------------- 播放地址 ----------------

def play(ep_id: str) -> dict:
    """返回 {hls, anon, locked}；匿名优先（清晰加密流），失败再带令牌。"""
    url = f"{config.SITE}/api/play/{urllib.parse.quote(ep_id)}?cb={int(time.time()*1000)}"
    p = get_json_anon(url)
    if isinstance(p, dict) and p.get("hls_url"):
        return {"hls": str(p["hls_url"]), "anon": True, "locked": bool(p.get("locked"))}
    p2 = get_json(url)
    if isinstance(p2, dict) and p2.get("hls_url"):
        return {"hls": str(p2["hls_url"]), "anon": False, "locked": bool(p2.get("locked"))}
    return {"hls": "", "anon": False, "locked": True}


_VARIANT_RE = re.compile(r"^#EXT-X-STREAM-INF", re.M)


def first_variant(master: str, base: str) -> str | None:
    """master playlist 里的第一条变体地址（绝对化）。"""
    for line in master.splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            return urllib.parse.urljoin(base, s)
    return None


def fetch_playlist(url: str) -> str:
    return get_bytes(url, accept="application/vnd.apple.mpegurl").decode("utf-8", "replace")


def variant_text(hls: str) -> tuple[str, str]:
    """把播放地址归一化为「变体 playlist 文本 + 它的绝对地址」。"""
    txt = fetch_playlist(hls)
    if _VARIANT_RE.search(txt):
        v = first_variant(txt, hls)
        if not v:
            raise SiteError("master playlist 里没有变体地址")
        return fetch_playlist(v), v
    return txt, hls


def stream_kind(hls: str) -> str:
    """clear = 加密清晰正片；decoy = 明文模糊诱饵流；unknown = 判不了。"""
    if not hls:
        return "unknown"
    try:
        txt, _ = variant_text(hls)
    except Exception:
        return "unknown"
    if "#EXT-X-KEY" in txt:
        return "clear"
    if "#EXTINF" in txt:
        return "decoy"
    return "unknown"
