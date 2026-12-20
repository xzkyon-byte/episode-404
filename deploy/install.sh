#!/usr/bin/env bash
# =============================================================================
# 裸机一键安装（Debian/Ubuntu、RHEL/Rocky/Alma、Alpine、openSUSE 都支持）
#
#   在项目根目录执行：
#     sudo bash deploy/install.sh
#     sudo bash deploy/install.sh --proxy http://127.0.0.1:7890     # 境内机器
#     sudo bash deploy/install.sh --no-systemd                       # 容器/WSL
#
# 装完的结构（路径可用参数改）：
#   /opt/dramlyx              代码（root 所有，服务只读）
#   /var/lib/dramlyx          数据：library.json / auth.json / 令牌 / 临时分片
#   /srv/dramas               下载的剧：2026-12-09 剧名/第001集.mp4
#   systemd 服务 dramlyx      挂了自动重启、开机自启
#
# 这一步**不需要**你先想好域名/备案/反代：装完只监听 127.0.0.1，
# 用什么方式对外（SSH 隧道 / Cloudflare Tunnel / Tailscale / nginx）可以以后再加。
# =============================================================================
set -euo pipefail

CODE_DIR=/opt/dramlyx
DATA_DIR=/var/lib/dramlyx
OUT_DIR=/srv/dramas
PROXY=""
USE_SYSTEMD=1

while [[ $# -gt 0 ]]; do
  case "$1" in
    --proxy) PROXY="${2:-}"; shift 2 ;;
    --proxy=*) PROXY="${1#*=}"; shift ;;
    --code-dir) CODE_DIR="${2:?}"; shift 2 ;;
    --data-dir) DATA_DIR="${2:?}"; shift 2 ;;
    --out-dir) OUT_DIR="${2:?}"; shift 2 ;;
    --no-systemd) USE_SYSTEMD=0; shift ;;
    -h|--help) sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "未知参数：$1（--help 看用法）"; exit 1 ;;
  esac
done

[[ $EUID -eq 0 ]] || { echo "请用 root 跑： sudo bash deploy/install.sh"; exit 1; }

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
[[ -f "$SRC/pyserver/run.py" ]] || { echo "没找到 pyserver/run.py，请在项目根目录执行"; exit 1; }

say() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m    ! %s\033[0m\n' "$*"; }
ok() { printf '\033[1;32m    ✓ %s\033[0m\n' "$*"; }

# -----------------------------------------------------------------------------
# 1. 系统依赖：四种包管理器 / 两种架构
# -----------------------------------------------------------------------------
say "安装系统依赖（python3 / ffmpeg / curl / rsync）"
ARCH="$(uname -m)"
OS_ID="unknown"
[[ -r /etc/os-release ]] && . /etc/os-release && OS_ID="${ID:-unknown}"
echo "    系统 $OS_ID  架构 $ARCH"

PM=""
for c in apt-get dnf yum apk zypper; do command -v $c >/dev/null && { PM=$c; break; }; done

PKGS_OK=1
case "$PM" in
  apt-get)
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq || warn "apt update 失败，继续尝试安装"
    apt-get install -y -qq python3 python3-pip ffmpeg tzdata ca-certificates curl rsync || PKGS_OK=0
    ;;
  dnf)
    # RHEL 系默认源没有 ffmpeg，先试一次；不行再试 rpmfusion
    dnf install -y python3 python3-pip tzdata ca-certificates curl rsync || PKGS_OK=0
    dnf install -y ffmpeg || {
      warn "默认源没有 ffmpeg，尝试启用 rpmfusion"
      dnf install -y "https://mirrors.rpmfusion.org/free/el/rpmfusion-free-release-$(rpm -E %rhel).noarch.rpm" 2>/dev/null || true
      dnf install -y ffmpeg || PKGS_OK=0
    }
    ;;
  yum)
    yum install -y python3 ca-certificates curl rsync || PKGS_OK=0
    yum install -y ffmpeg || {
      warn "yum 源没有 ffmpeg，尝试 epel"
      yum install -y epel-release 2>/dev/null || true
      yum install -y ffmpeg || PKGS_OK=0
    }
    ;;
  apk)
    apk add --no-cache python3 py3-pip ffmpeg tzdata ca-certificates curl rsync || PKGS_OK=0
    ;;
  zypper)
    zypper --non-interactive install python3 python3-pip ffmpeg tzdata ca-certificates curl rsync || PKGS_OK=0
    ;;
  *)
    warn "不认识的包管理器。请手动装 python3(>=3.9) + ffmpeg + curl 后重跑"
    PKGS_OK=0
    ;;
