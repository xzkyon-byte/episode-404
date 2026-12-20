"""配置：全部走环境变量，缺省值沿用本地跑的习惯。

本地跑：什么都不设，直接 `python run.py`，行为与 PowerShell 版一致。
服务器跑：设 DRAMLYX_OUT / DRAMLYX_DATA / HOST / PORT / API_TOKEN 即可。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG_ROOT = HERE.parent                       # pyserver/
PROJECT_ROOT = PKG_ROOT.parent               # episode-404/

def _env(name: str, default: str = "") -> str:
    v = os.environ.get(name)
    return default if v is None or v == "" else v

# ---- 数据目录：auth.json / library.json / downloads.json / settings.json 都在这里 ----
# 默认指向老的 web 目录，这样已有的 32 部剧、令牌、设置可以**直接继承**，前端完全不用改
DATA_DIR = Path(_env("DRAMLYX_DATA", str(PROJECT_ROOT / "web"))).expanduser().resolve()
LIB_FILE = DATA_DIR / "library.json"
LIB_BAK = DATA_DIR / "library.bak.json"
HISTORY_FILE = DATA_DIR / "downloads.json"
AUTH_FILE = DATA_DIR / "auth.json"
SETTINGS_FILE = DATA_DIR / "settings.json"
LIMIT_FILE = DATA_DIR / "limit.json"

# ---- 静态页：默认用老前端的 index.html（接口契约一模一样）----
# 服务器上 DATA_DIR 是干净的可写数据盘，里面不会有 index.html；此时回退到
# 「代码自带的 web/index.html」。否则新装的环境首页直接 500（找不到 index.html）。
_WEB_INDEX = PROJECT_ROOT / "web" / "index.html"
_idx_env = _env("DRAMLYX_INDEX", "")
if _idx_env:
    INDEX_HTML = Path(_idx_env).expanduser().resolve()
else:
    _cand = DATA_DIR / "index.html"
    if not _cand.exists() and _WEB_INDEX.exists():
        _cand = _WEB_INDEX
    INDEX_HTML = _cand

# ---- 归档根目录 ----
# 默认不跟程序装在哪块盘走：程序放在 D 盘，默认目录照样落在当前用户的「视频/家目录」里。
#   Windows: C:\Users\<你>\Videos\短剧
#   Linux/macOS: ~/dramas
# 想放数据盘（服务器上基本都要）就用 DRAMLYX_OUT 指定，或者在网页「保存目录 → 浏览…」里选，
# 选完写进 settings.json，重启后依然生效。
def _default_out() -> str:
    v = _env("DRAMLYX_OUT")
    if v:
        return v
    try:
        home = Path.home()
        if os.name == "nt":
            p = home / "Videos" / "短剧"
        else:
            p = home / "dramas"
        if str(p).strip():
            return str(p)
    except Exception:
        pass
    return str(PROJECT_ROOT / "downloads")


DEFAULT_OUT = _default_out()

# ---- 服务 ----
HOST = _env("HOST", "127.0.0.1")
PORT = int(_env("PORT", "8787"))
# 设了这个就要求所有 /api/* 带 `X-Api-Token` 头或 `?k=` 参数（上公网必须设）
API_TOKEN = _env("API_TOKEN", "")
# 服务器模式：隐藏 /api/ls（列盘符）、/api/open（打开资源管理器）
SERVER_MODE = _env("SERVER_MODE", "0").lower() in ("1", "true", "yes", "on")

# ---- 登录与账号（users.json）----
# 默认开着：打开网页先登录，登录后才解析、下载、改设置。
# 想回到「本机自己用、不设门」的老行为，启动前设 LOGIN=0 即可。
LOGIN_REQUIRED = _env("LOGIN", "1").lower() not in ("0", "false", "no", "off")
USERS_FILE = DATA_DIR / "users.json"
LOGIN_HTML = PROJECT_ROOT / "web" / "login.html"
# 首次运行自动建的管理员。口令有两种来源：
#   1) 启动前设 ADMIN_PASS：按指定值创建；
#   2) 不设（默认）：首次初始化时随机生成一个口令，只在启动日志里打印一次。
# 仓库里不存在固定的默认口令；初始口令改过之后 users.json 的 defaultPass 置 false。
ADMIN_USER = _env("ADMIN_USER", "admin")
ADMIN_PASS = _env("ADMIN_PASS", "")
SESSION_DAYS = int(_env("SESSION_DAYS", "7"))       # 勾了「记住我」的有效期（天）

# 网页「保存目录 → 浏览…」能不能列服务器目录。
# 默认开：装在服务器上时，别的电脑通过网页就能直接点着选目录、新建文件夹，
# 不用 SSH 上去敲路径（这是本项目的使用场景）。
# 上公网担心有人翻文件系统，就设 FS_BROWSE=0，再配合 FS_ROOTS 把范围锁死在数据盘。
_browse = _env("FS_BROWSE", "")
FS_BROWSE = True if _browse == "" else _browse.lower() in ("1", "true", "yes", "on")
# 可选：把浏览与新建限制在这几个根目录里（分号分隔），例如 /data;/mnt/disk2
FS_ROOTS = [p.strip() for p in _env("FS_ROOTS", "").split(";") if p.strip()]
# 本机对外地址（同步到网站时，站点拿它来调 /api/site/* 播放接口）。
# 挂在 NAT 后面 / 走反代时必须显式设，否则只能靠「你正在访问的这个地址」兜底。
PUBLIC_BASE = _env("DRAMLYX_PUBLIC_BASE", "").rstrip("/")


def env_public_base() -> str:
    return PUBLIC_BASE

# 站点
SITE = _env("DRAMLYX_SITE", "https://dramlyx.com")
UA = _env("DRAMLYX_UA",
          "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
API_INTERVAL = float(_env("API_INTERVAL", "0.6"))     # /api/* 全局最小间隔（秒）
DOWNLOAD_CONCURRENCY = int(_env("DL_CONCURRENCY", "6"))
FFMPEG = _env("FFMPEG_PATH", "")

# ---- 出站网络（境内服务器 / 需要代理时全靠这几个）----
# PROXY 优先；没设就继承 HTTPS_PROXY / HTTP_PROXY，这样老配置不会因为改名失效。
# 全都没设 = 直连（net.py 会显式关闭环境变量继承，避免宿主机的 ALL_PROXY 偷偷生效）。
PROXY = _env("PROXY", _env("HTTPS_PROXY", _env("https_proxy", _env("HTTP_PROXY", _env("http_proxy", "")))))
# 按域名指定出口，分号分隔： a.com=http://127.0.0.1:7890;b.com=socks5h://127.0.0.1:7891
# 用途：某些 CDN 需要直连、某些站必须走代理时不必二选一。
PROXY_RULES = _env("PROXY_RULES", "")
# 永不代理的主机（本地地址 net.py 里恒定排除，这里追加内网段/域名）
NO_PROXY = _env("NO_PROXY", "127.0.0.1,localhost,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16")
# 单次请求默认超时。境内直连境外时给太小会大面积失败，给太大（默认 40s）等于卡死，
# 判定「要不要代理」请用 deploy/preflight.sh，别用这个值试。
NET_TIMEOUT = float(_env("NET_TIMEOUT", "40"))

# 临时工作目录（分片落地、拼本地 playlist、封面缓存都用它）
# Windows 仍用 %TEMP%（保持老行为）；Linux 默认放进数据目录，原因两条：
#   1) 有些发行版 /tmp 是 tmpfs，落几个 G 的分片会直接吃满内存；
#   2) /tmp 会被 systemd-tmpfiles 定期清，下载中途被清 = 白下。
_TMP_DEFAULT = (str(Path(os.environ.get("TEMP", "/tmp")) / "dramlyx-py")
                if os.name == "nt" else str(DATA_DIR / "tmp"))
TMP_DIR = Path(_env("DRAMLYX_TMP", _TMP_DEFAULT))

# 自动同步（无人值守）：分钟数，0 = 关闭
AUTO_SYNC_MINUTES = int(_env("AUTO_SYNC_MINUTES", "0"))
AUTO_SYNC_DOWNLOAD = _env("AUTO_SYNC_DOWNLOAD", "1").lower() in ("1", "true", "yes", "on")
VERSION = "1.0.0"


def load_settings() -> dict:
    """settings.json 与老版本同格式：{outRoot: "..."}"""
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8-sig") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def save_settings(obj: dict) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = SETTINGS_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(obj), encoding="utf-8")
        os.replace(tmp, SETTINGS_FILE)
    except Exception:
        pass


def stored_out() -> str:
    """用户在网页里真正选过的目录；没选过就是空串（不编造一个默认路径）。"""
    try:
        return str(load_settings().get("outRoot") or "").strip()
    except Exception:
        return ""


def env_out() -> str:
    """管理员用环境变量显式指定的目录（服务器部署时常见：DRAMLYX_OUT=/srv/dramas）。
    这是「有意为之」的设置，可以当作已配置，不算替用户编默认值。"""
    return _env("DRAMLYX_OUT").strip()


def effective_out() -> str:
    return stored_out() or env_out()


def is_configured() -> bool:
    """保存目录是否已经确定（网页里选过，或部署时用 DRAMLYX_OUT 指定）。
    都没有就不许开始下载/提取——第一次必须有人指定。"""
    return bool(effective_out())


def out_root() -> Path:
    """归档根目录。

    只有确定过的目录才用、并且顺手建出来；没设置时只返回一个占位路径
    （供扫描/展示用），不创建任何目录——第一次必须由人点「浏览…」指定。
    """
    p = effective_out()
    if p:
        try:
            q = Path(p).expanduser()
        except Exception:
            q = Path(DEFAULT_OUT)
        try:
            q.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        return q
    try:
        return Path(DEFAULT_OUT).expanduser()
    except Exception:
        return Path(DEFAULT_OUT)


def find_ffmpeg() -> str:
    """ffmpeg 可执行文件：环境变量 > 项目自带 > PATH。"""
    if FFMPEG and Path(FFMPEG).exists():
        return FFMPEG
    for cand in (
        PROJECT_ROOT / "tools" / "ffmpeg" / "bin" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg"),
        PROJECT_ROOT / "tools" / "ffmpeg" / "bin" / "ffmpeg",
    ):
        if cand.exists():
            return str(cand)
    return "ffmpeg"


def find_ffprobe() -> str:
    """ffprobe：和 ffmpeg 同目录（去水印要先量片子分辨率）。"""
    ff = find_ffmpeg()
    p = Path(ff)
    cand = p.with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
    if cand.exists():
        return str(cand)
    return "ffprobe"
