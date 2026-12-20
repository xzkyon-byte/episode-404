"""启动入口。

本地：  python run.py
服务器：HOST=0.0.0.0 PORT=8787 DRAMLYX_OUT=/data/dramas API_TOKEN=xxx python run.py
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app import config          # noqa: E402
from app.server import serve    # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser(description="dramlyx python downloader")
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--out", default=None, help="归档根目录")
    args = ap.parse_args()
    if args.host:
        config.HOST = args.host
    if args.port:
        config.PORT = args.port
    if args.out:
        stored = config.load_settings().get("outRoot")
        if not stored:
            config.DEFAULT_OUT = args.out
            config.save_settings({"outRoot": str(Path(args.out).expanduser())})
        elif Path(stored).expanduser() != Path(args.out).expanduser():
            # 启动脚本里的 --out 只是「首次默认值」，网页上选过的目录优先
            print(f"[i] 忽略 --out {args.out}：保存目录已在网页里设为 {stored}")
    os.makedirs(str(config.TMP_DIR), exist_ok=True)
    serve()


if __name__ == "__main__":
    main()
