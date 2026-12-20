"""自动同步（无人值守）：定时看免费池 → 新剧入库 → 补下缺的集 → 清临时文件。

只有设了 AUTO_SYNC_MINUTES 才启动；默认关闭，避免本地跑的时候悄悄替你下东西。
"""
from __future__ import annotations

import threading
import time

from . import channels, config, jobs, store

_status = {"last_run": 0.0, "last_msg": "", "runs": 0}


def status() -> dict:
    return dict(_status)


def _tick() -> str:
    """跑一轮：返回一句人话结果。"""
    if jobs.current_download() and jobs.current_download().running:
        return "跳过：有下载任务在跑"
    if jobs.current_extract() and jobs.current_extract().running:
        return "跳过：有提取任务在跑"

    # 自动同步只跑有「免费池」概念的渠道（目前是 dramlyx）；
    # narto 这类全站可下的渠道不设无人值守，避免把整个镜像站拖下来。
    auto_chs = [c for c in channels.all_channels() if c.caps.get("free")]
    if not auto_chs:
        return "没有支持免费池的渠道"
    ch = auto_chs[0]

    pool = ch.list_free()
    items = [x for x in (pool.get("items") or []) if x.get("id")]
    if not items:
        return "免费池为空"

    try:
        lib = store.read_lib_items()
    except Exception as e:
        return f"读库失败: {e}"
    known = {str(x.get("id")) for x in lib if store.item_channel(x) == ch.id}
    new = [x for x in items if str(x.get("id")) not in known]
    msg = []
    if new:
        jobs.start_extract("all", channel=ch.id)
        msg.append(f"新剧 {len(new)} 部开始提取")
        # 提取是异步的，本轮不再往下走
        _cleanup()
        return "；".join(msg)

    if config.AUTO_SYNC_DOWNLOAD:
        for x in lib:
            have = store.count_local_eps(
                store.resolve_local_dir(str(x.get("title") or ""), store.item_channel(x)))
            want = sum(1 for e in (x.get("episodes") or []) if e.get("hls"))
            if want > 0 and have < want:
                title = str(x.get("title") or "")
                jobs.start_download("lib", str(x.get("id")), title=title,
                                    folder=store.folder_for(title, channel=store.item_channel(x)),
                                    seqs="all", total=want,
                                    channel=store.item_channel(x))
                msg.append(f"补下《{title}》{want - have} 集")
                break
    _cleanup()
    return "；".join(msg) if msg else "无变化"


def _cleanup() -> None:
    """清掉超过 1 天的临时下载目录。"""
    try:
        cutoff = time.time() - 86400
        for p in config.TMP_DIR.glob("dl_*"):
            if p.is_dir() and p.stat().st_mtime < cutoff:
                import shutil
                shutil.rmtree(p, ignore_errors=True)
    except Exception:
        pass


def _loop(interval_min: int) -> None:
    while True:
        try:
            _status["last_msg"] = _tick()
            _status["last_run"] = time.time()
            _status["runs"] += 1
        except Exception as e:
            _status["last_msg"] = f"出错: {type(e).__name__}: {e}"
        time.sleep(max(60, interval_min * 60))


def start() -> threading.Thread:
    t = threading.Thread(target=_loop, args=(config.AUTO_SYNC_MINUTES,),
                         daemon=True, name="autosync")
    t.start()
    return t
