"""抓新热（CLI 版）：给自动化调度器用，把 hotsync 的一次执行放进子进程里跑。

为什么单独开一个入口：
- `app.hotsync` 是给 HTTP 接口用的（起线程、立刻返回）；
- 自动化任务要的是「跑完 → 拿到结论 → 写日志」，子进程里同步跑最省心，
  超时 / 停止也能直接 kill 掉，不会把服务进程的思想状态搅乱。

用法：
  python pyserver/scripts/hot_sync_cli.py --ch narto --pages 8
输出末尾会打一行 `@@RESULT {json}`，调度器据此提炼结论。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import channels, hotsync  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="抓新热（同步版，不下片）")
    ap.add_argument("--ch", default="narto", help="渠道 id")
    ap.add_argument("--pages", type=int, default=8, help="每个分栏最多抓几页")
    ap.add_argument("--workers", type=int, default=2, help="详情页并发数")
    args = ap.parse_args(argv)

    ch_id = args.ch.strip() or "narto"
    if not channels.exists(ch_id):
        print(f"未知渠道：{ch_id}")
        return 2
    pages = max(1, min(20, args.pages))
    t0 = time.time()
    print(f"[{datetime.now().strftime('%H:%M:%S')}] 抓新热开始 · {ch_id} · 最多 {pages} 页", flush=True)

    hotsync._run(ch_id, pages, max(1, args.workers))          # 阻塞执行，内部已兜异常

    rec = hotsync.status(ch_id) if hasattr(hotsync, "status") else {}
    elapsed = round(time.time() - t0, 1)
    if rec.get("error"):
        print(f"[{datetime.now().strftime('%H:%M:%S')}] 失败：{rec['error']}", flush=True)
        print("@@RESULT " + json.dumps({"ok": False, "error": rec["error"],
                                        "count": rec.get("count") or 0}, ensure_ascii=False))
        return 1
    print(f"[{datetime.now().strftime('%H:%M:%S')}] 完成，用时 {elapsed}s · 新增 {rec.get('newly', 0)} 部"
          f" · {rec.get('note') or ''}".rstrip(), flush=True)
    print("@@RESULT " + json.dumps({
        "ok": True, "count": rec.get("count") or 0, "newly": rec.get("newly") or 0,
        "merged": rec.get("merged") or 0, "note": rec.get("note") or "",
        "digest": rec.get("digest") or "", "stat": rec.get("stat") or {},
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
