#!/usr/bin/env bash
# =============================================================================
# 部署前体检：拿到新服务器后**先跑这个**，再把输出发回来。
#
#   bash deploy/preflight.sh                     # 只测直连
#   bash deploy/preflight.sh --proxy http://127.0.0.1:7890   # 额外测一轮代理
#
# 它不安装任何东西、不写系统文件、不改配置，纯只读：
#   1) 机器底子：发行版 / 架构 / CPU / 内存 / 磁盘 / 时区
#   2) 运行时：python3 / pip / ffmpeg / curl / rsync
#   3) 出站连通性：三条上游 + 两个 CDN，逐条给出「通 / 网络通但被拦 / 不通」
#   4) 结论：要不要代理、建议的并发数、建议的 .env 草案
#
# 为什么值得单独做：这套程序 90% 的「部署失败」不是代码问题，是
# 「境内机器连不上 dramlyx」或者「有代理但程序没走代理」。这两个用 8 秒就能测出来，
# 不用装完、不用等下载失败再回头查。
# =============================================================================
set -uo pipefail

PROXY_ARG=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --proxy) PROXY_ARG="${2:-}"; shift 2 ;;
    --proxy=*) PROXY_ARG="${1#*=}"; shift ;;
    -h|--help) sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "未知参数：$1（用 --help 看用法）"; exit 1 ;;
  esac
done

# 环境里已经有代理也算（用户可能已经 export 过）
EFFECTIVE_PROXY="${PROXY_ARG:-${PROXY:-${HTTPS_PROXY:-${https_proxy:-}}}}"

if [[ -t 1 ]]; then
  B=$'\033[1m'; C=$'\033[1;36m'; G=$'\033[1;32m'; Y=$'\033[1;33m'; R=$'\033[1;31m'; N=$'\033[0m'
else
  B=""; C=""; G=""; Y=""; R=""; N=""
fi
hr() { printf '%s\n' "----------------------------------------------------------------------"; }
sec() { printf '\n%s== %s ==%s\n' "$C" "$*" "$N"; }
kv() { printf '  %-22s %s\n' "$1" "$2"; }

FAILED_CH=()          # 直连不通的渠道
PROXY_FAILED=()       # 代理也不通的渠道
NEED_PROXY=0
DOCKER_HUB_OK=-1      # 1=通 0=不通 -1=没测

# -----------------------------------------------------------------------------
sec "1. 机器"
OS_NAME="unknown"; OS_VER=""; ARCH="$(uname -m)"
if [[ -r /etc/os-release ]]; then
  # shellcheck disable=SC1091
  . /etc/os-release
  OS_NAME="${PRETTY_NAME:-${NAME:-unknown}}"; OS_VER="${VERSION_ID:-}"
fi
kv "系统" "$OS_NAME"
kv "内核" "$(uname -r)"
kv "架构" "$ARCH"
kv "主机名" "$(hostname 2>/dev/null || echo -)"
kv "时区" "$(date +'%Z %z  %Y-%m-%d %H:%M')"
kv "开机时长" "$(uptime -p 2>/dev/null || uptime 2>/dev/null || echo -)"

CPUS="$(nproc 2>/dev/null || grep -c ^processor /proc/cpuinfo 2>/dev/null || echo 1)"
MEM_MB="$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || echo 0)"
SWAP_MB="$(awk '/SwapTotal/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || echo 0)"
kv "CPU" "${CPUS} 核"
kv "内存" "${MEM_MB} MB"
kv "Swap" "${SWAP_MB} MB"
kv "根分区" "$(df -h / 2>/dev/null | awk 'NR==2 {print $2" 总 / "$4" 可用 ("$5" 已用)"}')"
for d in /srv /data /mnt; do
  [[ -d "$d" ]] && kv "  $d" "$(df -h "$d" 2>/dev/null | awk 'NR==2 {print $2" 总 / "$4" 可用"}')"
done

if [[ "$ARCH" == "aarch64" || "$ARCH" == "arm64" ]]; then
  echo "  ${G}ARM 机器：Docker 镜像和 apt/dnf 的 ffmpeg 都支持，不用特殊处理${N}"
elif [[ "$ARCH" != "x86_64" ]]; then
  echo "  ${Y}非主流架构（$ARCH）：ffmpeg 可能需要自己编译或找静态包${N}"
