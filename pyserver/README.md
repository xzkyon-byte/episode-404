# 短剧下载器 · Python 服务器版

功能与 PowerShell 版**完全一致**（同一份 `index.html`、同一批 `/api/*` 接口、同一套数据文件），
但运行时换成 **Python 3.9+ 标准库 + ffmpeg**：

- **零第三方依赖**：不用 pip install，不依赖 PowerShell / Windows；
- **一处代码，本地和服务器都能跑**：本地双击启动，服务器改成 `systemd` 常驻；
- **无人值守**：可选定时同步（免费池 → 新剧入库 → 补下缺集 → 清临时文件）。

```
pyserver/
├── run.py                 启动入口
├── app/
│   ├── config.py          配置（全部走环境变量，缺省沿用本地习惯）
│   ├── store.py           library.json / downloads.json / limit.json（老格式，可直接继承）
│   ├── auth.py            令牌 + 账密自动重登 + 站点 Cookie
│   ├── site.py            dramlyx 站点协议：限流、匿名优先取址、清晰/模糊流判别
│   ├── channels/          渠道适配器（一个来源一个渠道）
│   │   ├── base.py        Channel 基类：统一数据结构 + 渠道语义开关
│   │   ├── dramlyx.py     dramlyx 渠道（包 site.py，不改写原逻辑）
│   │   ├── narto.py       Narto 镜像渠道（ReelShort 明文正片）
│   │   └── __init__.py    注册表：register/get/all_channels
│   ├── library_group.py   档案归并：同名剧跨渠道合成一张卡片
│   ├── engine.py          HLS 并发下载 → 本地 playlist → ffmpeg 解密转封装
│   ├── jobs.py            提取 / 下载 / 重试（线程内任务，结构化进度）
│   ├── autosync.py        定时同步（默认关闭）
│   └── server.py          HTTP 层（stdlib ThreadingHTTPServer）
└── deploy/                systemd / nginx / Dockerfile / 环境变量样例
```

> 多来源、渠道切换、同名剧归并、以及「加一个新渠道要改哪几处」见 **[CHANNELS.md](CHANNELS.md)**。

---

## 一、本地跑

Windows 双击 `启动-python.cmd`，或命令行：

```bash
python run.py                 # 默认 127.0.0.1:8787
python run.py --port 8788     # 端口被 PowerShell 版占着时换个口
```

打开 `http://localhost:8787/` —— 就是原来那个页面，操作也一模一样。

**它默认直接读老目录的数据**：`web/auth.json`（令牌）、`web/library.json`（资源库）、
`web/downloads.json`（历史）、`web/settings.json`（归档目录）。所以已有的 32 部剧、
令牌、设置都是无缝继承的。

> 两个版本别同时跑：都会写 `library.json`（原子替换 + 备份，不会写坏，但会互相覆盖）。

## 二、服务器跑

**完整步骤见 [`../deploy/README.md`](../deploy/README.md)**（含 Docker / systemd 两条路、nginx 反代、
数据迁移、按机器配置调优、排错表）。最短路径：

```bash
# 第 0 步（强烈建议）：先体检。系统/CPU/内存/python/ffmpeg/三条上游连通性，
# 输出末尾直接给一份 .env 草案，还会告诉你「这台机器要不要配代理」。
bash deploy/preflight.sh
bash deploy/preflight.sh --proxy http://127.0.0.1:7890    # 有代理时再测一轮

# 路 A：Docker Compose
cd deploy && cp env.example .env && vi .env        # 填 API_TOKEN（国内机器再填 PROXY）
mkdir -p data && docker compose up -d --build

# 路 B：systemd 一键（装 python3/ffmpeg、建用户、装服务、生成口令、按内存调 MemoryMax）
sudo bash deploy/install.sh
sudo bash deploy/install.sh --proxy http://127.0.0.1:7890   # 境内机器一步到位
```

两条路都带自动重启（`restart: unless-stopped` / `Restart=always`），
这是解决「服务突然打不开」的关键——挂在终端会话里跑的进程会被回收，没人拉起。

装完可以随时查「程序眼中的网络」：

```bash
curl -s "http://127.0.0.1:8787/api/net?k=<token>"            # 代理配置 + 运行环境
curl -s "http://127.0.0.1:8787/api/net?probe=1&k=<token>"    # 现测三条上游 + CDN
```

`API_TOKEN` 一设，所有 `/api/*` 都要带口令：浏览器打开 `http://host:8787/?k=<token>` 一次，
服务会种一个 `dramlyx_key` Cookie，之后页面照常用（不用每次加参数）。

### 登录与账号（默认开）

打开网页先看到登录页，登录后才能解析、下载、改设置。账号存在数据目录的 `users.json`：

- 口令只存 PBKDF2-HMAC-SHA256（26 万轮 + 每人随机盐）哈希，服务端也还原不出原文；忘了只能由管理员重置。
- 会话是 HMAC 签名的 Cookie（`ep404_sess`），**重启服务不掉线**；改口令 / 停用 / 删号会立刻让旧会话失效。
- 角色三档：`admin` 管账号和全部功能、`operator` 能解析下载抓取但看不到「用户管理」、`viewer` 只读。
- 首次运行自动建管理员（用户名默认 `admin`，可用 `ADMIN_USER` 指定）。**没有固定默认口令**：设了 `ADMIN_PASS` 就用它，否则首次初始化随机生成一个，只在启动终端/日志里打印一次；登录页只提示「仍是初始口令」而不回显口令，**改过之后提示自动消失**。侧栏「用户管理」里可以加人、改角色、停用、重置口令。
- 不想要登录这道门：启动前设 `LOGIN=0`，行为回到原来「本机自己用、不设门」。
- 脚本 / 自动化直连不用登录：仍然可以用 `?k=<API_TOKEN>` 或 `X-Api-Token`；站点同步走 `/api/site/*` 的同步密钥，不受影响。