esac
[[ $PKGS_OK -eq 1 ]] && ok "依赖安装完成" || warn "有依赖没装上，下面会逐项检查"

# ffmpeg 兜底：包管理器装不上时给一条静态版命令（不自动下，80MB 在国内常失败）
if ! command -v ffmpeg >/dev/null 2>&1; then
  warn "ffmpeg 仍然不可用 —— 能浏览、能解析，但「下载」一定失败"
  case "$ARCH" in
    x86_64)
      echo "    静态版（约 80MB）："
      echo "      curl -L -o /tmp/ff.tar.xz https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz"
      echo "      tar -xJf /tmp/ff.tar.xz -C /tmp && install -m755 /tmp/ffmpeg-*-static/ffmpeg /usr/local/bin/"
      ;;
    aarch64|arm64)
      echo "    静态版（arm64）："
      echo "      curl -L -o /tmp/ff.tar.xz https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-arm64-static.tar.xz"
      echo "      tar -xJf /tmp/ff.tar.xz -C /tmp && install -m755 /tmp/ffmpeg-*-static/ffmpeg /usr/local/bin/"
      ;;
    *) echo "    $ARCH 架构没有官方静态包，建议改用 Docker 部署" ;;
  esac
  echo "    装完把路径写进 .env 的 FFMPEG_PATH，或直接重跑本脚本。"
fi

# -----------------------------------------------------------------------------
# 2. python 版本
# -----------------------------------------------------------------------------
say "检查 python3"
if ! command -v python3 >/dev/null 2>&1; then
  echo "!! 没有 python3。最省事的办法是改用 Docker（见 deploy/README.md）"
  exit 1
fi
PYV="$(python3 -c 'import sys;print("%d.%d.%d"%sys.version_info[:3])')"
PYOK="$(python3 -c 'import sys;print(1 if sys.version_info>=(3,9) else 0)')"
echo "    python3 $PYV"
if [[ "$PYOK" != "1" ]]; then
  echo "!! python3 版本过低（需要 3.9+）。三条路："
  echo "     1) 用 Docker 部署（deploy/compose.yaml），不依赖系统 python"
  echo "     2) Ubuntu 20.04: add-apt-repository ppa:deadsnakes/ppa && apt install python3.11"
  echo "     3) RHEL/Alma: dnf install python3.11  然后把 .env 里不需要改，service 已用 /usr/bin/env python3"
  exit 1
fi
ok "python3 版本可用"

# PySocks 只有 socks5 代理才需要，装不上不影响 http 代理
if ! python3 -c 'import socks' 2>/dev/null; then
  python3 -m pip install --quiet PySocks >/dev/null 2>&1 \
    && ok "已装 PySocks（支持 socks5 代理）" \
    || warn "PySocks 没装上：只影响 socks5 代理，http 代理不需要它"
fi

# -----------------------------------------------------------------------------
# 3. 用户与目录
# -----------------------------------------------------------------------------
say "创建用户与目录"
if ! id -u dramlyx >/dev/null 2>&1; then
  SHELL_BIN="$(command -v nologin || command -v false || echo /bin/false)"
  useradd --system --home "$CODE_DIR" --shell "$SHELL_BIN" dramlyx 2>/dev/null \
    || adduser -S -H -h "$CODE_DIR" -s "$SHELL_BIN" dramlyx 2>/dev/null \
    || warn "建用户失败，继续（可能已有同名用户）"
fi
mkdir -p "$CODE_DIR" "$DATA_DIR" "$OUT_DIR" "$DATA_DIR/tmp"
echo "    代码 $CODE_DIR / 数据 $DATA_DIR / 下载 $OUT_DIR"

