#!/usr/bin/env python
"""本地语种识别：whisper.cpp（tiny 74MB，纯 CPU，不联网）多集抽样投票，写回档案库角标。

为什么不用源站 language 字段：yourchannel 等站点大量「中文原声 + 英文字幕」的出海剧
被标成 language=0/英文（标题简介也全英译），照搬就错。这里直接听音频。

用法：
  python scripts/lang_detect.py --selftest            # 先跑这个：查环境、后端、模型
  python scripts/lang_detect.py --lib                 # 只测档案库，跳过人工标记过的
  python scripts/lang_detect.py --lib --force         # 连人工标记的也重测
  python scripts/lang_detect.py --id <剧id> --ch yourchannel
  python scripts/lang_detect.py --lib --dry           # 只打印结果不写回

依赖（两条路，能跑通任意一条即可）：
  A. pywhispercpp + numpy      pip install pywhispercpp     ← 最省事，x86_64 有预编译包
  B. whisper.cpp 官方命令行     whisper-cli / main 在 PATH 或 $WHISPER_CLI 里  ← ARM 用这个

除此之外只用标准库（不依赖 curl / numpy / requests），所以 Docker slim 镜像里也能跑。
ffmpeg 走 pyserver/app/config.find_ffmpeg()：环境变量 $FFMPEG > 项目 tools/ > PATH。
模型默认 models/ggml-tiny.bin，可用 $WHISPER_MODEL 覆盖。
"""
from __future__ import annotations

import argparse
import array
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "pyserver"))

from app import channels, config, store       # noqa: E402

FFMPEG = config.find_ffmpeg()
MODEL_PATH = os.environ.get("WHISPER_MODEL") or str(ROOT / "models" / "ggml-tiny.bin")

