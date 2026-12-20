"""状态层：与 PowerShell 版**同一套文件格式**，可以直接继承已有数据。

- library.json      {"items":[{...}]}     原子替换 + library.bak.json
- downloads.json    {"items":[{...}]}    下载历史（最多 100 条）
- limit.json        {"until": <utc ms>}   429 解封时刻
- settings.json     {"outRoot": "..."}
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from . import config

_ILLEGAL = re.compile(r'[\\/:*?"<>|]')
_EP_RE = re.compile(r"^第(\d{3})集\.(mp4|ts)$")
# 归档目录名：「2026-12-09 剧名」或「2026-12-09 剧名 [narto]」。
# 后缀只给非默认渠道加，见 dir_channel()
_DIR_NAME_RE = re.compile(r"^(?P<date>\d{4}-\d{2}-\d{2}) (?P<title>.+?)(?: \[(?P<ch>[a-z0-9_]+)\])?$")


def now_ms() -> int:
    return int(time.time() * 1000)


def safe_name(s: str) -> str:
    return _ILLEGAL.sub("_", s or "").strip().rstrip(".")


# ---------------- library.json ----------------

def read_lib_items() -> list[dict]:
    p = config.LIB_FILE
    if not p.exists():
        return []
    txt = ""
    for _ in range(5):
        try:
            txt = p.read_text(encoding="utf-8-sig")
            if txt.strip():
                break
        except Exception:
            pass
        time.sleep(0.15)
    if not txt.strip():
        return []
    try:
        obj = json.loads(txt)
    except Exception:
        bad = config.DATA_DIR / f"library.corrupt-{time.strftime('%Y%m%d-%H%M%S')}.json"
        try:
            bad.write_text(txt, encoding="utf-8")
        except Exception:
            pass
        raise RuntimeError(f"library.json 解析失败（已另存 {bad.name}），为避免覆盖数据，本次不写入")
    items = obj.get("items") or []
    return [x for x in items if isinstance(x, dict)]


def write_lib_items(items: list[dict]) -> None:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    body = json.dumps({"items": items}, ensure_ascii=False, separators=(",", ":"))
    tmp = config.LIB_FILE.with_suffix(".json.tmp")
    tmp.write_text(body, encoding="utf-8")
    if config.LIB_FILE.exists():
        for _ in range(6):
            try:
                os.replace(tmp, config.LIB_FILE)
                # 备份上一版（等价 PowerShell 的 File.Replace 第二参）
                try:
                    import shutil
                    shutil.copyfile(config.LIB_FILE, config.LIB_BAK)
                except Exception:
                    pass
                return
            except Exception:
                time.sleep(0.12)
        raise RuntimeError("library.json 写入失败（文件被占用）")
    os.replace(tmp, config.LIB_FILE)


def find_lib_item(items: list[dict], key: str, channel: str = "") -> dict | None:
    """按 id/slug 找条目。给了 channel 就只在这个渠道里找（同 slug 跨渠道可能都存在）。"""
    for x in items:
        if channel and str(x.get("channel") or "dramlyx") != channel:
            continue
        if str(x.get("id")) == key or str(x.get("slug")) == key:
            return x
    return None


def item_channel(x: dict) -> str:
    """老数据没有 channel 字段 → 一律视为 dramlyx（迁移前的唯一渠道）。"""
    return str(x.get("channel") or "dramlyx")


def migrate_channels() -> int:
    """给老条目补 channel 字段。幂等，启动时跑一次。"""
    try:
        items = read_lib_items()
    except Exception:
        return 0
    touched = 0
    for x in items:
        if "channel" not in x:
            x["channel"] = "dramlyx"
            touched += 1
    if touched:
        write_lib_items(items)
    return touched


def prune_empty_items() -> int:
    """删掉一集地址都没有的历史脏条目（启动时跑一次）。"""
    try:
        items = read_lib_items()
    except Exception:
        return 0
    keep, dropped = [], []
    for x in items:
        n = sum(1 for e in (x.get("episodes") or []) if e.get("hls"))
        (keep if n > 0 else dropped).append(x)
    if dropped:
        write_lib_items(keep)
    return len(dropped)


# ---------------- downloads.json ----------------

def read_history() -> list[dict]:
    p = config.HISTORY_FILE
    if not p.exists():
        return []
    try:
        obj = json.loads(p.read_text(encoding="utf-8-sig") or "{}")
        items = obj.get("items") or []
        return [x for x in items if isinstance(x, dict)]
    except Exception:
        return []


def _write_history(items: list[dict]) -> None:
    body = json.dumps({"items": items}, ensure_ascii=False, separators=(",", ":"))
    tmp = config.HISTORY_FILE.with_suffix(".json.tmp")
    try:
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, config.HISTORY_FILE)
    except Exception:
        pass


def add_history(rec: dict) -> None:
    items = read_history()
    items.insert(0, rec)
    _write_history(items[:100])


def update_history(job_id: str, patch: dict) -> None:
    items = read_history()
    for x in items:
        if str(x.get("id")) == str(job_id):
            x.update(patch)
            break
    _write_history(items)


def clear_history() -> int:
    """清空已结束的下载记录，返回删掉的条数。

    正在跑的那条要留着：它结束后还会走 update_history 落「完成/失败」，
    连它一起删掉的话，这一单就彻底不在日志里了（用户会以为下载丢了）。
    """
    items = read_history()
    keep = [x for x in items if str(x.get("status")) == "running"]
    removed = len(items) - len(keep)
    if removed:
        _write_history(keep)
    return removed


def mark_running_as_stopped() -> None:
    items = read_history()
    touched = False
    for x in items:
        if str(x.get("status")) == "running":
            x["status"] = "stopped"
            x["ended"] = now_ms()
            touched = True
    if touched:
        _write_history(items)


# ---------------- limit.json ----------------

def read_limit_until() -> int:
    try:
        obj = json.loads(config.LIMIT_FILE.read_text(encoding="utf-8-sig"))
        v = int(obj.get("until") or 0)
        return v if v > now_ms() else 0
    except Exception:
        return 0


def save_limit_until(until: int) -> None:
    try:
        if until > now_ms():
            config.LIMIT_FILE.write_text('{"until":%d}' % until, encoding="utf-8")
        elif config.LIMIT_FILE.exists():
            config.LIMIT_FILE.unlink()
    except Exception:
        pass


# ---------------- 本地归档目录 ----------------

def local_dirs() -> dict[str, Path]:
    root = config.out_root()
    if not root.exists():
        return {}
    return {p.name: p for p in root.iterdir() if p.is_dir()}


def dir_channel(channel: str | None) -> str:
    """渠道 → 目录名后缀。默认渠道不加后缀（保持老目录原样），其余加 [渠道 id]。

    Windows 文件名不分大小写，两个渠道的同名剧写同一个「日期 剧名」会互相覆盖
    （force=0 时后来的集被静默跳过，留下的是另一家的版本），所以按渠道分目录。
    """
    cid = (channel or "").strip().lower()
    if not cid:
        return ""
    try:
        from . import channels
        if cid == channels.DEFAULT:
            return ""
    except Exception:
        pass
    return cid


def parse_dir_name(name: str) -> tuple[str, str]:
    """目录名 → (剧名, 渠道)。没有日期的老目录按 (原名, "") 返回。"""
    m = _DIR_NAME_RE.match(name or "")
    if not m:
        return (name or "", "")
    return (m.group("title"), m.group("ch") or "")


def resolve_local_dir(title: str, channel: str | None = None) -> Path | None:
    sn = safe_name(title)
    if not sn:
        return None
    want = dir_channel(channel)
    dirs = local_dirs()
    for name, path in dirs.items():
        t, c = parse_dir_name(name)
        if c == want and safe_name(t) == sn:
            return path
    # 老目录没有后缀、或者剧名里带了「[xxx]」被截断过：退回后缀匹配（只在无后缀目标上做，
    # 否则默认渠道会误认领别的渠道那份）
    if not want:
        for name, path in dirs.items():
            t, c = parse_dir_name(name)
            if not c and name.endswith(sn):
                return path
    return None


def count_local_eps(folder: Path | None) -> int:
    if not folder:
        return 0
    try:
        return sum(1 for p in folder.iterdir() if p.is_file() and _EP_RE.match(p.name))
    except Exception:
        return 0


def local_seqs(folder: Path | None) -> list[int]:
    if not folder:
        return []
    out = []
    try:
        for p in folder.iterdir():
            m = _EP_RE.match(p.name)
            if m:
                out.append(int(m.group(1)))
    except Exception:
        pass
    return sorted(out)


def find_local_episode(item_id: str, seq: int) -> Path | None:
    try:
        items = read_lib_items()
    except Exception:
        return None
    it = find_lib_item(items, item_id)
    if not it:
        return None
    folder = resolve_local_dir(str(it.get("title") or ""), item_channel(it))
    if not folder:
        return None
    for ext in (".mp4", ".ts"):
        f = folder / f"第{seq:03d}集{ext}"
        if f.exists():
            return f
    return None


def folder_name(title: str, channel: str | None = None) -> str:
    """归档目录名（不含父目录）：「2026-12-09 剧名」/「2026-12-09 剧名 [narto]」。"""
    name = f"{time.strftime('%Y-%m-%d')} {safe_name(title)}"
    suf = dir_channel(channel)
    return f"{name} [{suf}]" if suf else name


def folder_for(title: str, root: Path | None = None, channel: str | None = None) -> Path:
    root = root or config.out_root()
    return root / folder_name(title, channel)


def apply_dir(raw: str) -> int:
    """设置归档目录：1 成功 / -1 无效 / 0 未提供。

    目录不存在时顺手建出来：服务器上刚部署完往往还没有目标文件夹，
    非要人先 SSH 上去 mkdir 一次才让保存，太别扭。
    """
    if not raw or not raw.strip():
        return 0
    p = Path(raw.strip().strip('"')).expanduser()
    if not p.is_absolute():
        return -1
    try:
        if not p.exists():
            p.mkdir(parents=True, exist_ok=True)
        if not p.is_dir():
            return -1
    except Exception:
        return -1
    config.save_settings({"outRoot": str(p)})
    return 1