# -----------------------------------------------------------------------------
# 4. 代码
# -----------------------------------------------------------------------------
say "同步代码"
if command -v rsync >/dev/null 2>&1; then
  rsync -a --delete --exclude '__pycache__' --exclude '*.pyc' --exclude '.env' \
        "$SRC/pyserver/" "$CODE_DIR/pyserver/"
  mkdir -p "$CODE_DIR/web" "$CODE_DIR/deploy"
  rsync -a "$SRC/web/index.html" "$CODE_DIR/web/index.html"
  rsync -a --exclude '.env' "$SRC/deploy/" "$CODE_DIR/deploy/"
else
  # 没有 rsync 的极简系统：用 cp（不 delete，旧文件残留无害）
  mkdir -p "$CODE_DIR/pyserver" "$CODE_DIR/web" "$CODE_DIR/deploy"
  cp -a "$SRC/pyserver/." "$CODE_DIR/pyserver/"
  cp -a "$SRC/web/index.html" "$CODE_DIR/web/index.html"
  cp -a "$SRC/deploy/." "$CODE_DIR/deploy/"
  rm -f "$CODE_DIR/deploy/.env"
  find "$CODE_DIR" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
fi
ok "代码已同步"

# -----------------------------------------------------------------------------
# 5. 配置（已有则保留）
# -----------------------------------------------------------------------------
say "生成配置 $CODE_DIR/deploy/.env"
ENV_FILE="$CODE_DIR/deploy/.env"

# 按本机规格给默认值（和 preflight.sh 的结论一致）
CPUS="$(nproc 2>/dev/null || grep -c ^processor /proc/cpuinfo 2>/dev/null || echo 1)"
MEM_MB="$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || echo 0)"
CONC=6
if [[ "$CPUS" -le 1 || ( "$MEM_MB" -gt 0 && "$MEM_MB" -lt 1800 ) ]]; then CONC=3
elif [[ "$CPUS" -ge 4 && ( "$MEM_MB" -eq 0 || "$MEM_MB" -ge 3800 ) ]]; then CONC=8; fi
if [[ "$MEM_MB" -gt 0 ]]; then
  MM=$(( MEM_MB / 2 )); [[ $MM -lt 1024 ]] && MM=1024
  MEMMAX="$(( MM / 1024 ))G"
else
  MEMMAX=2G
fi

if [[ ! -f "$ENV_FILE" ]]; then
  TOKEN="$(openssl rand -hex 16 2>/dev/null || head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  cat > "$ENV_FILE" <<EOF
# 由 install.sh 生成。改完重启生效： systemctl restart dramlyx
API_TOKEN=$TOKEN

DRAMLYX_DATA=$DATA_DIR
DRAMLYX_OUT=$OUT_DIR
DRAMLYX_TMP=$DATA_DIR/tmp
FFMPEG_PATH=$(command -v ffmpeg || echo "")

HOST=127.0.0.1
PORT=8787
SERVER_MODE=1
TZ=Asia/Shanghai

API_INTERVAL=0.6
DL_CONCURRENCY=$CONC
NET_TIMEOUT=40

AUTO_SYNC_MINUTES=0
AUTO_SYNC_DOWNLOAD=1
EOF
  if [[ -n "$PROXY" ]]; then
    cat >> "$ENV_FILE" <<EOF

# 出站代理（install.sh --proxy 传入）
PROXY=$PROXY
NO_PROXY=127.0.0.1,localhost,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16
EOF
  else
    cat >> "$ENV_FILE" <<'EOF'

# 出站代理：境内机器访问 dramlyx 不通时取消注释并改成你自己的地址
# PROXY=http://127.0.0.1:7890
# 只让部分域名走代理（省流量，CDN 大文件明显）：
# PROXY_RULES=narto-drama.com=socks5h://127.0.0.1:7891;*.crazymaplestudios.com=
# NO_PROXY=127.0.0.1,localhost,::1
EOF
  fi
  chmod 600 "$ENV_FILE"
  ok "已生成"
else
  echo "    已存在，保留不动（要改请直接编辑 $ENV_FILE）"
