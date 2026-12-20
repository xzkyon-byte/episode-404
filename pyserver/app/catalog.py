"""全量目录快照。

终端原来直接打上游 /api/dramas 翻页：翻到几百条就慢，而且同一部剧被镜像重复上架
（只差一个标点，或者多了「(English-dubbed)」这种配音后缀）时，两条会落在不同页里，
翻到了才发现「怎么这么多重复的」。

这里把整份目录抓一次落盘（web/catalog/<渠道>.json），按归一化剧名全局去重后
再给 /api/all 分页用。快照不存在时自动回落到实时接口，不会把功能绑死。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

from . import channels, config

_DIR = config.DATA_DIR / "catalog"
_lock = threading.Lock()
_STATE: dict[str, dict] = {}      # ch_id -> {running, pages, count, ...}

# 归一化：去掉标点、大小写、配音语言后缀。只做「同一部剧的不同写法」，
# 「(Animated Drama)」这类前缀是另一个片子（动画版），故意保留
_PUNCT = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")
_PAREN_DUB = re.compile(r"\([^)]*\bdubbed\b[^)]*\)")
_DUB = re.compile(r"\b(?:english|spanish|portuguese|hindi|french|german|italian|indonesian|"
                  r"thai|vietnamese|japanese|korean|arabic|turkish|russian)[\s\-]*dubbed\b")
_SUFFIX_DUB = re.compile(r"[\s\-_]+dubbed\b")


def norm_title(t: str) -> str:
    s = str(t or "").lower()
    s = _PAREN_DUB.sub(" ", s)
    s = _DUB.sub(" ", s)
    s = _SUFFIX_DUB.sub(" ", s)
    s = s.replace("&", " and ")
    s = _PUNCT.sub(" ", s)
    return " ".join(s.split())


def path_of(ch_id: str) -> Path:
    return _DIR / f"{ch_id}.json"


# ---- 续抓点 ----
# narto 抓全量要翻 2.7 万页、跑一小时。服务被关掉/机器睡眠都会让这一小时白跑，
# 所以每 2000 页把已抓条目和「下一页页码」落到 _crawl_<渠道>.json，下次点抓全量时
# 自动从断点续上；真正抓完落盘后删除。
def _partial_path(ch_id: str) -> Path:
    return _DIR / f"_crawl_{ch_id}.json"


def _save_partial(ch_id: str, next_page: int, raw: list[dict]) -> None:
    try:
        _DIR.mkdir(parents=True, exist_ok=True)
        tmp = _partial_path(ch_id).with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            f.write('{"nextPage":%d,"items":[' % next_page)
            for i, it in enumerate(raw):
                if i:
                    f.write(",")
                f.write(json.dumps(it, ensure_ascii=False))
            f.write("]}")
        os.replace(tmp, _partial_path(ch_id))
    except Exception:
        pass


def _load_partial(ch_id: str) -> tuple[int, list[dict]]:
    p = _partial_path(ch_id)
    if not p.exists():
        return 0, []
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        return int(obj.get("nextPage") or 0), list(obj.get("items") or [])
    except Exception:
        return 0, []


# ---- 首次收录日期 ----
# narto 这类镜像站上游完全不给上架时间（列表/详情/搜索/JSON-LD/sitemap 都没有），
# 于是记「我们第一次抓到它的日期」：每抓一次目录，没见过的才写当天，见过的保持不变，
# 所以这个日期只会越来越准。前端把这类渠道的文案显示成「收录」而不是「上架」。
def _seen_path(ch_id: str) -> Path:
    return _DIR / f"_seen_{ch_id}.json"


def _seen_load(ch_id: str) -> dict:
    try:
        obj = json.loads(_seen_path(ch_id).read_text(encoding="utf-8"))
    except Exception:
        return {}
    return {str(k): int(v) for k, v in obj.items() if v} if isinstance(obj, dict) else {}


def _seen_save(ch_id: str, m: dict) -> None:
    try:
        _DIR.mkdir(parents=True, exist_ok=True)
        tmp = _seen_path(ch_id).with_suffix(".tmp")
        tmp.write_text(json.dumps(m), encoding="utf-8")
        os.replace(tmp, _seen_path(ch_id))
    except Exception:
        pass


def _stamp_seen(ch_id: str, items: list[dict], now_ms: int) -> None:
    seen = _seen_load(ch_id)
    added = 0
    for it in items:
        if it.get("createdAt"):
            continue
        k = str(it.get("slug") or it.get("id") or "")
        if not k:
            continue
        ms = seen.get(k)
        if not ms:
            ms = now_ms          # 首次见到：记本次抓取时间（历史条目一次性占位）
            seen[k] = ms
            added += 1
        it["createdAt"] = ms
    if added:
        _seen_save(ch_id, seen)


# ---- 快照缓存 ----
# 全量抓到底后 narto 快照是 20 万～60 万条、几百 MB，`json.loads` 一次要好几秒。
# 而 /api/catalog 在抓取过程中每 1.5 秒轮询一次 summary()（内部对每个渠道 load()），
# 前端每次翻页 /api/all 也要 load() —— 不缓存会把服务拖死（内存也会翻倍）。
# 用 (mtime_ns, size) 做键：抓完 os.replace 落盘后键就变了，自动重新解析，不会读到旧库。
_CACHE: dict[str, tuple[tuple[int, int], dict]] = {}


def load(ch_id: str) -> dict | None:
    p = path_of(ch_id)
    try:
        stt = p.stat()
    except OSError:
        _CACHE.pop(ch_id, None)
        return None
    key = (stt.st_mtime_ns, stt.st_size)
    hit = _CACHE.get(ch_id)
    if hit and hit[0] == key:
        return hit[1]
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    _CACHE[ch_id] = (key, obj)
    return obj


def state(ch_id: str) -> dict:
    with _lock:
        return dict(_STATE.get(ch_id) or {})


def summary() -> list[dict]:
    """给前端：每个渠道的快照概况 + 当前抓取进度。"""
    out = []
    for ch in channels.all_channels():
        snap = load(ch.id)
        st = state(ch.id)
        out.append({
            "channel": ch.id, "name": ch.name,
            "count": int((snap or {}).get("count") or 0),
            "raw": int((snap or {}).get("raw") or 0),
            "dups": int((snap or {}).get("dups") or 0),
            "gone": int((snap or {}).get("gone") or 0),
            "crawledAt": int((snap or {}).get("crawledAt") or 0),
            "running": bool(st.get("running")),
            "pages": int(st.get("pages") or 0),
            "progress": int(st.get("count") or 0),
            "error": st.get("error") or "",
        })
    return out


def _pick(it: dict) -> dict:
    return {
        "id": str(it.get("id") or ""), "slug": str(it.get("slug") or ""),
        "title": str(it.get("title") or ""), "cover": str(it.get("cover") or ""),
        "epCount": int(it.get("epCount") or 0), "freeCount": int(it.get("freeCount") or 0),
        "payMode": str(it.get("payMode") or ""), "vip": bool(it.get("vip")),
        "heat": int(it.get("heat") or 0), "createdAt": int(it.get("createdAt") or 0),
        # 分类 / 标签也存进快照：有的渠道（YourChannel）分类只在列表接口里，
        # 解析页要显示「分类」时只能回快照查，不存就永远显示不出来
        "tags": [str(t) for t in (it.get("tags") or []) if t],
        "categories": [str(c) for c in (it.get("categories") or []) if c],
        # 语种：有的渠道（YourChannel）只有列表接口给名字，解析页/资源库角标要回快照查
        "lang": str(it.get("lang") or ""),
        "language": int(it.get("language") or 0),
        "languageName": str(it.get("languageName") or ""),
        # 详情页链接一起存，换渠道/换模板后老快照也能拼出正确链接（上层还有渠道模板兜底）
        "url": str(it.get("url") or ""),
    }


def _crawl(ch_id: str, page: int, max_pages: int, delay: float) -> None:
    ch = channels.get(ch_id)
    st = _STATE.setdefault(ch_id, {})
    st.update({"running": True, "pages": 0, "count": 0, "error": "", "startedAt": int(time.time() * 1000)})
    raw: list[dict] = []
    seen: set[str] = set()
    offset = 0
    pages = 0
    stall = 0
    holes = 0
    complete = False
    try:
        # 渠道可声明并发抓取页数（narto 每页只有 24 部、全站十万级，
        # 串行 1.5s/页要跑几小时；并发 6 路约 4 页/秒）
        workers = max(1, int(getattr(ch, "crawl_workers", 1) or 1))
        # 续抓：上次没跑完（关窗口/断网/被强杀）就接着上次的页码往下翻，
        # 已经抓到的条目直接复用，不重新从第 1 页爬。
        resume_page, resume_raw = _load_partial(ch_id)
        if resume_page and resume_raw:
            raw = resume_raw
            for it in raw:
                key = str(it.get("slug") or it.get("id") or "")
                if key:
                    seen.add(key)
            pages = min(resume_page, max_pages)
            offset = pages * page
            with _lock:
                st.update({"pages": pages, "count": len(raw), "resumed": resume_page})
        if workers > 1:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=workers) as ex:
                nxt: int = pages
                pending: dict[int, object] = {}
                while pages < max_pages:
                    # 保持 2 倍窗口，让请求一直在飞；按页号顺序消费，结果顺序稳定
                    while len(pending) < workers * 2 and nxt < max_pages:
                        pending[nxt] = ex.submit(ch.list_dramas, "latest", nxt * page, page)
                        nxt += 1
                    if not pending:
                        complete = True
                        break
                    k = min(pending)
                    pj = None
                    try:
                        pj = pending.pop(k).result()
                    except Exception:
                        pending.pop(k, None)
                    if pj is None:
                        # 单页失败重试 2 次。仍然失败就记成「空洞」并照常计入已翻页数：
                        # 老写法是 `continue` 不计页数，于是 nxt 一路涨到 max_pages、
                        # pending 排空后 complete=True —— 整库被判成「抓完了」，
                        # 实际只拿到前 100 多页（narto 2809 部那次的真凶之一）。
                        for _ in range(2):
                            time.sleep(0.4)
                            try:
                                pj = ch.list_dramas("latest", k * page, page)
                                break
                            except Exception:
                                pj = None
                        if pj is None:
                            pages += 1
                            holes += 1
                            with _lock:
                                st["pages"] = pages
                                st["count"] = len(raw)
                                st["holes"] = holes
                            if holes >= 3:
                                break        # 连续打不通，认作网络断了，别把 complete 置真
                            continue
                    holes = 0
                    batch = pj.get("items") or []
                    if not batch:
                        complete = True
                        break
                    added = 0
                    for it in batch:
                        key = str(it.get("slug") or it.get("id") or "")
                        if not key or key in seen:
                            continue
                        seen.add(key)
                        raw.append(_pick(it))
                        added += 1
                    pages += 1
                    stall = stall + 1 if added == 0 else 0
                    if stall >= 3:
                        complete = True
                        break
                    with _lock:
                        st["pages"] = pages
                        st["count"] = len(raw)
                    if pages % 2000 == 0:            # 续抓点（60 万条的活不能一口气赌）
                        _save_partial(ch_id, pages, raw)
                    if not pj.get("has_more"):
                        complete = True
                        break
                    if delay > 0:
                        time.sleep(max(0.0, delay / workers))
        else:
            while pages < max_pages:
                pj = ch.list_dramas("latest", offset, page)
                batch = pj.get("items") or []
                if not batch:
                    complete = True
                    break
                added = 0
                for it in batch:
                    key = str(it.get("slug") or it.get("id") or "")
                    if not key or key in seen:
                        continue
                    seen.add(key)
                    raw.append(_pick(it))
                    added += 1
                pages += 1
                # 站点超末页有时不回空页，而是回退到某个固定页（内容全见过）。
                # 连续 3 页一点新增都没有就认定到底，避免无限翻下去。
                stall = stall + 1 if added == 0 else 0
                if stall >= 3:
                    complete = True
                    break
                with _lock:
                    st["pages"] = pages
                    st["count"] = len(raw)
                if not pj.get("has_more"):
                    complete = True
                    break
                offset += page
                time.sleep(delay)

        # 全局去重：同一条剧名只留第一条（快照按最新排序，留的就是最新上架那条），
        # 其余记为 variants，前端可以显示「N 版本」
        groups: dict[str, dict] = {}
        kept: list[dict] = []
        for it in raw:
            k = norm_title(it["title"])
            if not k:
                kept.append(it)
                continue
            g = groups.get(k)
            if g is None:
                it["variants"] = []
                groups[k] = it
                kept.append(it)
            else:
                g["variants"].append({"id": it["id"], "slug": it["slug"], "title": it["title"]})
        dups = len(raw) - len(kept)

        # 上游不给上架时间的渠道（narto）：用「首次收录时间」补齐 createdAt
        if getattr(ch, "date_kind", "publish") == "seen":
            _stamp_seen(ch_id, kept, int(time.time() * 1000))

        # 站点已下架：上一份快照里有、这次抓到底却没抓到 → 保留条目并打 goneAt，
        # 前端在卡片上显示「已下架」（点进去就是 404，别让用户以为是自己的网）。
        # 两个前提缺一不可：本次抓到底（complete）+ 条数没腰斩（≥80%）。
        # 中途断掉或某页返回空会把半库剧误标成下架，比不标更糟。
        old = load(ch_id) or {}
        old_items = old.get("items") or []

        # 派生字段回填：热度/集数这类站点不给、由我们算出来写进快照的字段，
        # 重抓时 `_pick` 只能取到站点的空值（narto 永远 heat=0），
        # 不回填就会「抓一次全量，最热按钮就废了」（用户报过）。
        if old_items:
            prev: dict[str, dict] = {}
            for o in old_items:
                k = str(o.get("slug") or o.get("id") or "")
                if k and k not in prev:
                    prev[k] = o
            for it in kept:
                k = str(it.get("slug") or it.get("id") or "")
                o = prev.get(k) if k else None
                if not o:
                    continue
                if not int(it.get("heat") or 0) and int(o.get("heat") or 0):
                    it["heat"] = int(o.get("heat") or 0)
                for f in ("epCount", "freeCount"):
                    if not int(it.get(f) or 0) and int(o.get(f) or 0):
                        it[f] = int(o.get(f) or 0)
                if not it.get("payMode") and o.get("payMode"):
                    it["payMode"] = o.get("payMode")
                if not it.get("vip") and o.get("vip"):
                    it["vip"] = True

        gone_n = 0
        if complete and kept and old_items and len(kept) >= max(1, int(len(old_items) * 0.8)):
            now_ms = int(time.time() * 1000)
            keep_keys = {str(it.get("slug") or it.get("id") or "") for it in kept}
            for o in old_items:
                k = str(o.get("slug") or o.get("id") or "")
                if not k or k in keep_keys:
                    continue
                # 老剧的下架时间沿用上次记的，别每次抓全量都刷新
                kept.append({**o, "goneAt": int(o.get("goneAt") or now_ms)})
                gone_n += 1

        payload = {
            "channel": ch_id, "sort": "latest", "crawledAt": int(time.time() * 1000),
            "count": len(kept), "raw": len(raw), "dups": dups, "gone": gone_n,
            "complete": complete,
            "items": kept,
        }
        _DIR.mkdir(parents=True, exist_ok=True)
        tmp = path_of(ch_id).with_suffix(".tmp")
        # 流式落盘：narto 抓到底有 60 万条、整份 JSON 270MB+，
        # json.dumps 一次性拼出字符串要再吃 270MB 内存并卡住十几秒，这里逐条写。
        with tmp.open("w", encoding="utf-8") as f:
            f.write('{"channel":%s,"sort":"latest","crawledAt":%d,"count":%d,'
                    '"raw":%d,"dups":%d,"gone":%d,"complete":%s,"items":['
                    % (json.dumps(ch_id), payload["crawledAt"], payload["count"],
                       payload["raw"], payload["dups"], payload["gone"],
                       "true" if complete else "false"))
            for i, it in enumerate(kept):
                if i:
                    f.write(",")
                f.write(json.dumps(it, ensure_ascii=False))
            f.write("]}")
        os.replace(tmp, path_of(ch_id))
        _partial_path(ch_id).unlink(missing_ok=True)   # 抓完了，续抓点作废
        with _lock:
            st.update({"running": False, "pages": pages, "count": len(kept)})
    except Exception as e:                       # noqa: BLE001 - 后台线程不能把异常抛出去
        with _lock:
            st.update({"running": False, "error": str(e)[:200]})


def sync(ch_id: str, *, page: int = 0, max_pages: int = 0, delay: float = -1) -> dict:
    """启动后台抓取（不阻塞 HTTP 请求）。

    页大小与间隔默认取渠道自身的 `crawl_page` / `crawl_delay`（yourchannel 单页能吃
    200 条，5694 部 29 页就抓完，没必要按 96 条一页爬 60 次），渠道没声明才落回 96/0.72。
    页数上限同理：narto 全站十万级，需要 `crawl_max_pages` 放宽（默认 200 页会在
    4800 部处就停）。
    """
    if not channels.exists(ch_id):
        raise RuntimeError("未知渠道")
    ch = channels.get(ch_id)
    page = int(page or getattr(ch, "crawl_page", 96) or 96)
    page = max(1, min(200, page))
    if delay < 0:
        delay = float(getattr(ch, "crawl_delay", 0.72) or 0.72)
    if not max_pages:
        max_pages = int(getattr(ch, "crawl_max_pages", 200) or 200)
    with _lock:
        cur = _STATE.get(ch_id) or {}
        if cur.get("running"):
            return {"started": False, "running": True, "msg": "已经在抓了"}
        _STATE[ch_id] = {"running": True, "pages": 0, "count": 0, "error": ""}
    threading.Thread(target=_crawl, args=(ch_id, page, max_pages, delay), daemon=True).start()
    return {"started": True, "running": True}


# ---- 快照版本号 ----
# 只认 crawledAt 是不够的：「抓新热」把新剧并进快照时**不重抓全量**，crawledAt 不变，
# 于是排序 / 搜索 / 热度缓存全都不失效 —— 新剧明明写进了 JSON，前端点「最新」还是
# 老样子（628851 vs 628856），看起来就像「抓新热没抓」。所以版本号要把
# hotNewMergedAt（并库时间）和 count 一起算进去。
def _rev(snap: dict) -> tuple[int, int, int]:
    return (int(snap.get("crawledAt") or 0),
            int(snap.get("hotNewMergedAt") or 0),
            int(snap.get("count") or 0))


# ---- 排序结果缓存 ----
# narto 抓到底有 66 万条，sorted() 一次要 1~2 秒；而前端翻一页就打一次 /api/all。
# 按 (版本号, sort) 缓存排好序的列表，快照没变就一直复用。
_SORT_CACHE: dict[str, tuple[tuple[int, int, int], dict[str, list]]] = {}


# ---- 搜索用的归一化剧名表 ----
# 66 万条上每次搜索都现算 norm_title（一串正则）要好几秒，建一次表复用。
_NORM_CACHE: dict[str, tuple[tuple[int, int, int], dict[str, str]]] = {}


def _norm_map(ch_id: str, snap: dict) -> dict[str, str]:
    stamp = _rev(snap)
    c = _NORM_CACHE.get(ch_id)
    if c and c[0] == stamp:
        return c[1]
    m = {}
    for x in snap.get("items") or []:
        k = str(x.get("slug") or x.get("id") or "")
        if k:
            m[k] = norm_title(x.get("title"))
    _NORM_CACHE[ch_id] = (stamp, m)
    return m


def _sorted_items(ch_id: str, snap: dict, sort: str) -> list[dict]:
    stamp = _rev(snap)
    box = _SORT_CACHE.get(ch_id)
    if not box or box[0] != stamp:
        box = (stamp, {})
        _SORT_CACHE[ch_id] = box
    cache = box[1]
    got = cache.get(sort)
    if got is not None:
        return got
    items = snap["items"]
    # narto 这类站点不给上架时间，`createdAt` 记的是「我们第一次抓到它」。
    # 首次全量抓取会把几十万部剧塞进同一两个小时里，按毫秒排等于按「哪一批抓到的」排：
    # 站点最新的那几千部（先被上一次抓到的）反而沉到后面，用户看着就是「最新上架不对」。
    # 所以对这类渠道按「天」比较，同一天内保持站点原始顺序（站点本身就是新→旧）。
    seen_kind = False
    try:
        seen_kind = getattr(channels.get(ch_id), "date_kind", "publish") == "seen"
    except Exception:
        seen_kind = False
    if sort == "hot":
        res = sorted(items, key=lambda x: (
            1 if x.get("goneAt") else 0,
            -int(x.get("heat") or 0),
            -int(x.get("createdAt") or 0),
        ))
    elif sort == "latest":
        if seen_kind:
            # 按「卡片上显示的那一日」倒序：用本地日而不是 UTC 日切分，
            # 否则凌晨/早上抓到的剧会落到前一天那一组，页面上看着日期忽新忽旧。
            # 同一天内保持站点原始顺序（快照本来就是新→旧）。
            def _day_key(x):
                ms = int(x.get("createdAt") or 0) // 1000
                t = time.localtime(ms) if ms else time.localtime(0)
                return -(t.tm_year * 1000 + t.tm_yday)
            res = sorted(items, key=lambda x: (
                1 if x.get("goneAt") else 0,
                _day_key(x),
            ))
        else:
            res = sorted(items, key=lambda x: (
                1 if x.get("goneAt") else 0,
                -int(x.get("createdAt") or 0),
                -int(x.get("heat") or 0),
            ))
    else:                                            # all：只把已下架的沉底，其余保持原序
        res = sorted(items, key=lambda x: 1 if x.get("goneAt") else 0)
    cache[sort] = res
    return res


# ---- 整库是否带热度 ----
_HEAT_CACHE: dict[str, tuple[tuple[int, int, int], bool]] = {}


def _has_heat(ch_id: str, snap: dict) -> bool:
    stamp = _rev(snap)
    c = _HEAT_CACHE.get(ch_id)
    if c and c[0] == stamp:
        return c[1]
    got = any(int(x.get("heat") or 0) > 0 for x in (snap.get("items") or []))
    _HEAT_CACHE[ch_id] = (stamp, got)
    return got


def query(ch_id: str, sort: str, offset: int, limit: int, q: str) -> dict | None:
    """从快照分页；没有快照（或上次没抓完）返回 None，让调用方回落到实时接口。"""
    snap = load(ch_id)
    if not snap or not snap.get("items") or not snap.get("complete"):
        return None
    items = _sorted_items(ch_id, snap, sort)
    if q:
        kq = norm_title(q)
        norms = _norm_map(ch_id, snap)
        items = [x for x in items
                 if kq and kq in norms.get(str(x.get("slug") or x.get("id") or ""), "")]
    # 三种排序口径：
    #   all    = 快照原始顺序（抓取时的站点顺序），不做任何重排
    #   latest = 按上架/收录时间倒序（同刻用热度兜底，保证结果稳定）
    #   hot    = 按热度倒序（同热度用时间兜底）
    # 无论哪种，已下架的（goneAt）一律沉到最后：排在最前面等于点了打不开。
    total = len(items)
    end = offset + limit
    return {
        "items": items[offset:end], "total": total,
        "has_more": end < total, "total_unknown": False,
        # 整库有没有热度（不是只看这一页）：前端拿它决定要不要提示「该渠道无热度数据」。
        # 只看当前页会误报——narto 有热度的就那几百部，翻到第三页就说没热度了。
        "hasHeat": _has_heat(ch_id, snap),
        "snapshot": {"crawledAt": int(snap.get("crawledAt") or 0), "raw": int(snap.get("raw") or 0),
                     "dups": int(snap.get("dups") or 0)},
    }


def by_date(ch_id: str, day: str, sort: str = "latest", limit: int = 0) -> dict | None:
    """按「上架/收录日期」从快照筛剧，供一键提取用。

    day 是本地日期 YYYY-MM-DD（前端日期框的原值），用 createdAt 的本地日比较，
    和目录卡片上显示的日期口径一致（date_kind=publish 取站点上架时间，seen 取首次收录）。
    sort=latest 按毫秒倒序（同日按热度兜底），sort=hot 按热度倒序（同热度按时间兜底）。
    已下架的照例排除；limit>0 时截断。没有快照返回 None，让调用方提示先抓全量。
    """
    from datetime import datetime
    snap = load(ch_id)
    if not snap or not snap.get("items") or not snap.get("complete"):
        return None
    try:
        d = datetime.strptime(day, "%Y-%m-%d")
        start = int(d.timestamp() * 1000)
        end = start + 86400000
    except Exception:
        return None
    seen_kind = False
    try:
        seen_kind = getattr(channels.get(ch_id), "date_kind", "publish") == "seen"
    except Exception:
        pass
    picked = [x for x in snap["items"]
              if start <= int(x.get("createdAt") or 0) < end and not x.get("goneAt")]
    if sort == "hot":
        picked.sort(key=lambda x: (-int(x.get("heat") or 0), -int(x.get("createdAt") or 0)))
    else:
        # seen 渠道同日保持站点原序（快照里本来就是新→旧），别用毫秒把同日打乱
        if seen_kind:
            picked.sort(key=lambda x: -int(x.get("createdAt") or 0) // 86400000)
        else:
            picked.sort(key=lambda x: (-int(x.get("createdAt") or 0), -int(x.get("heat") or 0)))
    total = len(picked)
    if limit > 0:
        picked = picked[:limit]
    return {
        "items": picked, "total": total, "date": day, "sort": sort,
        "dateKind": getattr(channels.get(ch_id), "date_kind", "publish"),
        "snapshot": {"crawledAt": int(snap.get("crawledAt") or 0)},
    }
