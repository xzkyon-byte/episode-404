"""站点失效（404 / 已下架）记账。

档案里的条目是从站点提取来的，站点删剧之后我们这边还在：点「查看」打开的详情页是 404，
点「下载」也会整单失败。以前只能在失败提示里看到「HTTP 404」，分不清是网络问题还是剧没了。

这里只记**明确的下架信号**（HTTP 404 / 410、上游回「不存在」）。限流 429、401、超时、
连接重置一律不记 —— 那些是临时故障，记下来会冤枉好剧，用户看到灰标就会把条目删掉。
解析成功一次就自动销账（站点重新上架 / 之前误判都能自愈）。
"""
from __future__ import annotations

import json
import os
import threading
import time

from . import config

_PATH = config.DATA_DIR / "gone.json"
_LOCK = threading.Lock()
_CACHE: dict = {"mtime": -1.0, "data": {}}

# 上游明确说「没有这部剧」的几种说法（dramlyx 抛 SiteError("HTTP 404 ...")，
# narto/yourchannel 抛 RuntimeError("剧集不存在: xxx")）
_GONE_HINTS = ("http 404", "http 410", "404 not found", "410 gone",
               "剧集不存在", "没有这部剧", "not exist")


def looks_gone(err) -> bool:
    """异常像不像「这部剧站点没有」（而不是网络抖动）。"""
    s = str(err or "").lower()
    return any(h in s for h in _GONE_HINTS)


def _load() -> dict:
    try:
        mt = _PATH.stat().st_mtime
    except OSError:
        return {}
    with _LOCK:
        if _CACHE["mtime"] == mt:
            return _CACHE["data"]
    try:
        obj = json.loads(_PATH.read_text(encoding="utf-8"))
    except Exception:
        obj = {}
    data: dict = {}
    if isinstance(obj, dict):
        for ch, m in obj.items():
            if isinstance(m, dict):
                data[str(ch)] = {str(k): int(v or 0) for k, v in m.items()}
    with _LOCK:
        _CACHE["mtime"] = mt
        _CACHE["data"] = data
    return data


def _save(data: dict) -> None:
    try:
        _PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, _PATH)
        with _LOCK:
            _CACHE["mtime"] = _PATH.stat().st_mtime
            _CACHE["data"] = data
    except Exception:
        pass


def mark(ch_id: str, key: str) -> None:
    key = str(key or "").strip()
    if not key:
        return
    data = _load()
    m = data.setdefault(ch_id or "", {})
    if not m.get(key):
        m[key] = int(time.time() * 1000)
        _save(data)


def clear(ch_id: str, *keys: str) -> None:
    data = _load()
    m = data.get(ch_id or "")
    if not m:
        return
    hit = False
    for k in keys:
        k = str(k or "").strip()
        if k and k in m:
            m.pop(k, None)
            hit = True
    if hit:
        if m:
            data[ch_id] = m
        else:
            data.pop(ch_id, None)
        _save(data)


def at(ch_id: str, *keys: str) -> int:
    """返回记录的下架时间（毫秒），没记录返回 0。"""
    m = _load().get(ch_id or "") or {}
    for k in keys:
        k = str(k or "").strip()
        if k and m.get(k):
            return int(m[k])
    return 0


def is_gone(ch_id: str, *keys: str) -> bool:
    return at(ch_id, *keys) > 0


def count() -> int:
    return sum(len(m) for m in _load().values())


def as_map() -> dict:
    """整份记录（按 mtime 缓存）。批量判断时用这个，避免逐条 stat。"""
    return _load()
