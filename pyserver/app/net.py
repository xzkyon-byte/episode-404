"""出站网络层：所有对外请求都从这里走。

为什么单独抽一层（不是为了好看）：

1. **服务器可能在境内**。dramlyx / narto 都在境外，境内机器直连大概率超时或被 CloudFront
   按国家 403。urllib 只认 `HTTP(S)_PROXY` 环境变量，且 **socks5:// 直接报
   `unknown url type`**——不自己接管，用户填了代理也是白填。
2. **本地请求不能走代理**。服务自身探活、`/api` 自检打的是 `127.0.0.1`，代理没配好
   时会被绕进去，表现为「服务起来了但自检失败」，极难排查。
3. **调用点分散**在 site / auth / narto / yourchannel / narto_daily / watchdog 六个文件，
   每处各写一遍代理必然漏；漏掉的那条就是「其他都通，只有某某不通」。

所以：统一 `net.urlopen(req, timeout=...)`，代理规则只在这里解析一次。

配置（全部环境变量，见 deploy/env.example）：

```
PROXY=http://127.0.0.1:7890        # 全局出站代理，空 = 直连
PROXY_RULES=narto-drama.com=socks5h://127.0.0.1:7891;dramlyx.com=http://...
NO_PROXY=127.0.0.1,localhost,::1   # 这些主机永不代理（默认已含本地）
NET_TIMEOUT=40                     # 默认超时秒数（调用点可覆盖）
```

`socks5://` 与 `socks5h://` 需要 `pip install PySocks`（`deploy/install.sh` 会尝试装）；
没装时会在启动横幅里明确报出来，而不是等到下载才炸。
"""
from __future__ import annotations

import http.client
import ipaddress
import urllib.parse
import urllib.request
from typing import Iterable

from . import config

try:                                    # PySocks 是可选的，只给 socks5 用
    import socks as _socks              # type: ignore
    _SOCKS_OK = _socks is not None and hasattr(_socks, "socksocket")
except Exception:                       # pragma: no cover - 环境相关
    _socks = None
    _SOCKS_OK = False

_LOCAL = ("127.0.0.1", "localhost", "::1", "0.0.0.0")


class ProxyError(RuntimeError):
    """代理配置有问题（格式、缺 PySocks、连不上）。"""


# ---------------- 规则解析 ----------------

def _parse_rules(raw: str) -> list[tuple[str, str]]:
    """`a.com=http://x;b.com=socks5h://y` → [(a.com, http://x), ...]，按后缀长度倒序。

    **代理值为空也是有效规则**：`cdn.com=` 表示「这个域名强制直连」，
    其余域名再走全局 PROXY。境内机器常用它让视频 CDN 直连、只代理 API，
    既省代理流量又避免大文件走代理被限速。
    """
    out: list[tuple[str, str]] = []
    for part in (raw or "").replace("\n", ";").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        host, _, proxy = part.partition("=")
        host = host.strip().lower().lstrip("*.")
        if not host:
            continue
        out.append((host, proxy.strip()))
    out.sort(key=lambda x: -len(x[0]))          # 最长后缀优先
    return out


def _no_proxy_list() -> list[str]:
    raw = (config.NO_PROXY or "").replace(" ", ",")
    items = [x.strip().lower() for x in raw.split(",") if x.strip()]
    for h in _LOCAL:                            # 本地主机恒定排除
        if h not in items:
            items.append(h)
    return items


def _bypass(host: str) -> bool:
    host = (host or "").lower().split(":")[0]
    for item in _no_proxy_list():
        if item == "*":
            return True
        if "/" in item:                       # 内网段（10.0.0.0/8 之类）
            try:
                if ipaddress.ip_address(host) in ipaddress.ip_network(item, strict=False):
                    return True
            except ValueError:                # host 是域名，不是 IP
                pass
            continue
        item = item.split(":")[0]
        if host == item or host.endswith("." + item.lstrip("*.")):
            return True
    return False


def pick(url: str) -> str:
    """这个 URL 该走哪个代理；返回 '' 表示直连。"""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return ""
    if not host or _bypass(host):
        return ""
    for suffix, proxy in _parse_rules(config.PROXY_RULES):
        if host == suffix or host.endswith("." + suffix):
            return proxy
    return (config.PROXY or "").strip()


# ---------------- opener 构造 ----------------

