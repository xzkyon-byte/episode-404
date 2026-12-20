"""同步到网站：把资源库里的剧推送给自己的「短剧平台」站点。

和 remote.py 的分工：
- remote.py 是「下到别处」——把任务转给别的机器，或把文件搬到 SFTP/WebDAV/FTP；
- 这里是「同步到站」——文件仍然留在这台机器上，站点只拿到清单 + 播放地址。

所以推过去的东西只有三样：剧的元数据、封面地址、每集的播放地址。
播放地址指回本程序的 /api/site/play，每次现取现签：
源站的 HLS 签名 8 分钟就过期，把签名直接写进站点的数据库等于第二天全挂。

协议（v1，站点侧要实现两个端点，见 tools/site_receiver.py）：

    POST {站点地址}/api/sync/ping     鉴权: X-Sync-Key
      → {"ok":true,"site":"ep404-site","version":"1.0","count":12}

    POST {站点地址}/api/sync/drama    鉴权: X-Sync-Key
      body = {"v":1,"key":"…","base":"http://下载机:8787","drama":{…},"episodes":[…]}
      → {"ok":true}
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.parse
from pathlib import Path

from . import channels, config, store
from .remote import _json_of, _req

SITES_FILE = config.DATA_DIR / "sites.json"
SYNC_FILE = config.DATA_DIR / "sitesync.json"
PROTO = 1

# 站点的两套对接方式：
#   lincrazy  对接 LIN.CRAZY（Next.js 自研站，POST /api/internal/v1/import，幂等键 externalId）
#   generic   本项目自带的通用协议（POST /api/sync/drama，见 tools/site_receiver.py）
BRANDS = ("lincrazy", "generic")
BR_LABEL = {"lincrazy": "LIN.CRAZY", "generic": "通用协议"}
BR_DEFAULT = "lincrazy"

# 库里 lang 存的是大写站点码（EN/ZH），LIN.CRAZY 吃 ISO 639-1 小写
_LANG = {"EN": "en", "ZH": "zh", "CN": "zh", "JP": "ja", "JA": "ja",
         "KR": "ko", "KO": "ko", "ES": "es", "PT": "pt", "FR": "fr",
         "DE": "de", "IT": "it", "AR": "ar", "TH": "th", "VI": "vi",
         "ID": "id", "TR": "tr", "RU": "ru", "HI": "hi"}

_lock = threading.RLock()
_play_cache: dict[tuple[str, int], tuple[float, dict]] = {}
_play_lock = threading.Lock()
_key_cache: tuple[float, set[str]] | None = None


def _blank(v) -> bool:
    return v is None or str(v).strip() == ""


# ---------------------------------------------------------------- 站点配置
def read_sites() -> list[dict]:
    if not SITES_FILE.exists():
        return []
    try:
        d = json.loads(SITES_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []
    items = d.get("items") if isinstance(d, dict) else d
    return [x for x in (items or []) if isinstance(x, dict) and x.get("id")]


def _write(items: list[dict]) -> None:
    try:
        SITES_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SITES_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"items": items}, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(SITES_FILE)
    except Exception:
        pass


def get(sid: str) -> dict | None:
    for x in read_sites():
        if str(x.get("id")) == str(sid):
            return x
    return None


def new_key() -> str:
    return os.urandom(16).hex()


def public_list() -> list[dict]:
    out = []
    for s in read_sites():
        d = dict(s)
        st = sync_stats(str(s.get("id") or ""))
        d["stats"] = st
        out.append(d)
    return out


def brand(site: dict) -> str:
    """这套站点用哪套对接方式。老数据没有这个字段，按通用协议算。"""
    b = str(site.get("br") or "").strip().lower()
    return b if b in BRANDS else "generic"


def save(data: dict) -> tuple[dict | None, str]:
    sid = str(data.get("id") or "").strip()
    name = str(data.get("name") or "").strip() or "我的短剧站"
    url = str(data.get("url") or "").strip().rstrip("/")
    if not url:
        return None, "填一下站点地址，如 https://www.mydrama.com"
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
    old = get(sid) if sid else None
    item = dict(old or {})
    br = str(data.get("br") or "").strip().lower()
    if br not in BRANDS:
        br = brand(old) if old else BR_DEFAULT
    item.update({
        "id": sid or ("site_" + os.urandom(4).hex()),
        "name": name,
        "url": url,
        "br": br,
        "publicBase": str(data.get("publicBase") or "").strip().rstrip("/"),
        "note": str(data.get("note") or "").strip(),
        "enabled": True,
    })
    key = str(data.get("key") or "").strip()
    if key:
        item["key"] = key
    elif not item.get("key"):
        item["key"] = new_key()
    if not old:
        item["createdAt"] = int(time.time() * 1000)
    items = [x for x in read_sites() if str(x.get("id")) != item["id"]]
    items.append(item)
    items.sort(key=lambda x: int(x.get("createdAt") or 0))
    _write(items)
    return item, ""


def delete(sid: str) -> bool:
    items = read_sites()
    keep = [x for x in items if str(x.get("id")) != str(sid)]
    if len(keep) == len(items):
        return False
    _write(keep)
    # 同步记录一起清掉，别留着幽灵统计
    try:
        rec = _read_sync()
        if sid in rec:
            rec.pop(sid, None)
            _write_sync(rec)
    except Exception:
        pass
    return True


# ---------------------------------------------------------------- 同步台账
def _read_sync() -> dict:
    if not SYNC_FILE.exists():
        return {}
    try:
        d = json.loads(SYNC_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_sync(d: dict) -> None:
    try:
        SYNC_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SYNC_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(SYNC_FILE)
    except Exception:
        pass


def record(sid: str, drama_id: str, ok: bool, msg: str = "", eps: int = 0) -> None:
    with _lock:
        d = _read_sync()
        site = d.setdefault(str(sid), {})
        site[str(drama_id)] = {"at": store.now_ms(), "ok": bool(ok),
                               "msg": str(msg or "")[:400], "eps": int(eps)}
        _write_sync(d)


def record_one(drama_id: str) -> dict:
    """这部剧本机同步到了哪些站（档案卡片上的小标）。"""
    out = {}
    d = _read_sync()
    names = {str(s.get("id")): str(s.get("name") or "") for s in read_sites()}
    for sid, per in d.items():
        r = (per or {}).get(str(drama_id))
        if r:
            out[sid] = dict(r, name=names.get(sid, sid))
    return out


def sync_stats(sid: str) -> dict:
    per = (_read_sync() or {}).get(str(sid)) or {}
    ok = [r for r in per.values() if r.get("ok")]
    last = max((int(r.get("at") or 0) for r in per.values()), default=0)
    return {"synced": len(ok), "tried": len(per), "lastAt": last}


# ---------------------------------------------------------------- 出站推送
def join(url: str, *parts: str) -> str:
    """拼 URL：每段都编码，免得剧名里的空格/中文把 urllib 顶回来。"""
    base = str(url or "").rstrip("/")
    segs = [urllib.parse.quote(str(p).strip("/"), safe="") for p in parts if str(p or "").strip("/")]
    return base + ("/" + "/".join(segs) if segs else "")


def mirror_base(site: dict, fallback: str = "") -> str:
    """站点该用哪个地址来调我们的播放接口。

    优先用站点里手填的「本机对外地址」——下载机可能在 NAT 后面、或者走反代，
    它自己猜不出来；没填就用「你正在用的这个地址」兜底。
    """
    b = str(site.get("publicBase") or "").strip().rstrip("/")
    if b:
        return b
    b = str(config.env_public_base() or "").strip().rstrip("/")
    return b or str(fallback or "").rstrip("/")


def build_payload(item: dict, base: str, key: str, *, host_episodes: bool = True) -> dict:
    did = str(item.get("id") or "")
    ch = store.item_channel(item)
    cover = str(item.get("cover") or "")
    cov_url = ""
    if cover:
        # key 必须带上：站点侧是拿这个地址去抓图的，它没有访问口令
        q = urllib.parse.urlencode({"id": did, "ch": ch, "u": cover, "key": key})
        cov_url = base + "/api/site/cover?" + q
    eps = []
    for e in (item.get("episodes") or []):
        try:
            seq = int(e.get("seq") or 0)
        except Exception:
            continue
        if seq <= 0:
            continue
        q = urllib.parse.urlencode({"id": did, "seq": seq, "key": key})
        eps.append({"seq": seq, "dur": int(e.get("dur") or 0),
                    "play": (base + "/api/site/play?" + q) if host_episodes else ""})
    eps.sort(key=lambda x: x["seq"])
    drama = {
        "id": did,
        "slug": str(item.get("slug") or ""),
        "title": str(item.get("title") or ""),
        "synopsis": str(item.get("synopsis") or ""),
        "tags": list(item.get("tags") or []),
        "categories": list(item.get("categories") or []),
        "lang": str(item.get("lang") or ""),
        "epCount": int(item.get("epCount") or len(eps)),
        "freeCount": int(item.get("freeCount") or 0),
        "cover": cov_url,
        "source": str(item.get("url") or ""),
        "channel": ch,
        "capturedAt": int(item.get("capturedAt") or 0),
    }
    return {"v": PROTO, "key": key, "base": base, "drama": drama, "episodes": eps}


def build_lc_payload(item: dict, base: str, key: str) -> dict:
    """组装 LIN.CRAZY 的导入契约（POST /api/internal/v1/import）。

    和通用协议的区别有三个，都是踩过的坑：

    1. 幂等键叫 externalId，不是 drama.id —— 重复推同 id 只覆盖不新建；
    2. 播放地址字段叫 playUrl，还要带 protocol；它那边存的是「远程解析源」，
       后台点「下载到本地」时拿这个地址喂 ffmpeg；
    3. 没有 X-Sync-Key，认 x-import-token。

    playUrl 必须是 /api/site/play 这种「现取现签」的入口：库里那个 hls 字段
    是当初抓下来的带签名地址（?e=过期时间戳&k=签名），存进站点数据库第二天全废。
    """
    did = str(item.get("id") or "")
    ch = store.item_channel(item)
    cover = str(item.get("cover") or "")
    cov_url = ""
    if cover:
        # 封面也包一层：站点存的是 URL 不落盘，直传源站 CDN 会防盗链 + 过期
        q = urllib.parse.urlencode({"id": did, "ch": ch, "u": cover, "key": key})
        cov_url = base + "/api/site/cover?" + q
    eps = []
    for e in (item.get("episodes") or []):
        try:
            seq = int(e.get("seq") or 0)
        except Exception:
            continue
        if seq <= 0:
            continue
        q = urllib.parse.urlencode({"id": did, "seq": seq, "key": key})
        # /api/site/play 有两条分支：本地下好了就直传 mp4（200 + Range），
        # 没下就 302 到 /api/hls 的 m3u8。同一个 URL 两种协议，所以得逐集看，
        # 写死成 hls 会让已下载的集在站点播放器里直接崩。
        local = store.find_local_episode(did, seq)
        proto = "mp4" if (local and local.exists()) else "hls"
        eps.append({
            "number": seq,
            "title": f"Episode {seq}",
            "durationSeconds": int(e.get("dur") or 0),
            "playUrl": base + "/api/site/play?" + q,
            "protocol": proto,
        })
    eps.sort(key=lambda x: x["number"])
    body = {
        "externalId": did,
        "slug": str(item.get("slug") or ""),
        "title": str(item.get("title") or ""),
        "synopsis": str(item.get("synopsis") or ""),
        "categories": list(item.get("categories") or []),
        "tags": list(item.get("tags") or []),
        "lang": _LANG.get(str(item.get("lang") or "").upper(), "en"),
        "cover": cov_url,
        "episodes": eps,
    }
    # 故意不传 freeEpisodeCount：库里的 freeCount 是「源站自己免费放几集」
    # （多半就等于总集数），照抄过去等于把站上的付费墙整个废掉。
    # 免费几集是站点的商业策略，那边有全局默认、也能逐部改。
    return body


def push_lc(site: dict, item: dict, base: str = "") -> dict:
    url = str(site.get("url") or "").rstrip("/")
    key = str(site.get("key") or "")
    if not url:
        return {"ok": False, "msg": "站点地址是空的"}
    base = mirror_base(site, base)
    if not base:
        return {"ok": False, "msg": "不知道下载机对外地址：在站点设置里填一下「本机对外地址」"}
    if not (item.get("episodes") or []):
        return {"ok": False, "msg": "这部剧的库里没有剧集，先提取再推送"}
    body = json.dumps(build_lc_payload(item, base, key), ensure_ascii=False).encode("utf-8")
    try:
        code, raw = _req(url + "/api/internal/v1/import", method="POST", data=body,
                         headers={"Content-Type": "application/json", "x-import-token": key},
                         timeout=25)
    except Exception as e:
        why = getattr(e, "reason", None) or type(e).__name__
        return {"ok": False, "msg": f"连不上 {url}：{why}"}
    j = _json_of(raw)
    err = j.get("error") if isinstance(j.get("error"), dict) else {}
    if code == 404:
        return {"ok": False, "msg": f"站点上没有导入接口：{url}/api/internal/v1/import"}
    if code == 401:
        return {"ok": False, "msg": "导入令牌不对（站点后台「404 档案库」页顶部那把，两边要一样）"}
    if code >= 500:
        # 500 且空响应体 = 站点接口内部抛异常，404 侧拿不到原因，只能提示去看站点日志
        return {"ok": False, "msg": f"站点接口内部出错（{code}）：去站点后台看 .next/dev/logs/next-development.log"}
    data = j.get("data") if isinstance(j.get("data"), dict) else {}
    if code != 200 or not data:
        why = err.get("message") or err.get("code") or "接口没说原因"
        return {"ok": False, "msg": f"站点返回 {code}：{why}"}
    n = int(data.get("episodeCount") or len(item.get("episodes") or []))
    return {"ok": True, "count": n,
            "msg": f"已推送 {n} 集 · 站上是 {data.get('status') or 'draft'}（去后台点发布才上线）"}


def push(site: dict, item: dict, base: str = "") -> dict:
    if brand(site) == "lincrazy":
        return push_lc(site, item, base)
    url = str(site.get("url") or "").rstrip("/")
    key = str(site.get("key") or "")
    if not url:
        return {"ok": False, "msg": "站点地址是空的"}
    base = mirror_base(site, base)
    if not base:
        return {"ok": False, "msg": "不知道下载机对外地址：在站点设置里填一下「本机对外地址」"}
    if not (item.get("episodes") or []):
        return {"ok": False, "msg": "这部剧的库里没有剧集，先提取再同步"}
    body = json.dumps(build_payload(item, base, key), ensure_ascii=False).encode("utf-8")
    try:
        code, raw = _req(url + "/api/sync/drama", method="POST", data=body,
                         headers={"Content-Type": "application/json", "X-Sync-Key": key},
                         timeout=20)
    except Exception as e:
        why = getattr(e, "reason", None) or type(e).__name__
        return {"ok": False, "msg": f"连不上 {url}：{why}"}
    j = _json_of(raw)
    if code == 401:
        return {"ok": False, "msg": "同步密钥不对（站点那边的 key 和这里填的不一样）"}
    if code != 200 or not j.get("ok", False):
        return {"ok": False, "msg": f"站点返回 {code}：{(j.get('msg') or '接口没说原因')}"}
    return {"ok": True, "msg": "已同步 " + str(len(item.get("episodes") or [])) + " 集",
            "count": int(j.get("count") or 0)}


def find_by_title(title: str) -> dict | None:
    """扫描页下载的不一定给得出条目 id（那是条链接），下完按剧名回查一遍库。"""
    t = str(title or "").strip().lower()
    if not t:
        return None
    for x in store.read_lib_items():
        if str(x.get("title") or "").strip().lower() == t:
            return x
    return None


def push_drama(sid: str, drama_id: str, base: str = "", title_hint: str = "") -> dict:
    site = get(sid)
    if not site:
        return {"ok": False, "msg": "找不到这个站点"}
    it = None
    if drama_id:
        it = store.find_lib_item(store.read_lib_items(), drama_id)
    if not it:
        it = find_by_title(title_hint)
    if not it:
        return {"ok": False, "msg": "资源库里还没有这部剧（先提取入库再同步）"}
    r = push(site, it, base)
    record(sid, str(it.get("id") or drama_id), bool(r.get("ok")), r.get("msg") or "",
           len(it.get("episodes") or []))
    return r


def probe(site: dict) -> dict:
    """真连一次站点，确认它确实挂好了接收端、密钥也对。"""
    if brand(site) == "lincrazy":
        return _probe_lc(site)
    url = str(site.get("url") or "").rstrip("/")
    key = str(site.get("key") or "")
    if not url:
        return {"ok": False, "msg": "还没填站点地址"}
    try:
        code, raw = _req(url + "/api/sync/ping", method="POST",
                         data=b"{}", headers={"Content-Type": "application/json",
                                              "X-Sync-Key": key}, timeout=10)
    except Exception as e:
        why = getattr(e, "reason", None) or type(e).__name__
        return {"ok": False, "msg": f"连不上 {url}：{why}"}
    j = _json_of(raw)
    if code == 404:
        return {"ok": False, "msg": "站点能打开，但没有 /api/sync/ping —— 接收端没在跑"}
    if code in (401, 403):
        return {"ok": False, "msg": "同步密钥不对（站点启动时 --key 要填这里这个）"}
    if code != 200 or not j.get("ok"):
        return {"ok": False, "msg": f"站点返回 {code}：{(j.get('msg') or '不是同步接口')}"}
    return {"ok": True, "msg": "连接正常 · 站上已有 " + str(j.get("count") or 0) + " 部剧",
            "site": j.get("site") or "", "version": j.get("version") or "",
            "count": int(j.get("count") or 0)}


def _probe_lc(site: dict) -> dict:
    """LIN.CRAZY 没有 /api/sync/ping，就用「空数据打导入接口」来探。

    空 body 必然过不了字段校验，所以：400 = 站活着且令牌对；401 = 令牌的问题。
    这一招比另加一个健康检查端点省事，也不用改站点。
    """
    url = str(site.get("url") or "").rstrip("/")
    key = str(site.get("key") or "")
    if not url:
        return {"ok": False, "msg": "还没填站点地址"}
    try:
        code, raw = _req(url + "/api/internal/v1/import", method="POST", data=b"{}",
                         headers={"Content-Type": "application/json", "x-import-token": key},
                         timeout=10)
    except Exception as e:
        why = getattr(e, "reason", None) or type(e).__name__
        return {"ok": False, "msg": f"连不上 {url}：{why}"}
    j = _json_of(raw)
    err = j.get("error") if isinstance(j.get("error"), dict) else {}
    ec = str(err.get("code") or "")
    if code == 404:
        return {"ok": False, "msg": "站点能打开，但没有 /api/internal/v1/import —— 导入接口没部署"}
    if code == 401:
        if ec == "NOT_CONFIGURED":
            return {"ok": False, "msg": "站上还没生成导入令牌：后台 → 全局设置 → 404 导入"}
        return {"ok": False, "msg": "导入令牌不对（两边填的不是同一个值）"}
    if code == 400:
        return {"ok": True, "msg": "连接正常 · 令牌有效", "site": "LIN.CRAZY"}
    return {"ok": False, "msg": f"站点返回 {code}：{err.get('message') or '不像是导入接口'}"}


# ---------------------------------------------------------------- 批量同步
class AllSync:
    """把整库推一遍。90 部也就几十秒，但 HTTP 轮询不能等着，丢线程里跑。"""

    def __init__(self, sid: str, base: str = "", force: bool = False,
                 today_only: bool = False):
        self.sid = sid
        self.site = get(sid) or {}
        self.base = base
        self.force = force
        self.today_only = today_only
        # 只推「今天提取入库」的剧：按本机本地日比 capturedAt，
        # 和档案页「抓取日期」chip 的口径一致。
        items = store.read_lib_items()
        if today_only:
            day = time.localtime()[:3]
            items = [x for x in items
                     if time.localtime(int(x.get("capturedAt") or 0) / 1000)[:3] == day]
        self.items = items
        self.total = len(items)
        self.done = 0
        self.ok = 0
        self.fail = 0
        self.skipped = 0
        self.running = True
        self.stopped = False
        self.title = ""
        self.msg = "准备中…"
        self.started = time.time()

    def status(self) -> dict:
        # 注意：字典里只能有一个 "ok"。之前它是 True、「成功部数」也叫 ok，
        # 后者把前者盖掉 → 前端 if(!j.ok) 把「正在同步」当成启动了失败。
        return {"ok": True, "running": self.running, "idle": not self.running,
                "site": str(self.site.get("name") or ""), "sid": self.sid,
                "todayOnly": bool(self.today_only),
                "total": self.total, "done": self.done, "doneOk": self.ok,
                "doneFail": self.fail, "skipped": self.skipped,
                "title": self.title, "msg": self.msg,
                "elapsed": int(time.time() - self.started)}

    def run(self) -> None:
        try:
            items = self.items
            if not items:
                self.msg = ("今天没有新入库的剧" if self.today_only
                            else "资源库里还没有剧")
                return
            for it in items:
                if self.stopped:
                    self.msg = "已停止"
                    break
                did = str(it.get("id") or "")
                self.title = str(it.get("title") or "")
                if not self.force:
                    r = record_one(did).get(self.sid) or {}
                    if r.get("ok"):
                        self.skipped += 1
                        self.done += 1
                        continue
                res = push(self.site, it, self.base)
                record(self.sid, did, bool(res.get("ok")), res.get("msg") or "",
                       len(it.get("episodes") or []))
                if res.get("ok"):
                    self.ok += 1
                else:
                    self.fail += 1
                    self.msg = res.get("msg") or "失败"
                self.done += 1
            if not self.stopped:
                self.msg = f"完成：成功 {self.ok}、失败 {self.fail}、跳过已同步 {self.skipped}"
        except Exception as e:
            self.msg = f"中断：{type(e).__name__}: {e}"
        finally:
            self.running = False


_all_job: AllSync | None = None


def start_all(sid: str, base: str = "", force: bool = False,
              today_only: bool = False) -> tuple[AllSync | None, str]:
    global _all_job
    if not get(sid):
        return None, "找不到这个站点"
    with _lock:
        if _all_job and _all_job.running:
            return None, "已有同步任务在跑，等它结束再试"
        job = AllSync(sid, base, force, today_only=today_only)
        if not job.items:
            # 没有候选就直接返回空闲状态，前端不必等线程跑完再提示「今天没新剧」
            job.running = False
            job.msg = "今天没有新入库的剧" if today_only else "资源库里还没有剧"
            return job, ""
        _all_job = job
        threading.Thread(target=job.run, daemon=True, name="site-sync-all").start()
        return job, ""


def current_all() -> AllSync | None:
    return _all_job


def stop_all() -> bool:
    j = _all_job
    if j and j.running:
        j.stopped = True
        return True
    return False


# ---------------------------------------------------------------- 下载完顺手同步
def after_download(job, sid: str, drama_id: str, base: str = "") -> None:
    """下载在跑的时候先记个待办，等它收工再把这部剧推上去。

    放线程里是因为下载可能跑半小时，HTTP 请求不能挂着等。
    """

    def wait():
        while getattr(job, "running", False):
            time.sleep(1.5)
        if getattr(job, "stopped", False):
            record(sid, drama_id, False, "下载被停止，没有同步", 0)
            return
        ok_eps = int(getattr(job, "ok", 0) or 0)
        if ok_eps <= 0:
            record(sid, drama_id, False, "一集都没下到，没有同步", 0)
            return
        r = push_drama(sid, drama_id, base, title_hint=str(getattr(job, "title", "") or ""))
        if not r.get("ok") and not drama_id:
            # 按剧名也没找到条目：记一笔，界面上能看到「为什么没同步」，不用翻日志
            record(sid, drama_id or ("title:" + str(getattr(job, "title", ""))),
                   False, r.get("msg") or "同步失败", 0)

    threading.Thread(target=wait, daemon=True, name="site-sync-after").start()


# ---------------------------------------------------------------- 站点来取
def check_key(key: str) -> bool:
    """这把密钥是不是某个站点的。播放时每片都要过一遍，所以带 2 秒缓存。"""
    k = str(key or "").strip()
    if not k:
        return False
    global _key_cache
    now = time.time()
    if _key_cache and now - _key_cache[0] < 2.0:
        return k in _key_cache[1]
    keys = {str(s.get("key") or "") for s in read_sites()} - {""}
    _key_cache = (now, keys)
    return k in keys


def public_dramas(limit: int = 60, offset: int = 0) -> dict:
    items = store.read_lib_items()
    items.sort(key=lambda x: int(x.get("capturedAt") or 0), reverse=True)
    page = items[offset: offset + limit]
    out = []
    for it in page:
        out.append({"id": str(it.get("id")), "slug": str(it.get("slug") or ""),
                    "title": str(it.get("title") or ""), "cover": str(it.get("cover") or ""),
                    "epCount": int(it.get("epCount") or len(it.get("episodes") or [])),
                    "tags": list(it.get("tags") or []),
                    "categories": list(it.get("categories") or []),
                    "lang": str(it.get("lang") or ""),
                    "channel": store.item_channel(it)})
    return {"ok": True, "total": len(items), "items": out}


def public_drama(key: str) -> dict | None:
    items = store.read_lib_items()
    it = store.find_lib_item(items, key)
    if not it:
        return None
    return it


def resolve_play(item_id: str, seq: int) -> dict:
    """这一集到底从哪播：下好了就给本地文件，没有就现签一个地址走代理。

    现签要打源站接口（有频率限制），同一个 (剧, 集) 90 秒内复用结果。
    """
    local = store.find_local_episode(item_id, seq)
    if local and local.exists():
        return {"kind": "local", "path": str(local)}
    ck = (str(item_id), int(seq))
    now = time.time()
    with _play_lock:
        hit = _play_cache.get(ck)
    if hit and now - hit[0] < 90:
        return hit[1]
    items = store.read_lib_items()
    it = store.find_lib_item(items, item_id)
    if not it:
        return {"error": "资源库里没有这部剧"}
    ep = next((e for e in (it.get("episodes") or []) if int(e.get("seq") or 0) == int(seq)), None)
    if not ep:
        return {"error": f"没有第 {seq} 集"}
    ch = channels.get(store.item_channel(it))
    try:
        pr = ch.play(str(ep.get("id") or ""))
    except Exception as e:
        return {"error": f"取播放地址失败：{e}"}
    if not pr.get("hls"):
        return {"error": "服务端未授权这一集（需付费或登录）"}
    out = {"kind": "hls", "url": pr["hls"], "ch": ch.id}
    with _play_lock:
        _play_cache[ck] = (now, out)
    return out
