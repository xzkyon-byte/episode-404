"""Narto 渠道：ReelShort 官方 CDN 的镜像站。

与 dramlyx 的关键差异（都实测过，改之前先看这里）：

1. **无 `#EXT-X-KEY` 是正常态**。它直接给明文 m3u8，分片是 ReelShort 的
   `static.vyntagetv.com/*.ts`，不加密也不是诱饵 —— 所以 `unkeyed_is_decoy = False`。
2. **集地址在 SSR 里**。详情页任意一集的播放页 `/detail/watch/<slug>/<n>` 的
   `episodeItemsRaw` 数组里嵌着**全部集**的 `play_url`；必须按 `number == seq`
   精确匹配，取「第一条」会把所有集都提成 EP1（老坑）。
3. **轻挑战 cookie**。无 cookie 时站点返回 1.7KB 的「Checking your browser」页，
   自己写个 `nd_ck=<随机串>` 就过，不需要用户填任何凭据。
4. **地址寿命约 12 小时**（payload 里 exp），比 dramlyx 的 10 分钟宽，
   但仍按「下载前现场取」统一处理。
"""
from __future__ import annotations

import concurrent.futures
import html
import json
import random
import re
import string
import time
import urllib.error
import urllib.parse
import urllib.request

from .. import config, net

from .base import Channel

HOST = "narto-drama.com"
BASE = "https://" + HOST

# 媒体域名（分片与 source playlist 都在这两个域上）
MEDIA_HOSTS = ("stream-e1.nartodrama-api.online", "cdn.nartodrama-api.online",
               "img.nartodrama-api.online", "static.vyntagetv.com",
               # 少数剧的封面直挂 ReelShort 图床（如 1-bonus-bought-the-whole-company-for-1），
               # 不在白名单里会被 /api/cover 判成 bad cover url → 卡片裂图
               "zshipubcf.farsunpteltd.com",
               # Hot/New 分栏里的 provider 剧（AnyReel 等）走 voddrama 的 vod CDN，
               # 不加进来 /api/hls 会判 bad media url → 预览黑屏、下载取不到分片
               "videoint.voddrama.com")

# 封面图床白名单：narto 自己的目录页把封面**原样外链**到各家上游的图床
# （一部剧一个来源，同一个库里能出现十几个域名）。这些域名不是正片 CDN，
# 只用于取缩略图，所以单独放一份、给 /api/cover 用。
#
# 这份名单不是拍脑袋写的：是从 web/catalog/narto.json 的 62.8 万条里
# 统计出来的全部「未被 media_hosts 覆盖」的封面域名（2026-12 实测 2561 条受影响）。
# 站点新接一家上游就会出现新域名 —— 那时卡片会重新变成「无封面」，
# 症状很直白：抓新热之后新剧卡片一片空白，按报错 `bad cover url` 查这条即可。
COVER_HOSTS = (
    "anyreel.app",              # AnyReel 上游（抓新热 provider 主力，anyoss.anyreel.app）
    "kalostv.com",              # Kalo（cdnts.kalostv.com）
    "tiktokcdn.com",            # TikTok 图床（p16/p19-common-sign）
    "cubetv.cc",                # CubeTV（static-aka / static-hw）
    "shortpeak.biz",
    "solona.tv",
    "dreameshort.com",
    "vigloo.com",
    "minutedrama.com",
    "cloudfront.net",           # 两家直接挂 CloudFront
    "getgalatea.com",
    "storeel.app",
    "serealshort.com",
    "bestshorts.tv",
    "cinerrashort.com",
    "snap-shorts.com",
    "farsunpteltd.com",         # ReelShort 系（含 realpubcf 子域）
)

_RE_SLUG = re.compile(r"/detail/watch/([A-Za-z0-9_\-]+)")
_RE_ITEMS = re.compile(r"episodeItemsRaw\s*=\s*\[")
_RE_LD = re.compile(r'<script type="application/ld\+json">([\s\S]*?)</script>')
# 播放页里签发的 refresh-source 上下文令牌（站点自己的播放器补源时用）
_RE_RS_TOKEN = re.compile(r"const\s+refreshSourceContextToken\s*=\s*\"([^\"]+)\"")

