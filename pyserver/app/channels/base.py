"""渠道基类：定义一个片源要提供什么能力，以及各渠道之间的**语义差异**。

设计要点（为什么不是简单的「同接口多实现」）：

1. **流的真假判定是渠道私有的**
   dramlyx：`#EXT-X-KEY` 缺失 = 站点下发的明文模糊诱饵流，必须拒绝下载；
   narto：明文 m3u8 就是正片（ReelShort 原始 CDN，不加密），无密钥是正常态。
   所以 `unkeyed_is_decoy` 是渠道属性，不是全局规则。

2. **地址寿命不同**
   dramlyx 签名 10 分钟过期，必须现场续期；narto 的 play_url 由 SSR 内嵌，
   有效期约 12 小时，但仍走「现场取」以统一逻辑。

3. **凭据需求不同**
   dramlyx 有账号体系（令牌/账密/cookie）；narto 只有一个轻挑战 cookie，
   程序自己生成即可，不需要用户填任何东西。

统一的数据结构（所有渠道都必须返回这个形状）：

剧（drama）:
    {id, slug, title, cover, synopsis, tags, categories, epCount, payMode, url}
集（episode）:
    {seq, id, dur, locked}
播放（play）:
    {hls, anon, locked}
"""
from __future__ import annotations

import re
import urllib.parse

_WS = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")


def norm_title(s: str) -> str:
    """剧名归一化：用于跨渠道判断「同名剧」。忽略大小写、标点、空白、全角符号。"""
    return _WS.sub("", (s or "").lower())


