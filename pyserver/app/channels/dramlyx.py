"""dramlyx 渠道：把已有的 site.py 包装成 Channel 接口。

**不做任何逻辑改写**——site.py 里的三条硬规则（600ms 限流、匿名优先、
10 分钟签名）都是踩坑换来的，这里只做形状适配。
"""
from __future__ import annotations

from .. import config, site

from .base import Channel


class DramlyxChannel(Channel):
    id = "dramlyx"
    name = "Dramlyx"
    label = "主站 · 加密正片"
    color = "#ff003c"
    site = config.SITE
    has_auth = True
    # 无 EXT-X-KEY = 明文模糊诱饵流（实测：带令牌取址时站点下发）
    unkeyed_is_decoy = True
    caps = {"free": True, "all": True, "resolve": True, "download": True}
    media_hosts = ("media.dramlyx.com",)   # 代理只转发这个域，别扩成开放代理
    detail_url = config.SITE + "/drama/{slug}"
    probe_url = config.SITE + "/"

    # ---- 列表 ----
    # 统一形状：{id, slug, title, cover, epCount, freeCount, payMode, vip, heat, createdAt}
    # 注意 dramlyx 原始字段是 title_i18n / cover_path / ep_count，必须在这里就转好，
    # 否则上层按 title 读会拿到空字符串。
    @staticmethod
    def _uni(d: dict) -> dict:
        # createdAt 统一成毫秒时间戳：站点的 created_at 是 ISO 字符串
        created_ms = 0
        raw = d.get("created_at")
        if isinstance(raw, (int, float)) and raw > 0:
            created_ms = int(raw)
        elif isinstance(raw, str) and raw.strip():
            try:
                from datetime import datetime, timezone
                dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                created_ms = int(dt.timestamp() * 1000)
            except Exception:
                created_ms = 0
        return {
            "id": str(d.get("id") or ""), "slug": str(d.get("slug") or ""),
            "title": site.title_of(d), "cover": str(d.get("cover_path") or ""),
            "epCount": int(d.get("ep_count") or 0),
            "freeCount": int(d.get("free_ep_count") or 0),
            "payMode": str(d.get("pay_mode") or ""),
            "vip": bool(d.get("vip") or d.get("vip_only")),
            "heat": int(d.get("heat") or 0),
            "createdAt": created_ms,
        }

    def list_free(self) -> dict:
        pool = site.free_pool()
        return {"items": [self._uni(x) for x in (pool.get("items") or []) if x.get("id")],
                "rotate": pool.get("rotate"), "day": pool.get("day"),
                "next_at": pool.get("next_at"), "source": pool.get("source")}

    def list_dramas(self, sort: str = "latest", offset: int = 0,
                    limit: int = 48, q: str = "") -> dict:
        pj = site.list_dramas(sort, offset, limit, q)
        return {"items": [self._uni(x) for x in (pj.get("items") or [])],
                "total": int(pj.get("total") or 0),
                "has_more": bool(pj.get("has_more"))}

    def title_of(self, d: dict) -> str:
        return site.title_of(d)

    def synopsis_of(self, d: dict) -> str:
        return site.synopsis_of(d)

    def cover_of(self, d: dict) -> str:
        return str(d.get("cover_path") or d.get("cover") or "")

    # ---- 详情 ----
    def parse_key(self, url: str) -> str | None:
        return site.parse_key(url)

    def resolve(self, key: str) -> dict:
        d = site.drama(key)
        if not d.get("id"):
            raise RuntimeError(f"剧集不存在: {key}")
        # 站点详情自带中英文两套文案（title_i18n / desc_i18n），
        # 简介.txt 的「中文在上、English 在下」就靠这两个字段，别只留英文
        ti = d.get("title_i18n") or {}
        di = d.get("desc_i18n") or {}
        return {
            "id": str(d["id"]), "slug": str(d.get("slug") or ""),
            "title": site.title_of(d), "cover": str(d.get("cover_path") or ""),
            "synopsis": site.synopsis_of(d),
            "titleZh": str(ti.get("zh") or "").strip(),
            "synopsisZh": str(di.get("zh") or "").strip(),
            "tags": [t for t in (d.get("tags") or []) if t],
            "categories": [c for c in (d.get("categories") or []) if c],
            "epCount": int(d.get("ep_count") or 0),
            "payMode": str(d.get("pay_mode") or ""),
            "url": f"{config.SITE}/drama/{d.get('slug')}",
            "raw": d,
        }

    def episodes(self, drama_id: str) -> list[dict]:
        raw = site.episodes(drama_id)
        return [{"seq": int(e.get("seq") or 0), "id": str(e["id"]),
                 "dur": int(e.get("duration_sec") or 0),
                 "locked": e.get("locked") is True} for e in raw if e.get("id")]

    # ---- 播放 / 媒体 ----
    def play(self, ep_id: str) -> dict:
        return site.play(ep_id)

    def get_bytes(self, url: str, **kw) -> bytes:
        return site.get_bytes(url, **kw)
