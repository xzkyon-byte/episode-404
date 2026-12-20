#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载运行所需的第三方大文件（不进 Git 仓库）：ffmpeg 与 whisper tiny 模型。

为什么单独写脚本：ffmpeg 解压后约 211MB、模型 78MB，塞进 Git 会让仓库暴涨；
它们都是公开可下载的固定版本，换电脑后跑一遍即可。只用 Python 标准库。

用法（在项目根目录执行）：
    python scripts/fetch_deps.py              # 缺什么下什么
    python scripts/fetch_deps.py --force      # 全部重新下载
    python scripts/fetch_deps.py --what ffmpeg
    python scripts/fetch_deps.py --what model

下载后校验 SHA-256，与仓库原本使用的版本逐字节一致；不一致会报错退出。
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# ---- ffmpeg 9.1 essentials（Windows 64 位静态构建）----
# 优先 .7z（约 35MB，比 zip 小 3 倍多）；GitHub Release 比 gyan.dev 快。
# 解压用 Windows 自带的 bsdtar（System32\tar.exe，libarchive 支持 7z）；没有就退回 zip。
FFMPEG_7Z_URLS = [
    "https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.7z",
    "https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.1-essentials_build.7z",
]
FFMPEG_URLS = [
    "https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip",
    "https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.1-essentials_build.zip",
    "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
]
FFMPEG_SHA256 = {
    "ffmpeg.exe": "ed8f66cb877087a96f5bbb40a2944f0e764f2ad8870d5cb647360d912e62bc07",
    "ffprobe.exe": "df0199f606faa88e9ad192732a7c3987acfb647663534c297772e17730611a08",
}

# ---- whisper.cpp tiny 模型（74MB）----
MODEL_URLS = [
    "https://hf-mirror.com/ggerganov/whisper.cpp/resolve/main/ggml-tiny.bin",
    "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-tiny.bin",
]
MODEL_SHA256 = "be07e048e1e599ad46341c8d2a135645097a538221678b7acdd1b1919c6e1b21"

UA = "Mozilla/5.0 (compatible; drama-platform-fetch-deps/1.0)"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _download(urls: list[str], dest: Path, label: str) -> None:
    last_err: Exception | None = None
    for url in urls:
        try:
            print(f"[{label}] 下载 {url}")
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=120) as r:
                total = int(r.headers.get("Content-Length") or 0)
                done = 0
                with dest.open("wb") as f:
                    while True:
                        buf = r.read(1024 * 256)
                        if not buf:
                            break
                        f.write(buf)
                        done += len(buf)
                        if total and (done == total or done % (8 * 1024 * 1024) < 262144):
                            print(f"  {done * 100 // total}% ({done // (1024 * 1024)}/"
                                  f"{total // (1024 * 1024)} MB)", flush=True)
            if dest.stat().st_size < 1024 * 1024:
                raise RuntimeError(f"下载文件过小：{dest.stat().st_size} 字节")
            return
        except Exception as e:  # noqa: BLE001
            last_err = e
            print(f"  失败：{type(e).__name__}: {e}")
            try:
                dest.unlink()
            except OSError:
                pass
    raise RuntimeError(f"{label} 全部下载地址都失败：{last_err}")


def _bsdtar() -> str | None:
    """Windows 10/11 自带的 bsdtar（System32\\tar.exe）能解 7z；Git Bash 里的 GNU tar 不能。"""
    cand = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "tar.exe"
    if cand.exists():
        return str(cand)
    return shutil.which("bsdtar") or shutil.which("tar")


def _install_from_tree(tree: Path, out: Path) -> None:
    """把解压后的 ffmpeg 目录树里的运行所需文件复制到 tools/ffmpeg/。"""
    bin_dir = out / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    found = 0
    for p in tree.rglob("*"):
        if not p.is_file():
            continue
        name = p.name
        rel = p.relative_to(tree).as_posix()
        if name in FFMPEG_SHA256 and "/bin/" in "/" + rel:
            shutil.copy2(p, bin_dir / name)
            found += 1
        elif name in ("LICENSE", "README.txt") and "/bin/" not in "/" + rel:
            shutil.copy2(p, out / name)
        elif "/presets/" in "/" + rel:
            target = out / "presets" / rel.split("/presets/", 1)[1]
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, target)
    if found < len(FFMPEG_SHA256):
        raise RuntimeError("ffmpeg 压缩包结构不符合预期（找不到 bin/ffmpeg.exe 或 ffprobe.exe）")


