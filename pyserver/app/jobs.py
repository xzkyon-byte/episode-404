"""任务层：提取地址 / 下载 / 重试，全部在进程内线程里跑。

与旧版最大的差别：不再起 powershell 子进程、也不靠解析 job.log 猜状态；
进度是结构化计数器，日志只是给人看的。对外的字段名保持与旧版一致，前端不用改。
"""
from __future__ import annotations

import os
import re
import threading
import time
import urllib.parse
from pathlib import Path

from . import channels, config, engine, gone, site, store


# ---------------- 归档辅助 ----------------

def write_cover(folder: Path, item: dict, log, force: bool = False) -> None:
    f = folder / "封面.jpg"
    if f.exists() and not force:
        log("cover   = 封面.jpg  (exists, skipped)")
        return
    url = str(item.get("cover") or "")
    ch = channels.get(store.item_channel(item))
    for attempt in (1, 2):
        if not url:
            break
        try:
            data = ch.get_bytes(url, accept="image/avif,image/webp,image/*,*/*;q=0.8")
            if data:
                f.write_bytes(data)
                log(f"cover   = 封面.jpg  ({len(data)/1024:.0f} KB)")
                return
        except Exception as e:
            if attempt == 1:
                # 封面地址也是签名令牌，过期就用剧 id 重新取一次
                try:
                    d = ch.resolve(str(item.get("id") or ""))
                    url = str(d.get("cover") or "")
                except Exception:
                    url = ""
                time.sleep(0.4)
            else:
                log(f"cover   = FAILED ({e})")


_DIV_ZH = "━━━━━━━ 中文 ━━━━━━━"
_DIV_EN = "━━━━━━━ English ━━━━━━"
_DATE_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2})\s")


def _cjk(s: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in str(s or ""))


def _archived_on(folder: Path) -> str:
    """归档日期：目录名自带（`YYYY-MM-DD 剧名`），没有就退到目录创建/修改时间。"""
    m = _DATE_PREFIX.match(folder.name)
    if m:
        return m.group(1)
    try:
        return time.strftime("%Y-%m-%d", time.localtime(folder.stat().st_mtime))
    except OSError:
        return time.strftime("%Y-%m-%d")


def write_desc(folder: Path, item: dict, log, force: bool = False) -> None:
    """写 简介.txt：**中文在上、English 在下，分隔线隔开，绝不混排**。

    站点（dramlyx）详情自带 title_i18n / desc_i18n 两套文案，中文区用 zh 那套；
    narto / yourchannel 只有英文，此时中文区只放中文标签（分类/标签/集数/归档），
    不拿英文硬凑——混排读起来更乱。两边都没有简介才不写文件。
    """
    f = folder / "简介.txt"
    syn = str(item.get("synopsis") or "")
    syn_zh = str(item.get("synopsisZh") or "")
    title_zh = str(item.get("titleZh") or "")
    ch = channels.get(store.item_channel(item))
    if (not syn or force):
        try:
            d = ch.resolve(str(item.get("id") or ""))
            syn = ch.synopsis_of(d) or syn
            syn_zh = str(d.get("synopsisZh") or "") or syn_zh
            title_zh = str(d.get("titleZh") or "") or title_zh
            time.sleep(0.3)
        except Exception:
            pass
    if not syn and not syn_zh:
        if f.exists():
            log("desc    = 简介.txt  (exists, kept)")
        else:
            log("desc    = 无简介（站点未提供）")
        return

    title = str(item.get("title") or "")
    cats = [c for c in (item.get("categories") or []) if c]
    # narto 的标签是 "#Music" 这种形式，写进文件时去掉井号，不然看着像话题标签
    tags = [str(t).lstrip("#").strip() for t in (item.get("tags") or []) if str(t).strip()]
    ep_total = int(item.get("epCount") or 0) or len(item.get("episodes") or [])
    ep_have = store.count_local_eps(folder)

    # 分区铁律：中文区只放中文、English 区只放非中文。dramlyx 的分类/标签本身是中文
    # （豪门逆袭 / 婚恋家庭），以前不分流会跑到 English 段里，读起来就是混排。
    zh_cats = [c for c in cats if _cjk(c)]
    zh_tags = [t for t in tags if _cjk(t)]
    en_cats = [c for c in cats if not _cjk(c)]
    en_tags = [t for t in tags if not _cjk(t)]

    zh = [title, _DIV_ZH]
    if title_zh and title_zh != title:
        zh.append("剧名: " + title_zh)
    if zh_cats:
        zh.append("分类: " + " / ".join(zh_cats))
    if zh_tags:
        zh.append("标签: " + " / ".join(zh_tags))
    if ep_total:
        zh.append(f"集数: 共 {ep_total} 集" + (f"，已存 {ep_have} 集" if ep_have else ""))
    zh.append("归档: " + _archived_on(folder))
    if syn_zh:
        zh += ["", "【剧情】", syn_zh]

    en = ["", _DIV_EN, "Title: " + title]
    if en_cats:
        en.append("Categories: " + " · ".join(en_cats))
    if en_tags:
        en.append("Tags: " + " · ".join(en_tags))
    if ep_total:
        en.append(f"Episodes: {ep_total} total" + (f", {ep_have} archived" if ep_have else ""))
    if syn:
        en += ["", "【Synopsis】", syn]

    while zh and zh[-1] == "":
        zh.pop()
    # 二进制写：文本模式在 Windows 会把 \n 再翻成 \r\n，"\r\n" 就变成 \r\r\n（行间多空行）
    f.write_bytes(("\r\n".join(zh + en) + "\r\n").encode("utf-8-sig"))
    log(f"desc    = 简介.txt  (中文 {len(syn_zh)} 字 / English {len(syn)} 字)")