fi

# -----------------------------------------------------------------------------
sec "2. 运行时"
have() { command -v "$1" >/dev/null 2>&1; }

if have python3; then
  PYV="$(python3 -c 'import sys;print("%d.%d.%d"%sys.version_info[:3])' 2>/dev/null || echo '?')"
  kv "python3" "$PYV  $(command -v python3)"
  PY_OK="$(python3 - <<'PY' 2>/dev/null || echo 0
import sys
print(1 if sys.version_info >= (3, 9) else 0)
PY
)"
  if [[ "$PY_OK" != "1" ]]; then
    echo "  ${R}!! 版本过低：本程序要 3.9+（Ubuntu 20.04 自带 3.8）。${N}"
    echo "     装新版本：Ubuntu/Debian 加 deadsnakes 源，或直接用 Docker 部署（推荐）"
    echo "     RHEL/Alma: dnf install python3.11"
    PYV="too-old"
  fi
else
  kv "python3" "${R}未安装${N}"
  PYV="missing"
fi

have pip3 && kv "pip3" "$(pip3 --version 2>/dev/null | cut -d' ' -f2)" || kv "pip3" "未安装（socks5 代理才需要）"

if have ffmpeg; then
  kv "ffmpeg" "$(ffmpeg -version 2>/dev/null | head -1 | cut -c1-64)"
else
  kv "ffmpeg" "${R}未安装 —— 下载一定失败${N}"
fi
have ffprobe && kv "ffprobe" "有（去水印需要）" || kv "ffprobe" "${Y}缺失${N}"
have curl && kv "curl" "$(curl --version | head -1 | cut -d' ' -f1-2)" || echo "  ${R}!! 没有 curl，本脚本的连通性测试会跳过${N}"
have rsync && kv "rsync" "有" || kv "rsync" "无（install.sh 会用 cp 兜底）"
have docker && kv "docker" "$(docker --version 2>/dev/null | cut -c1-50)" || kv "docker" "无（裸机部署也没问题）"
have systemctl && kv "systemd" "有（能装成开机自启服务）" || kv "systemd" "${Y}无（容器/WSL 里正常，需手动保持进程）${N}"

# -----------------------------------------------------------------------------
sec "3. 端口"
if have ss; then
  BIND="$(ss -lntp 2>/dev/null | awk 'NR>1 {print $4}' | grep -E ':(8787|80|443)$' | sort -u | tr '\n' ' ')"
elif have netstat; then
  BIND="$(netstat -lnt 2>/dev/null | awk 'NR>2 {print $4}' | grep -E ':(8787|80|443)$' | sort -u | tr '\n' ' ')"
else
  BIND=""
fi
kv "已占用" "${BIND:-无（8787 / 80 / 443 都空着）}"