class _Socks5Connection(http.client.HTTPConnection):
    """走 SOCKS5 的 HTTP 连接。HTTPS 用下面的 TLS 版本，**不能**直接继承这个。"""

    def __init__(self, host, port=None, timeout=None, proxy=None, **kw):
        self._px = proxy or {}
        super().__init__(host, port, timeout=timeout, **kw)

    def connect(self) -> None:
        self.sock = _socks_socket(self._px, self.host, self.port, self.timeout)


class _Socks5TLSConnection(http.client.HTTPSConnection):
    """socks5 + https。

    注意：**必须**继承 HTTPSConnection 而不是 HTTPConnection —— urllib 的
    `do_open(..., context=...)` 会把 `context` 透传给构造函数，HTTPConnection
    没有这个参数，直接 TypeError（踩过：报 "unexpected keyword argument 'context'"）。
    """

    def __init__(self, host, port=None, timeout=None, proxy=None, **kw):
        self._px = proxy or {}
        super().__init__(host, port, timeout=timeout, **kw)

    def connect(self) -> None:
        self.sock = _socks_socket(self._px, self.host, self.port, self.timeout)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


def _socks_socket(px: dict, host: str, port: int, timeout):
    if not _SOCKS_OK:
        raise ProxyError(
            "配置了 socks5 代理，但没装 PySocks：pip3 install PySocks\n"
            "（Clash / mihomo 的混合端口同时支持 http，也可以把地址改成 http://…）"
        )
    s = _socks.socksocket()
    s.set_proxy(_socks.SOCKS5, px["host"], px["port"],
                rdns=px.get("rdns", True),
                username=px.get("user"), password=px.get("pass"))
    s.settimeout(timeout)
    s.connect((host, port))
    return s


class _Socks5Handler(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    """把 http/https 请求接到 SOCKS5；ProxyHandler 不支持 socks，只能自己接。"""

    def __init__(self, proxy: dict):
        urllib.request.HTTPHandler.__init__(self)
        urllib.request.HTTPSHandler.__init__(self)
        self._px = proxy

    def http_open(self, req):
        return self.do_open(
            lambda host, **kw: _Socks5Connection(host, proxy=self._px, **kw), req)

    def https_open(self, req):
        return self.do_open(
            lambda host, **kw: _Socks5TLSConnection(host, proxy=self._px, **kw), req)


def _socks_spec(proxy: str) -> dict:
    p = urllib.parse.urlparse(proxy if "://" in proxy else "socks5://" + proxy)
    if not p.hostname:
        raise ProxyError(f"代理地址看不懂：{proxy}")
    return {
        "host": p.hostname,
        "port": p.port or 1080,
        # socks5h / socks5 都默认让代理解析 DNS：境内 DNS 污染时这是必须的
        "rdns": p.scheme.lower() in ("socks5h", "socks5", "socks4a", ""),
        "user": urllib.parse.unquote(p.username) if p.username else None,
        "pass": urllib.parse.unquote(p.password) if p.password else None,
    }


_cache: dict[str, urllib.request.OpenerDirector] = {}


def _build(proxy: str, extra: Iterable = ()) -> urllib.request.OpenerDirector:
    """按代理串构造 opener。`extra` 是调用方自带的 handler（例如禁跟随重定向）。"""
    extra = tuple(extra)
    proxy = (proxy or "").strip()
    if not proxy:
        # ProxyHandler({}) 显式关掉环境变量继承：不然宿主机上一个 ALL_PROXY
        # 就能把「我要直连」的意图悄悄推翻
        return urllib.request.build_opener(urllib.request.ProxyHandler({}), *extra)
    scheme = urllib.parse.urlparse(proxy if "://" in proxy else "http://" + proxy).scheme.lower()
    if scheme.startswith("socks"):
        # 必须显式塞一个空的 ProxyHandler：不塞的话 build_opener 会加默认的
        # ProxyHandler()，它读环境变量，于是请求先被环境里的 HTTP_PROXY 接走，
        # socks 配置形同虚设（踩过：socks 握手成功但目标地址是 127.0.0.1:2026）。
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _Socks5Handler(_socks_spec(proxy)), *extra)
    if scheme not in ("http", "https"):
        raise ProxyError(f"不支持的代理协议 {scheme}：只能是 http / https / socks5 / socks5h")
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy}), *extra)