def _fmt_eps(seqs: list[int]) -> str:
    a = sorted(seqs)
    if not a:
        return ""
    s = "、".join(f"第{n:03d}集" for n in a[:8])
    if len(a) > 8:
        s += f" 等 {len(a)} 集"
    return s


# ---------------- 下载任务 ----------------

class DownloadJob:
    def __init__(self, kind: str, target: str, *, title: str = "", folder: Path | None = None,
                 seqs: str = "all", force: bool = False, max_n: int = 0, total: int = 0,
                 dir_root: str = "", channel: str = "", delogo: bool = False) -> None:
        self.id = os.urandom(5).hex()
        self.kind = kind                 # lib | parse
        self.target = target             # 资源库 id 或 剧集链接
        self.channel = channel or channels.DEFAULT
        self.ch = channels.get(self.channel)
        self.title = title
        self.folder = folder
        self.seqs = seqs
        self.force = force
        self.delogo = delogo             # 去水印：转码时抹掉左上/右下的 R logo
        self.max_n = max_n
        self.total = total
        self.dir_root = dir_root or str(config.out_root())
        self.started_at = time.time()
        self.running = True
        self.stopped = False
        self.exit = None
        self.ok = 0
        self.nosec = 0
        self.fail = 0
        self.done = 0
        self.msg = ""
        self.log: list[str] = []
        self.base_bytes = 0
        self.plan_bytes = 0        # 预计要下的文件总字节（时长估算，随已下集校准）
        self.live_bytes = 0        # 实时已下字节（已完成集 + 当前集临时分片）
        self._speed = 0.0
        self._last_at = 0.0
        self._last_b = 0
        self._finalized = False
        self._lock = threading.Lock()

    def say(self, line: str) -> None:
        with self._lock:
            self.log.append(line)
            if len(self.log) > 4000:
                del self.log[:1000]

    def stop(self) -> None:
        self.stopped = True
        self.say("stop    : 收到停止指令，正在收尾…")

    # ---- 对外状态（字段名对齐旧版 /api/status）----
    def status(self) -> dict:
        folder = str(self.folder or "")
        files, total_bytes = [], 0
        if folder and Path(folder).exists():
            try:
                for p in sorted(Path(folder).iterdir()):
                    if p.is_file():
                        files.append({"name": p.name, "mb": round(p.stat().st_size / 1048576, 2)})
                        total_bytes += p.stat().st_size
            except Exception:
                pass
        now = time.time()
        if self._last_at <= 0:
            self._last_b, self._last_at = total_bytes, now
        else:
            dt = now - self._last_at
            if dt >= 0.6:
                inst = max(0.0, (total_bytes - self._last_b) / dt)
                self._speed = (self._speed * 0.55 + inst * 0.45) if self._speed > 0 else inst
                self._last_b, self._last_at = total_bytes, now
        if not self.running:
            speed = 0.0
        else:
            speed = self._speed
        recv = max(0, total_bytes - self.base_bytes)
        with self._lock:
            tail = self.log[-40:]
        return {
            "ok": True, "running": self.running, "exit": self.exit,
            "done": self.done, "total": self.total or self.done,
            "folder": folder, "title": self.title,
            "elapsed": round(now - self.started_at, 1),
            "speed": int(round(speed)), "bytes": total_bytes, "recv": recv,
            # 按文件字节的进度：planBytes=预计文件总大小，liveBytes=实时已下字节
            "planBytes": int(self.plan_bytes or 0),
            "liveBytes": int(self.live_bytes or recv),
            "msg": self.msg, "jobId": self.id, "kind": self.kind,
            "delogo": bool(self.delogo),
            "files": files, "log": tail,
        }

    def finalize(self) -> None:
        if self._finalized:
            return
        self._finalized = True
        st = "fail"
        if self.stopped:
            st = "stopped"
        elif self.ok > 0 and self.nosec == 0 and self.fail == 0:
            st = "done"
        if st == "done" and self.total and self.ok < self.total:
            st = "fail"
        if st == "fail" and not self.msg:
            if self.nosec + self.fail > 0:
                self.msg = f"{self.nosec + self.fail} 集没有下载成功（多半是站点没授权）"
            else:
                self.msg = "下载没有产出任何文件"
        stt = self.status()
        store.update_history(self.id, {
            "status": st, "done": self.ok, "total": self.total or self.ok,
            "bytes": stt["bytes"], "elapsed": stt["elapsed"], "ended": store.now_ms(),
            "title": self.title, "folder": str(self.folder or ""), "msg": self.msg,
        })