def fetch_ffmpeg(force: bool = False) -> bool:
    out = ROOT / "tools" / "ffmpeg"
    bin_dir = out / "bin"
    ok = all((bin_dir / name).exists() and
             _sha256(bin_dir / name) == sha for name, sha in FFMPEG_SHA256.items())
    if ok and not force:
        print("[ffmpeg] 已存在且校验通过，跳过（--force 可重下）")
        return True
    with tempfile.TemporaryDirectory(prefix="drama-ffmpeg-") as td:
        tdir = Path(td)
        tar = _bsdtar()
        used_7z = False
        if tar:
            try:
                apath = tdir / "ffmpeg.7z"
                _download(FFMPEG_7Z_URLS, apath, "ffmpeg(7z)")
                extract_dir = tdir / "x"
                extract_dir.mkdir()
                r = subprocess.run([tar, "-xf", str(apath), "-C", str(extract_dir)],
                                   capture_output=True, text=True, timeout=300)
                if r.returncode == 0 and any(extract_dir.rglob("ffmpeg.exe")):
                    _install_from_tree(extract_dir, out)
                    used_7z = True
                else:
                    print(f"  tar 解压 7z 失败（rc={r.returncode}）：{(r.stderr or '')[:120]}，改用 zip")
            except Exception as e:  # noqa: BLE001
                print(f"  7z 路径失败：{type(e).__name__}: {e}，改用 zip")
        if not used_7z:
            zpath = tdir / "ffmpeg.zip"
            _download(FFMPEG_URLS, zpath, "ffmpeg(zip)")
            with zipfile.ZipFile(zpath) as zf:
                zf.extractall(tdir / "z")
            _install_from_tree(tdir / "z", out)
    for name, sha in FFMPEG_SHA256.items():
        got = _sha256(bin_dir / name)
        if got != sha:
            raise RuntimeError(f"{name} SHA-256 不匹配：{got} != {sha}（上游版本变了？）")
    print(f"[ffmpeg] 完成：{bin_dir}")
    return True


def fetch_model(force: bool = False) -> bool:
    out = ROOT / "models" / "ggml-tiny.bin"
    if out.exists() and not force:
        if _sha256(out) == MODEL_SHA256:
            print("[model] 已存在且校验通过，跳过（--force 可重下）")
            return True
        print("[model] 已存在但校验不符，重新下载")
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    try:
        _download(MODEL_URLS, tmp, "model")
        got = _sha256(tmp)
        if got != MODEL_SHA256:
            raise RuntimeError(f"模型 SHA-256 不匹配：{got} != {MODEL_SHA256}")
        os.replace(tmp, out)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    print(f"[model] 完成：{out}")
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="下载 ffmpeg / whisper tiny 模型（不进仓库的大文件）")
    ap.add_argument("--what", choices=("all", "ffmpeg", "model"), default="all")
    ap.add_argument("--force", action="store_true", help="已存在也重新下载")
    args = ap.parse_args(argv)

    if os.name != "nt" and args.what in ("all", "ffmpeg"):
        print("[ffmpeg] 非 Windows：请用系统包管理器安装 ffmpeg/ffprobe，"
              "或设 FFMPEG_PATH 指向可执行文件；Docker/systemd 部署已自动安装。")
        if args.what == "ffmpeg":
            return 0
    try:
        if args.what in ("all", "ffmpeg") and os.name == "nt":
            fetch_ffmpeg(args.force)
        if args.what in ("all", "model"):
            fetch_model(args.force)
    except Exception as e:  # noqa: BLE001
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    print("依赖就绪。下一步：python pyserver/run.py --port 8787")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