### 服务器上别做的两件事

- **不要开多副本**（`--scale`、gunicorn 多 worker）：下载队列、抓取进度都在进程内存里，
  多份会各算各的，界面上一会儿有一会儿没有。
- **不要把 `DRAMLYX_TMP` 指回 `/tmp`**：部分发行版 `/tmp` 是 tmpfs，落几 G 分片会吃满内存；
  而且会被 `systemd-tmpfiles` 定期清，下载中途被清等于白下。默认已放到数据目录下。

## 三、环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `HOST` / `PORT` | `127.0.0.1` / `8787` | 监听地址；服务器上建议 127.0.0.1 + nginx，别裸奔 |
| `DRAMLYX_OUT` | Windows `D:\短剧` / Linux `./downloads` | 归档根目录（也会被 `settings.json` 覆盖） |
| `DRAMLYX_DATA` | `../web` | 数据目录（auth/library/downloads/settings） |
| `DRAMLYX_INDEX` | `<DATA>/index.html` | 前端页面路径 |
| `API_TOKEN` | 空 | 设了就要求口令，**上公网必须设** |
| `LOGIN` | `1` | 网页登录门；设 `0` 关掉（回到不设门的老行为） |
| `ADMIN_USER` / `ADMIN_PASS` | `admin` / 空（随机生成） | **首次运行**建管理员用的用户名与口令；`ADMIN_PASS` 不设则随机生成并只在启动日志打印一次；已有账号时不生效 |
| `SESSION_DAYS` | `7` | 勾「记住我」后的有效期（天）；不勾是 1 天 |
| `SERVER_MODE` | `0` | 设 1 关闭 `/api/ls`、`/api/open`（服务器上没用且危险） |
| `FFMPEG_PATH` | 自动找 | 明确指定 ffmpeg 可执行文件 |
| `DL_CONCURRENCY` | `6` | 单集分片并发 |
| `API_INTERVAL` | `0.6` | `/api/*` 全局最小间隔（秒），低于 0.5 容易被 429 封 10 分钟 |
| `AUTO_SYNC_MINUTES` | `0` | 定时同步间隔；0 关闭 |
| `AUTO_SYNC_DOWNLOAD` | `1` | 只提取不下载就设 0 |

## 四、和 PowerShell 版的差异（都是变好的地方）

| | PowerShell 版 | Python 版 |
|---|---|---|
| 运行时 | Windows + PS 5.1 + HttpListener | 任意平台 + stdlib HTTP |
| 任务 | 每集起一个 powershell 子进程，靠解析日志猜进度 | 进程内线程，进度是结构化计数器 |
| 下载 | 每片 6 路并发 | 每片 6 路并发（同算法），耗时相当 |
| 状态 | 日志文本是唯一真相 | 计数器是真相，日志只给人看 |
| 限流 | 每个脚本各自 sleep，多脚本会叠加 | 单例全局限流器，永不叠加 |

**已经继承的教训**（照抄，别改）：

- `/api/*` 限流 600ms、429 封 10 分钟（`error code: 1015`）；
- 播放地址**匿名优先**：匿名是 AES-128 加密清晰流，带令牌反而可能拿到明文模糊诱饵流；
- 编号判定：variant 里没有 `#EXT-X-KEY` 就是糊片，一律拒绝下载（`BLURRED`）；
- 签名地址 10 分钟过期，下载前必须现场续期；
- 免费池数据在 `/api/free-pool`，`/free` 页面 CSS 会被 CDN 长缓存，要带 `?cb=`。

## 五、接口

与 PowerShell 版同名同参数：`/api/ping`、`/api/auth-get|set`、`/api/settings`、`/api/ls`、
`/api/free`、`/api/all`、`/api/vip-list`、`/api/cover`、`/api/hls`、`/api/resolve`、
`/api/library`、`/api/lib-restore|item|extract|extract-all|stop|status|del|download`、
`/api/ep-play`、`/api/lib-play`、`/api/lib-local`、`/api/local-video`、`/api/download`、
`/api/retry`、`/api/status`、`/api/stop`、`/api/history`、`/api/open`。

### 渠道相关

新增 `/api/channels`，其余接口统一认 `?ch=<渠道id>`（缺省 `dramlyx`，等于老行为）：

| 参数 | 作用 |
|---|---|
| `/api/channels` | 渠道清单 + 每渠道在库条目数（侧栏用） |
| `?ch=narto` | 让这次请求走哪个渠道：目录、免费池、封面、取址、下载全部跟着变 |
| `/api/lib-item?id=&ch=` | 取某渠道那条的集列表，返回值带 `siblings`（其它渠道的同名条目） |
| `/api/library` | **不吃 `?ch=`**：档案是跨渠道总览，同名剧合成一组带 `channels[]`；只想看某渠道传 `?only=` |
| `/api/resolve`、`/api/download` | **不吃 `?ch=`**：扫描页是复合页，按链接自身认领渠道（`channels.detect`），粘谁家的链接就按谁解析 |

## 六、已知限制

- `dl_sess` Cookie 无法在服务器侧自动生成（站点不给 `Set-Cookie`）→ 超出免费窗口的集只能糊片或跳过；
- 站点改协议（字段/分流规则/签名有效期）仍然需要人改代码，这部分永远不可能零维护；
- 单出口 IP 的 120 次/60 秒是硬约束，吞吐上限就在那儿，多出口代理会踩风控，不建议；
- 磁盘只会涨：一部剧 30~60 集 ≈ 200MB~1GB，配额和清理策略要自己盯（`autosync` 只清临时文件）。