_job_lock = threading.Lock()
_dl_job: DownloadJob | None = None
_ex_lock = threading.Lock()
_ex_job: "ExtractJob | None" = None


def current_download() -> DownloadJob | None:
    return _dl_job


def current_extract() -> "ExtractJob | None":
    return _ex_job


# ---------------- 提取任务 ----------------

class ExtractJob:
    def __init__(self, mode: str, url: str = "", force: bool = False, limit: int = 0,
                 channel: str = "", keys: list[str] | None = None, label: str = "") -> None:
        self.mode = mode              # one | all | keys（按指定剧目列表提取）
        self.url = url
        self.force = force
        self.limit = limit
        self.keys = list(keys or [])  # keys 模式：要提取的 slug/id 列表
        self.label = label            # 任务说明，如「当日最新 · 2026-12-09」
        self.channel = channel or channels.DEFAULT
        self.ch = channels.get(self.channel)
        self.running = True
        self.stage = "start"
        self.done = 0
        self.total = 0
        self.msg = "准备中…"
        self.item_id = ""
        self.drama_index = 0
        self.drama_total = 0
        self.drama_title = ""
        self.all_done = 0
        self.all_total = 0
        # 上一部（已结束的那部）的结果：ok 入库 / skip 跳过。前端切卡时据此落终态文案，
        # 不能靠轮询猜——1 秒一次很可能错过「done==total」那一帧，把成功误标成跳过
        self.last_result = ""
        self.started_at = time.time()
        self.stop_flag = False
        self.exit = None
        self.log: list[str] = []
        self.limit_until = store.read_limit_until()
        self._lock = threading.Lock()

    def say(self, line: str) -> None:
        with self._lock:
            self.log.append(line)
            if len(self.log) > 3000:
                del self.log[:800]

    def status(self) -> dict:
        with self._lock:
            tail = self.log[-6:]
        # 停止请求一旦发出，msg 在退出前的每一帧都固定成这句：集循环里还会继续写
        # 「提取 i/N 集地址」，不覆盖的话前端就一直显示正常进度，用户以为没点上
        msg = "已请求停止，正在结束当前这一集…" if (self.stop_flag and self.running) else self.msg
        return {
            "ok": True, "running": self.running, "exit": self.exit, "mode": self.mode,
            "channel": self.channel, "label": self.label,
            "stage": self.stage, "done": self.done, "total": self.total, "msg": msg,
            "itemId": self.item_id, "dramaIndex": self.drama_index,
            "dramaTotal": self.drama_total, "dramaTitle": self.drama_title,
            "allDone": self.all_done, "allTotal": self.all_total, "url": self.url or "free-pool",
            "lastResult": self.last_result,
            # 已收到停止请求但还没真的退出来（正在取当前这一集/这一部）：
            # 前端据此把按钮显示成「停止中…」，而不是让用户以为没点上又去点一次
            "stopping": bool(self.stop_flag and self.running),
            "limited": self.limit_until > store.now_ms(),
            "limitedUntil": self.limit_until,
            "elapsed": round(time.time() - self.started_at, 1), "log": tail,
        }