# -----------------------------------------------------------------------------
# 4. 连通性
# -----------------------------------------------------------------------------
if have curl; then
  sec "4. 出站连通性（直连）"
  printf '  %-34s %-6s %-8s %s\n' "目标" "HTTP" "耗时" "判定"
  printf '  %-34s %-6s %-8s %s\n' "----------------------------------" "-----" "-------" "------"

  # 名称|地址|是不是决定下载成败的关键渠道（关键渠道不通要强烈建议代理）
  TARGETS=(
    "dramlyx|https://dramlyx.com/|1"
    "narto|https://narto-drama.com/|1"
    "yourchannel|https://yourchannel.ai/|1"
    "yc-api|https://api.yourwebnovel.com/|1"
    "cdn(图片/切片)|https://v-img.crazymaplestudios.com/|0"
    "cdn(yc)|https://yc-static.ycbdabroad.com/|0"
    "docker-hub|https://registry-1.docker.io/v2/|0"
    "pypi|https://pypi.org/simple/|0"
  )

  probe_one() {   # $1=url  $2=额外 curl 参数（代理或 --noproxy）
    local url="$1"; shift
    local out code tmo
    out="$(curl -sS -o /dev/null -A 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/140.0.0.0 Safari/537.36' \
           -w '%{http_code} %{time_total}' --max-time 10 "$@" "$url" 2>/dev/null)"
    code="${out%% *}"; tmo="${out##* }"
    printf '%s %s' "${code:-000}" "${tmo:-0}"
  }

  for row in "${TARGETS[@]}"; do
    IFS='|' read -r name url critical <<<"$row"
    read -r code secs <<<"$(probe_one "$url" --noproxy '*')"
    case "$code" in
      2*|3*) verdict="${G}通${N}" ;;
      401|403|404|410) verdict="${Y}网络通（站点拒绝/路径不存在）${N}" ;;
      000) verdict="${R}不通${N}" ;;
      *) verdict="${Y}HTTP $code${N}" ;;
    esac
    printf '  %-34s %-6s %-8s %b\n' "$name" "$code" "${secs}s" "$verdict"
    if [[ "$name" == "docker-hub" ]]; then
      [[ "$code" == "000" ]] && DOCKER_HUB_OK=0 || DOCKER_HUB_OK=1
    fi
    if [[ "$code" == "000" ]]; then
      [[ "$critical" == "1" ]] && FAILED_CH+=("$name")
    fi
  done

  if [[ ${#FAILED_CH[@]} -gt 0 ]]; then
    NEED_PROXY=1
    echo
    echo "  ${Y}有 ${#FAILED_CH[@]} 个关键渠道直连不通：${FAILED_CH[*]}${N}"
  fi

  # ---- 代理复测 ----
  if [[ -n "$EFFECTIVE_PROXY" ]]; then
    sec "5. 出站连通性（走代理 ${EFFECTIVE_PROXY}）"
    printf '  %-34s %-6s %-8s %s\n' "目标" "HTTP" "耗时" "判定"
    for row in "${TARGETS[@]}"; do
      IFS='|' read -r name url critical <<<"$row"
      read -r code secs <<<"$(probe_one "$url" --proxy "$EFFECTIVE_PROXY")"
      case "$code" in
        2*|3*) verdict="${G}通${N}" ;;
        401|403|404|410) verdict="${Y}网络通${N}" ;;
        000) verdict="${R}不通${N}"; [[ "$critical" == "1" ]] && PROXY_FAILED+=("$name") ;;
        *) verdict="${Y}HTTP $code${N}" ;;
      esac
      printf '  %-34s %-6s %-8s %b\n' "$name" "$code" "${secs}s" "$verdict"
    done
    if [[ ${#PROXY_FAILED[@]} -gt 0 ]]; then
      echo
      echo "  ${R}代理也不通：${PROXY_FAILED[*]}${N}"
      echo "  → 检查代理是否支持 HTTPS CONNECT、是否需要账号密码、或该站是否被代理服务商屏蔽"
    fi
  elif [[ "$NEED_PROXY" == "1" ]]; then
    echo
    echo "  ${Y}没有提供代理，无法测第二轮。有代理的话重跑：${N}"
    echo "     bash deploy/preflight.sh --proxy http://127.0.0.1:7890"
  fi
else
  sec "4. 出站连通性"
  echo "  ${Y}跳过：没有 curl。先装：apt install -y curl（Debian/Ubuntu）/ dnf install -y curl${N}"
fi

# -----------------------------------------------------------------------------
# 6. 结论
# -----------------------------------------------------------------------------
sec "6. 结论与建议"

# 并发：按核数和内存取小
CONC=6
if [[ "$CPUS" -le 1 || ( "$MEM_MB" -gt 0 && "$MEM_MB" -lt 1800 ) ]]; then CONC=3
elif [[ "$CPUS" -ge 4 && ( "$MEM_MB" -eq 0 || "$MEM_MB" -ge 3800 ) ]]; then CONC=8; fi

# systemd 内存上限：留一半给系统
if [[ "$MEM_MB" -gt 0 ]]; then
  MEMMAX_MB=$(( MEM_MB / 2 )); [[ "$MEMMAX_MB" -lt 1024 ]] && MEMMAX_MB=1024
  MEMMAX="$(( MEMMAX_MB / 1024 ))G"
else
  MEMMAX="2G"
fi

if [[ ${#FAILED_CH[@]} -eq 0 && ${#PROXY_FAILED[@]} -eq 0 ]]; then
  echo "  ${G}✓ 上游全部直连可达${N} —— 不需要代理，部署最省事。"
elif [[ ${#FAILED_CH[@]} -gt 0 && ${#PROXY_FAILED[@]} -eq 0 && -n "$EFFECTIVE_PROXY" ]]; then
  echo "  ${G}✓ 直连不通但代理通了${N} —— 部署时必须配 PROXY，见下面的草案。"
elif [[ ${#FAILED_CH[@]} -gt 0 ]]; then
  echo "  ${R}✗ 关键渠道不通且没有可用代理${N} —— 先解决出网，再谈部署。三条路："
  echo "     1) 换一台能出海的机器（香港/新加坡/日本，最省事）"
  echo "     2) 在这台机器上装代理客户端（mihomo/clash），填 http://127.0.0.1:7890"
  echo "     3) 用另一台海外的机器做跳板（ssh -D 1080，然后 PROXY=socks5h://127.0.0.1:1080）"
else
  echo "  ${Y}未能完成连通性测试，结论仅供参考${N}"
fi

[[ "$PYV" == "missing" || "$PYV" == "too-old" ]] && \
  echo "  ${R}✗ python3 不可用${N} —— 建议直接用 Docker 部署（deploy/compose.yaml），绕开系统 python 版本问题。"
have ffmpeg || echo "  ${R}✗ ffmpeg 未安装${N} —— 下载会失败：apt install -y ffmpeg / dnf install -y ffmpeg"
if [[ "$DOCKER_HUB_OK" == "0" ]]; then
  echo "  ${Y}⚠ Docker Hub 不可达${N} —— 想用 Docker 部署得先配镜像加速（写入 /etc/docker/daemon.json 的 registry-mirrors），"
  echo "     否则 docker compose up 会卡在拉镜像。裸机 install.sh 不受影响。"
fi

echo
echo "  建议参数（按本机 ${CPUS} 核 / ${MEM_MB}MB 算）："
kv "DL_CONCURRENCY" "$CONC"
kv "MemoryMax" "$MEMMAX"
kv "API_INTERVAL" "0.6（不要调小，dramlyx 限流 120 次/60 秒）"

echo
hr
echo "  ${B}把这整段输出发回即可，不用你自己改配置。${N}"
echo "  想留档： bash deploy/preflight.sh ${PROXY_ARG:+--proxy $PROXY_ARG} 2>&1 | tee preflight-\$(hostname).txt"
hr

# -----------------------------------------------------------------------------
# 7. .env 草案（可直接复制）
# -----------------------------------------------------------------------------
sec "7. .env 草案（按上面的结果生成）"
cat <<EOF
# ---- 路径 ----
DRAMLYX_DATA=/var/lib/dramlyx
DRAMLYX_OUT=/srv/dramas
DRAMLYX_TMP=/var/lib/dramlyx/tmp
$([ -n "$(command -v ffmpeg 2>/dev/null)" ] && echo "FFMPEG_PATH=$(command -v ffmpeg)" || echo "# FFMPEG_PATH=   # ffmpeg 没装，装完再填这里")

# ---- 服务 ----
HOST=127.0.0.1
PORT=8787
SERVER_MODE=1
TZ=Asia/Shanghai
API_TOKEN=$( (openssl rand -hex 16 2>/dev/null || head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n') )

# ---- 抓取节奏 ----
API_INTERVAL=0.6
DL_CONCURRENCY=${CONC}
EOF

if [[ -n "$EFFECTIVE_PROXY" ]]; then
  cat <<EOF

# ---- 出站代理（本机实测直连${#FAILED_CH[@]} 个渠道不通，必须配）----
PROXY=${EFFECTIVE_PROXY}
NO_PROXY=127.0.0.1,localhost,::1
EOF
elif [[ "$NEED_PROXY" == "1" ]]; then
  cat <<EOF

# ---- 出站代理（本机直连不通，装好代理客户端后打开下面两行）----
# PROXY=http://127.0.0.1:7890
# NO_PROXY=127.0.0.1,localhost,::1
EOF
else
  cat <<EOF

# ---- 出站代理（本机直连可达，留空即可）----
# PROXY=http://127.0.0.1:7890
EOF
fi

cat <<'EOF'

# 可选：只让部分域名走代理，其余直连（省代理流量，CDN 大文件尤其明显）
# PROXY_RULES=narto-drama.com=socks5h://127.0.0.1:7891;*.crazymaplestudios.com=
EOF
echo
echo "  提示：Docker 部署时 HOST 必须是 0.0.0.0，且这行路径要改回容器内路径（见 deploy/env.example）。"
