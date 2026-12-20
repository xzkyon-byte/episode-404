# -*- coding: utf-8 -*-
"""EPISODE 404 后台守护：脱离工具会话常驻，服务挂了自动重启。

用法：
    python _daemon.py            # 后台模式（自身脱离，立即返回）
    python _daemon.py --run      # 前台跑守护循环（调试用）
    python _daemon.py --stop     # 停掉守护和服务
    python _daemon.py --status   # 看状态
"""
import ctypes
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
WEB.mkdir(parents=True, exist_ok=True)
PIDF = WEB / "_daemon.pid"
LOG = WEB / "_daemon.log"
PORT = int(os.environ.get("PORT", "8787"))

PY = Path(sys.executable)
PYW = PY.with_name("pythonw.exe")
if not PYW.exists():
    PYW = PY

PROXY = 0x00000008          # DETACHED_PROCESS
NEW_GROUP = 0x00000200      # CREATE_NEW_PROCESS_GROUP
BREAKAWAY = 0x01000000      # CREATE_BREAKAWAY_FROM_JOB
K32 = ctypes.windll.kernel32 if os.name == "nt" else None


def log(msg):
    try:
        with open(LOG, "a", encoding="utf-8", errors="replace") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def listening(port=None):
    p = PORT if port is None else port
    try:
        with socket.socket() as s:
            s.settimeout(0.5)
            return s.connect_ex(("127.0.0.1", p)) == 0
    except Exception:
        return False


STILL_ACTIVE = 259


def alive(pid):
    """必须问 exit code：已退出但句柄仍在的进程不能算活，PID 复用也不能算。"""
    if not pid or not K32:
        return False
    h = K32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = ctypes.c_ulong(0)
        if not K32.GetExitCodeProcess(h, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        K32.CloseHandle(h)


# ---- 单实例锁：同一端口只允许一个守护循环，防止重复守护互相踩 ----
_MUTEX = [None]


def single_instance(name):
    if not K32:
        return True
    try:
        K32.CreateMutexW.restype = ctypes.c_void_p
        h = K32.CreateMutexW(None, False, ctypes.c_wchar_p(name))
    except Exception:
        return True
    if not h:
        return True
    if K32.GetLastError() == 183:          # ERROR_ALREADY_EXISTS
        return False
    _MUTEX[0] = h                          # 句柄要保住，否则 GC 会把它关掉
    return True


def read_pid():
    try:
        return int(PIDF.read_text(encoding="utf-8").strip())
    except Exception:
        return 0


def spawn(args, stdout, stderr):
    """尽力让子进程脱离当前 job object。"""
    for flags in (PROXY | NEW_GROUP | BREAKAWAY, PROXY | NEW_GROUP):
        try:
            return subprocess.Popen(
                args, cwd=str(ROOT),
                stdin=subprocess.DEVNULL,
                stdout=stdout, stderr=stderr,
                creationflags=flags, close_fds=True,
            )
        except OSError as e:
            if flags & BREAKAWAY:
                continue
            raise e


def start_service():
    out = open(WEB / "_server.out.log", "ab")
    err = open(WEB / "_server.err.log", "ab")
    try:
        p = spawn([str(PYW), "-u", str(ROOT / "pyserver" / "run.py"), "--port", str(PORT)], out, err)
        log("拉起服务 PID=%s" % p.pid)
        return p
    finally:
        # 句柄交给子进程，父端关掉自己的引用
        out.close()
        err.close()


def start_self_background():
    """把守护循环本身放到脱离会话的后台进程里。"""
    out = open(WEB / "_daemon.out.log", "ab")
    err = open(WEB / "_daemon.err.log", "ab")
    try:
        p = spawn([str(PYW), "-u", str(Path(__file__).resolve()), "--run"], out, err)
        log("守护已后台启动 PID=%s" % p.pid)
        return p
    finally:
        out.close()
        err.close()


def loop():
    log("守护循环开始（端口 %d，间隔 5s）" % PORT)
    fail = 0
    while True:
        if not listening():
            start_service()
            ok = False
            for _ in range(30):
                time.sleep(1)
                if listening():
                    ok = True
                    break
            if ok:
                log("服务已应答")
                fail = 0
            else:
                fail += 1
                log("启动 30 秒后仍无应答（连续 %d 次）" % fail)
                if fail >= 5:
                    log("连续失败，等 60 秒再说")
                    time.sleep(60)
                    fail = 0
        time.sleep(5)


def stop_all():
    pid = read_pid()
    if pid and alive(pid):
        if K32.TerminateProcess(K32.OpenProcess(0x0001, False, pid), 0):
            log("已停止守护 PID=%s" % pid)
    # 顺手清掉占端口的 python
    subprocess.run(
        'for /f "tokens=5" %P in (\'netstat -ano ^| findstr ":8787 " ^| findstr LISTENING\') do taskkill /F /PID %P',
        shell=True, cwd=str(ROOT),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        PIDF.unlink()
    except Exception:
        pass


def main():
    argv = sys.argv[1:]
    if "--run" in argv:
        if not single_instance("shortdrama_daemon_%d" % PORT):
            print("daemon already running on port %d" % PORT)
            return
        PIDF.write_text(str(os.getpid()), encoding="utf-8")
        try:
            loop()
        finally:
            try:
                if read_pid() == os.getpid():
                    PIDF.unlink()
            except Exception:
                pass
        return

    if "--stop" in argv:
        stop_all()
        print("stopped")
        return

    if "--status" in argv:
        pid = read_pid()
        print("daemon pid:", pid, "alive:", alive(pid))
        print("8787 listening:", listening())
        return

    pid = read_pid()
    if pid and alive(pid):
        print("daemon already running pid=%s" % pid)
    else:
        p = start_self_background()
        print("daemon started pid=%s" % p.pid)

    # 等端口起来
    for _ in range(30):
        if listening():
            print("8787 listening: http://127.0.0.1:%d/" % PORT)
            return
        time.sleep(1)
    print("WARN: 8787 still not listening, check web/_server.out.log")


if __name__ == "__main__":
    main()
