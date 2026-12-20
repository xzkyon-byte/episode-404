"""8787 服务看门狗 —— 由 Windows 计划任务每分钟调用一次，几秒内退出。

它只做三件事：
  1. 端口活着、HTTP 也正常  -> 什么都不做
  2. 端口没监听             -> 拉起 `pyserver/run.py`
  3. 端口在监听但连续几次 HTTP 不通（进程卡死/半死） -> 杀掉该 PID 再拉起

为什么要它：这套服务是当日常工具用的，但进程没有任何守护。
它静默退出后网页会白屏，且不会有任何提示，只能靠人发现。

用法：
    python pyserver/scripts/watchdog.py            # 检查一次，必要时拉起
    python pyserver/scripts/watchdog.py --status   # 只报告状态，不动进程
    python pyserver/scripts/watchdog.py --stop     # 停掉服务（计划任务会再拉起来）

日志：web/_watchdog.log（超过 256KB 自动截断保留后半段）
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "pyserver"))

PORT = int(os.environ.get("SHORTDRAMA_PORT") or 8787)
HOST = "127.0.0.1"
LOG = ROOT / "web" / "_watchdog.log"
SERVER_LOG = ROOT / "web" / "_server.log"
STATE = ROOT / "web" / "_watchdog_state.json"

SPAWN_COOLDOWN = 25          # 秒：刚拉起来还在 bind，别重复拉
MAX_FAIL_BEFORE_KILL = 3     # 连续几次 HTTP 不通就认定卡死
LOG_MAX = 256 * 1024


def _out_root() -> str:
    """归档根目录。config 导入失败也要能跑（计划任务用 pythonw，报错看不见）。"""
    try:
        from app import config                          # noqa: PLC0415
        return str(config.out_root())
    except Exception:                                   # noqa: BLE001
        # 兜底别再写死 D 盘：换台机器/换到服务器上这个路径根本不存在
        return str(ROOT / "downloads")


# ---------------- 基础工具 ----------------
def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        if LOG.exists() and LOG.stat().st_size > LOG_MAX:
            tail = LOG.read_bytes()[-LOG_MAX // 2:]
            LOG.write_bytes(tail)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:                                    # noqa: BLE001
        pass


def _load_state() -> dict:
    try:
        obj = json.loads(STATE.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except Exception:                                    # noqa: BLE001
        return {}


def _save_state(st: dict) -> None:
    try:
        STATE.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:                                    # noqa: BLE001
        pass


def port_open(timeout: float = 1.2) -> bool:
    try:
        with socket.create_connection((HOST, PORT), timeout=timeout):
            return True
    except OSError:
        return False


# 探活必须直连：宿主机若设了 HTTP_PROXY，urlopen 会把 127.0.0.1 也送去代理，
# 于是「进程明明活着」却被判定为挂了，然后被反复重启。这里显式关掉代理继承。
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_ok(timeout: float = 4.0) -> bool:
    try:
        with _LOCAL_OPENER.open(f"http://{HOST}:{PORT}/api/channels", timeout=timeout) as r:
            return r.status == 200
    except Exception:                                    # noqa: BLE001
        return False


def pid_on_port() -> int:
    """找出监听 8787 的 PID（Windows netstat）。"""
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True,
                             timeout=15, errors="ignore").stdout
    except Exception:                                    # noqa: BLE001
        return 0
    for ln in out.splitlines():
        if "LISTENING" not in ln or f":{PORT} " not in ln:
            continue
        parts = ln.split()
        if parts and parts[-1].isdigit():
            return int(parts[-1])
    return 0


def kill_pid(pid: int) -> None:
    if pid <= 0:
        return
    try:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                       capture_output=True, timeout=15)
        log(f"已强杀卡死进程 PID {pid}")
    except Exception as e:                               # noqa: BLE001
        log(f"强杀 PID {pid} 失败：{e}")


# ---------------- 拉起 ----------------
def _server_python() -> str:
    """拉起服务要用带控制台的 python.exe，不能用 pythonw.exe。

    看门狗自己可能是 pythonw 跑的（开机自启为了不弹黑窗），此时 sys.executable
    指向 pythonw —— 用它拉起的服务拿不到有效 stdout，日志一行都写不出来，
    出问题时完全抓瞎。这里强制换回同目录的 python.exe。
    服务进程本身用 DETACHED_PROCESS 启动，没有控制台，所以不会弹窗。
    """
    exe = sys.executable
    if os.name == "nt" and exe.lower().endswith("pythonw.exe"):
        cand = exe[:-len("pythonw.exe")] + "python.exe"
        if os.path.exists(cand):
            return cand
    return exe


def spawn() -> bool:
    """后台拉起服务。DETACHED_PROCESS 让它脱离看门狗，看门狗退出后继续跑。"""
    out_dir = _out_root()
    cmd = [_server_python(), "-u", str(ROOT / "pyserver" / "run.py"),
           "--port", str(PORT), "--out", out_dir]
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        SERVER_LOG.parent.mkdir(parents=True, exist_ok=True)
        # 追加而不是覆盖：保留上一次崩溃前的现场
        fh = SERVER_LOG.open("ab")
        fh.write(f"\n\n===== 看门狗拉起 {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n".encode("utf-8"))
        fh.flush()
        subprocess.Popen(cmd, cwd=str(ROOT), stdout=fh, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, creationflags=flags, close_fds=True)
        st = _load_state()
        st["lastSpawn"] = int(time.time())
        st["spawnCount"] = int(st.get("spawnCount") or 0) + 1
        st["failStreak"] = 0
        _save_state(st)
        # 拉起来不等于起来了：确认端口真的监听上，否则日志里要留痕
        ok = False
        for _ in range(16):                              # 最多等 8 秒
            time.sleep(0.5)
            if port_open():
                ok = True
                break
        log(f"已拉起服务：{' '.join(cmd)}  ->  {'端口已监听' if ok else '警告：8 秒内端口仍未监听'}")
        return True
    except Exception as e:                               # noqa: BLE001
        log(f"拉起失败：{type(e).__name__}: {e}")
        return False


# ---------------- 主流程 ----------------
def once(verbose: bool = False) -> int:
    st = _load_state()
    if port_open():
        if http_ok():
            if st.get("failStreak"):
                st["failStreak"] = 0
                _save_state(st)
            if verbose:
                log(f"正常：{HOST}:{PORT} 监听中，HTTP 200")
            return 0
        # 端口在监听但 HTTP 不通：可能正在启动，也可能是卡死
        streak = int(st.get("failStreak") or 0) + 1
        st["failStreak"] = streak
        _save_state(st)
        pid = pid_on_port()
        log(f"端口在监听但 HTTP 不通（第 {streak} 次），PID={pid}")
        if streak >= MAX_FAIL_BEFORE_KILL:
            kill_pid(pid)
            st["failStreak"] = 0
            _save_state(st)
            time.sleep(1.0)
            spawn()
        return 0

    # 端口空着：确认不是刚拉起还在 bind
    last = int(st.get("lastSpawn") or 0)
    if last and (time.time() - last) < SPAWN_COOLDOWN:
        if verbose:
            log(f"端口未监听，但 {int(time.time() - last)} 秒前刚拉起过，等待中")
        return 0

    log(f"端口 {PORT} 未监听，准备拉起服务")
    spawn()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="8787 服务看门狗")
    ap.add_argument("--status", action="store_true", help="只报告状态，不动进程")
    ap.add_argument("--stop", action="store_true", help="停掉服务")
    ap.add_argument("--daemon", action="store_true",
                    help="常驻模式：每 60 秒检查一次（开机自启用这个）")
    ap.add_argument("--interval", type=int, default=60, help="常驻模式的检查间隔（秒）")
    ap.add_argument("--verbose", action="store_true", help="即使正常也写一行日志")
    args = ap.parse_args(argv)

    if args.status:
        up, ok, pid = port_open(), http_ok(), pid_on_port()
        st = _load_state()
        print(f"端口监听: {'是' if up else '否'}")
        print(f"HTTP 正常: {'是' if ok else '否'}")
        print(f"PID: {pid or '-'}")
        print(f"累计拉起次数: {st.get('spawnCount') or 0}")
        last = int(st.get("lastSpawn") or 0)
        print(f"上次拉起: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(last)) if last else '-'}")
        return 0

    if args.stop:
        pid = pid_on_port()
        if pid:
            kill_pid(pid)
        else:
            print("没有在跑的服务")
        return 0

    if args.daemon:
        # 常驻：开机自启挂在 HKCU\...\Run 上（不需要管理员权限）。
        # 挂掉也不会有人管，所以循环里任何异常都必须吞掉继续跑。
        log(f"看门狗常驻启动，间隔 {args.interval} 秒")
        while True:
            try:
                once(verbose=False)
            except Exception as e:                       # noqa: BLE001
                log(f"检查出错（已忽略继续）：{type(e).__name__}: {e}")
            time.sleep(max(15, args.interval))

    return once(verbose=args.verbose)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException:                               # noqa: BLE001
        # 计划任务用 pythonw.exe 跑，没有控制台，异常会彻底静默 —— 至少落一行盘
        import traceback
        try:
            LOG.parent.mkdir(parents=True, exist_ok=True)
            with LOG.open("a", encoding="utf-8") as f:
                f.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] 看门狗自身异常：\n")
                f.write(traceback.format_exc())
        except Exception:                               # noqa: BLE001
            pass
        raise SystemExit(1)