_ck = "".join(random.choices(string.ascii_lowercase + string.digits, k=16))


def _headers(url: str) -> dict:
    h = {"User-Agent": config.UA,
         "Accept": "application/json, text/html, */*",
         "Accept-Language": "en-US,en;q=0.9"}
    if HOST in url or "nartodrama" in url:
        # 过轻挑战：站点只要看到这个 cookie 就放行
        h["Cookie"] = "nd_ck=" + _ck
        h["Referer"] = BASE + "/"
    return h


def _fetch(url: str, *, timeout: int = 40) -> bytes:
    req = urllib.request.Request(url, headers=_headers(url))
    try:
        with net.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise RuntimeError(f"该剧不存在（404）：{url[:100]}")
        raise RuntimeError(f"HTTP {e.code} {url[:100]}")
    except Exception as e:
        raise RuntimeError(f"{type(e).__name__}: {e}")


def _html(url: str) -> str:
    return _fetch(url).decode("utf-8", "replace")


# ---- SSR 解析缓存：同一个 slug 的 episodeItemsRaw 5 分钟内复用 ----
_cache: dict[str, tuple[float, list[dict]]] = {}
_CACHE_TTL = 300
# 站点播放页签发的 refresh-source 令牌；跟着 SSR 一起缓存（同一份 HTML）
_ctx: dict[str, tuple[float, str]] = {}
# 补源结果缓存：站点的 play_url 有时效，别拿几小时前的 URL 一直用
_rs_cache: dict[tuple[str, int], tuple[float, str]] = {}
_RS_TTL = 1800
# 站点播放器自己走的补源端点（主站被 nginx 403，必须走 edge 子域）
_RS_BASE = "https://nartodrama.com/e/rs"


def _token_of(slug: str, force: bool = False) -> str:
    """取播放页签发的 refresh-source 令牌（页面每次渲染都会重新签一个）。"""
    now = time.time()
    hit = _ctx.get(slug)
    if hit and not force and now - hit[0] < _CACHE_TTL:
        return hit[1]
    page = _html(f"{BASE}/detail/watch/{urllib.parse.quote(slug)}/1?lang=en-US")
    m = _RE_RS_TOKEN.search(page)
    token = m.group(1).replace("\\/", "/") if m else ""
    if token:
        _ctx[slug] = (now, token)
    return token