def _do_extract_one(url: str, ex: ExtractJob) -> tuple[str, int, int]:
    """提取单部剧的所有已授权集地址，写入资源库。返回 (标题, 成功数, 锁定数)。"""
    ch = ex.ch
    ex.stage = "start"
    # 换剧必须先把上一部的进度清零：done/total 是逐部累加的，不清零的话新剧的卡片
    # 会顶着上一部的终值（例如 61/61 100%）一闪，看起来像「集数显示不正常」
    ex.done = 0
    ex.total = 0
    ex.item_id = ""
    ex.msg = "解析链接…"
    key = ch.parse_key(url)
    if not key:
        raise RuntimeError(f"无法从链接解析 {ch.name} 的剧集标识")
    # 停止请求可能是上一部结束时刚发出来的：这里先看一次，省掉后面的两次网络往返
    if ex.stop_flag:
        raise RuntimeError("已手动停止")
    d = ch.resolve(key)
    if not d.get("id"):
        raise RuntimeError(f"剧集不存在: {key}")
    title = d.get("title") or key
    ex.item_id = str(d["id"])
    ex.drama_title = title
    ex.stage = "episodes"
    ex.msg = "读取集数：" + title
    raw = ch.episodes(str(d["id"]))
    targets = [e for e in raw if e.get("locked") is not True]
    locked = len(raw) - len(targets)
    if not targets:
        raise RuntimeError("这部剧没有任何已授权的集（全部锁定）")
    ex.total = len(targets)
    eps, ok = [], 0
    for i, e in enumerate(targets, 1):
        if ex.stop_flag:
            raise RuntimeError("已手动停止")
        ex.done = i - 1
        ex.msg = f"提取 {i} / {len(targets)} 集地址"
        hls, state = "", "error"
        for attempt in (1, 2):
            try:
                p = ch.play(str(e["id"]))
                if p["hls"]:
                    hls, state = p["hls"], "ok"
                break
            except site.RateLimited:
                raise
            except Exception:
                if attempt == 1:
                    time.sleep(0.9)
        ok += 1 if hls else 0
        eps.append({
            "seq": int(e.get("seq") or 0), "id": str(e["id"]), "dur": int(e.get("dur") or 0),
            "hls": hls, "at": store.now_ms(), "state": state,
        })
        ex.say(f"  ep{int(e.get('seq') or 0):03d} {'ok' if hls else 'NO-AUTH'}")
        # narto 的集地址全在同一个 SSR 数组里，取一次就有；逐集再 sleep 纯属浪费
        if ch.id == "dramlyx":
            time.sleep(config.API_INTERVAL)
    if ok == 0:
        raise RuntimeError("这一部没有可下集（服务端未授权，可能已换批），未入库")

    item = {
        "id": str(d["id"]), "slug": str(d.get("slug") or ""), "title": title,
        "channel": ch.id,
        "synopsis": str(d.get("synopsis") or ""),
        # 中文字段只有 dramlyx 有（title_i18n / desc_i18n），其余渠道为空字符串；
        # 一起入库存着，下载时写简介.txt 的中文区就不用再回站点取一趟
        "titleZh": str(d.get("titleZh") or ""),
        "synopsisZh": str(d.get("synopsisZh") or ""),
        "tags": [t for t in (d.get("tags") or []) if t],
        "categories": [c for c in (d.get("categories") or []) if c],
        # 语种角标：上游有语言字段就用它，没有就按渠道默认（见 Channel.default_lang）
        "lang": str(d.get("lang") or ch.default_lang),
        "cover": str(d.get("cover") or ""), "epCount": int(d.get("epCount") or 0),
        "freeCount": ok, "lockCount": locked, "payMode": str(d.get("payMode") or ""),
        "capturedAt": store.now_ms(), "url": str(d.get("url") or ""),
        "episodes": eps,
    }
    items = store.read_lib_items()
    # 同一渠道内同 id 才替换；不同渠道的同名剧各留一条，档案层按剧名归并
    kept = [x for x in items
            if not (str(x.get("id")) == item["id"] and store.item_channel(x) == ch.id)]
    kept.append(item)
    store.write_lib_items(kept)
    ex.done = len(targets)
    return title, ok, locked


def _run_extract(ex: ExtractJob) -> None:
    try:
        if ex.mode == "one":
            title, ok, locked = _do_extract_one(ex.url, ex)
            ex.stage = "done"
            ex.msg = f"已入库：可下 {ok} 集" + (f"，锁定 {locked} 集" if locked else "")
            ex.say(f"title  = {title}")
            ex.exit = 0
        elif ex.mode == "keys":
            _run_extract_keys(ex)
            ex.exit = 0
        else:
            _run_extract_all(ex)
            ex.exit = 0
    except site.RateLimited as r:
        ex.limit_until = store.read_limit_until()
        ex.stage = "limited"
        mins = max(1, round(r.wait / 60))
        ex.msg = f"被站点限流（429），提取已停止（未入库）；约 {mins} 分钟后可重新提取"
        ex.exit = 1
    except Exception as e:
        ex.stage = "error"
        ex.msg = str(e) or type(e).__name__
        ex.exit = 1
    finally:
        ex.running = False


