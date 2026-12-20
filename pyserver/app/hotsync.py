"""抓新热 —— 各渠道的「只抓热门 / 新上架」，不跑全量、不下片。

三个渠道的上游能力并不一样，所以这里不假装统一，各自走最合适的路：

- **narto**：站点有独立的 Hot 🔥 / New 两个 provider 分栏，和 `?page=N` 那个总库
  零重合，是真正意义上的「热榜 + 新上架」。直接复用 `scripts/narto_daily.py`
  的采集逻辑（认 tab_key → 抓分栏 → 302 解析 slug → 记首次收录日期 → 并进目录 → 出日报）。
- **dramlyx**：没有独立热榜池，用 `sort=hot` 的前 N 页近似「当前热门 + 新上架」，
  按 slug 去重后 upsert 进快照；新出现的条目才计入 newly。
- **yourchannel**：列表接口本身就是首页运营位（不分页、也没有 hot 排序），
  「抓新热」等于重抓首页推荐位并 upsert —— 对这个渠道来说和抓全量等价。

每次执行的结果落 `DATA_DIR/hot_last_<ch>.json`，前端拿 `date == 今天` 点绿灯。
失败不写日期（只写 error），所以失败那天灯还是红的，可以立刻重试。
"""
from __future__ import annotations

import importlib.util
import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

from . import catalog, channels
from .channels.base import norm_title
from .config import DATA_DIR

_ND_PATH = Path(__file__).resolve().parents[1] / "scripts" / "narto_daily.py"

# 每个渠道一把锁 + 一份内存态（running/progress），落盘那份是「上次跑完的结论」
_locks: dict[str, threading.Lock] = {}
_live: dict[str, dict] = {}
_guard = threading.Lock()


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _rec_path(ch_id: str) -> Path:
    return DATA_DIR / f"hot_last_{ch_id}.json"


def _rec_load(ch_id: str) -> dict:
    try:
        obj = json.loads(_rec_path(ch_id).read_text(encoding="utf-8"))
        if isinstance(obj, dict):
            return obj
    except Exception:                                # noqa: BLE001
        pass
    return {}


def _rec_save(ch_id: str, rec: dict) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = _rec_path(ch_id).with_suffix(".tmp")
        tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, _rec_path(ch_id))
    except Exception:                                # noqa: BLE001
        pass


def _set_live(ch_id: str, **kw) -> None:
    with _guard:
        cur = _live.setdefault(ch_id, {"running": False, "progress": 0, "error": ""})
        cur.update(kw)


def status(ch_id: str) -> dict:
    """给前端：上次执行记录 + 当前是否在跑 + 今天跑没跑过。"""
    rec = dict(_rec_load(ch_id))
    with _guard:
        live = dict(_live.get(ch_id) or {})
    if live:
        rec["running"] = bool(live.get("running"))
        rec["progress"] = int(live.get("progress") or 0)
        if live.get("error"):
            rec["error"] = str(live["error"])
        if live.get("phase"):
            rec["phase"] = str(live["phase"])
    rec["running"] = bool(rec.get("running"))
    rec["today"] = bool(rec.get("date") == _today() and not rec.get("error"))
    return rec


def status_all() -> dict[str, dict]:
    return {ch.id: status(ch.id) for ch in channels.all_channels()}


def start(ch_id: str, *, pages: int = 8, workers: int = 2) -> dict:
    """启动一次后台抓取（不阻塞 HTTP 请求），前端轮询 /api/catalog 看结果。"""
    if not channels.exists(ch_id):
        raise RuntimeError("未知渠道")
    with _guard:
        cur = _live.get(ch_id) or {}
        if cur.get("running"):
            return {"started": False, "running": True, "msg": "已经在抓了"}
        _live[ch_id] = {"running": True, "progress": 0, "error": "", "phase": "启动"}
    threading.Thread(target=_run, args=(ch_id, max(1, pages), max(1, workers)),
                     daemon=True).start()
    return {"started": True, "running": True}


def _run(ch_id: str, pages: int, workers: int) -> None:
    t0 = time.time()
    today = _today()
    try:
        if ch_id == "narto":
            res = _run_narto(pages, workers)
        else:
            res = _run_generic(ch_id, pages)
        # NEW 标 = 「最近 48 小时内新收录的剧」，不再按「当天」清零。
        # 原来的 `prev["date"] == today` 会在跨零点后的第一次抓取把昨天抓到的 NEW
        # 全部抹掉（用户凌晨看到 NEW 全消失，以为白抓了）。改成按上一批的时间戳过期：
        # 48 小时内的上一批继续沿用，再点一次只累加，不会滚雪球超过两批。
        prev = _rec_load(ch_id)
        prev_ts = int(prev.get("ts") or 0)
        prev_alive = bool(prev.get("freshSlugs")) and not prev.get("error") and \
            (time.time() * 1000 - prev_ts) < 48 * 3600 * 1000
        carry = list(prev.get("freshSlugs") or []) if prev_alive else []
        fresh = list(dict.fromkeys(
            [str(x) for x in carry + list(res.get("freshSlugs") or []) if x]))
        rec = {
            "channel": ch_id, "date": today, "ts": int(time.time() * 1000),
            "count": int(res.get("count") or 0),
            "newly": int(res.get("newly") or 0),
            "merged": int(res.get("merged") or 0),
            "updated": int(res.get("updated") or 0),
            # narto 专有：本次把目录里过时/上游图床的封面换回站点自有图床的数量
            "fixed": int(res.get("fixed") or 0),
            "patched": int(res.get("patched") or 0),
            "elapsed": round(time.time() - t0, 1),
            "error": str(res.get("error") or "")[:200],
            # 今天抓到的全部新剧（slug/id）：前端给它们打 NEW 标，明天自动换批
            "freshSlugs": fresh,
        }
        for k in ("stat", "tabs", "digest", "note"):
            if res.get(k):
                rec[k] = res[k]
        _rec_save(ch_id, rec)
        _set_live(ch_id, running=False, progress=0,
                  error=rec["error"], phase="完成" if not rec["error"] else "失败")
    except Exception as e:                           # noqa: BLE001 - 后台线程别抛
        err = f"{type(e).__name__}: {e}"[:200]
        _rec_save(ch_id, {"channel": ch_id, "date": today, "ts": int(time.time() * 1000),
                          "count": 0, "newly": 0, "merged": 0, "error": err,
                          "elapsed": round(time.time() - t0, 1)})
        _set_live(ch_id, running=False, progress=0, error=err, phase="失败")