def _refresh_one(slug: str, seq: int, token: str, force: bool = False) -> str:
    """走站点自己的 refresh-source 补一条播放地址（不是绕锁：这是播放器本身的补源接口）。

    站点 SSR 里 play_url 经常是空串、is_playable=false，但真实用户在网页上点播放时，
    播放器会拿页面签发的 rs_ctx 调这个接口，从服务端拿到新的 stream URL。我们照做即可。
    """
    key = (slug, seq)
    now = time.time()
    hit = _rs_cache.get(key)
    if hit and not force and now - hit[0] < _RS_TTL:
        return hit[1]
    u = (f"{_RS_BASE}/detail/watch/{urllib.parse.quote(slug)}/{seq}/refresh-source"
         f"?lang=en-US&force=1&rs_ctx={urllib.parse.quote(token)}")
    req = urllib.request.Request(u, headers={
        **_headers(u),
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json, text/plain, */*",
    })
    try:
        with net.urlopen(req, timeout=60) as r:
            obj = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return ""
    if not isinstance(obj, dict) or obj.get("ok") is not True:
        return ""
    url = str(obj.get("play_url") or obj.get("direct_play_url") or "")
    if url:
        _rs_cache[key] = (now, url)
    return url


def _items_of(slug: str, force: bool = False) -> list[dict]:
    now = time.time()
    hit = _cache.get(slug)
    if hit and not force and now - hit[0] < _CACHE_TTL:
        return hit[1]
    html = _html(f"{BASE}/detail/watch/{urllib.parse.quote(slug)}/1?lang=en-US")
    m = _RE_RS_TOKEN.search(html)
    if m:
        _ctx[slug] = (now, m.group(1).replace("\\/", "/"))
    m = _RE_ITEMS.search(html)
    if not m:
        raise RuntimeError(f"没在页面里找到集数据（{slug}）—— 站点结构可能变了")
    try:
        arr, _ = json.JSONDecoder().raw_decode(html[m.end() - 1:])
    except Exception as e:
        raise RuntimeError(f"集数据解析失败：{e}")
    if not isinstance(arr, list) or not arr:
        raise RuntimeError("集数据为空")
    _cache[slug] = (now, arr)
    return arr


def _seq_of(e: dict) -> int:
    """集号口径：以 route_episode_number（链接里的槽位）为准。

    站点偶发把某一集的 `number` 写成垃圾值（实测 387 集那部的最后一集
    `number: 999`），用 number 当集号会凭空多出一个 999 集、还和 epCount 对不上。
    """
    for k in ("route_episode_number", "number"):
        try:
            v = int(e.get(k) or 0)
        except Exception:
            v = 0
        if v > 0:
            return v
    return 0


def _play_of(e: dict) -> str:
    """取这一集的播放地址：优先 m3u8，其次整文件直链。

    有一部分剧 `play_url` 是空串、`is_playable` 也是 false，但 `direct_play_url`
    给了 `…/nd4/<id>/<ep>/epN-xxxx.mp4`（实测 My Divorce Made Me a Billionaire
    54 集全是这样）。只看 play_url 会把整部剧判成「不可下载」。
    """
    return str(e.get("play_url") or e.get("direct_play_url") or "")


def _clean_title(t: str) -> str:
    # 必须先解 HTML 实体：og:title 里带引号的剧名长这样
    # content="&quot;CONTRACT MAID: Ex-Fiance Comes Knocking &quot;"，
    # 不解就会把 &quot; 当成剧名的一部分写进文件夹（实测真出现过）
    t = _unescape(t)
    t = t.strip()
    # 站点标题常被包成 " 剧名 " 或带弯引号，去掉首尾引号与空白
    t = t.strip('"“”\'').strip()
    t = re.sub(r"\s*-\s*Free Streaming\s*$", "", t, flags=re.I)
    t = re.sub(r"\s*\(\d{4}\)\s*$", "", t)          # 去掉年份后缀
    return t.strip().strip('"“”').strip() or "Untitled"


def _unescape(s: str) -> str:
    # 站点混用命名实体与数字实体（`&#039;` 这种带前导 0 的写法，手写 replace 会漏），
    # 统一交给 html.unescape
    s = html.unescape(s or "")
    return re.sub(r"\s+", " ", s).strip()


# og:description / JSON-LD 里都会在简介后面接一段站点口号，得切掉
_SITE_TAIL = re.compile(r"\s*Narto\s+Drama\s*-\s*Watch Short Dramas.*$", re.I | re.S)


def _seo_block(html: str) -> str:
    """取详情页的 SEO 段（比 og:description 长，且不含站点口号）。"""
    m = re.search(r'<section class="detail-seo-block"[\s\S]*?</section>', html)
    return m.group(0) if m else ""


def _synopsis_of(html: str) -> str:
    blk = _seo_block(html)
    syn = ""
    if blk:
        # <strong>Synopsis 剧名:</strong> 后面的正文，到 </p> 结束
        m = re.search(r"<strong>\s*Synopsis[^<]*</strong>([\s\S]*?)</p>", blk, re.I)
        if m:
            syn = _unescape(re.sub(r"<[^>]+>", " ", m.group(1)))
    if not syn:
        m = re.search(r'property="og:description" content="([^"]*)"', html)
        syn = _unescape(m.group(1)) if m else ""
    syn = _SITE_TAIL.sub("", syn)
    # 站点自己会截断到「...」，留个省略号比硬留半句好读
    syn = re.sub(r"\s*(?:\.\.\.|…)+\s*$", "…", syn)
    return syn.strip()


def _tags_of(html: str) -> list[str]:
    """Related tags 在 SEO 段里，页脚那堆 /tag/ 是全站标签云，不能要。

    站点原文带 `#`（`#Mafia`），前端已经有一层「标签：」前缀，
    留着会显示成「标签：#Mafia / #Erotic」，所以这里就去掉。
    """
    blk = _seo_block(html)
    if not blk:
        return []
    m = re.search(r"Related tags:\s*([\s\S]*?)(?:</p>|</section>)", blk, re.I)
    if not m:
        return []
    out = []
    for t in re.findall(r'<a[^>]+href="[^"]*/tag/[^"]*"[^>]*>([^<]+)</a>', m.group(1)):
        t = _unescape(t).lstrip("#").strip()
        if t and t not in out:
            out.append(t)
    return out


def _categories_of(html: str) -> list[str]:
    """Narto 详情页没有结构化分类；正文里偶尔有 Genres 链接，有就收。"""
    blk = _seo_block(html)
    if not blk:
        return []
    out = []
    for t in re.findall(r'<a[^>]+href="[^"]*/(?:genre|category)/[^"]*"[^>]*>([^<]+)</a>', blk):
        t = _unescape(t)
        if t and t not in out:
            out.append(t)
    return out


class NartoChannel(Channel):
    id = "narto"
    name = "Narto"
    label = "镜像 · 明文正片"
    color = "#00e5ff"
    site = BASE
    has_auth = False          # 自己处理挑战 cookie，不用用户填
    unkeyed_is_decoy = False  # 明文就是正片
    # 站点完全没有上架时间（首页/详情正文、搜索 JSON、JSON-LD、sitemap 都查过），
    # 所以 createdAt 用「首次收录时间」，前端文案显示「收录」
    date_kind = "seen"
    # 首页 ?page=N 每页 24 部（ld+json）。实测：page=12000 还是德语剧、page=20000 印尼语、
    # page=25000 还有新剧、page=27000 仍有、**page=28000 起 ld+json 完全解析不出东西**
    # → 真末页就在 2.7 万页附近，全站约 66 万条（11 种语言的正片镜像）。
    # 所以页数上限必须放到末页之外，否则会在某一页硬停、把半库当成全库（以前 120 页 = 2809 部）。
    # 16 路并发实测 ~8 页/秒，跑完约 55 分钟；中途断开有续抓点，不会白跑。
    crawl_page = 24
    crawl_delay = 0.25
    crawl_max_pages = 28000
    crawl_workers = 16
    # 没有「限时免费池」这个概念：全站可下
    caps = {"free": False, "all": True, "resolve": True, "download": True}
    media_hosts = tuple(h for h in MEDIA_HOSTS) + (HOST, "nartodrama-api.online")
    cover_hosts = tuple(COVER_HOSTS) + (HOST,)
    detail_url = BASE + "/detail/watch/{slug}?lang=en-US"
    probe_url = BASE + "/"

    # ---------------- 列表 ----------------
    def _ld_items(self, url: str) -> list[dict]:
        html = _html(url)
        for block in _RE_LD.findall(html):
            try:
                obj = json.loads(block)
            except Exception:
                continue
            ents = (((obj.get("mainEntity") or {}).get("itemListElement")) or [])
            if not ents:
                continue
            out = []
            for e in ents:
                u = str(e.get("url") or "")
                sm = _RE_SLUG.search(u)
                if not sm:
                    continue
                img = str(e.get("image") or "")
                if img.startswith("/"):
                    img = BASE + img
                out.append({"slug": sm.group(1), "title": _clean_title(str(e.get("name") or "")),
                            "cover": img})
            if out:
                return out
        return []

    def _search_items(self, q: str) -> list[dict]:
        """搜索端点直接返回 JSON（不是 HTML），所以不能走 _ld_items 找 JSON-LD。

        实测：`/search?q=fatal` 回 `{"ok":true,"items":[{id,title,poster_url,url,...}]}`，
        条目 url 形如 `/detail/watch/fatal-marriage?lang=en-US&from=search`。
        """
        url = f"{BASE}/search?q={urllib.parse.quote(q)}&lang=en-US"
        txt = _html(url).strip()
        obj = None
        if txt[:1] in "{[":
            try:
                obj = json.loads(txt)
            except Exception:
                obj = None
        if isinstance(obj, dict) and isinstance(obj.get("items"), list):
            out = []
            for e in obj["items"]:
                sm = _RE_SLUG.search(str(e.get("url") or ""))
                if not sm:
                    continue
                img = str(e.get("poster_url") or "")
                if img.startswith("/"):
                    img = BASE + img
                out.append({"slug": sm.group(1),
                            "title": _clean_title(str(e.get("title") or "")),
                            "cover": img})
            return out
        # 万一站点以后改成 SSR 渲染，回退到 JSON-LD 解析
        return self._ld_items(url)

    def list_dramas(self, sort: str = "latest", offset: int = 0,
                    limit: int = 48, q: str = "") -> dict:
        page_size = 24
        items: list[dict] = []
        if q:
            items = self._search_items(q)
            has_more = False
        else:
            # 站点只做 ?page=N 翻页，每页 24 条；按 offset 折算页码
            start_page = offset // page_size + 1
            need = max(1, (limit + page_size - 1) // page_size)
            for p in range(start_page, start_page + need):
                raw = self._ld_items(f"{BASE}/?lang=en-US&page={p}")
                if not raw:
                    has_more = False
                    break
                items.extend(raw)
                # 站点分页极深（实测 page=25000 仍有新剧），而且个别页会少一条
                # （page=64 只有 23 条）。以前拿「本页是否满 24」判末页，会在
                # 第 63 页就误判抓完（只剩 1514 部）。改成「本页是否还有条目」，
                # 真末页是 ld+json 完全解析不出东西（page=30000 只剩 5 个推荐位）。
                has_more = bool(raw)
                if not has_more:
                    break
            items = items[offset % page_size:]
        if not items:
            return {"items": [], "total": 0, "has_more": False, "total_unknown": True}
        out = []
        for it in items[:limit]:
            out.append({
                "id": it["slug"], "slug": it["slug"], "title": it["title"],
                "cover": it["cover"],
                "epCount": 0, "freeCount": 0, "payMode": "free",
                "vip": False, "heat": 0, "createdAt": 0,
            })
        # 站点只有 ?page=N，没有「总共有多少部」；total 不能拿当前页长度冒充
        return {"items": out, "total": 0, "has_more": has_more, "total_unknown": True}

    # ---------------- 详情 ----------------
    def parse_key(self, url: str) -> str | None:
        u = (url or "").strip()
        m = _RE_SLUG.search(u)
        if m:
            return m.group(1)
        if u.startswith("narto:"):
            return u[6:].strip() or None
        # 裸 slug（含连字符、且不是 dramlyx 的 d-xxxxxxx / drama-uuid）
        if re.fullmatch(r"[A-Za-z0-9_\-]{3,}", u) and not re.fullmatch(r"d-[0-9a-zA-Z]{6,}", u):
            return u
        return None

    def resolve(self, key: str) -> dict:
        slug = key
        html = _html(f"{BASE}/detail/watch/{urllib.parse.quote(slug)}?lang=en-US")

        mt = re.search(r'property="og:title" content="([^"]*)"', html) or \
            re.search(r"<title>([^<]*)</title>", html)
        title = _clean_title(mt.group(1) if mt else slug)

        mc = re.search(r'property="og:image" content="([^"]*)"', html)
        cover = (mc.group(1) if mc else "").replace("&amp;", "&")
        if cover.startswith("/"):
            cover = BASE + cover

        syn = _synopsis_of(html)
        tags = _tags_of(html)
        cats = _categories_of(html)

        # 集数：取详情页里最大的分集链接序号
        nums = [int(x) for x in re.findall(re.escape(slug) + r"/(\d+)\?", html)]
        ep_count = max(nums) if nums else 0

        return {"id": slug, "slug": slug, "title": title, "cover": cover,
                "synopsis": syn, "tags": tags, "categories": cats, "epCount": ep_count,
                "payMode": "free", "url": f"{BASE}/detail/watch/{slug}?lang=en-US"}

    def episodes(self, drama_id: str) -> list[dict]:
        slug = drama_id
        arr = _items_of(slug)
        # SSR 的 play_url 是「详情页渲染那一刻的缓存」，大量集是空的/过期的。
        # 网页播放器遇到空源会拿页面签发的 rs_ctx 调 refresh-source 现场补源，
        # 我们必须照做，否则会把一大半正常集误判成「地址未放出」。
        need = []
        for e in arr:
            seq = _seq_of(e)
            if seq <= 0:
                continue
            if (not _play_of(e)) or (e.get("is_playable") is False and not e.get("direct_play_url")):
                need.append(seq)
        refreshed: dict[int, str] = {}
        if need:
            token = _token_of(slug)
            if token:
                # 20~50 集全串行补源会让「解析」卡十几秒，4 路并发即可
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                    futures = {pool.submit(_refresh_one, slug, seq, token): seq for seq in need}
                    for f in concurrent.futures.as_completed(futures):
                        seq = futures[f]
                        try:
                            refreshed[seq] = f.result() or ""
                        except Exception:
                            refreshed[seq] = ""
        out = []
        for e in arr:
            seq = _seq_of(e)
            if seq <= 0:
                continue
            play = _play_of(e) or refreshed.get(seq, "")
            # 有直链/补源结果就算能下，别被 is_playable=false 挡住
            locked = not play
            out.append({"seq": seq, "id": f"{slug}|{seq}", "dur": 0, "locked": bool(locked)})
        out.sort(key=lambda x: x["seq"])
        return out

    # ---------------- 播放 ----------------
    def play(self, ep_id: str) -> dict:
        """ep_id 形如 `<slug>|<seq>`；返回该集的 play_url。

        缓存的数组多半还在有效期内；若取到空就强制刷新一次页面。
        """
        if "|" not in ep_id:
            raise RuntimeError(f"narto 集标识格式不对：{ep_id}")
        slug, _, seqs = ep_id.partition("|")
        seq = int(seqs) if seqs.isdigit() else 0
        for attempt in (1, 2):
            force = attempt == 2
            arr = _items_of(slug, force=force)
            token = _token_of(slug, force=force)
            for e in arr:
                # 必须和 episodes() 用同一个集号口径，否则选集下载会「找不到那一集」
                if _seq_of(e) != seq:
                    continue
                play = _play_of(e)
                if play:
                    return {"hls": play, "anon": True, "locked": False}
                if token:
                    fresh = _refresh_one(slug, seq, token, force=force)
                    if fresh:
                        return {"hls": fresh, "anon": True, "locked": False}
        return {"hls": "", "anon": True, "locked": True}

    def get_bytes(self, url: str, **kw) -> bytes:
        return _fetch(url, timeout=int(kw.get("timeout") or 60))

    def media_range(self, url: str, start: int, end: int | None = None
                    ) -> tuple[bytes, int]:
        """narto 的整文件直链（`direct_play_url`）支持 Range：按段取，别整部读进内存。"""
        h = _headers(url)
        h["Range"] = f"bytes={start}-{'' if end is None else end}"
        req = urllib.request.Request(url, headers=h)
        with net.urlopen(req, timeout=60) as r:
            body = r.read()
            total = 0
            m = re.search(r"/(\d+)\s*$", r.headers.get("Content-Range") or "")
            if m:
                total = int(m.group(1))
            elif r.headers.get("Content-Length") and start == 0:
                total = int(r.headers["Content-Length"])
            return body, total

    # ---------------- 封面/媒体域名判定 ----------------
    @staticmethod
    def owns(url: str) -> bool:
        try:
            host = urllib.parse.urlparse(url).hostname or ""
        except Exception:
            return False
        return host in MEDIA_HOSTS or host == HOST or host.endswith(".nartodrama-api.online")