def _run_extract_all(ex: ExtractJob) -> None:
    ch = ex.ch
    ex.stage = "pool"
    ex.msg = "读取当前频道…"
    pool = ch.list_free()
    items = [x for x in (pool.get("items") or []) if x.get("id") or x.get("slug")]
    if not items:
        # 没有「限时免费池」概念的渠道（如 narto）：退化成按目录前 N 部提取
        ex.msg = f"{ch.name} 没有免费池概念，改按目录提取…"
        lst = ch.list_dramas("latest", 0, ex.limit or 24, "")
        items = [x for x in (lst.get("items") or []) if x.get("slug") or x.get("id")]
    if ex.limit:
        items = items[: ex.limit]
    try:
        existing = {(store.item_channel(x), str(x.get("id")))
                    for x in store.read_lib_items()}
    except Exception:
        existing = set()
    todo = items if ex.force else [
        x for x in items if (ch.id, str(x.get("id") or x.get("slug"))) not in existing]
    ex.drama_total = len(todo)
    ex.all_total = len(todo)
    if not todo:
        ex.stage = "done"
        ex.msg = "这一批的剧都已在库，无需提取"
        return
    ex.say(f"channel: {ch.name}  {len(items)} 部，待提取 {len(todo)} 部")
    for idx, d0 in enumerate(todo, 1):
        if ex.stop_flag:
            ex.stage = "stopped"
            ex.msg = "已手动停止"
            return
        ex.drama_index = idx
        ex.drama_title = str(d0.get("title") or d0.get("slug") or d0.get("id") or "")
        ex.msg = f"[{idx}/{len(todo)}] {ex.drama_title}"
        ex.say(f"--- {idx}/{len(todo)} {ex.drama_title}")
        try:
            _do_extract_one(str(d0.get("slug") or d0.get("id")), ex)
            ex.all_done = idx
            ex.last_result = "ok"
        except site.RateLimited:
            raise
        except Exception as e:
            # 停止请求是在集循环里以异常形式抛出来的，别把它当「跳过」吞掉再白睡一个间隔：
            # 那样点取消后还要多等几秒、日志里还会多一条 skip，看起来就像停不下来
            if ex.stop_flag:
                ex.stage = "stopped"
                ex.msg = "已手动停止"
                return
            ex.last_result = "skip"
            ex.say(f"    skip: {e}")
        time.sleep(config.API_INTERVAL)
    ex.stage = "done"
    ex.msg = f"一键提取完成：{ex.all_done}/{len(todo)} 部入库"


def _run_extract_keys(ex: ExtractJob) -> None:
    """按给定 slug/id 列表逐部提取（一键提取：当日最新/最热/指定日期）。

    这些剧来自目录快照筛选，未必在免费池里，所以直接走 _do_extract_one 逐部取
    已授权集；和 all 模式一样跳过已在库的，撞限流立即停（不绕过）。
    """
    ex.stage = "pool"
    ex.msg = "准备提取 " + (ex.label or "指定剧目") + "…"
    if not ex.keys:
        ex.stage = "done"
        ex.msg = "这一批没有符合条件的剧"
        return
    try:
        existing = {(store.item_channel(x), str(x.get("id")))
                    for x in store.read_lib_items()}
    except Exception:
        existing = set()
    todo = ex.keys if ex.force else [
        k for k in ex.keys
        if (ex.channel, str(k)) not in existing
    ]
    ex.drama_total = len(todo)
    ex.all_total = len(todo)
    if not todo:
        ex.stage = "done"
        ex.msg = "这一批的剧都已在库，无需提取"
        return
    ex.say(f"channel: {ex.channel}  {ex.label or 'keys'}  {len(todo)} 部待提取")
    for idx, key in enumerate(todo, 1):
        if ex.stop_flag:
            ex.stage = "stopped"
            ex.msg = "已手动停止"
            return
        ex.drama_index = idx
        ex.drama_title = str(key)
        ex.msg = f"[{idx}/{len(todo)}] {ex.label} · {key}"
        ex.say(f"--- {idx}/{len(todo)} {key}")
        try:
            _do_extract_one(str(key), ex)
            ex.all_done = idx
            ex.last_result = "ok"
        except site.RateLimited:
            raise
        except Exception as e:
            # 同上：停止请求以异常形式从集循环里冒上来，立即收尾，不要记成 skip
            if ex.stop_flag:
                ex.stage = "stopped"
                ex.msg = "已手动停止"
                return
            ex.last_result = "skip"
            ex.say(f"    skip: {e}")
        time.sleep(config.API_INTERVAL)
    ex.stage = "done"
    ex.msg = f"提取完成：{ex.all_done}/{len(todo)} 部入库"