# ---------------- narto：复用 scripts/narto_daily.py ----------------
def _narto_mod():
    spec = importlib.util.spec_from_file_location("_narto_daily_rt", _ND_PATH)
    if not spec or not spec.loader:
        raise RuntimeError("找不到 narto_daily.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_narto(pages: int, workers: int) -> dict:
    mod = _narto_mod()
    _set_live("narto", progress=0, phase="抓 Hot/New 分栏")
    rc = mod.main(["--pages", str(pages), "--workers", str(workers)])
    if rc != 0:
        raise RuntimeError(f"narto 采集退出码 {rc}")
    data = dict(getattr(mod, "LAST", None) or {})
    if not data:
        raise RuntimeError("narto 采集没返回结果")
    return {
        "count": int(data.get("collected") or data.get("tracked") or 0),
        "newly": int(data.get("newly") or 0),
        "merged": int(data.get("merged") or 0),
        "fixed": int(data.get("fixed") or 0),
        "patched": int(data.get("patched") or 0),
        "freshSlugs": [str(x) for x in (data.get("todaySlugs") or []) if x],
        "stat": data.get("stat"), "tabs": data.get("tabs"),
        "digest": data.get("digest"),
        "note": (f"Hot/New 抓 {data.get('collected') or 0} 部 · "
                 f"台账累计 {data.get('tracked') or 0} 部 · "
                 f"今日收录 {data.get('today_total') or 0} 部"),
    }


# ---------------- 其他渠道：sort=hot 前 N 页 upsert ----------------
_UPSERT_KEYS = ("heat", "epCount", "freeCount", "payMode", "vip", "cover", "title")


def _run_generic(ch_id: str, pages: int) -> dict:
    ch = channels.get(ch_id)
    limit = max(24, min(240, pages * 48))
    _set_live(ch_id, progress=0, phase="读热门列表")
    pj = ch.list_dramas("hot", 0, limit, "")
    incoming = [d for d in (pj.get("items") or []) if (d.get("slug") or d.get("id"))]
    if not incoming:
        return {"count": 0, "newly": 0, "merged": 0, "error": "上游没有返回任何条目"}

    snap = catalog.load(ch_id)
    if not snap or not snap.get("items"):
        # 还没抓过全量：没有快照可比对，只能如实报告，别把目录写成半截
        return {"count": len(incoming), "newly": len(incoming), "merged": 0,
                "note": "该渠道还没有全量快照，先点一次「抓全量」再抓新热才有对比基准"}

    items = snap["items"]
    idx: dict[str, int] = {}
    for i, x in enumerate(items):
        for k in (str(x.get("slug") or ""), str(x.get("id") or "")):
            if k and k not in idx:
                idx[k] = i

    now_ms = int(time.time() * 1000)
    have_title = {norm_title(str(x.get("title") or "")) for x in items}
    add: list[dict] = []
    updated = 0
    for d in incoming:
        slug = str(d.get("slug") or "")
        did = str(d.get("id") or "")
        title = str(d.get("title") or "").strip()
        if not title:
            continue
        hit = idx.get(slug) if slug in idx else (idx.get(did) if did in idx else None)
        if hit is not None:
            cur = items[hit]
            for k in _UPSERT_KEYS:
                v = d.get(k)
                if v not in (None, "", 0):
                    cur[k] = v
            updated += 1
            continue
        nt = norm_title(title)
        if nt in have_title:
            continue
        add.append({
            "id": did or slug, "slug": slug or did, "title": title,
            "cover": str(d.get("cover") or ""),
            "epCount": int(d.get("epCount") or 0),
            "freeCount": int(d.get("freeCount") or 0),
            "payMode": str(d.get("payMode") or ""),
            "vip": bool(d.get("vip")), "heat": int(d.get("heat") or 0),
            # 上游给了真实上架时间就留着，没有才用「今天」占位
            "createdAt": int(d.get("createdAt") or 0) or now_ms,
            "variants": d.get("variants") or [], "source": "hot-new",
        })
        have_title.add(nt)

    if add:
        snap["items"] = add + items
        snap["count"] = len(snap["items"])
        snap["hotNewMergedAt"] = now_ms
        tmp = catalog.path_of(ch_id).with_suffix(".tmp")
        tmp.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, catalog.path_of(ch_id))

    return {"count": len(incoming), "newly": len(add), "merged": len(add),
            "updated": updated,
            "freshSlugs": [str(a.get("slug") or "") for a in add if a.get("slug")],
            "note": f"热门前 {limit} 部：新增 {len(add)}、更新 {updated}"}
