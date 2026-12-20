"""下载引擎：并发拉分片 → 拼本地 playlist → 交给 ffmpeg 解密转封装。

为什么不自己实现 AES：
- 分片要**并发**拉（站点单连接只有 140~160KB/s，串行下一集会 60~80 秒）；
- AES-128 解密交给 ffmpeg 更省事：把分片和 key 落到本地，写一份本地 m3u8 指过去，
  ffmpeg 读到 `#EXT-X-KEY` 会自己解密 —— 不用引入任何第三方 Python 包。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import channels, config, site


class DecoyStream(Exception):
    """站点只下发了明文模糊诱饵流（无密钥）。"""


_RE_KEY = re.compile(r'#EXT-X-KEY:.*?URI="([^"]+)"(?:.*?IV=(0x[0-9A-Fa-f]+))?')
_RE_MAP = re.compile(r'#EXT-X-MAP:.*?URI="([^"]+)"')
_RE_INF = re.compile(r"#EXTINF:\s*([0-9.]+)")
_RE_SEQ = re.compile(r"#EXT-X-MEDIA-SEQUENCE:\s*(\d+)")


def probe(path: Path) -> dict:
    size = path.stat().st_size if path.exists() else 0
    return {"size": size, "mb": round(size / 1048576, 2)}


def remux(src: Path, dest: Path, timeout: int = 1800) -> None:
    """TS/fMP4 → MP4（faststart，音频 aac 转换）。失败抛 RuntimeError。"""
    ff = config.find_ffmpeg()
    tmp = dest.with_name(dest.stem + ".part" + dest.suffix)   # 保留扩展名，ffmpeg 才能推断封装格式
    cmd = [ff, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
           "-i", str(src), "-c", "copy", "-bsf:a", "aac_adtstoasc",
           "-movflags", "+faststart", str(tmp)]
    p = subprocess.run(cmd, capture_output=True, timeout=timeout)
    if p.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise RuntimeError("ffmpeg 转封装失败: " + (p.stderr or b"").decode("utf-8", "replace")[-300:])
    os.replace(tmp, dest)


def _fetch_segment(url: str, dest: Path, base: str, ch, tries: int = 3) -> int:
    abs_url = urllib.parse.urljoin(base, url)
    last = None
    for i in range(tries):
        try:
            data = ch.get_bytes(abs_url, timeout=120)
            if not data:
                raise RuntimeError("空分片")
            dest.write_bytes(data)
            return len(data)
        except Exception as e:  # 网络抖动 / 单分片超时
            last = e
            if i + 1 < tries:
                time.sleep(1.0 * (i + 1))
    raise RuntimeError(f"分片下载失败 {abs_url[:80]}: {last}")


_PROBE_ERR = ""


def _probe_size(path) -> tuple[int, int]:
    """量分辨率（读本地 playlist，不用额外解码）。失败返回 (0,0)。

    `-allowed_extensions ALL` 不能省：本地 playlist 指向的是 .ts/.m4s，
    ffprobe 默认只放行少数扩展名，会直接拒读。
    """
    ff = config.find_ffprobe()
    try:
        p = subprocess.run([ff, "-v", "error", "-allowed_extensions", "ALL",
                            "-select_streams", "v:0",
                            "-show_entries", "stream=width,height", "-of", "csv=p=0", str(path)],
                           capture_output=True, timeout=90)
        global _PROBE_ERR
        _PROBE_ERR = (p.stderr or b"").decode("utf-8", "replace").strip()[-200:]
        out = (p.stdout or b"").decode("utf-8", "replace").strip().splitlines()
        if not out:
            return (0, 0)
        parts = out[0].split(",")
        return (int(parts[0]), int(parts[1]))
    except Exception:
        return (0, 0)


_FILE_EXT = (".mp4", ".m4v", ".mov", ".mkv", ".webm", ".flv")


def _is_file_url(url: str) -> bool:
    """直链文件还是播放列表？

    narto 有一部分剧 `play_url` 是空的，只给 `direct_play_url`
    （`…/nd4/<id>/<ep>/epN-xxxx.mp4`）。这种没有 m3u8 可拆，得整文件下。
    """
    path = urllib.parse.urlparse(url).path.lower()
    return path.endswith(_FILE_EXT)


def _ffmpeg_to_mp4(src: Path, out_mp4: Path, *, delogo: bool, log,
                   probe_fallback: Path | None = None) -> None:
    """src（本地 playlist / 分片 / 直链文件）→ out_mp4。失败抛 RuntimeError。"""
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    ff = config.find_ffmpeg()
    tmp_out = out_mp4.with_name(out_mp4.stem + ".part" + out_mp4.suffix)
    # -allowed_extensions 是 hls 解复用器的私有选项，喂给普通 mp4 会直接
    # 报 "Option allowed_extensions not found"，所以只有 playlist 才带
    ext_opt = ["-allowed_extensions", "ALL"] if src.suffix.lower() == ".m3u8" else []
    if delogo:
        # 水印坐标是 540x960 上量的（左上 38,56 / 右下 424,826，方框 78），
        # 按实际分辨率等比缩放；框比 logo 大 8px，边角才能盖干净
        # 探测顺序：本地 playlist（会按 #EXT-X-KEY 自动解密）→ 首个分片
        # 不能只探分片：dramlyx 的分片是 AES-128 密文，ffprobe 会报 Invalid data
        w, h = _probe_size(src)
        if (not w or not h) and probe_fallback:
            w, h = _probe_size(probe_fallback)
        if w and h:
            s = max(8, round(78 * w / 540))
            x1, y1 = round(38 * w / 540), round(56 * h / 960)
            x2, y2 = round(424 * w / 540), round(826 * h / 960)
            x1, y1 = max(0, min(x1, w - s)), max(0, min(y1, h - s))
            x2, y2 = max(0, min(x2, w - s)), max(0, min(y2, h - s))
            vf = (f"delogo=x={x1}:y={y1}:w={s}:h={s},"
                  f"delogo=x={x2}:y={y2}:w={s}:h={s}")
            log(f"      delogo  {w}x{h} -> 左上({x1},{y1}) 右下({x2},{y2}) 框 {s}px")
            cmd = [ff, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                   *ext_opt, "-i", str(src),
                   "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                   "-c:a", "copy", "-bsf:a", "aac_adtstoasc",
                   "-movflags", "+faststart", str(tmp_out)]
        else:
            log("      delogo  量不到分辨率，退回普通转封装" + (f"（{_PROBE_ERR}）" if _PROBE_ERR else ""))
            delogo = False
    if not delogo:
        cmd = [ff, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
               *ext_opt, "-i", str(src),
               "-c", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart",
               str(tmp_out)]
    p = subprocess.run(cmd, capture_output=True, timeout=3600)
    if p.returncode != 0 or not tmp_out.exists() or tmp_out.stat().st_size == 0:
        err = (p.stderr or b"").decode("utf-8", "replace")[-400:]
        if not err.strip():
            err = (f"rc={p.returncode} "
                   + (p.stdout or b"").decode("utf-8", "replace")[-300:]).strip()
        err += " | out=" + str(tmp_out) + " | in=" + str(src)
        try:
            tmp_out.unlink(missing_ok=True)
        except Exception:
            pass
        raise RuntimeError("ffmpeg 转封装失败: " + err)
    os.replace(tmp_out, out_mp4)


def _download_direct(url: str, out_mp4: Path, *, ch, delogo: bool, log,
                     started: float) -> dict:
    """整文件直链（没有 m3u8）：先落盘再交给同一个转封装函数。"""
    work = Path(tempfile.mkdtemp(prefix="dlf_", dir=str(config.TMP_DIR)))
    try:
        log(f"      直链整文件 {url[:80]}")
        raw = ch.get_bytes(url, timeout=600)
        if not raw:
            raise site.SiteError("直链下载失败：空响应")
        src = work / "src.mp4"
        src.write_bytes(raw)
        log(f"      已下载 {len(raw)/1048576:.1f} MB，开始转封装")
        _ffmpeg_to_mp4(src, out_mp4, delogo=delogo, log=log)
        return {"segs": 1, "bytes": out_mp4.stat().st_size,
                "secs": round(time.time() - started, 1)}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def download_episode(hls: str, out_mp4: Path, *, concurrency: int | None = None,
                     on_log=None, ch=None, delogo: bool = False, on_progress=None) -> dict:
    """把一条 m3u8 下成 mp4。返回 {segs, bytes, secs}。

    ch      = 渠道对象（决定取字节时带什么头、无密钥是否算诱饵）。
    delogo  = 去水印：ReelShort 的 R logo 在左上/右下轮流停约 50 秒，两处一起抹掉。
              代价是必须重编码（不能 -c copy），单集会慢 1-3 倍。
    """
    log = on_log or (lambda s: None)
    ch = ch or channels.get(None)
    concurrency = concurrency or config.DOWNLOAD_CONCURRENCY
    started = time.time()

    # 直链 MP4（narto 有一部分剧只给 direct_play_url）：没有 playlist 可拆，整文件下
    if _is_file_url(hls):
        return _download_direct(hls, out_mp4, ch=ch, delogo=delogo, log=log, started=started)

    txt, base = ch.variant_text(hls)
    if "#EXTINF" not in txt:
        raise site.SiteError("播放列表里没有分片（地址可能已过期）")

    key_uri = None
    iv = None
    m = _RE_KEY.search(txt)
    if m:
        key_uri = urllib.parse.urljoin(base, m.group(1))
        iv = m.group(2)
    has_segments = any(ln.strip() and not ln.strip().startswith("#") for ln in txt.splitlines())
    if not has_segments:
        raise site.SiteError("播放列表里没有分片")
    if not key_uri and ch.unkeyed_is_decoy:
        # 无密钥 = 明文模糊诱饵流（dramlyx 按请求特征分流下发的），下了也是糊的。
        # 注意：narto 这类渠道的明文就是正片，unkeyed_is_decoy=False，不走这里。
        raise DecoyStream("站点只下发了模糊诱饵流（无加密密钥）")

    seq_no = 1
    ms = _RE_SEQ.search(txt)
    if ms:
        seq_no = int(ms.group(1))

    # 分片清单（保留顺序和时长，本地 playlist 要用）
    segs: list[tuple[str, float]] = []
    dur = 0.0
    init_uri = None
    mm = _RE_MAP.search(txt)
    if mm:
        init_uri = urllib.parse.urljoin(base, mm.group(1))
    for line in txt.splitlines():
        s = line.strip()
        if s.startswith("#EXTINF"):
            mi = _RE_INF.search(s)
            dur = float(mi.group(1)) if mi else 0.0
        elif s and not s.startswith("#"):
            segs.append((s, dur))
            dur = 0.0
    if not segs:
        raise site.SiteError("播放列表里没有分片")

    work = Path(tempfile.mkdtemp(prefix="dl_", dir=str(config.TMP_DIR)))
    try:
        key_name = ""
        if key_uri:
            (work / "key.bin").write_bytes(ch.get_bytes(key_uri, timeout=30))
            key_name = "key.bin"

        init_name = ""
        if init_uri:
            (work / "init.mp4").write_bytes(ch.get_bytes(init_uri, timeout=60))
            init_name = "init.mp4"

        total_bytes = 0
        done = 0
        names = []
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futs = {}
            for i, (u, _d) in enumerate(segs):
                name = f"seg_{i:05d}.ts"
                names.append(name)
                futs[pool.submit(_fetch_segment, u, work / name, base, ch)] = i
            for fut in as_completed(futs):
                total_bytes += fut.result()
                done += 1
                if on_progress:
                    try:
                        on_progress(total_bytes)   # 当前集已下字节（实时，含临时分片）
                    except Exception:
                        pass
                if done % 10 == 0 or done == len(segs):
                    log(f"      分片 {done}/{len(segs)}  {total_bytes/1048576:.1f} MB")

        # 本地 playlist：KEY/MAP 都指向本地文件，ffmpeg 读它即完成解密
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{max(1, int(max(d for _u, d in segs) or 2))}",
                 f"#EXT-X-MEDIA-SEQUENCE:{seq_no}", "#EXT-X-PLAYLIST-TYPE:VOD"]
        if key_name:
            kline = f'#EXT-X-KEY:METHOD=AES-128,URI="{key_name}"'
            if iv:
                kline += f",IV={iv}"
            lines.append(kline)
        if init_name:
            lines.append(f'#EXT-X-MAP:URI="{init_name}"')
        for name, (_u, d) in zip(names, segs):
            lines.append(f"#EXTINF:{d if d > 0 else 2.0:.6f},")
            lines.append(name)
        lines.append("#EXT-X-ENDLIST")
        m3u8 = work / "local.m3u8"
        m3u8.write_text("\n".join(lines) + "\n", encoding="utf-8")

        _ffmpeg_to_mp4(m3u8, out_mp4, delogo=delogo, log=log,
                       probe_fallback=(work / names[0] if names else None))
        return {"segs": len(segs), "bytes": out_mp4.stat().st_size,
                "secs": round(time.time() - started, 1)}
    finally:
        shutil.rmtree(work, ignore_errors=True)