def start_extract(mode: str, url: str = "", force: bool = False, limit: int = 0,
                  channel: str = "", keys: list[str] | None = None,
                  label: str = "") -> ExtractJob:
    global _ex_job
    if not config.is_configured():
        raise RuntimeError("还没设置保存目录：先在「保存目录」里点「浏览…」选一个目录，再开始提取")
    with _ex_lock:
        if _ex_job and _ex_job.running:
            raise RuntimeError("已有提取任务在运行，请稍等")
        ex = ExtractJob(mode, url, force, limit, channel, keys=keys, label=label)
        _ex_job = ex
        threading.Thread(target=_run_extract, args=(ex,), daemon=True, name="extract").start()
        return ex


def stop_extract() -> bool:
    ex = _ex_job
    if not ex or not ex.running:
        return False
    ex.stop_flag = True
    # 立刻给前端一个可读的反馈：stop_flag 只在「当前这一集取完」时才被检查，
    # 中间那几百毫秒到几秒里 msg 还是「提取 23/41 集」，看着就像点了没反应
    ex.msg = "已请求停止，正在结束当前这一集…"
    ex.say("收到停止请求")
    return True


# ---------------- 下载流程 ----------------

def _mark_gone(job) -> None:
    """下载时撞上 404：把这部剧记成「站点已下架」（target 是库 id / 裸 slug 才有意义，
    传的是整条链接时跳过——那种 key 跟 gone.json 里的对不上）。"""
    t = str(getattr(job, "target", "") or "")
    if t and "://" not in t and "/" not in t:
        gone.mark(getattr(job, "channel", "") or "", t)


def _episodes_for(kind: str, target: str, ch=None) -> tuple[dict, list[dict], str]:
    """返回 (item 元信息, 待处理集列表, 标题)。lib=资源库条目；parse=现场解析剧集。"""
    ch = ch or channels.get(None)
    if kind == "lib":
        items = store.read_lib_items()
        it = store.find_lib_item(items, target, ch.id)
        if not it:
            raise RuntimeError(f"资源库里没有这部剧（{ch.name}）")
        eps = [e for e in (it.get("episodes") or []) if e.get("hls") or e.get("id")]
        return it, eps, str(it.get("title") or "")
    # parse：现场解析，只下 locked=false 的集
    key = ch.parse_key(target)
    if not key:
        raise RuntimeError(f"无法从链接解析 {ch.name} 的剧集标识")
    d = ch.resolve(key)
    if not d.get("id"):
        raise RuntimeError(f"剧集不存在: {key}")
    raw = ch.episodes(str(d["id"]))
    eps = [
        {"seq": int(e.get("seq") or 0), "id": str(e["id"]), "dur": int(e.get("dur") or 0),
         "hls": "", "at": 0, "state": "none"}
        for e in raw if e.get("locked") is not True
    ]
    item = {"id": str(d["id"]), "slug": str(d.get("slug") or ""),
            "title": d.get("title") or key, "cover": str(d.get("cover") or ""),
            "synopsis": str(d.get("synopsis") or ""),
            "titleZh": str(d.get("titleZh") or ""), "synopsisZh": str(d.get("synopsisZh") or ""),
            "tags": d.get("tags") or [],
            "categories": d.get("categories") or [], "url": str(d.get("url") or ""),
            "epCount": len(raw), "channel": ch.id}
    return item, eps, item["title"]


