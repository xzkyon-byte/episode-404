"""YourChannel 渠道：yourchannel.ai（uni-app H5 / api.yourwebnovel.com）。

实测要点（2026-12-09，接入前逐条验证过）：

1. **匿名可读，不用登录**。API 基址 `https://api.yourwebnovel.com/yourchannel`
   是从首页注入脚本 `startInitialEpisodeRequest` 里抠出来的。请求带
   `platform: H5` + `Request-Time` + `content-type: application/json` 即可，
   `Authorization` 留空也放行（站点自己的补登流程只在 401 时才触发）。
2. **两套取址端点**：
   - `/app/playlet/v4/{id}` → 剧详情 + 首集（首屏预取用）
   - `/app/playlet/v3/{id}?pageNo=1&pageSize=100` → 全集列表，一页装下
3. **免费/付费由服务端明确标记**：剧级 `beginFeeNo` 是分界线，
   每集 `unlocked` + `price`。`serialNo < beginFeeNo` 且 `price=0` → `unlocked=true`。
   本渠道的 `episodes()` **如实上报** `locked = not unlocked`，
   下载器据此只取服务端已授权的集，锁定集跳过（不绕过）。
4. **流是明文正片**：`m3u8Url` / `mp4Url` 都在 `yc-static.ycbdabroad.com`，
   无 `#EXT-X-KEY`、无需 Referer、直接 200 → `unkeyed_is_decoy = False`。
   取址优先返回 m3u8Url（下载引擎吃 m3u8，并发拉分片后 ffmpeg 转封装）。
5. **无水印**：抽 5 帧确认无平台 logo，去水印规则不适用（那是 Narto/ReelShort 专属）。
6. **目录**：全量走 `/app/playlet/pagePlaylet?pageNo=N&pageSize=M`
   （实测 total=5694，与 sitemap 的 5694 个 id 完全对上；pageSize 上限 200，
   记录里自带 title / coverImage / episodeCount / views / createTime /
   actualPublishTime / tags_dictText / beginFeeNo，**不用再逐个补详情**）。
   ⚠️ 别再用 `/app/home/position/data?positionCode=ShortDrama`——那是首页运营位，
   5 个栏目（Recommend Creator / POP / NEW / Most Popular / Premium Content）
   去重后只有 **34 部**，早期版本把它当目录，所以「抓全量」永远只有 34 部。
   该接口不吃 keyword / tagId / orderBy，搜索与热度排序只能本地做（见 `_all_items`）。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from .. import config, net
from .base import Channel

HOST = "api.yourwebnovel.com"
BASE = "https://" + HOST + "/yourchannel"
SITE = "https://yourchannel.ai"

# 媒体/封面域名：m3u8 与分片、MP4 在 yc-static；封面在 images，分集快照在 video
MEDIA_HOSTS = ("yc-static.ycbdabroad.com", "images.yourwebnovel.com",
               "video.yourwebnovel.com")

_RE_PLAYER = re.compile(r"(?:yourchannel\.ai)?/pagesSub/player\?.*?\bid=(\d+)")
_RE_SNOW = re.compile(r"^\d{15,20}$")   # 雪花 id（站点剧 id / 集 id 都是这个形状）


def _headers(url: str, *, accept: str = "application/json, text/plain, */*") -> dict:
    h = {
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"),
        "Accept": accept,
        "Accept-Language": "en-US",
        "Request-Time": str(int(time.time() * 1000)),
        "platform": "H5",
        "content-type": "application/json",
    }
    # 媒体域走浏览器头更稳；API 域不要 Referer（站点自身也不带）
    if any(h_host in url for h_host in MEDIA_HOSTS):
        h["Referer"] = SITE + "/"
    return h


def _fetch(url: str, *, timeout: int = 40, accept: str = "application/json, text/plain, */*") -> bytes:
    req = urllib.request.Request(url, headers=_headers(url, accept=accept))
    try:
        with net.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} {url[:100]}")
    except Exception as e:
        raise RuntimeError(f"{type(e).__name__}: {e}")


def _api(path: str, *, timeout: int = 40) -> dict:
    txt = _fetch(BASE + path, timeout=timeout).decode("utf-8", "replace")
    try:
        return json.loads(txt)
    except Exception:
        raise RuntimeError(f"API 返回非 JSON: {txt[:120]}")


def _ok(obj: dict) -> dict:
    if not isinstance(obj, dict) or obj.get("success") is not True or obj.get("code") != 200:
        msg = obj.get("message") if isinstance(obj, dict) else ""
        raise RuntimeError(f"API 失败: {msg or '未知错误'}")
    return obj.get("result") or {}


def _created_ms(s: str) -> int:
    """站点日期串 → 毫秒时间戳。实测格式 `2026-05-19 11:06:32`，
    个别字段可能带 T 或毫秒（`2026-05-19T11:06:32.000`），都兼容。"""
    t = (s or "").strip()
    if not t:
        return 0
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f",
                "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(t, fmt).timestamp() * 1000)
        except Exception:
            continue
    return 0


# ---- 上架日期：列表接口完全不带日期，只有 v4 详情有 actualPublishTime / createTime ----
# 目录只有 34 部（首页推荐位），首次补齐约 3 秒，之后走本地缓存，不再重复请求。
_DATES_FILE = None
_dates: dict[str, int] = {}
_dates_ready = False
_dates_lock = threading.Lock()


def _dates_path():
    global _DATES_FILE
    if _DATES_FILE is None:
        _DATES_FILE = config.DATA_DIR / "dates_yourchannel.json"
    return _DATES_FILE


def _dates_load() -> None:
    global _dates_ready
    with _dates_lock:
        if _dates_ready:
            return
        _dates_ready = True
        try:
            obj = json.loads(_dates_path().read_text(encoding="utf-8"))
            if isinstance(obj, dict):
                for k, v in obj.items():
                    try:
                        if int(v):
                            _dates[str(k)] = int(v)
                    except Exception:
                        continue
        except Exception:
            pass


def _dates_save() -> None:
    try:
        p = _dates_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(_dates, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        pass


def _date_from_detail(pid: str) -> int:
    """v4 详情取上架时间：actualPublishTime（实际发布）优先，其次 createTime。"""
    try:
        p = _ok(_api(f"/app/playlet/v4/{urllib.parse.quote(str(pid))}")).get("playlet") or {}
    except Exception:
        return 0
    for k in ("actualPublishTime", "scheduledPublishTime", "createTime"):
        ms = _created_ms(str(p.get(k) or ""))
        if ms:
            return ms
    return 0


def _fill_dates(items: list[dict]) -> None:
    """给列表条目补 createdAt（毫秒）。缓存里没有的才发请求，4 路并发。"""
    _dates_load()
    miss = [str(it["id"]) for it in items if not it.get("createdAt") and str(it["id"]) not in _dates]
    if miss:
        try:
            with ThreadPoolExecutor(max_workers=4) as ex:
                got = list(ex.map(_date_from_detail, miss))
            fresh = {pid: ms for pid, ms in zip(miss, got) if ms}
            if fresh:
                with _dates_lock:
                    _dates.update(fresh)
                _dates_save()
        except Exception:
            pass
    for it in items:
        if not it.get("createdAt"):
            it["createdAt"] = int(_dates.get(str(it["id"])) or 0)


# ---- v3 全集列表缓存：play() 按集号反查地址，5 分钟内复用 ----
_cache: dict[str, tuple[float, list[dict]]] = {}
_CACHE_TTL = 300


def _eps_of(drama_id: str, force: bool = False) -> list[dict]:
    """全集列表。v3 的 pageSize **上限 100**（给 200 直接 500「pageSize 范围为 1-100」），
    而站点有大量 200+ 集的长剧（如 A Lone Fortress… Season 4 是 296 集），
    只读第 1 页会把后面的集全丢掉——必须按 `pages` 翻完。
    """
    now = time.time()
    hit = _cache.get(drama_id)
    if hit and not force and now - hit[0] < _CACHE_TTL:
        return hit[1]
    q = urllib.parse.quote(str(drama_id))
    result = _ok(_api(f"/app/playlet/v3/{q}?pageNo=1&pageSize=100"))
    page = result.get("episodePage") or {}
    arr: list[dict] = list(page.get("records") or [])
    pages = int(page.get("pages") or 1)
    total = int(page.get("total") or len(arr))
    pn = 2
    while pn <= pages and len(arr) < total and pn <= 100:
        try:
            nxt = _ok(_api(f"/app/playlet/v3/{q}?pageNo={pn}&pageSize=100"))
        except Exception:
            break                       # 后面几页拿不到就用已有的，别整部判失败
        recs = (nxt.get("episodePage") or {}).get("records") or []
        if not recs:
            break
        arr.extend(recs)
        pn += 1
    if not arr:
        # 缓存可能被上游刷新打掉，强制再取一次
        if not force:
            return _eps_of(drama_id, force=True)
        raise RuntimeError("服务端没有返回任何集")
    # 翻页期间上游可能有增删，按集号去重，别让同一集出现两次
    uniq: dict[int, dict] = {}
    for e in arr:
        try:
            seq = int(e.get("serialNo") or 0)
        except Exception:
            continue
        if seq > 0 and seq not in uniq:
            uniq[seq] = e
    arr = [uniq[k] for k in sorted(uniq)]
    _cache[drama_id] = (now, arr)
    return arr


# ---- 全量目录：/app/playlet/pagePlaylet 分页 ----
# 单页上限 200（实测给 200 就回 200），5694 部 ≈ 29 页。
# 老版本读的是 /app/home/position/data（首页 5 个运营位去重后只有 34 部），
# 所以「抓全量」永远是 34——别改回去。
_PAGE_MAX = 200
_ALL_TTL = 900          # 整库缓存 15 分钟：搜索与 hot 排序要全量，不能每次重扫
_all: dict = {"t": 0.0, "items": None}
_all_lock = threading.Lock()      # 只保护缓存读写
_build_lock = threading.Lock()    # 串行化整库构建，避免并发重复扫 29 页


def _page(n: int, size: int) -> tuple[list[dict], int]:
    size = max(1, min(_PAGE_MAX, int(size or 48)))
    n = max(1, int(n or 1))
    result = _ok(_api(f"/app/playlet/pagePlaylet?pageNo={n}&pageSize={size}"))
    return result.get("records") or [], int(result.get("total") or 0)


# ---- 语种：站点给 `language` 数字 + `language_dictText` 名字（只在列表接口里）----
# 全库 5696 部实测只有 11 种：0 英文 5498 / 2 西班牙语 100 / 17 繁体中文 73 /
# 6 韩语 7 / 4 泰语 5 / 7 日语 4 / 10 俄语 3 / 1 印尼语 2 / 8 阿拉伯语 2 /
# 9 德语 1 / 5 葡萄牙语 1。名字优先（准确），没有名字再按数字反查。
# 表里同时收中文名、英文名和 ISO 码，站点以后加语种也不用改代码。
_LANG_NAME = {
    # 中文名（站点 language_dictText 给的就是这些）
    "英文": "EN", "英语": "EN", "简体中文": "CN", "繁体中文": "CN", "中文": "CN",
    "繁体": "CN", "粤语": "CN", "西班牙语": "ES", "西班牙文": "ES",
    "韩语": "KR", "朝鲜语": "KR", "韩文": "KR", "泰语": "TH", "日语": "JP", "日文": "JP",
    "俄语": "RU", "印尼语": "ID", "印度尼西亚语": "ID", "阿拉伯语": "AR",
    "德语": "DE", "葡萄牙语": "PT", "法语": "FR", "意大利语": "IT",
    "越南语": "VI", "土耳其语": "TR", "马来语": "MS", "印地语": "HI",
    "荷兰语": "NL", "波兰语": "PL", "乌克兰语": "UK", "希伯来语": "HE",
    "波斯语": "FA", "乌尔都语": "UR", "孟加拉语": "BN", "菲律宾语": "TL",
    "他加禄语": "TL", "缅甸语": "MY", "高棉语": "KM", "柬埔寨语": "KM",
    "老挝语": "LO", "蒙古语": "MN", "瑞典语": "SV", "挪威语": "NO",
    "丹麦语": "DA", "芬兰语": "FI", "希腊语": "EL", "捷克语": "CS",
    "罗马尼亚语": "RO", "匈牙利语": "HU",
    # 英文名
    "english": "EN", "chinese": "CN", "mandarin": "CN", "cantonese": "CN",
    "spanish": "ES", "korean": "KR", "thai": "TH", "japanese": "JP",
    "russian": "RU", "indonesian": "ID", "arabic": "AR", "german": "DE",
    "portuguese": "PT", "french": "FR", "italian": "IT", "vietnamese": "VI",
    "turkish": "TR", "malay": "MS", "hindi": "HI", "dutch": "NL",
    "polish": "PL", "ukrainian": "UK", "hebrew": "HE", "persian": "FA",
    "urdu": "UR", "bengali": "BN", "tagalog": "TL", "filipino": "TL",
    "burmese": "MY", "khmer": "KM", "lao": "LO", "mongolian": "MN",
    "swedish": "SV", "norwegian": "NO", "danish": "DA", "finnish": "FI",
    "greek": "EL", "czech": "CS", "romanian": "RO", "hungarian": "HU",
    # 已经是 ISO 码
    "en": "EN", "cn": "CN", "zh": "CN", "tw": "CN", "hk": "CN",
    "jp": "JP", "ja": "JP", "kr": "KR", "ko": "KR", "es": "ES", "pt": "PT",
    "fr": "FR", "de": "DE", "it": "IT", "th": "TH", "id": "ID", "vi": "VI",
    "ru": "RU", "ar": "AR", "tr": "TR", "ms": "MS", "hi": "HI", "nl": "NL",
    "pl": "PL", "uk": "UK", "he": "HE", "fa": "FA", "ur": "UR", "bn": "BN",
}
# 数字反查：只填实测确认过的，猜错会把英文剧标成别国语言
_LANG_CODE = {0: "EN", 1: "ID", 2: "ES", 4: "TH", 5: "PT", 6: "KR",
              7: "JP", 8: "AR", 9: "DE", 10: "RU", 17: "CN"}


def _lang_of(name: str, code) -> str:
    """名字优先（准确），没有名字再看数字。认不出返回空串，交给渠道默认值。"""
    n = str(name or "").strip().lower()
    if n:
        if n in _LANG_NAME:
            return _LANG_NAME[n]
        # "English (US)" / "英语（美国）" 这类带地区后缀的写法
        bare = re.sub(r"[（(\[].*?[)）\]]", "", n).strip()
        if bare in _LANG_NAME:
            return _LANG_NAME[bare]
        if len(bare) <= 3 and bare in _LANG_NAME:
            return _LANG_NAME[bare]
    try:
        return _LANG_CODE.get(int(code), "")
    except Exception:
        return ""


def _map(p: dict) -> dict:
    """列表记录 → 统一条目。列表接口自带全部字段，这里不再发详情请求。"""
    pid = str(p.get("id") or "")
    tags = [t.strip() for t in str(p.get("tags_dictText") or p.get("tags") or "").split(",")
            if t.strip()]
    # 分类：列表接口给的是 category_dictText（人读的名字，如 Suspense / Romance），
    # 而 v4 详情里的 category 只有雪花 id 且所有剧都是同一个值（没用），
    # 所以分类只能从列表侧拿——抓全量时顺带存进快照，解析时再回查。
    cats = [c.strip() for c in str(p.get("category_dictText") or "").split(",") if c.strip()]
    # 语种同理：名字在列表侧（language_dictText），v4 详情只有数字
    lang = _lang_of(p.get("language_dictText"), p.get("language"))
    try:
        begin = int(p.get("beginFeeNo") or 0)
    except Exception:
        begin = 0
    created = 0
    for k in ("actualPublishTime", "scheduledPublishTime", "createTime"):
        created = _created_ms(str(p.get(k) or ""))
        if created:
            break
    return {
        "id": pid, "slug": pid,
        "title": str(p.get("title") or "").strip(),
        "cover": str(p.get("coverImage") or ""),
        "epCount": int(p.get("episodeCount") or 0),
        "freeCount": max(0, begin - 1) if begin > 1 else 0,
        "payMode": "partial" if begin > 1 else "paid",
        "vip": False,
        "heat": int(p.get("views") or 0),
        "createdAt": created,
        "synopsis": str(p.get("description") or ""),
        "tags": tags,
        "categories": cats,
        "lang": lang,
        "language": int(p.get("language") or 0),
        "languageName": str(p.get("language_dictText") or ""),
    }


def _all_items() -> list[dict]:
    """整库拉一遍（15 分钟缓存）。搜索与 hot 排序要全量，单页接口做不了。

    单页 ~1.9 秒，5694 部 29 页串行要 56 秒，所以页之间并发拉（6 路），
    按页码顺序拼回去保持站点原序。
    """
    with _all_lock:
        if _all["items"] is not None and time.time() - _all["t"] < _ALL_TTL:
            return _all["items"]
    with _build_lock:
        with _all_lock:                 # 双检：等锁期间别人可能已经建好
            if _all["items"] is not None and time.time() - _all["t"] < _ALL_TTL:
                return _all["items"]
        first, total = _page(1, _PAGE_MAX)
        if not first:
            raise RuntimeError("全量目录第一页就是空的")
        pages = max(1, min(40, -(-int(total or len(first)) // _PAGE_MAX)))
        got: dict[int, list[dict]] = {1: first}
        missing: list[int] = []
        if pages > 1:
            with ThreadPoolExecutor(max_workers=6) as ex:
                futs = {ex.submit(_page, n, _PAGE_MAX): n for n in range(2, pages + 1)}
                for f, n in futs.items():
                    try:
                        got[n] = f.result()[0]
                    except Exception:
                        missing.append(n)
        if missing:                     # 补一次，仍失败就报错——半库比没库更糟
            for n in missing:
                try:
                    got[n] = _page(n, _PAGE_MAX)[0]
                except Exception as e:
                    raise RuntimeError(f"全量目录第 {n} 页取不到：{e}")
        items: list[dict] = []
        seen: set[str] = set()
        for n in range(1, pages + 1):
            for p in got.get(n) or []:
                pid = str(p.get("id") or "")
                if not pid or pid in seen:
                    continue
                seen.add(pid)
                items.append(_map(p))
        if not items:
            raise RuntimeError("全量目录一页都没返回")
        with _all_lock:
            _all.update({"t": time.time(), "items": items})
        return items


# ---- 分类回查：v4 详情没有分类名，只有列表接口的 category_dictText ----
# 抓全量快照里每条都带 categories，解析时按 id 去快照里查一次即可（本地文件，不发请求）。
# 索引缓存 10 分钟：5601 条建一次字典约 30ms，比每部解析都读盘便宜。
_cat_idx: dict = {"t": 0.0, "m": {}}
_cat_lock = threading.Lock()


def _cat_of(pid: str) -> dict:
    now = time.time()
    with _cat_lock:
        if _cat_idx["m"] and now - _cat_idx["t"] < 600:
            return _cat_idx["m"].get(str(pid)) or {}
    try:
        from .. import catalog          # 延迟导入：catalog 反向依赖 channels，模块级会循环
        snap = catalog.load("yourchannel") or {}
        m = {str(x.get("id")): x for x in (snap.get("items") or [])}
    except Exception:
        m = {}
    with _cat_lock:
        _cat_idx["m"] = m
        _cat_idx["t"] = now
    return m.get(str(pid)) or {}


class YourChannelChannel(Channel):
    id = "yourchannel"
    name = "YourChannel"
    label = "H5 · 前 N 集免费"
    color = "#a259ff"       # 站点主色紫
    site = SITE
    has_auth = False        # 匿名可读
    unkeyed_is_decoy = False  # 明文 m3u8 就是正片
    # 首页推荐位有「Premium Content」等栏目，但没有独立的限时免费池
    caps = {"free": False, "all": True, "resolve": True, "download": True}
    media_hosts = tuple(MEDIA_HOSTS)
    # 该站的 slug 就是剧 id（pid），播放页按 pid 打开
    detail_url = SITE + "/pagesSub/player?id={slug}&type=shotDrama&click=click"
    probe_url = SITE + "/"
    # 全量接口单页能吃 200，5694 部 ≈ 29 页；latest/hot 走整库缓存，
    # 所以抓全量时翻页本身是内存切片，不需要再等网络间隔
    crawl_page = 200
    crawl_delay = 0.0

    # ---------------- 列表 ----------------
    def list_dramas(self, sort: str = "latest", offset: int = 0,
                    limit: int = 48, q: str = "") -> dict:
        limit = max(1, int(limit or 48))
        offset = max(0, int(offset or 0))
        q = (q or "").strip()

        # 搜索 / 最新 / 热度：上游这三样都不支持（不吃 keyword、不吃 orderBy，
        # 且分页顺序既不是 createTime 也不是 views——全库最新那条根本不在第 1 页），
        # 只能整库拉下来本地排。走内存切片，limit 可以超过单页 200（抓新热要 240）。
        if q or sort in ("hot", "latest"):
            items = _all_items()
            if q:
                kq = q.lower()
                items = [x for x in items if kq in str(x.get("title") or "").lower()]
            if sort == "hot":
                items = sorted(items, key=lambda x: (-int(x.get("heat") or 0),
                                                     -int(x.get("createdAt") or 0)))
            elif sort == "latest":
                items = sorted(items, key=lambda x: (-int(x.get("createdAt") or 0),
                                                     -int(x.get("heat") or 0)))
            total = len(items)
            page = items[offset:offset + limit]
            return {"items": page, "total": total,
                    "has_more": offset + len(page) < total}

        # all（站点原始顺序）：按页直取，不用等整库；单页上限 200
        limit = min(_PAGE_MAX, limit)
        page_no = offset // limit + 1
        skip = offset % limit
        recs, total = _page(page_no, limit)
        items = [_map(p) for p in recs][skip:]
        return {"items": items, "total": total,
                "has_more": offset + len(items) < total}

    # ---------------- 详情 ----------------
    def parse_key(self, url: str) -> str | None:
        u = (url or "").strip()
        m = _RE_PLAYER.search(u)
        if m:
            return m.group(1)
        if u.startswith("yourchannel:"):
            return u[len("yourchannel:"):].strip() or None
        # 裸 id（15~20 位数字），且不是普通短数字
        if _RE_SNOW.fullmatch(u):
            return u
        return None

    def resolve(self, key: str) -> dict:
        pid = str(key).strip()
        result = _ok(_api(f"/app/playlet/v4/{urllib.parse.quote(pid)}"))
        p = result.get("playlet") or {}
        # 顺手把上架日期写进缓存，列表页就不用再为这部多发一次请求
        try:
            _dates_load()
            for _k in ("actualPublishTime", "scheduledPublishTime", "createTime"):
                _ms = _created_ms(str(p.get(_k) or ""))
                if _ms:
                    with _dates_lock:
                        _dates[str(p.get("id") or pid)] = _ms
                    _dates_save()
                    break
        except Exception:
            pass
        raw_tags = p.get("tags_dictText") or p.get("tags") or ""
        tags = [t.strip() for t in str(raw_tags).split(",") if t.strip()]
        cats = [c.strip() for c in str(p.get("category_dictText") or "").split(",") if c.strip()]
        # v4 详情既没有分类名、也有不少剧连标签都是空的（站点只填了分类），
        # 缺哪个就去抓全量快照里补哪个；语种的名字也只有快照里有
        hit = _cat_of(pid)
        if not cats:
            cats = [str(x) for x in (hit.get("categories") or []) if x]
        if not tags:
            tags = [str(x) for x in (hit.get("tags") or []) if x]
        lang = _lang_of(hit.get("languageName") or p.get("language_dictText"),
                        p.get("language") if p.get("language") is not None else hit.get("language"))
        desc = str(p.get("description") or "")
        # beginFeeNo 决定「前几集免费」，给 payMode 一个可读的标记
        begin = p.get("beginFeeNo")
        pay = "partial" if begin and int(begin) > 1 else "paid"
        return {
            "id": str(p.get("id") or pid),
            "slug": str(p.get("id") or pid),
            "title": str(p.get("title") or p.get("titleCn") or pid),
            "cover": str(p.get("coverImage") or ""),
            "synopsis": desc,
            "tags": tags,
            "categories": cats,
            "lang": lang or self.default_lang,
            "epCount": int(p.get("episodeCount") or 0),
            "payMode": pay,
            "url": f"{SITE}/pagesSub/player?id={pid}&type=shotDrama&click=click",
        }

    def episodes(self, drama_id: str) -> list[dict]:
        """如实上报锁定状态：locked = not unlocked，下载器据此跳过付费集。"""
        arr = _eps_of(str(drama_id))
        out = []
        for e in arr:
            try:
                seq = int(e.get("serialNo") or 0)
            except Exception:
                continue
            if seq <= 0 or not e.get("m3u8Url"):
                continue
            out.append({
                "seq": seq,
                # 集 id 编码 drama_id + seq，play() 靠它反查地址
                "id": f"{drama_id}|{seq}",
                "dur": 0,
                "locked": e.get("unlocked") is not True,
            })
        out.sort(key=lambda x: x["seq"])
        return out

    # ---------------- 播放 ----------------
    def play(self, ep_id: str) -> dict:
        """ep_id 形如 `<drama_id>|<seq>`；返回该集 m3u8Url（明文正片）。"""
        s = str(ep_id)
        if "|" not in s:
            raise RuntimeError(f"yourchannel 集标识格式不对：{s}")
        drama_id, _, seqs = s.partition("|")
        if not seqs.isdigit():
            raise RuntimeError(f"yourchannel 集号不是数字：{s}")
        seq = int(seqs)
        for attempt in (1, 2):
            arr = _eps_of(drama_id, force=(attempt == 2))
            for e in arr:
                if int(e.get("serialNo") or 0) == seq:
                    hls = str(e.get("m3u8Url") or "")
                    if hls:
                        return {"hls": hls, "anon": True,
                                "locked": e.get("unlocked") is not True}
        return {"hls": "", "anon": True, "locked": True}

    def get_bytes(self, url: str, **kw) -> bytes:
        return _fetch(url, timeout=int(kw.get("timeout") or 60),
                      accept=str(kw.get("accept") or "application/json, text/plain, */*"))

    @staticmethod
    def owns(url: str) -> bool:
        try:
            host = urllib.parse.urlparse(url).hostname or ""
        except Exception:
            return False
        return any(host == h or host.endswith("." + h) for h in MEDIA_HOSTS)
