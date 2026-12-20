"""Narto 每日采集：抓 Hot / New 两个 tab，按「首次收录日期」入库，不下片。

为什么单独写一个脚本：
- 站点自己的 Hot 🔥 / New 不是 `?page=N` 那个总库，而是 `/home/providers/sections`
  接口里的两个 provider 分栏（默认 provider=anyreel），两边剧集几乎不重合；
- 站点完全不给上架时间（详情页只显示全站同步的 Latest Update），所以日期只能记
  「我们第一次看到它的那天」，即 catalog 里的 seen 语义；
- 用户要求下载归档保持手动，所以这里只采集、只记日期、只出日报，绝不触发下载。

用法：
  python pyserver/scripts/narto_daily.py                # 采集 + 记日期 + 合并进目录 + 出日报
  python pyserver/scripts/narto_daily.py --pages 2      # 每个 tab 抓 2 页（48 部）
  python pyserver/scripts/narto_daily.py --no-merge     # 只记日期，不动前端目录快照
  python pyserver/scripts/narto_daily.py --catalog-sync # 顺带把总库也重抓一遍（约 2 分钟）

产物：
  <DATA_DIR>/hot_new_narto.json           —— 采集台账（book_id 为键，含首末次日期、排名）
  <DATA_DIR>/narto_daily/YYYY-MM-DD.md    —— 当天日报（新增剧目 + 收录日期）
  <DATA_DIR>/_seen_narto.json             —— 与总库共用的「首次收录时间」映射
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]          # pyserver/
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import catalog, config, net                 # noqa: E402
from app.channels import narto as N                  # noqa: E402
from app.channels.base import norm_title             # noqa: E402

CH_ID = "narto"
# 被 pyserver 的 hotsync 当函数调用时，结果从这里取（比截获 stdout 干净）
LAST: dict = {}
STORE_FILE = config.DATA_DIR / "hot_new_narto.json"
DIGEST_DIR = config.DATA_DIR / "narto_daily"
SECTIONS_URL = N.BASE + "/home/providers/sections"
_RE_SLUG = re.compile(r"/detail/watch/([A-Za-z0-9_\-]+)")


# ---------------- 站点接口 ----------------
def _get(url: str, *, timeout: int = 40, retry: int = 2) -> str:
    last = ""
    for i in range(retry + 1):
        try:
            _throttle()
            req = urllib.request.Request(
                url, headers={**N._headers(url), "X-Requested-With": "XMLHttpRequest"})
            with net.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            if e.code in (403, 429, 500, 502, 503, 504):
                time.sleep(1.5 * (i + 1))
                continue
            raise RuntimeError(f"{last} {url[:90]}")
        except Exception as e:                        # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(last)


def sections(tab: str = "", page: int = 1) -> dict:
    """拉 provider 分栏。tab 为空 → 全部 tab（首屏，用来发现 tab_key）。"""
    qs = {"lang": "en-US"}
    if tab:
        qs["only_tab"] = tab
        qs["tab_pages[" + tab + "]"] = str(max(1, page))
    url = SECTIONS_URL + "?" + urllib.parse.urlencode(qs)
    obj = json.loads(_get(url))
    if not isinstance(obj, dict) or not obj.get("sections"):
        raise RuntimeError("sections 返回结构异常")
    return obj


def discover_tabs() -> dict:
    """按 label 认出 Hot / New 的 tab_key（写死 key 太脆，站点会变）。"""
    obj = sections()
    out: dict[str, str] = {}
    for s in obj.get("sections") or []:
        label = str(s.get("tab_label") or "").strip().lower()
        key = str(s.get("tab_key") or "").strip()
        if not key:
            continue
        if "hot" in label and "hot" not in out:
            out["hot"] = key
        elif label.startswith("new") and "new" not in out:
            out["new"] = key
    if not out:
        raise RuntimeError("没在首页分栏里认出 Hot / New")
    return out


_rl_lock = threading.Lock()
_rl_last = [0.0]
_MIN_GAP = float(os.environ.get("NARTO_MIN_GAP", "0.7"))


def _throttle() -> None:
    """站点对连续请求会回 429，所有请求串行化到一个最小间隔。"""
    with _rl_lock:
        wait = _MIN_GAP - (time.time() - _rl_last[0])
        if wait > 0:
            time.sleep(wait)
        _rl_last[0] = time.time()


def slug_of(watch_url: str) -> str:
    """provider 条目给的是 /search/import?provider=..&book_id=..，302 到详情页，取 slug。"""
    m = _RE_SLUG.search(watch_url or "")
    if m:
        return m.group(1)

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):        # noqa: D102
            return None

    op = net.opener(_NoRedirect)
    for attempt in range(4):
        _throttle()
        try:
            op.open(urllib.request.Request(watch_url, headers=N._headers(watch_url)), timeout=25)
            return ""
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                m = _RE_SLUG.search(e.headers.get("Location") or "")
                return m.group(1) if m else ""
            if e.code in (429, 403) and attempt < 3:
                time.sleep(3.0 * (attempt + 1))
                continue
            return ""
        except Exception:                            # noqa: BLE001
            if attempt >= 2:
                return ""
            time.sleep(2.0)
    return ""


def _resolve_slug(rec: dict) -> str:
    """条目 → 详情页 slug：优先用站点给的 import 链接，缺失时自己拼一个再试。"""
    watch = str(rec.get("watch") or "")
    if watch:
        got = slug_of(watch)
        if got:
            return got
    bid = urllib.parse.quote(str(rec.get("book_id") or ""))
    title = urllib.parse.quote(str(rec.get("title") or ""))
    prov = urllib.parse.quote(str(rec.get("provider") or "anyreel").strip().lower().replace(" ", ""))
    if not bid:
        return ""
    return slug_of(f"{N.BASE}/search/import?provider={prov}&book_id={bid}&title={title}"
                   f"&lang=en-US&target_lang=en-US&from=provider-explorer")


def ep_count_of(slug: str) -> int:
    """补一次集数（详情页里最大的分集链接号），失败就当 0。"""
    try:
        _throttle()
        html = N._html(f"{N.BASE}/detail/watch/{urllib.parse.quote(slug)}?lang=en-US")
        nums = [int(x) for x in re.findall(re.escape(slug) + r"/(\d+)\?", html)]
        return max(nums) if nums else 0
    except Exception:                                # noqa: BLE001
        return 0


# ---------------- 台账 ----------------
def load_store() -> dict:
    try:
        obj = json.loads(STORE_FILE.read_text(encoding="utf-8"))
        if isinstance(obj, dict) and isinstance(obj.get("items"), dict):
            return obj
    except Exception:                                # noqa: BLE001
        pass
    return {"channel": CH_ID, "updatedAt": 0, "items": {}}


def save_store(store: dict) -> None:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STORE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(store, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, STORE_FILE)


def collect(tab_keys: dict, pages: int, delay: float) -> tuple[dict[str, dict], dict]:
    """抓 Hot/New 若干页，返回 {book_id: 条目} 与各 tab 的抓取情况。"""
    found: dict[str, dict] = {}
    stat: dict[str, dict] = {}
    for name in ("hot", "new"):
        key = tab_keys.get(name)
        if not key:
            continue
        got = 0
        pages_done = 0
        # 防越界用「本 tab 自己的」集合：Hot 和 New 有重叠剧（如 Five Alpha Beasts 两边都有），
        # 若共用 found 判断，New 第一页就会因为「全在 Hot 里见过」被误判成末页而提前收工
        tab_seen: set[str] = set()
        for p in range(1, pages + 1):
            try:
                obj = sections(key, p)
            except Exception as e:                   # noqa: BLE001
                stat[name] = {"pages": pages_done, "items": got, "error": str(e)[:120]}
                break
            sec = (obj.get("sections") or [{}])[0]
            items = sec.get("items") or []
            if not items:
                break
            # 防越界：站点对超出末页的请求会回退到第一页，整页都是本 tab 见过的就停
            page_ids = [str(it.get("book_id") or "").strip() for it in items]
            page_ids = [b for b in page_ids if b]
            if p > 1 and page_ids and all(b in tab_seen for b in page_ids):
                break
            tab_seen.update(page_ids)
            pages_done += 1
            for idx, it in enumerate(items):
                bid = str(it.get("book_id") or "").strip()
                if not bid:
                    continue
                poster = str(it.get("poster_url") or "")
                if poster.startswith("/"):
                    poster = N.BASE + poster
                rec = found.get(bid) or {
                    "book_id": bid, "title": str(it.get("title") or ""),
                    "cover": poster, "provider": str(it.get("category_name") or ""),
                    "tags": it.get("tag_names") or [], "slug": "",
                    # 站点给的 /search/import 链接带 provider 键和签名参数，原样留着最稳
                    "watch": str(it.get("watch_url") or ""),
                    "lists": {}, "first": 0, "last": 0, "desc": str(it.get("description") or ""),
                }
                rec["lists"][name] = {"page": p, "rank": (p - 1) * 24 + idx + 1}
                found[bid] = rec
                got += 1
            if len(items) < 24:
                break
            time.sleep(delay)
        stat[name] = {"pages": pages_done, "items": got}
    return found, stat


# ---------------- 主流程 ----------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Narto Hot/New 每日采集（只记日期，不下片）")
    ap.add_argument("--pages", type=int, default=8,
                    help="每个 tab 最多抓几页（每页 24）；站点实际 Hot/New 各 7 页共 300 部，"
                         "默认 8 页靠「不足 24 部就停」自动收尾")
    ap.add_argument("--delay", type=float, default=0.8, help="翻页间隔秒")
    ap.add_argument("--workers", type=int, default=6, help="解析 slug / 集数的并发数")
    ap.add_argument("--no-merge", action="store_true", help="不把新条目并进前端目录快照")
    ap.add_argument("--catalog-sync", action="store_true", help="顺带重抓总库（约 2 分钟）")
    ap.add_argument("--json", action="store_true", help="只输出 JSON 结果")
    args = ap.parse_args(argv)

    now = datetime.now()
    now_ms = int(now.timestamp() * 1000)
    today = now.strftime("%Y-%m-%d")
    log = (lambda *a: None) if args.json else (lambda *a: print(*a, flush=True))

    # 0) 可选：先把总库重抓一遍（会重建快照，所以必须在合并前）
    sync_info = {}
    if args.catalog_sync:
        log("[1/4] 重抓 Narto 总库 …")
        catalog.sync(CH_ID, page=96, max_pages=300, delay=0.72)
        t0 = time.time()
        while time.time() - t0 < 900:
            st = catalog.state(CH_ID)
            if not st.get("running"):
                sync_info = dict(st)
                break
            time.sleep(1.0)
        log(f"        总库完成：{sync_info.get('count')} 部 / {sync_info.get('pages')} 页"
            f"{' / 错误 ' + str(sync_info.get('error')) if sync_info.get('error') else ''}")

    # 1) 认清 tab
    log("[*] 识别 Hot / New 分栏 …")
    tabs = discover_tabs()
    log(f"    hot={tabs.get('hot')}  new={tabs.get('new')}")

    # 2) 采集
    log(f"[2/4] 采集 Hot / New 各 {args.pages} 页 …")
    found, stat = collect(tabs, args.pages, args.delay)
    log(f"        共 {len(found)} 部（hot {stat.get('hot', {}).get('items', 0)} / "
        f"new {stat.get('new', {}).get('items', 0)}）")

    # 3) 入库：老条目只刷新 last/排名，新条目解析 slug
    store = load_store()
    items = store.setdefault("items", {})
    fresh: list[dict] = []
    for bid, rec in found.items():
        old = items.get(bid)
        if old:
            old.update({"title": rec["title"] or old.get("title"), "cover": rec["cover"] or old.get("cover"),
                        "tags": rec.get("tags") or old.get("tags"), "lists": rec["lists"],
                        "last": now_ms, "slug": old.get("slug") or rec.get("slug") or ""})
        else:
            rec["first"] = now_ms
            rec["last"] = now_ms
            items[bid] = rec
            fresh.append(rec)

    need_slug = [r for r in items.values() if not r.get("slug")]
    if need_slug:
        log(f"[3/4] 解析 {len(need_slug)} 个条目的详情 slug / 集数 …")
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            slugs = list(pool.map(lambda r: _resolve_slug(r), need_slug))
        got = 0
        for rec, sl in zip(need_slug, slugs):
            rec["slug"] = sl
            if sl:
                got += 1
        log(f"        slug 命中 {got}/{len(need_slug)}")
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            counts = list(pool.map(ep_count_of, [r["slug"] for r in need_slug if r.get("slug")]))
        ci = 0
        for rec in need_slug:
            if rec.get("slug"):
                rec["epCount"] = counts[ci] if ci < len(counts) else 0
                ci += 1

    store["updatedAt"] = now_ms
    save_store(store)

    # 3.5) 与总库共用「首次收录时间」：写当前台账已知的最早值
    seen = catalog._seen_load(CH_ID)
    seen_before = len(seen)
    for rec in items.values():
        sl = str(rec.get("slug") or "")
        if not sl:
            continue
        ms = int(rec.get("first") or 0)
        if ms and (not seen.get(sl) or ms < int(seen[sl])):
            seen[sl] = ms
    added_seen = len(seen) - seen_before
    if added_seen:
        catalog._seen_save(CH_ID, seen)

    # 4) 并进前端目录快照，让新剧在「全部短剧」里带收录日期露头
    #
    # 同时补两件站点本身不给、但排序必需的数据：
    #   heat      ← Hot / New 分栏的真实排名派生（Hot 权重高于 New，两榜都在取 Hot）
    #   createdAt ← 台账里的首次收录时间（毫秒），比目录里那个批次占位戳精确
    # 站点对总库完全不给热度与上架时间，不派生的话「最热 / 最新」两个按钮点了没反应。
    merged = 0
    patched = 0
    fixed = 0
    if not args.no_merge:
        snap = catalog.load(CH_ID)
        if snap and snap.get("items"):
            rank = {}
            by_slug = {}                     # 台账以 book_id 为键，回填要按 slug 索引
            for rec in items.values():
                sl = str(rec.get("slug") or "")
                if not sl:
                    continue
                by_slug[sl] = rec
                lists = rec.get("lists") or {}
                scores = []
                for key, base in (("hot", 2000), ("new", 1000)):
                    r = (lists.get(key) or {}).get("rank")
                    if isinstance(r, int) and r > 0:
                        scores.append(base - r)
                if scores:
                    rank[sl] = max(scores)

            # 4a) 已有条目回填 heat / createdAt / 封面 / 集数（台账里 239 部，历史存量保持原样）
            #
            # 封面为什么要回填：provider 剧第一次被我们看到时，poster_url 还挂在上游图床
            # （anyoss.anyreel.app / tiktokcdn / kalostv…），等它真入库进 narto 自己的库，
            # 台账里的 cover 会换成站点自有图床。但「并进目录」这一步以前只 add 不 update，
            # 目录里那张就永远停在旧地址 —— 上游图床过期或被防盗链一挡，卡片全变「无封面」。
            # 这就是「抓新热之后新剧一片空封面」的直接原因。
            patched = 0
            fixed = 0
            _own = ("narto-drama.com", "nartodrama-api.online")
            for x in snap["items"]:
                sl = str(x.get("slug") or "")
                rec = by_slug.get(sl) if sl else None
                if not rec:
                    continue
                h = rank.get(sl)
                if h is not None and int(x.get("heat") or 0) != h:
                    x["heat"] = h
                    patched += 1
                ms = int(rec.get("first") or 0)
                if ms and int(x.get("createdAt") or 0) != ms:
                    x["createdAt"] = ms

                cv = str(rec.get("cover") or "")
                cur_cv = str(x.get("cover") or "")
                if cv and cv != cur_cv:
                    cur_own = any(h2 in cur_cv for h2 in _own)
                    new_own = any(h2 in cv for h2 in _own)
                    # 换的条件：目录那张不是自家图床（容易被防盗链/过期干掉），
                    # 或者台账已经换成自家图床（更稳、不再变）
                    if new_own or not cur_own:
                        x["cover"] = cv
                        fixed += 1

                ep = int(rec.get("epCount") or 0)
                if ep and int(x.get("epCount") or 0) != ep:
                    x["epCount"] = ep
                    fixed += 1

            have_slug = {str(x.get("slug") or "") for x in snap["items"]}
            have_title = {norm_title(str(x.get("title") or "")) for x in snap["items"]}
            add = []
            for rec in sorted(items.values(), key=lambda r: -int(r.get("first") or 0)):
                sl = str(rec.get("slug") or "")
                t = str(rec.get("title") or "")
                if not sl or sl in have_slug or not t:
                    continue
                if norm_title(t) in have_title:
                    continue
                add.append({
                    "id": sl, "slug": sl, "title": t, "cover": str(rec.get("cover") or ""),
                    "epCount": int(rec.get("epCount") or 0), "freeCount": int(rec.get("epCount") or 0),
                    "payMode": "free", "vip": False, "heat": rank.get(sl, 0),
                    "createdAt": int(rec.get("first") or now_ms), "variants": [],
                    "source": "hot-new",
                })
                have_slug.add(sl)
                have_title.add(norm_title(t))
            if add or patched or fixed:
                if add:
                    snap["items"] = add + snap["items"]
                    snap["count"] = len(snap["items"])
                snap["hotNewMergedAt"] = now_ms
                tmp = catalog.path_of(CH_ID).with_suffix(".tmp")
                tmp.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, catalog.path_of(CH_ID))
                merged = len(add)
            log(f"[4/4] 并进目录快照：新增 {merged} 部，热度/时间回填 {patched} 部，"
                f"封面/集数修正 {fixed} 部")

    # 5) 日报
    # 用「台账里 first 落在今天的全部条目」重建，而不是只写本次新增的：
    # 同一天手动再点一次「抓新热」时本次 fresh 是 0，但当天收录过的剧不该从日报里消失。
    fresh_ok = [r for r in fresh if r.get("slug")]
    today_ok = [r for r in items.values()
                if r.get("slug")
                and datetime.fromtimestamp(int(r.get("first") or 0) / 1000).strftime("%Y-%m-%d") == today]
    DIGEST_DIR.mkdir(parents=True, exist_ok=True)
    digest = DIGEST_DIR / f"{today}.md"
    lines = [f"# Narto 每日采集 · {today}", "",
             f"- 采集时间：{now.strftime('%Y-%m-%d %H:%M')}",
             f"- Hot 🔥：{stat.get('hot', {}).get('items', 0)} 部 / {stat.get('hot', {}).get('pages', 0)} 页",
             f"- New：{stat.get('new', {}).get('items', 0)} 部 / {stat.get('new', {}).get('pages', 0)} 页",
             f"- 台账累计：{len(items)} 部；今日收录：{len(today_ok)} 部"
             f"（本次新发现 {len(fresh)} 部）",
             ""]
    if today_ok:
        lines += ["## 首次收录", "", "| 收录日期 | 剧名 | 出现位置 | 集数 | 详情 |",
                  "|---|---|---|---|---|"]
        for r in sorted(today_ok, key=lambda x: str(x.get("title") or "").lower()):
            where = "、".join(
                f"{'Hot' if k == 'hot' else 'New'} #{v.get('rank')}"
                for k, v in (r.get("lists") or {}).items())
            lines.append(f"| {datetime.fromtimestamp(int(r['first']) / 1000).strftime('%Y-%m-%d')} "
                         f"| {r.get('title')} | {where} | {r.get('epCount') or '?'} "
                         f"| [打开]({N.BASE}/detail/watch/{r['slug']}?lang=en-US) |")
        lines.append("")
    digest.write_text("\n".join(lines), encoding="utf-8")

    result = {
        "ok": True, "date": today, "channel": CH_ID,
        "tabs": tabs, "stat": stat,
        "tracked": len(items), "newly": len(fresh), "newly_ok": len(fresh_ok),
        "collected": len(found), "today_total": len(today_ok),
        # 今天收录的全部剧（不只是本次新增）：前端据此打 NEW 标，换天自动换批
        "todaySlugs": [str(r.get("slug") or "") for r in today_ok if r.get("slug")],
        "merged": merged, "fixed": fixed, "patched": patched,
        "seen_added": added_seen, "catalog_sync": sync_info or None,
        "digest": str(digest),
        "items": [{"title": r.get("title"), "slug": r.get("slug"),
                   "first": datetime.fromtimestamp(int(r["first"]) / 1000).strftime("%Y-%m-%d"),
                   "lists": {k: v.get("rank") for k, v in (r.get("lists") or {}).items()},
                   "epCount": r.get("epCount") or 0} for r in fresh_ok],
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"\n完成：累计 {len(items)} 部，今日收录 {len(today_ok)} 部"
              f"（本次新增 {len(fresh_ok)} 部），并入目录 {merged} 部\n日报：{digest}")
    LAST.clear()
    LAST.update(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