def _run_download(job: DownloadJob) -> None:
    try:
        item, all_eps, title = _episodes_for(job.kind, job.target, job.ch)
        job.title = title or job.title
        folder = job.folder or store.folder_for(title, channel=job.channel)
        job.folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        job.say(f"folder  = {folder}")
        job.say(f"title   = {title}")

        want = all_eps
        if job.seqs and job.seqs != "all":
            s = {int(t) for t in str(job.seqs).split(",") if t.strip().isdigit()}
            want = [e for e in all_eps if int(e.get("seq") or 0) in s]
        if job.kind == "parse" and job.max_n > 0 and (not job.seqs or job.seqs == "all"):
            want = sorted(want, key=lambda e: int(e.get("seq") or 0))[: job.max_n]
        if not want:
            raise RuntimeError("没有匹配到要下载的集（检查 seq 清单）")
        job.total = len(want)
        job.say(f"plan    : {len(want)} 集")

        write_cover(folder, item, job.say, force=job.force)
        write_desc(folder, item, job.say, force=job.force)

        job.base_bytes = sum(p.stat().st_size for p in folder.iterdir() if p.is_file())
        # 预计文件总字节：优先用目标文件夹已有 mp4 的「字节/秒」校准，否则短剧经验码率 130KB/s。
        # 每集 dur 来自解析；无 dur 用 90s 兜底。这是进度条的分母（按文件大小，不按集数）。
        KBPS = 130 * 1024
        rate = KBPS
        rate_src = "经验码率"
        try:
            ratios = []
            for p in folder.glob("第*集.mp4"):
                if p.stat().st_size < 102400:
                    continue
                seq = int(p.stem.replace("第", "").replace("集", "") or 0)
                e = next((x for x in want if int(x.get("seq") or 0) == seq), None)
                d = float(e.get("dur") or 0) if e else 0
                if d > 0:
                    ratios.append(p.stat().st_size / d)
            if ratios:
                rate = sum(ratios) / len(ratios)
                rate_src = "已有文件校准"
        except Exception:
            pass
        est = sum((float(e.get("dur") or 0) or 90) * rate for e in want)
        # 若目标已存在部分集，分母要把它们算进去（recv 只算本次新增）
        job.plan_bytes = int(est)
        job.live_bytes = 0
        job.say(f"planSize: ~{est/1048576:.0f} MB ({rate_src}) · {len(want)} 集")
        ok_seqs, nosec_seqs, fail_seqs = [], [], []
        for i, e in enumerate(want, 1):
            if job.stopped:
                break
            seq = int(e.get("seq") or 0)
            tag = f"[{i}/{job.total}]"
            dest = folder / f"第{seq:03d}集.mp4"
            legacy = folder / f"第{seq:03d}集.ts"

            if dest.exists() and not job.force and dest.stat().st_size > 102400:
                job.say(f"{tag} ep{seq:03d} exists ({dest.stat().st_size/1048576:.1f} MB) - skipped")
                job.done += 1
                ok_seqs.append(seq)
                continue
            if legacy.exists() and not dest.exists() and legacy.stat().st_size > 102400:
                job.say(f"{tag} ep{seq:03d} remux local ts -> mp4 ...")
                try:
                    engine.remux(legacy, dest)
                    legacy.unlink(missing_ok=True)
                    job.done += 1
                    ok_seqs.append(seq)
                    job.say(f"{tag} ep{seq:03d} ok  {dest.stat().st_size/1048576:.2f} MB")
                    continue
                except Exception as ex:
                    job.say(f"{tag} ep{seq:03d} remux failed ({ex}), will download instead")

            # 地址续期：库里的签名地址 8 分钟后就不再信，一律现场取
            hls = ""
            at = int(e.get("at") or 0)
            fresh = (bool(e.get("hls")) and at > 0
                     and (store.now_ms() - at) < 8 * 60 * 1000 and e.get("state") == "ok")
            if fresh:
                hls = str(e.get("hls") or "")
            else:
                for attempt in (1, 2, 3):
                    try:
                        p = job.ch.play(str(e.get("id") or ""))
                        hls = p["hls"]
                        break
                    except site.RateLimited:
                        raise
                    except Exception:
                        if attempt < 3:
                            time.sleep(0.7 * attempt)
            if not hls:
                job.say(f"{tag} ep{seq:03d} NO-AUTH 站点没给播放地址（未授权/已退出免费池）- 未下载")
                nosec_seqs.append(seq)
                continue

            ok_this = False
            for attempt in (1, 2):
                if job.stopped:
                    break
                try:
                    # 当前集的实时字节 = 已完成集字节 + 本集临时分片字节
                    done_bytes = sum(p.stat().st_size for p in dest.parent.glob("第*集.mp4")
                                     if p.exists() and p.stat().st_size > 102400)
                    def _prog(cur, _base=done_bytes):
                        job.live_bytes = _base + cur
                    r = engine.download_episode(hls, dest, on_log=job.say, ch=job.ch,
                                                delogo=job.delogo, on_progress=_prog)
                    job.say(f"{tag} ep{seq:03d} ok  {r['bytes']/1048576:.2f} MB / {r['segs']} 片 / {r['secs']}s")
                    ok_this = True
                    break
                except engine.DecoyStream:
                    job.say(f"{tag} ep{seq:03d} BLURRED 站点只给模糊诱饵流（无加密密钥），跳过 - 可在「凭据」填站点 Cookie 后重试")
                    nosec_seqs.append(seq)
                    break          # 既不算失败、也不算成功：单独归到 no-auth
                except site.RateLimited:
                    raise
                except Exception as ex:
                    if attempt == 1:
                        job.say(f"{tag} ep{seq:03d} retry ({ex}) ...")
                        time.sleep(2)
                    else:
                        job.say(f"{tag} ep{seq:03d} FAILED: {ex}")
                        # 明确 404 = 站点把这剧删了：记进 gone.json，档案卡下次就带灰标
                        if gone.looks_gone(ex):
                            _mark_gone(job)
                        fail_seqs.append(seq)
                        dest.unlink(missing_ok=True)
            if ok_this:
                ok_seqs.append(seq)
                job.done += 1
        # 下完再刷一次简介：开头那次「已存 N 集」还是 0，收尾要落最终值（不再抓站，纯本地重写）
        if ok_seqs:
            write_desc(folder, item, lambda s: None)

        # 统计
        job.ok, job.nosec, job.fail = len(ok_seqs), len(nosec_seqs), len(fail_seqs)
        total_size = sum(p.stat().st_size for p in folder.iterdir() if p.is_file())
        job.say("")
        job.say(f"folder      : {folder}")
        job.say(f"downloaded  : {job.ok} / {job.total}")
        if nosec_seqs:
            job.say("no-auth     : " + ", ".join(str(s) for s in sorted(nosec_seqs)))
        if fail_seqs:
            job.say("failed      : " + ", ".join(str(s) for s in sorted(fail_seqs)))
        job.say(f"total size  : {total_size/1048576:.2f} MB")
        job.say(f"summary     : ok={job.ok} nosec={job.nosec} fail={job.fail} total={job.total}")
        why = []
        if nosec_seqs:
            why.append(_fmt_eps(nosec_seqs) + " 站点没有授权（不在限时免费池里，或已下架），没有下载")
        if fail_seqs:
            why.append(_fmt_eps(fail_seqs) + " 下载出错（网络或分片校验失败）")
        if ok_seqs and (nosec_seqs or fail_seqs):
            why.append(f"已下好 {job.ok} 集")
        if why:
            job.say("reason      : " + "；".join(why))
            job.msg = "；".join(why)
        if job.ok == 0 and nosec_seqs and not fail_seqs:
            leftovers = [p for p in folder.iterdir()
                         if p.is_file() and p.name not in ("封面.jpg", "简介.txt")]
            if not leftovers:
                import shutil
                shutil.rmtree(folder, ignore_errors=True)
                job.say("cleanup     : 没有下到任何一集，已删掉本次创建的目录")
        job.exit = 1 if (job.fail or job.nosec) else 0
    except Exception as e:
        job.msg = str(e) or type(e).__name__
        job.say("ERROR: " + job.msg)
        job.exit = 1
    finally:
        job.running = False
        job.finalize()