class Channel:
    """片源渠道。子类至少要实现 list_dramas / resolve / episodes / play。"""

    # ---- 元信息（子类覆盖）----
    id: str = ""
    name: str = ""            # 侧栏显示名
    label: str = ""           # 一句话说明
    color: str = "#00e5ff"    # 角标颜色
    site: str = ""
    has_auth: bool = False    # 是否需要用户在「凭据」里填东西
    unkeyed_is_decoy: bool = True   # 无 EXT-X-KEY 是否代表诱饵流
    # createdAt 的语义：publish = 站点给的上架时间；seen = 上游没有日期，
    # 用「我们第一次抓到它的日期」代替（前端文案显示「收录」而非「上架」）
    date_kind: str = "publish"

    # 站点默认语种（ISO 639-1 大写两字母），提取时写进资源库给卡片打 CN/EN/JP 角标。
    # 只有上游带语言字段的渠道（YourChannel）会按剧覆盖，其余渠道站点上根本没有
    # 语言信息（详情页、JSON-LD、音频轨道 TAG:language 全查过，都是 und），
    # 只能按站点内容语种给默认值 —— 这两个站都是英文站、英文配音+英文字幕。
    default_lang: str = "EN"

    # 详情页链接模板，`{slug}` 会被替换。条目自带 url 时以条目为准，
    # 没有 url（老快照、列表接口不给）时用它兜底 —— 前端「提取地址 / 下载」
    # 就是靠这个拼链接，写死站点会导致点了跑到别的渠道去。
    detail_url: str = ""

    # 连通性探测用（`/api/net?probe=1` 和 deploy/preflight.sh 都参考它）：
    # 填站点根地址即可，用来判断这个渠道在当前网络下直连能不能通。
    probe_url: str = ""

    # ---- 能力开关：不支持的功能在接口里返回空而不是报错 ----
    caps = {"free": True, "all": True, "resolve": True, "download": True}

    # 封面图床白名单（后缀匹配）。media_hosts 管正片分片，这个只管封面，
    # 两者不要混：混在一起会让「封面域名」顺带获得拉流权限。
    cover_hosts: tuple[str, ...] = ()

    # ---------------- 列表 ----------------
    def list_free(self) -> dict:
        """当前可白拿的一批剧。返回 {items, rotate, day, next_at, source}"""
        return {"items": [], "rotate": 60, "day": "", "next_at": None, "source": "none"}

    def list_dramas(self, sort: str = "latest", offset: int = 0,
                    limit: int = 48, q: str = "") -> dict:
        """全量目录。返回 {items, total, has_more}"""
        return {"items": [], "total": 0, "has_more": False}

    # ---------------- 详情 ----------------
    def parse_key(self, url: str) -> str | None:
        """从链接/标识里取出本渠道的剧 id 或 slug。"""
        return None

    def resolve(self, key: str) -> dict:
        """剧详情，统一结构。"""
        raise NotImplementedError

    def episodes(self, drama_id: str) -> list[dict]:
        """集列表，统一结构。"""
        raise NotImplementedError

    def drama_url(self, slug: str) -> str:
        """按 slug 拼本渠道的详情页链接；拼不出来就返回空串。"""
        slug = str(slug or "").strip()
        if not slug or not self.detail_url:
            return ""
        return self.detail_url.replace("{slug}", slug)

    # ---------------- 播放 ----------------
    def play(self, ep_id: str) -> dict:
        """播放地址。返回 {hls, anon, locked}；取不到就 hls=""。"""
        raise NotImplementedError

    def get_bytes(self, url: str, **kw) -> bytes:
        """取媒体字节（分片/playlist/封面）。子类按需加请求头。"""
        raise NotImplementedError

    def media_range(self, url: str, start: int, end: int | None = None
                    ) -> tuple[bytes, int]:
        """取整文件媒体的 [start, end] 字节，返回 (数据, 资源总长度)。

        `<video>` 拖动进度要发 Range 请求，代理必须能按段取。默认实现整取后切片
        （小文件够用），有 Range 能力的渠道覆盖它，避免整部片读进内存。
        总长度未知时返回 0。
        """
        data = self.get_bytes(url)
        total = len(data)
        if start <= 0 and end is None:
            return data, total
        return (data[start:end + 1] if end is not None else data[start:]), total

    # ---------------- 通用工具（子类可覆盖）----------------
    def title_of(self, d: dict) -> str:
        return str(d.get("title") or "")

    def synopsis_of(self, d: dict) -> str:
        return str(d.get("synopsis") or "")

    def cover_of(self, d: dict) -> str:
        return str(d.get("cover") or "")

    @staticmethod
    def first_variant(master: str, base: str) -> str | None:
        for line in master.splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                return urllib.parse.urljoin(base, s)
        return None

    def variant_text(self, hls: str) -> tuple[str, str]:
        """归一化为「变体 playlist 文本 + 绝对地址」。"""
        txt = self.get_bytes(hls, accept="application/vnd.apple.mpegurl").decode("utf-8", "replace")
        if "#EXT-X-STREAM-INF" in txt:
            v = self.first_variant(txt, hls)
            if not v:
                raise RuntimeError("master playlist 里没有变体地址")
            return self.get_bytes(v, accept="application/vnd.apple.mpegurl").decode("utf-8", "replace"), v
        return txt, hls

    def stream_kind(self, hls: str) -> str:
        """clear = 清晰正片 / decoy = 诱饵糊片 / unknown = 判不了。"""
        if not hls:
            return "unknown"
        try:
            txt, _ = self.variant_text(hls)
        except Exception:
            return "unknown"
        if "#EXT-X-KEY" in txt:
            return "clear"
        if "#EXTINF" in txt:
            return "decoy" if self.unkeyed_is_decoy else "clear"
        return "unknown"

    # ---------------- 域名归属 ----------------
    # 媒体代理只转发本渠道的域名，避免变成开放代理（SSRF）
    media_hosts: tuple[str, ...] = ()

    def owns(self, url: str) -> bool:
        try:
            host = urllib.parse.urlparse(url).hostname or ""
        except Exception:
            return False
        if not host:
            return False
        return any(host == h or host.endswith("." + h) for h in self.media_hosts)

    def covers(self, url: str) -> bool:
        """封面专用白名单（只给 /api/cover 用，放不进播放链路）。

        为什么需要单独一份：narto 全量抓目录时，封面是各家上游的原始图床
        （AnyReel 的 anyoss.anyreel.app、Kalo 的 cdnts.kalostv.com、TikTok CDN…），
        和正片的分片域名完全不是一回事。把它们塞进 media_hosts 等于允许拿这些域名
        去拉 m3u8，语义就乱了；但封面不放进白名单，卡片会静默裂图成「无封面」。
        """
        try:
            host = urllib.parse.urlparse(url).hostname or ""
        except Exception:
            return False
        if not host:
            return False
        return any(host == h or host.endswith("." + h) for h in self.cover_hosts)

    # ---------------- 序列化（给前端）----------------
    def info(self) -> dict:
        return {"id": self.id, "name": self.name, "label": self.label,
                "color": self.color, "site": self.site,
                "hasAuth": self.has_auth, "dateKind": self.date_kind,
                "caps": dict(self.caps)}