# 各渠道 CDN 的防盗链：dramlyx 只认自己站点的 Referer，yc 只认自己，narto 无所谓
REFERER = {
    "dramlyx": "https://dramlyx.com/",
    "yourchannel": "https://yourchannel.ai/",
    "narto": "https://narto-drama.com/",
}
UA = getattr(config, "UA", None) or (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")

# 短剧实际会出现的语种。whisper 对静音/音乐会给高置信的乱标签（实测静音段判成 nn 0.75），
# 不在这个集合里的一律当无效票丢掉
ALLOWED = {"zh", "en", "ja", "ko", "es", "pt", "th", "id", "ru", "ar", "de", "fr",
           "vi", "tr", "hi", "it", "nl", "pl", "uk", "fa", "ms", "tl", "my", "km"}

# whisper 的语种码 → 我们角标用的码
CODE_MAP = {
    "zh": "CN", "en": "EN", "ja": "JP", "ko": "KR", "es": "ES", "pt": "PT",
    "th": "TH", "id": "ID", "ru": "RU", "ar": "AR", "de": "DE", "fr": "FR",
    "vi": "VI", "tr": "TR", "hi": "HI", "it": "IT", "nl": "NL", "pl": "PL",
    "uk": "UK", "fa": "FA", "ms": "MS", "tl": "TL", "my": "MY", "km": "KM",
    "he": "HE", "sv": "SV", "da": "DA", "fi": "FI", "no": "NO", "cs": "CS",
    "ro": "RO", "hu": "HU", "el": "EL", "bn": "BN", "ta": "TA", "ur": "UR",
}


def log(*a):
    print(*a, flush=True)


# ---------------- 网络（标准库，不依赖 curl） ----------------

def _fetch(url: str, out: str | None = None, timeout: int = 40,
           ref: str = "https://yourchannel.ai/") -> bytes:
    """GET 一个 URL。给 out 就落盘并返回 b""。

    用 urllib 而不是 curl：python:slim / alpine 这类镜像里没有 curl，
    在服务器上跑会因为 FileNotFoundError 直接挂掉。
    """
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": ref})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
    if out:
        with open(out, "wb") as f:
            f.write(data)
        return b""
    return data


# ---------------- 音频取样 ----------------

def _fast_segments(head: str, base: str, ref: str, tmpdir: str, tag: str,
                   start: float, dur: float) -> str | None:
    """明文 HLS 的快路径：只下目标分片直接拼，不碰 ffmpeg（每部省十几秒）。"""
    segs: list[tuple[str, float]] = []
    pend = 0.0
    for ln in head.splitlines():
        ln = ln.strip()
        if ln.startswith("#EXTINF:"):
            try:
                pend = float(ln[8:].split(",")[0])
            except ValueError:
                pend = 0.0
        elif ln and not ln.startswith("#"):
            segs.append((ln, pend or 4.0))
    acc, picked = 0.0, []
    for u, d in segs:
        if acc + d > start and acc < start + dur:
            picked.append(u)
        acc += d
        if acc >= start + dur:
            break
    parts = []
    for i, u in enumerate(picked[:2]):
        f = os.path.join(tmpdir, "seg_%s_%02d.ts" % (tag, i))
        if not u.startswith("http"):
            u = base + "/" + u
        try:
            _fetch(u, out=f, timeout=30, ref=ref)
        except Exception:
            continue
        if os.path.exists(f) and os.path.getsize(f) > 1000:
            parts.append(f)
    if not parts:
        return None
    joined = os.path.join(tmpdir, "join_%s.ts" % tag)
    with open(joined, "wb") as w:
        for f in parts:
            with open(f, "rb") as r:
                w.write(r.read())
            try:
                os.remove(f)
            except OSError:
                pass
    return joined


def grab_wav(ch, ep_id: str, start: int, dur: int, out: str) -> bool:
    """取该集某时间段的 16k 单声道 wav。"""
    try:
        p = ch.play(str(ep_id))
    except Exception as e:
        log("    play 失败:", str(e)[:90])
        return False
    url = str(p.get("hls") or p.get("url") or "")
    if not url:
        return False

    ch_id = getattr(ch, "id", "")
    ref = REFERER.get(ch_id, "https://yourchannel.ai/")
    tmpdir = os.path.dirname(out)
    tag = "".join(c for c in str(ep_id) if c.isalnum())[-14:]

    try:
        head = _fetch(url, timeout=25, ref=ref).decode("utf-8", "ignore")
    except Exception as e:
        log("    playlist 失败:", str(e)[:90])
        return False
    is_hls = "#EXTM3U" in head[:200]
    if is_hls:
        base = url.rsplit("/", 1)[0]
        if "#EXT-X-STREAM-INF" in head:              # master → 子 playlist
            lines = [l.strip() for l in head.splitlines() if l.strip()]
            for i, l in enumerate(lines):
                if l.startswith("#EXT-X-STREAM-INF") and i + 1 < len(lines):
                    nxt = lines[i + 1]
                    if nxt and not nxt.startswith("#"):
                        sub = nxt if nxt.startswith("http") else base + "/" + nxt
                        base = sub.rsplit("/", 1)[0]
                        head = _fetch(sub, timeout=25, ref=ref).decode("utf-8", "ignore")
                    break
        # 明文 + 分片带 .ts 后缀 → 直下拼接；否则交给 ffmpeg（它会解密、也能吃无扩展名分片）
        plain = "#EXT-X-KEY" not in head and ".ts" in head
        if plain:
            joined = _fast_segments(head, base, ref, tmpdir, tag, start, dur)
            if joined:
                r = subprocess.run([FFMPEG, "-y", "-nostdin", "-loglevel", "error",
                                    "-i", joined, "-vn", "-ac", "1", "-ar", "16000",
                                    "-c:a", "pcm_s16le", out], capture_output=True)
                try:
                    os.remove(joined)
                except OSError:
                    pass
                if r.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 8000:
                    return True

    # 通用路径：ffmpeg 直接读远程 m3u8。
    # -extension_picky 0 必须加：dramlyx 的分片/密钥 URL 没有媒体扩展名，
    # ffmpeg 9 默认的 allowed_segment_extensions 白名单会直接拒收整条流。
    # -extension_picky 只属于 hls demuxer，喂给 mp4 直链会报「Option not found」。
    # 老版本 ffmpeg 没这个选项（会报 Option not found），所以失败后去掉重试一次。
    base_cmd = [FFMPEG, "-y", "-nostdin", "-loglevel", "error"]
    tail = ["-user_agent", UA, "-headers", "Referer: " + ref + "\r\n",
            "-ss", str(start), "-t", str(dur), "-i", url,
            "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", out]
    for extra in ((["-extension_picky", "0"] if is_hls else []), []):
        r = subprocess.run(base_cmd + extra + tail, capture_output=True)
        if r.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 8000:
            return True
        if not extra:
            break
    if r.stderr:
        log("    ffmpeg:", r.stderr.decode("utf-8", "ignore")[:140].strip())
    return False


def _rms(path: str) -> float:
    """音频能量。静音段必须挡掉：whisper 在无声片段上会瞎给一个高置信标签。

    用标准库算（array + wave），不用 numpy —— numpy 在 ARM/精简镜像上是额外的坑。
    """
    try:
        with wave.open(path, "rb") as w:
            if w.getsampwidth() != 2:
                return 1.0                    # 不是 16bit，交给后续流程，不做能量判断
            data = array.array("h")
            data.frombytes(w.readframes(w.getnframes()))
        if not data:
            return 0.0
        total = 0
        for v in data:
            total += v * v
        return (total / len(data)) ** 0.5
    except Exception:
        return 0.0


# ---------------- 语种识别后端 ----------------

class LidPyWhisper:
    """后端 A：pywhispercpp（pip 装得上就用它，最省事）。"""

    name = "pywhispercpp"

    def __init__(self, model_path: str):
        from pywhispercpp.model import Model       # 延迟导入：没装也能跑 CLI 后端
        self._m = Model(model_path, print_progress=False, n_threads=4)

    def detect(self, wav: str) -> tuple[str, float]:
        (lang, p), _probs = self._m.auto_detect_language(wav)
        return str(lang), float(p)


_ASCII_COPY: dict[str, str] = {}


def _ascii_path(p: str) -> str:
    """把非 ASCII 路径映射到纯 ASCII 的副本位置。

    whisper-cli 是 C++ 程序，Windows 上走 ANSI argv：项目放在
    `D:\\某中文目录` 这种含中文的路径时，参数传进去会变成乱码
    `D:\\?\\models\\...`，进程直接 0xC0000409 崩溃。模型只复制一次，
    音频每次复制（几十 KB，可忽略）。Linux 下路径本来就是 ASCII，这段不触发。
    """
    try:
        p.encode("ascii")
        return p
    except UnicodeEncodeError:
        pass
    if p in _ASCII_COPY:
        return _ASCII_COPY[p]
    for base in (Path(tempfile.gettempdir()), Path("/tmp"),
                 Path(os.environ.get("SystemDrive", "C:") + "/ProgramData")):
        try:
            str(base).encode("ascii")
        except UnicodeEncodeError:
            continue                       # 用户名是中文，Temp 也跟着中文，换下一个
        d = base / "wb_whisper"
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        dst = d / Path(p).name
        src_sz = os.path.getsize(p)
        if not dst.exists() or dst.stat().st_size != src_sz:
            shutil.copyfile(p, dst)
        _ASCII_COPY[p] = str(dst)
        return str(dst)
    return p                               # 实在找不到 ASCII 位置，只能原样传


class LidCli:
    """后端 B：whisper.cpp 官方命令行（ARM 服务器、或 pip 装不上时用）。

    whisper.cpp 在 -l auto 时会把检测结果打到 stderr：
        auto-detected language: zh (p = 0.987654)
    不同版本的措辞略有差别，正则放宽一点。
    """

    name = "whisper-cli"

    _RE = re.compile(r"auto-detected language:\s*([a-zA-Z]{2,3})\s*\(p\s*=\s*([0-9.]+)")

    def __init__(self, exe: str):
        self.exe = exe
        self._model = _ascii_path(MODEL_PATH)

    def detect(self, wav: str) -> tuple[str, float]:
        cmd = [self.exe, "-m", self._model, "-f", _ascii_path(wav),
               "-l", "auto", "-t", "4"]
        r = subprocess.run(cmd, capture_output=True, timeout=180)
        txt = (r.stderr or b"").decode("utf-8", "ignore") + \
              (r.stdout or b"").decode("utf-8", "ignore")
        m = self._RE.search(txt)
        if not m:
            tail = txt.strip().splitlines()[-1:] or [""]
            raise RuntimeError("whisper-cli 没输出语种（rc=%s, %s）"
                               % (r.returncode, tail[0][:80]))
        return m.group(1).lower(), float(m.group(2))


def _find_cli() -> str | None:
    env = os.environ.get("WHISPER_CLI")
    if env and Path(env).exists():
        return env
    # 项目自带目录也认（tools/whisper/whisper-cli[.exe]）
    for nm in ("whisper-cli", "whisper-cli.exe", "main", "main.exe"):
        cand = ROOT / "tools" / "whisper" / nm
        if cand.exists():
            return str(cand)
        found = shutil.which(nm)
        if found:
            return found
    return None


def make_lid() -> object:
    """优先 pywhispercpp（快、免编译），退回 whisper-cli（跨架构）。"""
    try:
        return LidPyWhisper(MODEL_PATH)
    except Exception as e:
        log("pywhispercpp 不可用（%s），改用 whisper-cli" % str(e)[:80])
    exe = _find_cli()
    if exe:
        return LidCli(exe)
    raise SystemExit(
        "没有可用的 whisper 后端。二选一：\n"
        "  pip install pywhispercpp\n"
        "  或装 whisper.cpp 的 whisper-cli 并放进 PATH / 设 $WHISPER_CLI")


def detect(lid, wav: str) -> tuple[str, float]:
    try:
        lang, p = lid.detect(wav)
        lang = str(lang).lower()
        if lang not in ALLOWED:
            return "", 0.0
        return lang, float(p)
    except Exception as e:
        log("    lid 失败:", str(e)[:90])
        return "", 0.0


# ---------------- 主流程 ----------------

def check_item(lid, it: dict, samples: int, tmp: str) -> tuple[str, float, list]:
    ch_id = store.item_channel(it)
    try:
        ch = channels.get(ch_id)
    except Exception:
        return "", 0.0, []
    try:
        eps = ch.episodes(str(it.get("id")))
    except Exception as e:
        log("  取分集失败:", str(e)[:80])
        return "", 0.0, []
    seqs = [int(e.get("seq") or 0) for e in eps if e.get("seq")]
    if not seqs:
        return "", 0.0, []
    seqs.sort()
    # 抽样点：避开第 1 集片头（常有英文开场白），取靠后的集
    picks = []
    if samples >= 1:
        picks.append(seqs[min(1, len(seqs) - 1)])                 # 第 2 集
    if samples >= 2:
        picks.append(seqs[len(seqs) // 2])                        # 中间集
    if samples >= 3:
        picks.append(seqs[-1])                                    # 末集
    by_seq = {int(e.get("seq") or 0): e for e in eps}
    uniq = [s for s in dict.fromkeys(picks) if s in by_seq]

    # 三集并行拉分片：CDN 单连接约 550KB/s，串行下一部要一分多钟
    def _fetch_one(seq: int):
        wav = os.path.join(tmp, "s%d.wav" % seq)
        # 先取 25~45 秒；能量太低（黑屏/纯静音）就换 45~65 秒再试一次
        for start in (25, 45):
            if not grab_wav(ch, by_seq[seq].get("id"), start, 20, wav):
                continue
            if _rms(wav) >= 120:
                return seq, wav
            log("    EP%-4s 位置 %ds 近乎静音，换位置" % (seq, start))
        return seq, None

    votes = []
    with ThreadPoolExecutor(max_workers=3) as ex:
        fetched = list(ex.map(_fetch_one, uniq))
    for s, wav in fetched:
        if not wav:
            continue
        lang, p = detect(lid, wav)
        try:
            os.remove(wav)
        except OSError:
            pass
        if lang:
            votes.append((lang, p))
            log("    EP%-4s -> %s p=%.2f" % (s, lang, p))
    if not votes:
        return "", 0.0, []
    # 低置信票直接丢：纯音乐/音效段 whisper 会瞎给一个标签（实测过 p=0.21 的假 en），
    # 带进投票会把真正的对白压掉
    good = [(l, p) for l, p in votes if p >= 0.5]
    if not good:
        return "", 0.0, votes
    # 按置信度加权投票：某集片头英文开场白权重低时压不过正文
    score: dict[str, float] = {}
    for lang, p in good:
        score[lang] = score.get(lang, 0.0) + p
    best = max(score, key=score.get)
    avg_p = score[best] / max(1, len([1 for l, _ in good if l == best]))
    return best, avg_p, votes


def set_lang(it: dict, code: str) -> bool:
    """直接改 library.json（走 store，原子写）。

    不走 HTTP 接口：服务器上设了 API_TOKEN 之后 /api/lib-lang 要鉴权，
    而且服务没起的时候也得能跑。同组跨渠道一起改，否则组角标会被另一个渠道盖回去。
    """
    try:
        items = store.read_lib_items()
        ch = store.item_channel(it)
        key = str(it.get("id"))
        hit = 0
        for x in items:
            if store.item_channel(x) != ch:
                continue
            if str(x.get("id")) != key and str(x.get("slug")) != key:
                continue
            x["lang"] = code
            x["langManual"] = False           # 自动检测结果，以后还能被重测
            hit += 1
        if not hit:
            return False
        store.write_lib_items(items)
        return True
    except Exception as e:
        log("  写回失败:", str(e)[:100])
        return False


def selftest() -> int:
    """服务器上第一件事：一条命令看出这套东西能不能跑。"""
    ok = True
    log("== 环境 ==")
    log("  python  %s" % sys.version.split()[0])
    log("  平台    %s" % sys.platform)
    log("  数据目录 %s" % config.DATA_DIR)
    log("  档案库  %s" % config.LIB_FILE)

    log("== ffmpeg ==")
    log("  路径    %s" % FFMPEG)
    try:
        r = subprocess.run([FFMPEG, "-version"], capture_output=True, timeout=20)
        ver = (r.stdout or b"").decode("utf-8", "ignore").splitlines()
        log("  版本    %s" % (ver[0][:70] if ver else "?"))
    except Exception as e:
        log("  ✘ 跑不起来：%s" % str(e)[:100])
        ok = False

    log("== whisper 模型 ==")
    if os.path.exists(MODEL_PATH):
        log("  路径    %s（%.1f MB）" % (MODEL_PATH, os.path.getsize(MODEL_PATH) / 1048576))
    else:
        log("  ✘ 缺模型 %s" % MODEL_PATH)
        log("    下载： curl -L -o models/ggml-tiny.bin \\")
        log("      https://hf-mirror.com/ggerganov/whisper.cpp/resolve/main/ggml-tiny.bin")
        ok = False

    log("== 识别后端 ==")
    if ok:
        try:
            lid = make_lid()
            log("  ✔ 可用：%s" % lid.name)
        except SystemExit as e:
            log("  ✘ %s" % e)
            ok = False
    else:
        log("  跳过（上面有错）")

    log("== 结论 ==")
    log("  %s" % ("全部就绪，可以跑 --lib" if ok else "有阻塞项，按上面提示补齐"))
    return 0 if ok else 2


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lib", action="store_true", help="检测档案库全部条目")
    ap.add_argument("--id", help="只测某部剧")
    ap.add_argument("--ch", help="只测某个渠道（不给 --id 时生效）")
    ap.add_argument("--samples", type=int, default=3, help="抽样集数（默认 3）")
    ap.add_argument("--min-p", type=float, default=0.45, help="置信度门槛，低于就不改")
    ap.add_argument("--force", action="store_true", help="连人工标记过的也重测")
    ap.add_argument("--dry", action="store_true", help="只打印不写回")
    ap.add_argument("--selftest", action="store_true", help="只检查环境，不检测任何剧")
    args = ap.parse_args()

    if args.selftest:
        return selftest()

    if not os.path.exists(MODEL_PATH):
        log("缺模型:", MODEL_PATH)
        log("  curl -L -o models/ggml-tiny.bin https://hf-mirror.com/ggerganov/whisper.cpp/resolve/main/ggml-tiny.bin")
        return 2

    lid = make_lid()
    items = store.read_lib_items()

    if args.id:
        targets = [x for x in items
                   if str(x.get("id")) == args.id or str(x.get("slug")) == args.id]
        if args.ch:
            targets = [x for x in targets if store.item_channel(x) == args.ch]
    else:
        targets = list(items)
        if args.ch:
            targets = [x for x in targets if store.item_channel(x) == args.ch]
        if not args.force:
            targets = [x for x in targets if not x.get("langManual")]

    log("待检测 %d 部，后端 %s，模型 %s，抽样 %d 集"
        % (len(targets), lid.name, os.path.basename(MODEL_PATH), args.samples))
    tmp = tempfile.mkdtemp(prefix="langdet_")
    changed = 0
    t0 = time.time()
    try:
        for i, it in enumerate(targets, 1):
            title = str(it.get("title") or "")[:46]
            old = str(it.get("lang") or "")
            log("[%d/%d] %s  (现标 %s)" % (i, len(targets), title, old or "-"))
            lang, p, votes = check_item(lid, it, args.samples, tmp)
            if not lang:
                log("    跳过：没有可用音频")
                continue
            code = CODE_MAP.get(lang, lang.upper()[:2])
            detail = " ".join("%s:%.2f" % (l, v) for l, v in votes)
            if p < args.min_p:
                log("    低置信 %s p=%.2f（%s）→ 不改" % (code, p, detail))
                continue
            if code == old and not it.get("langManual"):
                log("    一致 %s p=%.2f" % (code, p))
                continue
            if args.dry:
                log("    [dry] %s -> %s p=%.2f（%s）" % (old or "-", code, p, detail))
                continue
            if set_lang(it, code):
                log("    ✔ %s -> %s p=%.2f（%s）" % (old or "-", code, p, detail))
                changed += 1
            else:
                log("    ✘ 写回失败")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    log("完成：%d 部，改了 %d 部，用时 %.1fs" % (len(targets), changed, time.time() - t0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