fi
TOKEN="$(grep -E '^API_TOKEN=' "$ENV_FILE" | head -1 | cut -d= -f2-)"

# 数据目录属主；代码目录保持 root 只读（service 里 ProtectSystem=strict）
chown -R dramlyx:dramlyx "$DATA_DIR" "$OUT_DIR" 2>/dev/null || true
chown -R root:root "$CODE_DIR" 2>/dev/null || true

# -----------------------------------------------------------------------------
# 6. 启动
# -----------------------------------------------------------------------------
if [[ $USE_SYSTEMD -eq 1 ]] && command -v systemctl >/dev/null 2>&1; then
  say "安装 systemd 服务"
  install -m 644 "$CODE_DIR/deploy/dramlyx.service" /etc/systemd/system/dramlyx.service
  # 按本机内存改写上限（模板里是 2G）
  sed -i "s/^MemoryMax=.*/MemoryMax=$MEMMAX/" /etc/systemd/system/dramlyx.service
  systemctl daemon-reload
  systemctl enable dramlyx >/dev/null 2>&1
  systemctl restart dramlyx
  MODE="systemd"
else
  say "无 systemd：后台启动"
  cd "$CODE_DIR/pyserver"
  set -a; . "$ENV_FILE"; set +a
  nohup python3 -u run.py >> "$DATA_DIR/server.log" 2>&1 &
  echo "    已后台启动（日志 $DATA_DIR/server.log）"
  echo "    注意：这种方式重启服务器不会自动拉起，长期用建议装 systemd 或用 Docker"
  MODE="nohup"
fi

# -----------------------------------------------------------------------------
# 7. 自检
# -----------------------------------------------------------------------------
say "等待启动"
READY=0
for _ in $(seq 1 25); do
  if curl -fsS --noproxy "*" "http://127.0.0.1:8787/?k=$TOKEN" -o /dev/null 2>/dev/null; then
    READY=1; break
  fi
  sleep 1
done

if [[ $READY -ne 1 ]]; then
  echo
  echo "!! 启动失败。先看日志："
  if [[ "$MODE" == "systemd" ]]; then
    echo "     journalctl -u dramlyx -n 60 --no-pager"
  else
    echo "     tail -60 $DATA_DIR/server.log"
  fi
  exit 1
fi

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
cat <<EOF

==============================================================
 装好了（启动方式：$MODE）
==============================================================
  访问地址： http://127.0.0.1:8787/?k=$TOKEN
  局域网  ： http://${IP:-<服务器IP>}:8787/?k=$TOKEN   （仅当 .env 里 HOST=0.0.0.0）
  访问口令： $TOKEN
  配置文件： $ENV_FILE
  数据    ： $DATA_DIR
  下载    ： $OUT_DIR

  健康检查： curl -s "http://127.0.0.1:8787/api/net?k=$TOKEN" | python3 -m json.tool
  连通探测： curl -s "http://127.0.0.1:8787/api/net?probe=1&k=$TOKEN"
             → 逐条返回 dramlyx / narto / yourchannel / CDN 的可达性与耗时

  日志： journalctl -u dramlyx -f        重启： systemctl restart dramlyx
  升级： 覆盖代码后重跑 sudo bash deploy/install.sh（.env 不会被覆盖）
==============================================================
 服务默认只监听 127.0.0.1。要从外面访问，四选一（都不用改代码）：
   1) SSH 隧道（最安全，零配置）
        ssh -N -L 8787:127.0.0.1:8787 你的账号@这台机器
        然后本机开 http://127.0.0.1:8787/?k=$TOKEN
   2) Cloudflare Tunnel（无需公网 IP、无需备案）
        cloudflared tunnel --url http://127.0.0.1:8787
   3) Tailscale（自组内网，手机也能看）
        tailscale up  → 用 100.x.y.z:8787 访问
   4) nginx + 域名（走 80/443，境内需备案）
        配置模板： deploy/nginx.conf
==============================================================
EOF

if [[ -z "$PROXY" ]]; then
  echo
  echo "提示：不确定上游通不通时，跑一次体检（逐条测三条上游并给结论）："
  echo "     bash $CODE_DIR/deploy/preflight.sh"
fi
