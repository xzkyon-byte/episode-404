<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/readme/logo-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/readme/logo-light.svg">
    <img alt="EPISODE 404" src="docs/readme/logo-light.svg" width="360">
  </picture>
</p>

<p align="center">
  <b>简体中文</b> · <a href="README.zh-TW.md">繁體中文</a> · <a href="README.en.md">English</a> · <a href="README.ja.md">日本語</a>
</p>

<p align="center">
  <a href="#快速开始"><img src="https://img.shields.io/badge/Python-3.9%2B-0a84ff?style=flat-square" alt="Python 3.9+"></a>
  <a href="#快速开始"><img src="https://img.shields.io/badge/dependencies-0%20(stdlib)-5e5ce6?style=flat-square" alt="零第三方依赖"></a>
  <a href="#配套项目">配套项目</a> ·
  <a href="#功能矩阵"><img src="https://img.shields.io/badge/channels-3-0a84ff?style=flat-square" alt="3 个渠道"></a>
  <a href="#功能矩阵"><img src="https://img.shields.io/badge/catalog-66%20万条-5e5ce6?style=flat-square" alt="目录 66 万条"></a>
  <a href="#部署"><img src="https://img.shields.io/badge/deploy-Docker%20%7C%20systemd%20%7C%20Windows-111827?style=flat-square" alt="部署方式"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-5e5ce6?style=flat-square" alt="MIT License"></a>
</p>

<p align="center"><b>EPISODE 404 · 自托管短剧采集与归档平台 · 多源解析、目录索引、并发下载、本地归档。</b></p>

<p align="center">把短剧免费池 / 热榜发现、解析选集、并发下载、封面与简介归档收进一个自托管服务。<br>面向个人自用、小团队内部部署与二次开发：单进程、零第三方依赖、数据全部落在自己的磁盘上。</p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="#核心能力">核心能力</a> ·
  <a href="#功能矩阵">功能矩阵</a> ·
  <a href="#架构">架构</a> ·
  <a href="#开发与测试">开发与测试</a> ·
  <a href="#部署">部署</a> ·
  <a href="#文档">文档</a> ·
  <a href="#作者与联系">联系作者</a>
</p>

---

EPISODE 404（仓库名 `episode-404`，内部也叫「短剧下载器」）是一套自托管的短剧采集与归档服务。它把原来散落在多个脚本里的能力收进一个网页后台和一套 Python 服务：**3 个来源渠道**（示例采集网 / Narto / YourChannel）的目录与取址、**66 万条**本地目录索引与抓新热、按集下载与 ffmpeg 转封装、档案库与同名剧跨渠道归并、账号权限、定时采集任务，以及可选的本地语种识别。

和「写个脚本一把梭」不同，这个项目从设计上就是 **服务端可迁移、数据可带走** 优先：核心只依赖 Python 标准库 + ffmpeg，Windows 本机与 Linux 服务器跑同一套代码；页面、接口、数据文件格式完全一致。下载产物默认落在独立归档目录（可用 `--out` 或环境变量指定），不写进程序目录；真正的密钥、令牌、用户数据和目录快照都不进版本库。

> 现行主力是 **`pyserver/`（Python 版）**；`web/` + `scripts/*.ps1` 里的 PowerShell 版是历史实现，仍保留作为协议参考和旧数据兼容。部署到服务器请直接看 [`deploy/README.md`](deploy/README.md)。

<p align="center">
  <img src="docs/readme/preview.png" alt="EPISODE 404 界面预览" width="860">
</p>

## 配套项目

