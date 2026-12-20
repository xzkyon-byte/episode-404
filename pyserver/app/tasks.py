"""自动化任务：服务进程自带的定时器（不依赖 WorkBuddy / 系统 cron）。

为什么放在服务里而不是外部调度：
- 需求是「脱离 WorkBuddy，独立在服务器上跑」；而这个服务本来就常驻在那台机器上，
  开机自启后自己按点执行，跟谁开着浏览器没关系；
- 采集脚本要用 app 里的渠道 / 目录逻辑，独立进程还得再拼一遍运行环境。

数据落盘（都在 DATA_DIR 下）：
  automations.json                      任务定义 + 上次结论（enabled / schedule / last*）
  automation_logs/<task_id>/<run>.log   单次执行的完整输出，**边跑边追加**，前端可实时看
  automation_logs/<task_id>/runs.json   该任务的运行索引（最多 40 条，新的在前）

原则：内置任务只采不发。这里没有任何 /api/download、/api/lib-download 的调用路径，
采集类任务跑完只写台账 / 日报，下载归档仍然由人在网页上手动点。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from . import config

STORE = config.DATA_DIR / "automations.json"
LOG_ROOT = config.DATA_DIR / "automation_logs"
RUNS_KEEP = 40
LOG_MAX_BYTES = 6 * 1024 * 1024      # 单次日志上限，超了就截断（防止刷盘）
DAILY_GRACE_H = 12                   # 错过当天计划点：12 小时内补跑，超过就等明天
TICK = 15                            # 调度器轮询间隔（秒）

ND_SCRIPT = config.PKG_ROOT / "scripts" / "narto_daily.py"
HS_SCRIPT = config.PKG_ROOT / "scripts" / "hot_sync_cli.py"

KINDS: dict[str, dict] = {
    "narto_daily": {
        "label": "Narto 每日采集",
        "desc": "抓 Hot 🔥 / New 两个分栏，按「首次看到」记收录日期，只采不下片",
    },
    "hotsync": {
        "label": "抓新热",
        "desc": "按渠道抓热门 / 新上架；narto 走 Hot/New 分栏（同样不下片）",
    },
    "cmd": {
        "label": "自定义命令",
        "desc": "在项目根目录执行一条命令（高级，日志同样会落到这里）",
    },
}

_live: dict = {}                     # 当前跑着的：{taskId, runId, proc, started, logPath}
# 必须可重入：_load() 里会顺手 _seed() → _save() → 又回头 _load()。
# 用普通 Lock 会在这个环形调用上自锁（2026-12-10 踩过，整个进程卡死两分多钟）。
_guard = threading.RLock()
_store: dict | None = None
_tick_lock = threading.Lock()        # 同一时刻只跑一个任务（站点对并发请求回 429）


# ---------------- 存取 ----------------
def _now_ms() -> int:
    return int(time.time() * 1000)


def _load() -> dict:
    global _store
    with _guard:
        if _store is not None:
            return _store
        obj = None
        try:
            obj = json.loads(STORE.read_text(encoding="utf-8"))
        except Exception:                            # noqa: BLE001
            obj = None
        if not isinstance(obj, dict) or not isinstance(obj.get("items"), dict):
            obj = {"items": {}}
        _store = obj
        # 进程重启后，上次没跑完的 run 不能永远显示「运行中」
        for t in _store["items"].values():
            for r in t.get("runs") or []:
                if r.get("status") == "running":
                    r["status"] = "stopped"
                    r["note"] = (r.get("note") or "") + "（服务重启，本轮中断）"
            if t.get("lastStatus") == "running":
                t["lastStatus"] = "stopped"
    # 种子任务要落盘，放到锁外（见 _guard 上方关于环形调用的注释）
    _seed(_store)
    return _store


def _save() -> None:
    st = _load()
    st["updatedAt"] = _now_ms()
    try:
        STORE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STORE.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, STORE)
    except Exception as e:                           # noqa: BLE001
        print(f"[auto] 保存任务失败: {e}", flush=True)


def _seed(st: dict) -> None:
    """首次启动放一个「Narto 每日采集」，和原来手敲 / WorkBuddy 那条对齐。

    只做一次（items 为空才种），之后完全听用户在网页上的增删改。
    """
    if st["items"]:
        return
    tid = "narto-daily"
    now = _now_ms()
    st["items"][tid] = {
        "id": tid, "name": "Narto 每日采集", "kind": "narto_daily",
        "pages": 8, "workers": 2, "ch": "narto", "cmd": "",
        "schedule": {"mode": "daily", "at": "11:45", "minutes": 360},
        "enabled": True, "createdAt": now, "lastRun": 0, "lastStatus": "",
        "runs": [],
    }
    _save()


# ---------------- 时间 / 计划 ----------------
def _parse_hm(s: str) -> tuple[int, int]:
    m = re.match(r"^(\d{1,2}):(\d{2})$", str(s or "").strip())
    if not m:
        return 9, 0
    h, mi = int(m.group(1)), int(m.group(2))
    return (h, mi) if 0 <= h < 24 and 0 <= mi < 60 else (9, 0)


def _daily_target(sch: dict, now: datetime) -> datetime:
    h, mi = _parse_hm(sch.get("at"))
    return now.replace(hour=h, minute=mi, second=0, microsecond=0)


def _fmt_when(ms: int) -> str:
    """毫秒时间戳 → 人话：今天 / 明天 / 昨天 / 月-日，带时分。"""
    if not ms:
        return "—"
    dt = datetime.fromtimestamp(ms / 1000)
    d = (dt.date() - datetime.now().date()).days
    hm = dt.strftime("%H:%M")
    if d == 0:
        return f"今天 {hm}"
    if d == 1:
        return f"明天 {hm}"
    if d == -1:
        return f"昨天 {hm}"
    return dt.strftime("%m-%d %H:%M")


def schedule_text(sch: dict) -> str:
    mode = str((sch or {}).get("mode") or "manual")
    if mode == "daily":
        h, mi = _parse_hm(sch.get("at"))
        return f"每天 {h:02d}:{mi:02d}"
    if mode == "every":
        mins = max(5, int(sch.get("minutes") or 360))
        return f"每 {mins} 分钟" if mins < 60 else (
            f"每 {mins // 60} 小时" + (f" {mins % 60} 分" if mins % 60 else ""))
    return "仅手动"


def next_run_at(t: dict, now: datetime | None = None) -> float:
    """下次自动执行的时间戳（秒）；手动任务或已停用返回 0。"""
    if not t.get("enabled"):
        return 0.0
    now = now or datetime.now()
    sch = t.get("schedule") or {}
    mode = str(sch.get("mode") or "manual")
    if mode == "manual":
        return 0.0
    if mode == "every":
        mins = max(5, int(sch.get("minutes") or 360)) * 60
        base = max(int(t.get("lastRun") or 0) / 1000, int(t.get("createdAt") or 0) / 1000)
        return base + mins if base else now.timestamp()
    target = _daily_target(sch, now)
    last = int(t.get("lastRun") or 0) / 1000
    if last >= target.timestamp():
        target += timedelta(days=1)
    if target <= now:
        # 已经过了今天的点：还在宽限里就是「马上跑」，否则顺延到明天
        return now.timestamp() if _due(t, now) else (target + timedelta(days=1)).timestamp()
    return target.timestamp()


def _due(t: dict, now: datetime) -> bool:
    if not t.get("enabled"):
        return False
    sch = t.get("schedule") or {}
    mode = str(sch.get("mode") or "manual")
    if mode == "manual":
        return False
    created = int(t.get("createdAt") or 0) / 1000
    last = int(t.get("lastRun") or 0) / 1000
    if mode == "every":
        mins = max(5, int(sch.get("minutes") or 360)) * 60
        base = max(last, created)
        return (now.timestamp() - base) >= mins
    target = _daily_target(sch, now)
    if now < target:
        return False
    if last >= target.timestamp():
        return False
    # 今天计划点之后才创建的任务不补跑（否则刚建就立刻跑一次，很突兀）
    if created >= target.timestamp():
        return False
    # 关机错过了半天：超过宽限就等明天，不在深夜一次性补跑
    if now - target > timedelta(hours=DAILY_GRACE_H):
        return False
    return True


# ---------------- 任务定义 ----------------
def _norm(payload: dict, old: dict | None = None) -> dict:
    """把前端参数收成合法任务；非法直接抛 ValueError（前端会把 msg 弹出来）。"""
    src = {**(old or {}), **{k: v for k, v in payload.items() if v not in (None, "")}}
    kind = str(src.get("kind") or "narto_daily")
    if kind not in KINDS:
        raise ValueError("未知任务类型：" + kind)

    name = str(src.get("name") or "").strip()[:40]
    if not name:
        name = KINDS[kind]["label"]

    def _int(src2: dict, key: str, lo: int, hi: int, default: int) -> int:
        try:
            v = int(src2.get(key))
        except (TypeError, ValueError):
            return default
        return max(lo, min(hi, v))

    out = {
        "name": name, "kind": kind,
        "pages": _int(src, "pages", 1, 20, 8),
        "workers": _int(src, "workers", 1, 8, 2),
        "ch": str(src.get("ch") or "narto").strip() or "narto",
        "cmd": str(src.get("cmd") or "").strip()[:500],
    }
    if kind == "cmd" and not out["cmd"]:
        raise ValueError("自定义命令不能为空")

    sch = dict(src.get("schedule") or {})
    mode = str(sch.get("mode") or "daily")
    if mode not in ("daily", "every", "manual"):
        mode = "daily"
    out["schedule"] = {"mode": mode,
                       "at": str(sch.get("at") or "09:00")[:5],
                       "minutes": _int(sch, "minutes", 5, 10080, 360)}
    if mode == "daily":
        h, mi = _parse_hm(out["schedule"]["at"])
        out["schedule"]["at"] = f"{h:02d}:{mi:02d}"

    out["enabled"] = bool(src.get("enabled", True))
    out["id"] = str(src.get("id") or "").strip() or ("t_" + uuid.uuid4().hex[:8])
    out["createdAt"] = int((old or {}).get("createdAt") or _now_ms())
    out["lastRun"] = int((old or {}).get("lastRun") or 0)
    out["lastStatus"] = str((old or {}).get("lastStatus") or "")
    out["runs"] = list((old or {}).get("runs") or [])[:RUNS_KEEP]
    return out


def save(payload: dict) -> dict:
    st = _load()
    old = st["items"].get(str(payload.get("id") or ""))
    t = _norm(payload, old)
    with _guard:
        st["items"][t["id"]] = t
    _save()
    return public(t)


def delete(tid: str) -> bool:
    st = _load()
    with _guard:
        if tid not in st["items"]:
            return False
        was_running = _live.get("taskId") == tid
        proc = _live.get("proc")
        del st["items"][tid]
    if was_running:                                  # 删任务时若正在跑，先掐掉子进程
        try:
            if proc is not None:
                proc.kill()
        except Exception:                            # noqa: BLE001
            pass
    _save()
    # 连带清掉这个任务的日志目录，否则会留下永远读不到的孤儿文件夹
    try:
        d = LOG_ROOT / tid
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)
    except Exception:                                # noqa: BLE001
        pass
    return True


def get(tid: str) -> dict | None:
    return _load()["items"].get(tid)


# ---------------- 对外视图 ----------------
def public(t: dict) -> dict:
    now = datetime.now()
    with _guard:
        running = _live.get("taskId") == t["id"]
        live_run = _live.get("runId") if running else ""
    nxt = next_run_at(t, now)
    due_now = _due(t, now)
    if not t.get("enabled"):
        next_text = "已停用"
    elif due_now:
        next_text = "等待执行"
    elif nxt:
        next_text = _fmt_when(int(nxt * 1000))
    else:
        next_text = "仅手动"
    last = (t.get("runs") or [{}])[0] if t.get("runs") else {}
    return {
        "id": t["id"], "name": t["name"], "kind": t["kind"],
        "kindLabel": KINDS.get(t["kind"], {}).get("label", t["kind"]),
        "kindDesc": KINDS.get(t["kind"], {}).get("desc", ""),
        "pages": t.get("pages"), "workers": t.get("workers"),
        "ch": t.get("ch"), "cmd": t.get("cmd"),
        "schedule": t.get("schedule"), "scheduleText": schedule_text(t.get("schedule") or {}),
        "enabled": bool(t.get("enabled")),
        "nextRun": int(nxt * 1000) if nxt else 0,
        "nextText": next_text,
        "lastRun": int(t.get("lastRun") or 0),
        "lastText": _fmt_when(int(t.get("lastRun") or 0)),
        "lastStatus": ("running" if running else (t.get("lastStatus") or "")),
        "lastMsg": str(last.get("summary") or ""),
        "lastRunId": str(last.get("id") or ""),
        "runCount": len(t.get("runs") or []),
        "running": running, "liveRunId": live_run,
    }


def public_list() -> list[dict]:
    st = _load()
    items = [public(t) for t in st["items"].values()]
    items.sort(key=lambda x: (not x["enabled"], x["kind"], x["name"].lower()))
    return items


def running() -> dict:
    with _guard:
        if not _live:
            return {}
        return {"taskId": _live.get("taskId"), "runId": _live.get("runId"),
                "started": _live.get("started"), "name": _live.get("name")}


def status() -> dict:
    st = _load()
    return {"ok": True, "items": public_list(), "running": running(),
            "kinds": [{"id": k, **v} for k, v in KINDS.items()],
            "store": str(STORE), "logRoot": str(LOG_ROOT),
            "scheduler": _sched_state()}


_sched = {"started": 0.0, "ticks": 0, "lastTick": 0.0, "lastMsg": ""}


def _sched_state() -> dict:
    return {"alive": bool(_sched["started"]) and (time.time() - _sched["lastTick"] < max(60, TICK * 4)),
            "ticks": _sched["ticks"], "lastTick": int(_sched["lastTick"] * 1000)}


# ---------------- 执行 ----------------
def _logs_dir(tid: str) -> Path:
    d = LOG_ROOT / tid
    d.mkdir(parents=True, exist_ok=True)
    return d


def _persist_runs(t: dict) -> None:
    try:
        d = _logs_dir(t["id"])
        tmp = d / "runs.json.tmp"
        tmp.write_text(json.dumps(t.get("runs") or [], ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, d / "runs.json")
    except Exception:                                # noqa: BLE001
        pass


def _argv(t: dict) -> list[str] | str:
    py = sys.executable or "python"
    if t["kind"] == "narto_daily":
        return [py, "-u", str(ND_SCRIPT), "--pages", str(t.get("pages") or 8),
                "--workers", str(t.get("workers") or 2), "--json"]
    if t["kind"] == "hotsync":
        return [py, "-u", str(HS_SCRIPT), "--ch", str(t.get("ch") or "narto"),
                "--pages", str(t.get("pages") or 8)]
    return t["cmd"]


def _env() -> dict:
    e = dict(os.environ)
    e["PYTHONIOENCODING"] = "utf-8"
    e["PYTHONUTF8"] = "1"
    e.setdefault("PYTHONUNBUFFERED", "1")
    return e


_SUMMARY_KEYS = ("newly", "tracked", "collected", "today_total", "merged", "digest",
                 "stat", "ok", "count")


def _parse_result(lines: list[str]) -> dict:
    """从输出里捞结构化结果：narto_daily 直接打整段 JSON，hotsync CLI 打 @@RESULT 前缀。"""
    for line in reversed(lines[-400:]):
        raw = line.strip()
        if raw.startswith("@@RESULT "):
            raw = raw[len("@@RESULT "):]
        if not raw.startswith("{"):
            continue
        try:
            obj = json.loads(raw)
        except Exception:                            # noqa: BLE001
            continue
        if isinstance(obj, dict) and any(k in obj for k in _SUMMARY_KEYS):
            return obj
    return {}


def _summary_of(t: dict, res: dict, exit_code: int) -> str:
    if t["kind"] == "narto_daily" and res:
        stat = res.get("stat") or {}
        hot = (stat.get("hot") or {})
        new = (stat.get("new") or {})
        parts = [f"Hot {hot.get('items', 0)} 部/{hot.get('pages', 0)} 页",
                 f"New {new.get('items', 0)} 部/{new.get('pages', 0)} 页",
                 f"台账累计 {res.get('tracked', 0)} 部"]
        n = int(res.get("newly") or 0)
        parts.append(f"本次新发现 {n} 部" if n else "本次无新剧")
        parts.append(f"今日收录 {res.get('today_total', 0)} 部")
        return " · ".join(parts)
    if t["kind"] == "hotsync" and res:
        return str(res.get("note") or (f"新增 {res.get('newly', 0)} 部"))
    if exit_code != 0:
        return f"命令退出码 {exit_code}"
    return "执行完成"


def _run_blocking(t: dict, run_id: str, logp: Path, run: dict) -> None:
    """同步跑一次（调用方已持有 _tick_lock，且在独立线程里）。"""
    argv = _argv(t)
    shell = isinstance(argv, str)
    logf = open(logp, "w", encoding="utf-8", errors="replace")
    proc = None
    lines: list[str] = []
    t0 = time.time()
    total = 0

    def say(s: str, keep: bool = True) -> None:
        nonlocal total
        if total < LOG_MAX_BYTES:
            logf.write(s + "\n")
            logf.flush()
            total += len(s) + 1
        if keep and len(lines) < 4000:
            lines.append(s)

    def absorb(raw: str) -> bool:
        """结果 JSON 不要原样塞进日志（一行几 KB，人没法看），换成一句人话。"""
        body = raw[len("@@RESULT "):] if raw.startswith("@@RESULT ") else raw
        if not body.startswith("{"):
            return False
        try:
            obj = json.loads(body)
        except Exception:                            # noqa: BLE001
            return False
        if not isinstance(obj, dict) or not any(k in obj for k in _SUMMARY_KEYS):
            return False
        if len(lines) < 4000:
            lines.append(raw)                        # 留着给 _parse_result 用
        # 原样塞进日志是几 KB 的一整行，人看不了；折叠成一句，数字统一放到下面「结果」里
        say(f"· 脚本返回 {len(body)} 字符的 JSON，摘要见下方「结果」", keep=False)
        return True

    say(f"==== {t['name']} ====")
    say(f"任务: {t['id']} · 类型: {KINDS.get(t['kind'], {}).get('label', t['kind'])}")
    say(f"开始: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    if t["kind"] == "narto_daily":
        say(f"参数: --pages {t.get('pages')} --workers {t.get('workers')}")
    elif t["kind"] == "hotsync":
        say(f"参数: --ch {t.get('ch')} --pages {t.get('pages')}")
    else:
        say(f"命令: {t.get('cmd')}")
    say("--- 输出 ---")

    try:
        proc = subprocess.Popen(
            argv, cwd=str(config.PROJECT_ROOT), env=_env(), shell=shell,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1)
    except Exception as e:                           # noqa: BLE001
        say(f"[启动失败] {type(e).__name__}: {e}")
        run.update({"status": "err", "exit": -1, "summary": f"启动失败：{e}"[:160]})
        logf.close()
        return

    with _guard:
        _live["proc"] = proc
    deadline = time.time() + 45 * 60
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            s = line.rstrip("\r\n")
            if not absorb(s):
                say(s)
            if time.time() > deadline:
                say("[超时] 45 分钟未结束，强制终止")
                proc.kill()
                break
        rc = proc.wait(timeout=30)
    except Exception as e:                           # noqa: BLE001
        say(f"[异常] {type(e).__name__}: {e}")
        try:
            rc = proc.poll() if proc else -1
        except Exception:                            # noqa: BLE001
            rc = -1

    stopped = bool(run.get("_stop"))
    res = _parse_result(lines)
    elapsed = round(time.time() - t0, 1)
    summary = ("已手动停止" if stopped else _summary_of(t, res, rc if rc is not None else -1))

    say("--- 结果 ---")
    say(f"退出码: {rc} · 用时 {elapsed}s")
    say(f"结论: {summary}")
    for k in ("digest",):
        if res.get(k):
            say(f"日报: {res[k]}")
    if t["kind"] == "narto_daily" and res:
        stat = res.get("stat") or {}
        if stat.get("hot") or stat.get("new"):
            say("分栏: " + " / ".join(
                f"{n} {v.get('items', 0)} 部·{v.get('pages', 0)} 页"
                for n, v in (("Hot", stat.get("hot") or {}), ("New", stat.get("new") or {}))))
    logf.close()

    run.update({
        "end": _now_ms(), "status": "stopped" if stopped else ("ok" if rc == 0 else "err"),
        "exit": int(rc if rc is not None else -1), "elapsed": elapsed, "summary": summary,
    })
    for k in ("newly", "tracked", "collected", "today_total", "digest"):
        if k in res:
            run[k] = res[k]
    items = res.get("items") or []
    if isinstance(items, list) and items:
        run["newItems"] = [{"title": str(x.get("title") or ""),
                            "first": str(x.get("first") or ""),
                            "epCount": int(x.get("epCount") or 0),
                            "lists": x.get("lists") or {}} for x in items[:40] if isinstance(x, dict)]
    run.pop("_stop", None)
    print(f"[auto] {t['name']} · {run['status']} · {summary}", flush=True)


def _run_task(tid: str, manual: bool = False) -> dict:
    t = get(tid)
    if not t:
        return {"started": False, "msg": "找不到这个任务"}
    with _guard:
        if _live:
            return {"started": False, "running": True,
                    "msg": f"已有任务在跑（{_live.get('name')}），等它跑完"}
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    logp = _logs_dir(tid) / f"{run_id}.log"
    run = {"id": run_id, "start": _now_ms(), "status": "running", "manual": bool(manual),
           "exit": None, "elapsed": None, "summary": "", "log": str(logp.name)}
    with _guard:
        _live.clear()
        _live.update({"taskId": tid, "runId": run_id, "proc": None,
                      "started": run["start"], "name": t["name"]})
    t["runs"] = ([run] + list(t.get("runs") or []))[:RUNS_KEEP]
    t["lastRun"] = run["start"]
    t["lastStatus"] = "running"
    _save()
    _persist_runs(t)
    logp.write_text("", encoding="utf-8")
    return {"started": True, "runId": run_id, "task": public(t), "_t": t, "_run": run}


def _worker(t: dict, run: dict) -> None:
    try:
        with _tick_lock:
            _run_blocking(t, run["id"], _logs_dir(t["id"]) / str(run["log"]), run)
    except Exception as e:                           # noqa: BLE001
        run.update({"status": "err", "elapsed": 0, "exit": -1,
                    "summary": f"运行异常：{type(e).__name__}: {e}"[:160]})
        try:
            with open(_logs_dir(t["id"]) / str(run["log"]), "a", encoding="utf-8") as f:
                f.write(f"\n[异常] {type(e).__name__}: {e}\n")
        except Exception:                            # noqa: BLE001
            pass
    finally:
        t["lastStatus"] = str(run.get("status") or "err")
        with _guard:
            _live.clear()
        _save()
        _persist_runs(t)


def run_now(tid: str) -> dict:
    r = _run_task(tid, manual=True)
    if not r.get("started"):
        return r
    threading.Thread(target=_worker, args=(r["_t"], r["_run"]),
                     daemon=True, name=f"auto-{tid}").start()
    return {"started": True, "runId": r["runId"], "task": public(r["_t"])}


def stop() -> dict:
    with _guard:
        if not _live:
            return {"ok": True, "msg": "当前没有在跑的任务"}
        tid = _live.get("taskId")
        proc = _live.get("proc")
        run_id = _live.get("runId")
        t = (_load()["items"].get(tid) or {})
        run = next((x for x in (t.get("runs") or []) if x.get("id") == run_id), None)
        if run:
            run["_stop"] = True
    if proc is None:
        return {"ok": False, "msg": "任务还在启动中，稍等一下再停"}
    try:
        proc.kill()
    except Exception as e:                           # noqa: BLE001
        return {"ok": False, "msg": f"停止失败：{e}"}
    return {"ok": True, "msg": "已发送停止信号"}


# ---------------- 日志读取 ----------------
def runs_of(tid: str) -> list[dict]:
    t = get(tid)
    return [dict(r) for r in (t.get("runs") or [])] if t else []


def read_log(tid: str, run_id: str = "", tail: int = 0) -> dict:
    """不给 run_id 就读最近一次。tail>0 只取末尾 N 行（运行中轮询用）。"""
    t = get(tid)
    if not t:
        return {"ok": False, "msg": "找不到这个任务"}
    runs = t.get("runs") or []
    if not runs:
        return {"ok": True, "run": {}, "text": "（还没有跑过）", "runs": []}
    run = next((r for r in runs if r.get("id") == run_id), None) if run_id else runs[0]
    if not run:
        run = runs[0]
    p = _logs_dir(tid) / str(run.get("log") or "")
    text = ""
    try:
        if p.exists():
            size = p.stat().st_size
            with open(p, "rb") as f:
                if size > 512 * 1024:
                    f.seek(size - 512 * 1024)
                    text = f.read().decode("utf-8", "replace")
                    text = "…（日志过长，只显示最后 512KB）\n" + text
                else:
                    text = f.read().decode("utf-8", "replace")
    except Exception as e:                           # noqa: BLE001
        text = f"（读日志失败：{e}）"
    if tail and text:
        parts = text.rstrip("\n").split("\n")
        text = "\n".join(parts[-max(1, tail):])
    return {"ok": True, "run": dict(run), "text": text or "（空）",
            "runs": [{"id": r.get("id"), "status": r.get("status"), "start": r.get("start"),
                      "summary": r.get("summary")} for r in runs[:20]],
            "task": public(t)}


# ---------------- 调度器 ----------------
def _tick() -> None:
    now = datetime.now()
    st = _load()
    due = [t for t in st["items"].values() if _due(t, now)]
    if not due:
        return
    t = sorted(due, key=lambda x: int(x.get("lastRun") or 0))[0]
    r = _run_task(t["id"])
    if r.get("started"):
        print(f"[auto] 定时触发「{t['name']}」（{schedule_text(t.get('schedule') or {})}）", flush=True)
        threading.Thread(target=_worker, args=(r["_t"], r["_run"]),
                         daemon=True, name=f"auto-{t['id']}").start()


def _loop() -> None:
    _sched["started"] = time.time()
    _sched["lastTick"] = time.time()
    while True:
        try:
            _tick()
            _sched["ticks"] += 1
            _sched["lastMsg"] = ""
        except Exception as e:                       # noqa: BLE001
            _sched["lastMsg"] = f"{type(e).__name__}: {e}"
            print(f"[auto] 调度出错: {_sched['lastMsg']}", flush=True)
        _sched["lastTick"] = time.time()
        time.sleep(TICK)


def start_scheduler() -> threading.Thread:
    _load()
    th = threading.Thread(target=_loop, daemon=True, name="auto-scheduler")
    th.start()
    return th
