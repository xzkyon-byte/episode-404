"""账号与登录会话（本地自建，不依赖任何外部服务）。

三条设计约束：

1. **口令只存哈希**：PBKDF2-HMAC-SHA256，26 万轮 + 每人独立随机盐，
   users.json 里没有明文、也没有可逆值。忘了口令只能由管理员重置。
2. **会话是无状态的签名 cookie**：payload = b64(uid|过期时间戳|口令指纹)，
   签名 = HMAC-SHA256(secret)。服务端只验签 + 查用户状态，所以重启服务不掉线、
   也不用维护会话表；改口令后旧 cookie 自动失效（指纹对不上）。
3. **密钥在 users.json 自己的 secret 字段**：首次运行生成；它是所有会话的根，
   删了它等于让全部人重新登录一次。

首次运行会自动建一个 admin：口令取 ADMIN_PASS，未设置时随机生成一个
（只在启动日志里打印一次，不落明文、不经接口回显）；同时置 defaultPass=true，
提醒管理员登录后尽快改密，改过之后标记自动清除。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone

from . import config

COOKIE = "ep404_sess"
ITER = 260_000
PASS_MIN = 6
_LOCK = threading.RLock()
_CACHE: dict = {"mtime": -1.0, "data": {"secret": "", "users": []}}
_FAILS: dict = {}          # 登录失败计数：key -> [次数, 解锁时间]
_FAIL_WINDOW = 30          # 连错 5 次锁 30 秒

_ROLE_NAME = {"admin": "管理员", "operator": "操作员", "viewer": "只读"}
ROLES = _ROLE_NAME            # 给前端/服务端读角色清单用（顺序即显示顺序）
_RE_USER = re.compile(r"^[A-Za-z0-9_.@-]{2,32}$")


class AuthError(Exception):
    """登录 / 账号操作的业务错误，消息直接给前端看。"""


# ---------------- 落盘 ----------------

def _now() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")


def _blank() -> dict:
    return {"secret": "", "defaultPass": False, "users": []}


def _read() -> dict:
    """读 users.json；带 mtime 缓存，避免每个请求都读盘。"""
    p = config.USERS_FILE
    try:
        mt = p.stat().st_mtime
    except OSError:
        mt = 0.0
    with _LOCK:
        if _CACHE["mtime"] == mt and _CACHE["data"]:
            return _CACHE["data"]
        data = None
        if mt:
            try:
                data = json.loads(p.read_text("utf-8"))
            except Exception:
                data = None
        if not isinstance(data, dict) or not isinstance(data.get("users"), list):
            data = _blank()
        data.setdefault("secret", "")
        data.setdefault("users", [])
        data.setdefault("defaultPass", False)
        _CACHE["mtime"] = mt
        _CACHE["data"] = data
        return data


def _write(data: dict) -> bool:
    p = config.USERS_FILE
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, p)
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
        _CACHE["mtime"] = p.stat().st_mtime
        _CACHE["data"] = data
        return True
    except OSError:
        return False


# ---------------- 口令 ----------------

def _hash(pw: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(salt), ITER).hex()


def _new_user(username: str, pw: str, name: str, role: str, by: str) -> dict:
    salt = secrets.token_hex(16)
    return {
        "id": "u" + secrets.token_hex(4),
        "username": username,
        "name": name or username,
        "role": role if role in _ROLE_NAME else "viewer",
        "salt": salt,
        "hash": _hash(pw, salt),
        "iter": ITER,
        "disabled": False,
        "createdAt": _now(),
        "createdBy": by or "init",
        "lastLoginAt": "",
        "lastIp": "",
    }


def _finger(u: dict) -> str:
    """口令指纹：进 cookie，改口令后旧会话立刻失效。"""
    return str(u.get("hash") or "")[:16]


def public(u: dict) -> dict:
    return {
        "id": u.get("id"),
        "username": u.get("username"),
        "name": u.get("name") or u.get("username"),
        "role": u.get("role") if u.get("role") in _ROLE_NAME else "viewer",
        "roleName": _ROLE_NAME.get(u.get("role"), "只读"),
        "disabled": bool(u.get("disabled")),
        "createdAt": u.get("createdAt") or "",
        "lastLoginAt": u.get("lastLoginAt") or "",
        "lastIp": u.get("lastIp") or "",
    }


# ---------------- 查询 ----------------

def _find(data: dict, username: str) -> dict | None:
    q = (username or "").strip().lower()
    if not q:
        return None
    for u in data.get("users") or []:
        if str(u.get("username") or "").lower() == q:
            return u
    return None


def _by_id(data: dict, uid: str) -> dict | None:
    for u in data.get("users") or []:
        if u.get("id") == uid:
            return u
    return None


def get(uid: str) -> dict | None:
    u = _by_id(_read(), uid)
    return public(u) if u else None


def list_users() -> list:
    return [public(u) for u in (_read().get("users") or [])]


def count() -> int:
    return len(_read().get("users") or [])


def _admins(data: dict, skip_uid: str = "") -> list:
    return [u for u in (data.get("users") or [])
            if u.get("role") == "admin" and not u.get("disabled") and u.get("id") != skip_uid]


def ensure() -> dict:
    """首次运行建 admin；返回 {created, username, password} 供启动日志打印。"""
    data = _read()
    changed = False
    if not data.get("secret"):
        data["secret"] = secrets.token_hex(32)
        changed = True
    created = None
    if not data.get("users"):
        # 没有固定默认口令：ADMIN_PASS 显式给了就用它，否则首次初始化随机生成。
        from_env = bool(config.ADMIN_PASS)
        pw = config.ADMIN_PASS or secrets.token_urlsafe(12)
        u = _new_user(config.ADMIN_USER, pw, config.ADMIN_USER, "admin", "init")
        data["users"] = [u]
        data["defaultPass"] = True
        data["createdAt"] = _now()
        changed = True
        created = {"username": u["username"], "password": pw, "fromEnv": from_env}
    if changed:
        _write(data)
    return {"created": created, "users": count()}


def hint() -> dict:
    """登录页用：只告诉前端「是否还是首次初始化的状态」，绝不回显任何口令。"""
    data = _read()
    first = bool(data.get("defaultPass")) and bool(data.get("users"))
    return {
        "ok": True,
        "first": first,
        "defaultUser": config.ADMIN_USER,
        "defaultPass": "",
        "userCount": len(data.get("users") or []),
    }


# ---------------- 会话 ----------------

def issue(u: dict, days: int | None = None) -> str:
    days = config.SESSION_DAYS if days is None else days
    exp = int(time.time()) + max(1, int(days)) * 86400
    body = f"{u['id']}|{exp}|{_finger(u)}"
    raw = base64.urlsafe_b64encode(body.encode("utf-8")).decode().rstrip("=")
    sig = hmac.new(_read()["secret"].encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()
    return raw + "." + sig


def auth(token: str) -> dict | None:
    """验 cookie：签名对、没过期、账号还在且启用、口令没被改过。"""
    if not token or "." not in token:
        return None
    raw, sig = token.rsplit(".", 1)
    data = _read()
    want = hmac.new(data["secret"].encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, sig):
        return None
    try:
        body = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8")
        uid, exp, fp = body.split("|")
        if int(exp) < time.time():
            return None
    except Exception:
        return None
    u = _by_id(data, uid)
    if not u or u.get("disabled"):
        return None
    if _finger(u) != fp:
        return None
    return public(u)


def login(username: str, password: str, ip: str = "", days: int | None = None) -> dict:
    """校验账密，成功则记账并返回 {user, token}。失败抛 AuthError（含原因）。"""
    key = (username or "").strip().lower()
    now = time.time()
    f = _FAILS.get(key)
    if f and f[1] > now:
        raise AuthError(f"尝试次数太多，请 {int(f[1] - now)} 秒后再试")
    if not key or not password:
        raise AuthError("用户名和口令都要填")
    data = _read()
    u = _find(data, key)
    if not u:
        _bump(key)
        raise AuthError("用户名或口令不对")
    if u.get("disabled"):
        raise AuthError("这个账号已停用，找管理员开一下")
    ok = hmac.compare_digest(_hash(password, u.get("salt") or ""), str(u.get("hash") or ""))
    if not ok:
        _bump(key)
        raise AuthError("用户名或口令不对")
    _FAILS.pop(key, None)
    u["lastLoginAt"] = _now()
    u["lastIp"] = ip or ""
    _write(data)
    return {"user": public(u), "token": issue(u, days)}


def _bump(key: str) -> None:
    f = _FAILS.get(key) or [0, 0.0]
    f[0] += 1
    if f[0] >= 5:
        f[0] = 0
        f[1] = time.time() + _FAIL_WINDOW
    _FAILS[key] = f


# ---------------- 账号管理 ----------------

def create(username: str, password: str, name: str, role: str, by: str) -> dict:
    username = (username or "").strip()
    if not _RE_USER.match(username):
        raise AuthError("用户名只能是 2~32 位字母、数字、_ . - @")
    if len(password or "") < PASS_MIN:
        raise AuthError(f"口令至少 {PASS_MIN} 位")
    if role not in _ROLE_NAME:
        raise AuthError("角色只能是管理员 / 操作员 / 只读")
    data = _read()
    if _find(data, username):
        raise AuthError("这个用户名已经有了")
    u = _new_user(username, password, (name or "").strip(), role, by)
    data["users"].append(u)
    if not _write(data):
        raise AuthError("写 users.json 失败")
    return public(u)


def update(uid: str, fields: dict, by: str) -> dict:
    data = _read()
    u = _by_id(data, uid)
    if not u:
        raise AuthError("用户不存在")
    old_role, old_dis = u.get("role"), bool(u.get("disabled"))
    if "username" in fields:
        nm = (fields.get("username") or "").strip()
        if not _RE_USER.match(nm):
            raise AuthError("用户名只能是 2~32 位字母、数字、_ . - @")
        other = _find(data, nm)
        if other and other is not u:
            raise AuthError("这个用户名已经有了")
        u["username"] = nm
    if "name" in fields:
        u["name"] = (fields.get("name") or "").strip() or u.get("username")
    if "role" in fields:
        r = fields.get("role")
        if r not in _ROLE_NAME:
            raise AuthError("角色只能是管理员 / 操作员 / 只读")
        u["role"] = r
    if "disabled" in fields:
        u["disabled"] = bool(fields.get("disabled"))
    # 别把最后一个能用的管理员降级 / 停用 / 删掉，否则谁都进不来了
    losing = (old_role == "admin" and not old_dis) and (
        u.get("role") != "admin" or u.get("disabled"))
    if losing and not _admins(data, skip_uid=uid):
        u["role"], u["disabled"] = old_role, old_dis
        raise AuthError("这是最后一个管理员，不能停用或降级")
    pw = (fields.get("password") or "").strip()
    if pw:
        if len(pw) < PASS_MIN:
            raise AuthError(f"口令至少 {PASS_MIN} 位")
        salt = secrets.token_hex(16)
        u["salt"], u["hash"], u["iter"] = salt, _hash(pw, salt), ITER
        u["passChangedAt"] = _now()
        if u.get("role") == "admin":
            data["defaultPass"] = False
    u["updatedAt"] = _now()
    u["updatedBy"] = by or ""
    if not _write(data):
        raise AuthError("写 users.json 失败")
    return public(u)


def set_password(uid: str, new: str, by: str, old: str | None = None) -> dict:
    """改自己的口令要带旧口令；管理员重置别人不用带。"""
    data = _read()
    u = _by_id(data, uid)
    if not u:
        raise AuthError("用户不存在")
    if old is not None and not hmac.compare_digest(
            _hash(old, u.get("salt") or ""), str(u.get("hash") or "")):
        raise AuthError("当前口令不对")
    if len(new or "") < PASS_MIN:
        raise AuthError(f"口令至少 {PASS_MIN} 位")
    salt = secrets.token_hex(16)
    u["salt"], u["hash"], u["iter"] = salt, _hash(new, salt), ITER
    u["passChangedAt"] = _now()
    if u.get("role") == "admin":
        data["defaultPass"] = False
    if not _write(data):
        raise AuthError("写 users.json 失败")
    return public(u)


def remove(uid: str, by: str) -> None:
    data = _read()
    u = _by_id(data, uid)
    if not u:
        raise AuthError("用户不存在")
    if u.get("id") == by:
        raise AuthError("不能删掉自己正在用的账号")
    if u.get("role") == "admin" and not u.get("disabled") and not _admins(data, skip_uid=uid):
        raise AuthError("这是最后一个管理员，不能删")
    data["users"] = [x for x in data["users"] if x.get("id") != uid]
    if not _write(data):
        raise AuthError("写 users.json 失败")