def opener_for(url: str, *extra) -> urllib.request.OpenerDirector:
    """取该 URL 对应的 opener（带缓存）。自带 handler 时不缓存。"""
    proxy = pick(url)
    if extra:
        return _build(proxy, extra)
    if proxy not in _cache:
        _cache[proxy] = _build(proxy)
    return _cache[proxy]


def opener(*extra) -> urllib.request.OpenerDirector:
    """给需要自定义 handler 的老代码用（如 narto_daily 的禁重定向 opener）。

    注意：这种 opener 用**全局**代理规则，不做按 URL 分流——它自己拿不到 URL 时
    只能这样。调用点少且都是同一批域名，够用。
    """
    return _build(config.PROXY or "", extra)


def urlopen(req, timeout: float | None = None, *extra):
    """替代 urllib.request.urlopen。参数兼容 Request 对象与纯 URL 字符串。"""
    url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
    op = opener_for(url, *extra)
    if timeout is None:
        return op.open(req, timeout=config.NET_TIMEOUT)
    return op.open(req, timeout=timeout)


def install() -> None:
    """把「按 URL 分流」装成全局 opener。

    装了之后，即使某处仍直接写 `urllib.request.urlopen(...)`（第三方库、以后新加的
    代码），也会自动经过这里，不会绕过代理。
    """
    if config.PROXY:
        urllib.request.install_opener(_build(config.PROXY))
    else:
        urllib.request.install_opener(_build(""))


# ---------------- 自检 / 展示 ----------------

def info() -> dict:
    """当前出站配置（给 `/api/net` 和排错用；不含明文密码）。"""
    rules = _parse_rules(config.PROXY_RULES)
    return {
        "proxy": _mask(config.PROXY) if config.PROXY else "",
        "rules": [{"host": h, "proxy": _mask(p) if p else "direct"} for h, p in rules],
        "noProxy": _no_proxy_list(),
        "socksReady": _SOCKS_OK,
        "timeout": config.NET_TIMEOUT,
        "describe": describe(),
    }


def describe() -> str:
    """启动横幅用的一行说明。"""
    rules = _parse_rules(config.PROXY_RULES)
    if not config.PROXY and not rules:
        return "直连（未配置代理）"
    bits = []
    if config.PROXY:
        bits.append(f"全局 {_mask(config.PROXY)}")
    if rules:
        bits.append("按域名 " + ", ".join(
            f"{h}→{_mask(p) if p else '直连'}" for h, p in rules[:3])
            + ("…" if len(rules) > 3 else ""))
    if any((p or "").startswith("socks") for p in [config.PROXY] + [r[1] for r in rules]) and not _SOCKS_OK:
        bits.append("!! socks5 需要 PySocks（未安装）")
    return " / ".join(bits)


def _mask(proxy: str) -> str:
    """日志里不打印代理的账号密码。"""
    p = urllib.parse.urlparse(proxy if "://" in proxy else "http://" + proxy)
    if p.username or p.password:
        netloc = f"{p.hostname}:{p.port}" if p.port else str(p.hostname)
        return f"{p.scheme}://***@{netloc}"
    return proxy


def probe(url: str, timeout: float = 8.0) -> dict:
    """单条连通性探测：不抛异常，返回结构化结果（preflight / 诊断接口用）。"""
    import socket
    import time

    t0 = time.time()
    proxy = pick(url)
    out = {"url": url, "proxy": _mask(proxy) if proxy else "", "ok": False,
           "status": 0, "ms": 0, "dns_ms": 0, "error": ""}
    host = (urllib.parse.urlparse(url).hostname or "")
    try:
        t = time.time()
        socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
        out["dns_ms"] = int((time.time() - t) * 1000)
    except Exception as e:
        out["error"] = f"DNS 解析失败: {e}"
        out["ms"] = int((time.time() - t0) * 1000)
        return out
    try:
        req = urllib.request.Request(url, headers={"User-Agent": config.UA})
        with urlopen(req, timeout=timeout) as r:
            out["status"] = int(getattr(r, "status", 0) or 0)
            out["ok"] = 200 <= out["status"] < 400
    except urllib.error.HTTPError as e:
        out["status"] = int(e.code)
        # 401/403 说明「网络通，只是要鉴权/被地区策略挡」——这已经比超时有用
        out["ok"] = int(e.code) in (401, 403, 404, 410)
        out["error"] = f"HTTP {e.code}"
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"[:160]
    out["ms"] = int((time.time() - t0) * 1000)
    return out