def start_download(kind: str, target: str, *, title: str = "", folder: Path | None = None,
                   seqs: str = "all", force: bool = False, max_n: int = 0, total: int = 0,
                   dir_root: str = "", channel: str = "", delogo: bool = False) -> DownloadJob:
    global _dl_job
    if not config.is_configured():
        raise RuntimeError("还没设置保存目录：先在「保存目录」里点「浏览…」选一个目录，再开始下载")
    with _job_lock:
        if _dl_job and _dl_job.running:
            raise RuntimeError("已有任务在运行，请等待完成或先停止")
        job = DownloadJob(kind, target, title=title, folder=folder, seqs=seqs,
                          force=force, max_n=max_n, total=total, dir_root=dir_root,
                          channel=channel, delogo=delogo)
        _dl_job = job
        store.add_history({
            "id": job.id, "title": title or target, "total": total, "done": 0,
            "channel": job.channel,
            "folder": str(folder or ""), "kind": kind, "status": "running",
            "started": store.now_ms(), "ended": 0, "elapsed": 0, "bytes": 0,
            "retry": ({"kind": "lib", "id": target, "seqs": seqs, "dir": job.dir_root,
                       "force": force, "ch": job.channel, "delogo": delogo} if kind == "lib" else
                      {"kind": "parse", "url": target, "max": max_n, "seqs": seqs,
                       "dir": job.dir_root, "force": force, "ch": job.channel,
                       "delogo": delogo}),
        })
        threading.Thread(target=_run_download, args=(job,), daemon=True, name="download").start()
        return job


def stop_download() -> bool:
    job = _dl_job
    if job and job.running:
        job.stop()
        return True
    return False
