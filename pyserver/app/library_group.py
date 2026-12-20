"""档案归并：把不同渠道的「同名剧」聚成一张卡片。

规则：
- 归一化剧名相同，**且**判定为同一部剧（`dedupe.same_show`）→ 同一组；
  同名但简介对不上（镜像站把不同的剧用同一个名字上架）→ 拆成各自一组，
  否则会出现「同一部剧两个渠道、集数 60 vs 80」的假合并；
- 同渠道内如果有重复（同一剧被提取两次），只留 capturedAt 最新的；
- 组的排序取组内最新 capturedAt（保证新提取的剧浮到前面）；
- 每个组带 `channels` 数组，前端据此显示「渠道数量」角标和切换 tab。
"""
from __future__ import annotations

from . import channels, dedupe, gone, store


def _folder_of(title: str, ch_id: str):
    """按「剧名 + 渠道」找归档目录。同一部剧两个渠道各有一份目录时不能认错。"""
    return store.resolve_local_dir(title, ch_id)


def build_groups(items: list[dict], *, with_local: bool = True,
                 only_usable: bool = True) -> list[dict]:
    """items = library.json 的原始条目。返回按剧名归并后的组列表。"""
    # 归一化剧名 → 该名字下的若干「真·不同剧」组（通常是 1 个）
    buckets: dict[str, list[dict]] = {}
    # 站点已下架记账（解析时明确 404 过的），一次读盘，逐条查
    dead = gone.as_map()

    for x in items:
        eps = x.get("episodes") or []
        n_hls = sum(1 for e in eps if e.get("hls"))
        if only_usable and n_hls <= 0:
            continue
        title = str(x.get("title") or "")
        ch_id = store.item_channel(x)
        key = channels.norm_title(title) or (ch_id + ":" + str(x.get("id") or ""))

        folder = _folder_of(title, ch_id) if with_local else None
        local_n = store.count_local_eps(folder) if folder else 0
        local_seqs = store.local_seqs(folder) if folder else []

        entry = {
            "channel": ch_id,
            "channelName": channels.get(ch_id).name,
            "channelColor": channels.get(ch_id).color,
            "id": str(x.get("id") or ""),
            "slug": str(x.get("slug") or ""),
            "freeCount": n_hls,
            "lockCount": int(x.get("lockCount") or 0),
            "epCount": int(x.get("epCount") or 0),
            "capturedAt": int(x.get("capturedAt") or 0),
            "localCount": local_n,
            "localSeqs": local_seqs,
            "folderExists": folder is not None,
            "folder": str(folder or ""),
            "url": str(x.get("url") or ""),
            "cover": str(x.get("cover") or ""),
            "synopsis": str(x.get("synopsis") or ""),
            "tags": x.get("tags") or [],
            "categories": x.get("categories") or [],
            # 语种角标：老条目没有 lang（提取时还没这个字段），按渠道默认补，
            # 否则一升级资源库卡片全是空白
            "lang": str(x.get("lang") or getattr(channels.get(ch_id), "default_lang", "EN") or ""),
            "title": title,
            # 站点还认这部剧吗：解析时明确 404 过才算，网络抖动不记（见 gone.py）
            "siteGone": bool((dead.get(ch_id) or {}).get(str(x.get("slug") or ""))
                             or (dead.get(ch_id) or {}).get(str(x.get("id") or ""))),
        }

        bucket = buckets.setdefault(key, [])
        target = None
        first_why, first_sc = "", 0.0
        for i, g in enumerate(bucket):
            ok, why, sc = dedupe.same_show(entry, g["channels"][0])
            if i == 0:
                first_why, first_sc = why, sc
            if ok:
                entry["mergeWhy"] = why
                entry["mergeScore"] = round(float(sc), 3)
                target = g
                break

        if target is None:
            g = {
                "key": key, "title": title,
                "cover": entry["cover"], "synopsis": entry["synopsis"],
                "tags": entry["tags"], "categories": entry["categories"],
                "capturedAt": entry["capturedAt"], "url": entry["url"], "folder": entry["folder"],
                "channelCount": 1,
                "channels": [entry],
                # 拆出来的组（bucket 里已经有另一组同名剧）要说明为什么没合并，
                # 前端据此在卡片上标「同名·不同剧」
                "splitReason": first_why if bucket else "",
                "splitScore": round(float(first_sc), 3) if bucket else 0.0,
            }
            bucket.append(g)
            continue

        g = target
        # 同渠道重复：保留较新的那条
        same = next((c for c in g["channels"] if c["channel"] == ch_id), None)
        if same:
            if entry["capturedAt"] >= same["capturedAt"]:
                g["channels"][g["channels"].index(same)] = entry
        else:
            g["channels"].append(entry)
            g["channelCount"] = len(g["channels"])
        if entry["capturedAt"] > g["capturedAt"]:
            g["capturedAt"] = entry["capturedAt"]
            g["cover"] = g["cover"] or entry["cover"]
        if not g["synopsis"] and entry["synopsis"]:
            g["synopsis"] = entry["synopsis"]

    out = []
    for key, arr in buckets.items():
        for i, g in enumerate(arr):
            # key 必须唯一（前端/接口按它认组），拆出来的第 2+ 组加序号
            g["key"] = key if i == 0 else f"{key}#{i + 1}"
            # 同一个剧名下出现多组 = 同名但判定为不同的剧。两组都要标，
            # 只标被拆出来的那组，用户看到两张同名卡会以为是 bug
            g["sameNameCount"] = len(arr)
            out.append(g)
    for g in out:
        g["channelCount"] = len(g["channels"])
        # 渠道顺序按注册顺序，前端 tab 稳定
        order = {c.id: i for i, c in enumerate(channels.all_channels())}
        g["channels"].sort(key=lambda c: order.get(c["channel"], 99))
        g["localCount"] = sum(c["localCount"] for c in g["channels"])
        g["freeCount"] = sum(c["freeCount"] for c in g["channels"])
        # 站点失效：组内所有渠道都 404 才算整部下架；只有部分渠道没了就列出是哪几个，
        # 前端文案不一样（「站点已下架」/「narto 已下架」）
        gone_ones = [c for c in g["channels"] if c.get("siteGone")]
        g["goneChannels"] = [c.get("channelName") or c.get("channel") for c in gone_ones]
        g["siteGone"] = bool(gone_ones) and len(gone_ones) == len(g["channels"])
        g["cover"] = g.get("cover") or next((c["cover"] for c in g["channels"] if c["cover"]), "")
        # 卡片右上角的语种角标：同名剧在多个渠道时取第一个有语言的（渠道顺序已固定）
        g["lang"] = next((c.get("lang") for c in g["channels"] if c.get("lang")), "")
        g["url"] = g.get("url") or next((c["url"] for c in g["channels"] if c["url"]), "")
        g["folder"] = g.get("folder") or next((c["folder"] for c in g["channels"] if c["folder"]), "")
    out.sort(key=lambda g: g["capturedAt"], reverse=True)
    return out