采集与归档之后，想让内容直接有一个可访问的站点？配套仓库 **[LIN.CRAZY DORAMA](https://github.com/xzkyon-byte/lin-crazy-dorama)** 是一套独立的 Next.js 16 短剧网站：前台浏览 / 搜索 / 详情 / 播放、最小运营后台、本地剧库与发布契约接入。它可以直接接收 EPISODE 404 推送的剧集事件（默认下架、人工发布），也可以脱离 404 独立运行——两个仓库各自部署、数据互不依赖，按需组合成「采集归档 + 站点播放」的一整套。

## 核心能力

### 多来源渠道与统一目录

- **示例采集网（默认渠道）**：主站免费池每小时轮换（`/api/free-pool`），AES-128 加密 HLS；支持令牌 / 账密自动续期，锁定集如实标记并跳过。
- **Narto**：ReelShort 明文镜像站，目录约 66 万条（11 语种），支持 Hot / New 热榜采集；SSR 里 `play_url` 为空时走站点自己的 `refresh-source` 补源，不再误判为锁定。
- **YourChannel**：匿名 API 可直取前 N 集，明文无水印；支持按语种、分类、热度在本地整库排序。
- 前端侧栏按渠道切换；同名剧在档案库里跨渠道归并成一张卡片，可切换版本。

### 解析、下载与归档

- 粘贴剧目链接 / 裸 ID 即可解析，展示可下载集数与锁定集；支持逐集或整部下载。
- HLS 并发下载（默认 6 路）、AES-128 解密、TS 校验、ffmpeg 无损转封装为 MP4；失败自动重试，任务进度实时可见。
- 归档规范：`<归档根>/YYYY-MM-DD 剧名/`，含 `封面.jpg`、`简介.txt`（中英分区）、`第001集.mp4`。
- 可选去水印（`delogo`）与内嵌字幕保留策略；已下架剧目自动沉底并标记。

### 抓新热与目录索引

- 一键「抓新热」：Narto 抓 Hot / New 分栏，示例采集网取 `sort=hot` 前 N 页，YourChannel 取热度前 240；结果并进目录快照并生成当日日报。
- 目录快照支持 `all` / `latest` / `hot` 三种排序、搜索、分页与已下架过滤；大快照带缓存，首页/翻页毫秒级。
- 「抓全量」可重建整站目录（Narto 约 2.75 万页 / 66 万条，带续抓点）。

### 账号、自动化与运维

- 默认开启登录：`admin` / `operator` / `viewer` 三档角色；PBKDF2 口令哈希、HMAC 无状态会话，重启不掉线。
- **没有固定默认口令**：首次运行随机生成管理员初始口令，只在启动日志里打印一次；也可在启动前用 `ADMIN_PASS` 指定。
- 进程内定时任务（侧栏「自动化」）：如 Narto 每日采集，日志按任务落盘。
- 支持站点同步、服务器模式、反向代理、Docker / systemd / Windows 守护进程三种运行方式。
- 可选本地语种识别（whisper.cpp tiny，不联网、不调大模型），给档案库打 CN / EN / JP 等角标；人工标记优先。

## 功能矩阵

### 渠道（3）

| 渠道 | 免费池 / 目录 | 加密与取址 | 备注 |
|---|---|---|---|
| 示例采集网（默认渠道） | `/api/free-pool` 每小时换批 | AES-128 HLS；无 KEY 的流判为诱饵拒绝 | 需要站点令牌或账密（在设置页填写，不进仓库） |
| Narto | 目录约 66 万条；Hot / New 各 7 页 | 明文 m3u8 / 直链 mp4；SSR 空源走 `refresh-source` 补源 | 只需要站点挑战 cookie，无需账号 |
| YourChannel | 匿名 API，全集目录约 5700 部 | 明文 m3u8 | 免费判定 `serialNo < beginFeeNo` |

### 能力一览

| 能力 | 说明 |
|---|---|
| 免费池 / 目录浏览 | 按渠道展示封面、集数、热度、收录日期；支持搜索、排序、分页 |
| 解析与选集 | 识别链接所属渠道，返回可下载集与锁定集；支持跨渠道同名归并 |
| 下载引擎 | HLS 并发、AES 解密、断点重试、直链 Range、ffmpeg 转封装 |
| 归档 | 封面 / 简介 / 按集 MP4；简介中英分区；可选去水印 |
| 档案库 | 已提取剧集与逐集地址、已下载标记、语种角标（可人工修正） |
| 抓新热 / 抓全量 | 后台线程 + 进度轮询；失败不写成功日期，红灯可重试 |
| 自动化 | 进程内调度（每日采集等），日志可查 |
| 登录与账号 | 三档角色；首次运行随机生成初始口令；支持 `LOGIN=0` 关闭登录 |
| 语种识别（可选） | whisper.cpp tiny 本地听音频投票，不联网、不花 token |
| 站点同步（可选） | 把已归档剧集推送到外部站点（`/api/site/*` 同步密钥） |

## 快速开始

**环境要求**：Python 3.9+（实测 3.13；只用标准库，无需 `pip install`）；ffmpeg / ffprobe（Windows 用脚本下载 9.1 essentials，Linux 用系统包）；现代浏览器。可选：Node.js 仅用于 `web/cdp-check.js` 浏览器验收，语种识别需要 whisper 模型。

```bash
# 1. 取代码
git clone https://github.com/xzkyon-byte/episode-404.git
cd episode-404

# 2. 下载不进仓库的大文件（Windows：ffmpeg 9.1 + whisper tiny 模型；Linux 可跳过 ffmpeg 用系统包）
python scripts/fetch_deps.py

# 3. 启动（Windows 也可双击 启动.cmd 走后台守护；pyserver/启动-python.cmd 为前台版）
python pyserver/run.py --port 8787 --out "D:/dramas"
```

打开 `http://127.0.0.1:8787/`：

1. **登录**：首次运行自动创建管理员 `admin`（用户名可用 `ADMIN_USER` 覆盖）。**没有固定口令**：设了 `ADMIN_PASS` 就用它，否则随机生成并在启动终端 / 日志里打印一次；登录后请立即在「用户管理」改密。不想开登录门可设 `LOGIN=0`。
2. **看目录 / 免费池**：左侧切换渠道；顶部可按收录日期 / 热度排序、搜索、翻页。
3. **解析下载**：粘贴剧目链接或 ID → 解析 → 选集下载；进度在「下载任务」。
4. **抓新热**：点右上角「抓新热」；绿灯=今天跑过，红灯=没跑，黄灯闪=正在跑。首次使用可先「抓全量」建立目录快照。
5. **配置令牌（示例采集网）**：在设置页填写站点令牌或账密（只写入本机数据目录，不入库）。

> 数据目录默认是项目里的 `web/`（`auth.json`、`library.json`、`users.json`、`catalog/` 等）；归档目录用 `--out` 指定或在网页里选择。想把数据目录放到别处、或配置代理 / 并发，设置 `deploy/env.example` 里列出的环境变量即可。

### Linux / 服务器最短路径

```bash
sudo apt-get install -y python3 ffmpeg        # 或 dnf install python3 ffmpeg
python3 pyserver/run.py --host 127.0.0.1 --port 8787 --out /srv/dramas
```

对外访问、Docker Compose、systemd、nginx、代理与排错见 [`deploy/README.md`](deploy/README.md)。

## 架构

单进程 Python 服务（`ThreadingHTTPServer`）+ 线程池任务；前端是单个 `web/index.html`（内嵌 CSS/JS）；数据落本地 JSON 文件；下载调用 ffmpeg。零第三方 Python 依赖（仅可选 SFTP 需要 `paramiko`）。

| 模块 | 职责 |
|---|---|
| `pyserver/app/server.py` | HTTP 路由、鉴权、静态页、所有 `/api/*` |
| `pyserver/app/channels/` | 渠道适配器：默认采集渠道 / `narto.py` / `yourchannel.py` + 注册表 |
| `pyserver/app/engine.py` | HLS 并发下载、AES 解密、本地 playlist、ffmpeg 转封装 |
| `pyserver/app/catalog.py` | 目录快照、排序 / 搜索缓存、抓全量、下架标记 |
| `pyserver/app/jobs.py` | 提取 / 下载 / 重试任务与进度 |
| `pyserver/app/store.py` / `site.py` / `sites.py` | 档案库、采集站协议、站点同步 |
| `pyserver/app/hotsync.py` / `tasks.py` | 抓新热、进程内定时任务 |
| `pyserver/app/users.py` / `auth.py` | 账号与会话、采集站令牌 |
| `pyserver/scripts/narto_daily.py` | Narto Hot/New 采集与日报 |
| `scripts/lang_detect.py` | 本地语种识别（可选） |
| `scripts/fetch_deps.py` | 下载 ffmpeg / whisper 模型（不进仓库的大文件） |
| `scripts/smoke_test.py` | 离线冒烟验收（临时数据目录起服务 + 登录 + 核心接口） |
| `web/index.html` / `login.html` | 前端单页与登录页 |
| `deploy/` | Dockerfile、compose、install.sh、systemd、nginx、env.example |
| `docs/` | 部署方案、第三方许可说明 |

### 项目结构

```text
episode-404/
├── pyserver/               # Python 服务（核心）
│   ├── app/                # 路由 / 渠道 / 引擎 / 目录 / 任务 / 账号
│   ├── scripts/            # 采集脚本（narto_daily 等）
│   ├── deploy/             # 旧版部署样例（与根 deploy/ 并存）
│   └── run.py              # 启动入口
├── web/                    # 前端页面 + 本地数据目录（运行期文件已 gitignore）
├── scripts/                # 命令行脚本、语种识别、依赖下载、冒烟验收
├── tools/whisper/          # whisper.cpp Windows 可执行文件（4MB，随仓库提供）
├── models/                 # whisper 模型（gitignore，由 fetch_deps.py 下载）
├── deploy/                 # 部署脚本与说明
├── docs/                   # 部署方案、第三方许可说明、README 资源
├── _daemon.py              # Windows 后台守护（启动.cmd 调用）
├── 启动.cmd                # Windows 一键后台启动
├── README.md               # 本文件（简体中文）
├── README.zh-TW.md / README.en.md / README.ja.md
└── LICENSE                 # MIT
```

## 安全与设计原则

- **默认登录**：`LOGIN=1` 时所有页面与 `/api/*`（除 ping / 登录 / 登录提示 / 封面等白名单）都要会话；角色分 `admin` / `operator` / `viewer`。
- **无固定默认口令**：首次运行的管理员口令随机生成，只在启动终端 / 日志打印一次；`/api/login-info` 只返回「是否仍为初始状态」，绝不回显口令；哈希存储（PBKDF2-HMAC-SHA256，26 万轮 + 每人独立随机盐）。
- **凭据不进仓库**：`web/auth.json`（站点令牌）、`web/users.json`（口令哈希与会话签名密钥）、`web/sites.json`（站点同步密钥）、`web/settings.json` 均被 `.gitignore` 排除；仓库里只有 `deploy/env.example` 占位。
- **只下授权免费集**：锁定集标记并跳过，不绕过付费；采集站点的空 `play_url` 走站点自身播放器补源接口，不伪造来源。
- **数据与隐私**：用户档案库、下载历史、目录快照、自动化日志默认只在本地；缺失字段不伪造（目录无数据时如实显示「已显示」而非总数）。
- **单进程约束**：下载队列、抓取进度、调度器都在进程内存里，禁止多副本 / 多 worker；Windows 守护用单实例互斥锁。
- **最小权限**：服务器模式可关闭 `/api/ls`、`/api/open`；`FS_ROOTS` 可限制网页浏览目录；上公网请设 `API_TOKEN` 并走反代 HTTPS。

## 开发与测试

```bash
# 语法检查（全部 Python 源码）
python -m compileall -q pyserver scripts tools/site_receiver.py

# 离线冒烟验收：临时数据目录起一份新服务，验证登录页、随机/指定初始口令不回显、会话、渠道、抓新热状态、档案库、设置
python scripts/smoke_test.py

# 可选：语种识别环境自检（需要先跑 fetch_deps.py 下模型；有 ffmpeg + whisper 即可）
python scripts/lang_detect.py --selftest
python scripts/lang_detect.py --lib --dry     # 只看不改（需要已有档案库）
```

- 冒烟脚本不访问外部站点、不下载、不改仓库数据；测试口令每次运行随机生成并通过 `ADMIN_PASS` 传给临时实例，结束自动清理临时目录。
- 需要真实浏览器的验收用 `web/cdp-check.js`（Chrome 以 `--remote-debugging-port=9333` 启动后运行，见 `pyserver/CHANNELS.md`）。
- 不要提交 `web/auth.json`、`web/users.json`、`web/library.json`、`web/catalog/` 等运行期文件；`.gitignore` 已覆盖。
- 本地数据目录与归档目录分离：归档默认 `~/Videos/短剧`（Windows）或 `~/dramas`（Linux/macOS），可用 `--out` 覆盖。

## 部署

- 推荐：单实例 + 仅监听 `127.0.0.1`，对外用 nginx / SSH 隧道 / Cloudflare Tunnel / Tailscale。
- Docker：`cd deploy && cp env.example .env && docker compose up -d --build`。
- systemd 一键：`sudo bash deploy/install.sh`（自动装 python3 / ffmpeg、建用户、装服务）。
- 环境变量（**不写值**）：监听（`HOST` / `PORT`）、访问口令（`API_TOKEN`）、登录与初始管理员（`LOGIN` / `ADMIN_USER` / `ADMIN_PASS` / `SESSION_DAYS`）、数据 / 归档 / 临时目录、ffmpeg 路径、出站代理（`PROXY` / `PROXY_RULES` / `NO_PROXY`）、并发与超时（`DL_CONCURRENCY` / `NET_TIMEOUT`）等；完整清单与默认值见 `deploy/env.example` 与 `pyserver/README.md`。
- 备份：数据目录（默认 `web/`）+ 归档根目录；容器部署看 `deploy/README.md` 第 8 节。
- 不要开多副本；不要把临时目录指回 `/tmp`（tmpfs 可能吃满内存，或被定时清理）。

## 文档

- [deploy/README.md](deploy/README.md) —— 服务器部署完整步骤（Docker / systemd / 反代 / 代理 / 排错 / 语种识别）
- [pyserver/README.md](pyserver/README.md) —— Python 版接口、账号、环境变量与已知限制
- [pyserver/CHANNELS.md](pyserver/CHANNELS.md) —— 渠道协议与「加一个新渠道要改哪几处」
- [docs/服务器部署改造方案.md](docs/服务器部署改造方案.md) —— 服务器化改造设计记录
- [docs/THIRD-PARTY-NOTICES.md](docs/THIRD-PARTY-NOTICES.md) —— 第三方组件与许可说明

## 作者与联系

> **如果这个项目正好解决了你的问题，别只点 Star —— 来聊两句。**
>
> 我是 Kyon，这个项目来自我们在短剧出海采集、归档与多来源适配里踩过的坑。加微信 [**Kyon9988**](docs/readme/wechat-qr.png)（点击看二维码），备注 **「短剧下载」+ 你想做的事**（例如：部署 / 二次开发 / 同行交流），我会直接发你：
>
> - 《从 0 到上线部署与避坑清单》（代理分流、限流、大快照与迁移）
> - 数据迁移清单与 `env.example` 配置模板
> - 后续版本更新与新渠道适配优先通知
>
> 不建群、不群发，只回复真正在做事的人。只想要源码的话，仓库里都有，不必加；想把这套东西真正用到自己的业务里，欢迎来对一下路子。

## 说明

- 本项目以 [MIT License](LICENSE) 开源；第三方组件遵循各自许可（ffmpeg 为 GPL，whisper.cpp 为 MIT，详见 [docs/THIRD-PARTY-NOTICES.md](docs/THIRD-PARTY-NOTICES.md)）。
- 仓库不包含：站点令牌与账号、用户档案库、下载历史、目录快照、自动化日志、真实设置、ffmpeg 二进制（211MB）、whisper 模型（78MB）。这些文件均可由程序首次运行生成，或用 `scripts/fetch_deps.py` / 页面设置重建。
- 本项目仅用于采集服务端已授权免费内容；请遵守来源站点条款与当地法律，不要用于绕过付费或版权保护。
