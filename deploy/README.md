# 部署到服务器

这套程序是 **单进程 + 线程池** 的 Python 服务（零第三方依赖，只要系统里有 ffmpeg），
所以部署本身很轻。真正要处理的只有四件事：**能访问、不掉线、视频能拖进度、数据不丢**。

---

## 0. 拿到机器第一件事：跑体检

**不用先决定买哪台、国内还是海外。** 装完系统（或买到机器）后，把代码传上去，执行：

```bash
bash deploy/preflight.sh
```

它纯只读、不装任何东西，30 秒内给出：

- 系统 / 架构（x86_64 还是 ARM）/ 几核几 G / 磁盘 / 时区
- python3 版本、ffmpeg 有没有、能不能用
- **三条上游逐条连通性**：dramlyx、narto、yourchannel + 两个 CDN
- 结论：要不要代理、建议的 `DL_CONCURRENCY`、建议的内存上限
- **一份可以直接复制的 `.env` 草案**（连口令都生成好了）

有代理的话再测一轮，一条命令看出代理到底行不行：

```bash
bash deploy/preflight.sh --proxy http://127.0.0.1:7890
```

判定口径（脚本里也是这套）：

| 返回 | 含义 | 该做什么 |
|---|---|---|
| `200/30x` | 通 | 什么都不用做 |
| `401/403/404` | **网络通**，只是要鉴权/被地区策略挡/路径不存在 | 通常没问题；403 而且换代理才通 → 是地区封锁，要代理 |
| `000` + 10s 超时 | 不通（DNS / TCP / TLS 任一环节） | 配代理，或换机器 |

> 为什么单独做这一步：这套程序 90% 的「部署失败」不是代码问题，而是
> 「境内机器连不上 dramlyx」或「有代理但程序没走代理」。这两个用 8 秒就能测出来，
> 不用装完、等下载失败再回头翻日志。

把 `preflight.sh` 的整段输出发回来，就能定死配置，不用你自己试参数。

> 顺带说一句：ReelShort 主站（`reelshort.com`）按国家封锁、大陆 IP 直连 403，但它的 CDN
> （`v-img/v-mps.crazymaplestudios.com`、`static.vyntagetv.com`）不封。所以 narto 渠道能正常用。

---

## 1. 选一种方式

| 方式 | 适合 | 一条命令 |
|---|---|---|
| **A. Docker Compose**（推荐） | 任何服务器，环境隔离，升级干净 | `cd deploy && docker compose up -d --build` |
| **B. 一键脚本** | 不想装 Docker，直接用 systemd | `sudo bash deploy/install.sh` |
| C. 手动 | 想自己控制每个细节 | 照 A/B 里的命令拆开做 |

两种方式都会给一个 **`Restart=always` / `restart: unless-stopped`** 的常驻进程——
这就是治「服务突然打不开」的正解：以前它挂在会话里跑，会话一回收进程就没了，没人拉起。

### 机器还没买？先按这张表决定要什么

| 你在哪 | 会遇到的问题 | 怎么配 |
|---|---|---|
| **境外**（香港/新加坡/日本/美国） | 上游直连通常没问题 | `.env` 里不配 `PROXY`，`HOST=127.0.0.1` + Cloudflare Tunnel 或 SSH 隧道 |
| **境内 + 有代理客户端** | dramlyx / narto 直连超时或 403 | `PROXY=http://127.0.0.1:7890`（或 socks5h），其余照常 |
| **境内 + 没代理** | 上游全不通，装了也白装 | 先解决出网：换境外机器、或在同机装 mihomo/clash、或用境外机器 `ssh -D` 做跳板 |
| **境内 + 不想备案** | 80/443 开不了 | Cloudflare Tunnel（出站连接，不用开端口） |
| **ARM 机器**（Oracle 免费 ARM 等） | 担心 ffmpeg / 镜像架构 | 都支持；Docker 多架构镜像直接拉，apt/dnf 也有 aarch64 包 |

`preflight.sh` 会把上面这些自动判出来，不用自己对着表猜。

---

## 2. 方式 A：Docker Compose

### 2.1 装 Docker（已经装了跳过）

```bash
curl -fsSL https://get.docker.com | sh
sudo systemctl enable --now docker
```

### 2.2 把代码传上去

在**你自己的电脑**上（Windows 用 Git Bash）：

```bash
cd ~/episode-404
rsync -av --exclude '__pycache__' --exclude 'web/*.json' --exclude 'tools' \
      ./ user@服务器IP:/opt/dramlyx-src/
```

或者更省事：打个 zip 传上去解压。**只需要这三样**：`pyserver/`、`web/index.html`、`deploy/`。

### 2.3 配口令，起服务

```bash
cd /opt/dramlyx-src/deploy
cp env.example .env
sed -i "s/^API_TOKEN=.*/API_TOKEN=$(openssl rand -hex 16)/" .env   # 自动生成口令
grep API_TOKEN .env                                                # 记下这串
mkdir -p data
docker compose up -d --build
docker compose logs -f          # 看到 open: http://0.0.0.0:8787/ 就好了，Ctrl+C 退出日志
```

浏览器打开：`http://服务器IP:8787/?k=<刚才那串口令>`（**第一次要带 `?k=`**，它会种 Cookie，之后直接开首页即可）

> 第一次构建要装 ffmpeg，大概 1~3 分钟；之后改代码只需 `docker compose up -d --build`，几秒。

### 2.4 数据在哪

`deploy/data/` 一个目录装下所有东西：

```
deploy/data/
├── library.json     档案（40 组那些）
├── auth.json        dramlyx 令牌 / Cookie
├── settings.json    归档根目录设置
├── catalog/         三渠道目录快照、抓新热台账
├── tmp/             分片临时区 + 封面缓存
└── dramas/          下载的剧：2026-12-09 剧名/第001集.mp4
```

**删掉容器、重建镜像都不影响它**。备份就 `tar czf` 这个目录。

---

## 3. 方式 B：一键脚本（systemd）

```bash
# 代码传到服务器任意目录，进项目根执行
sudo bash deploy/install.sh
```

脚本会做：装 `python3` + `ffmpeg` → 建 `dramlyx` 用户 → 代码同步到 `/opt/dramlyx` →
生成带随机口令的 `/opt/dramlyx/deploy/.env` → 装 systemd 服务并启动 → 打印访问地址。

目录约定：

| 路径 | 放什么 |
|---|---|
| `/opt/dramlyx` | 代码（只读，服务里 `ProtectSystem=strict`） |
| `/var/lib/dramlyx` | library.json / 令牌 / 临时分片 / 封面缓存 |
| `/srv/dramas` | 下载的剧 |

常用命令：

```bash
systemctl status dramlyx
journalctl -u dramlyx -f        # 实时日志
systemctl restart dramlyx
```

> 服务默认只听 `127.0.0.1:8787`。要从外网访问，见下一节（别直接把 HOST 改成 0.0.0.0 裸奔）。

---

## 4. 让它从外网访问（四选一）

**服务默认只听 `127.0.0.1:8787`，这是故意的**：先把服务跑稳定，对外暴露是独立的一步。
四种方式都不用改一行代码，只决定 `.env` 里 `HOST` 是不是 `0.0.0.0`。

| 方式 | 需要什么 | 适合 | 备案 |
|---|---|---|---|
| **SSH 隧道** | 一个 SSH 账号 | 自己用、临时看；最安全 | 不需要 |
| **Cloudflare Tunnel** | 一个域名（可免费）+ cloudflared | 境内机器、没有公网 IP、不想备案 | 不需要 |
| **Tailscale** | 装客户端、注册账号 | 多设备（手机/平板/公司电脑）看同一个库 | 不需要 |
| **nginx + 域名** | 公网 IP + 域名 + 证书 | 长期给别人用、要 HTTPS | **境内需备案** |

### 4.1 SSH 隧道（最安全，什么都不用改）

```bash
# 在你电脑上执行，保持这个窗口
ssh -N -L 8787:127.0.0.1:8787 user@服务器IP
# 然后本机浏览器开 http://127.0.0.1:8787/?k=<口令>
```

Windows 也可以用 `ssh -N -L 8787:127.0.0.1:8787 user@IP`（Win10+ 自带 OpenSSH）。

### 4.2 Cloudflare Tunnel（境内机器最省事，不需要公网 IP / 备案）

```bash
# 服务器上
curl -L -o cloudflared https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64
chmod +x cloudflared && sudo mv cloudflared /usr/local/bin/

# 临时用（给你一个随机的 trycloudflare.com 地址，重启就变）
cloudflared tunnel --url http://127.0.0.1:8787

# 长期用（绑自己的域名，重启不变）
cloudflared tunnel login
cloudflared tunnel create dramlyx
cloudflared tunnel route dns dramlyx drama.你的域名.com
cloudflared tunnel run --url http://127.0.0.1:8787 dramlyx
```

出站连接，所以**不需要开任何入站端口**、不需要公网 IP、不需要备案。
装成 systemd 服务让它常驻：`sudo cloudflared service install`。

### 4.3 Tailscale（自组内网，手机也能看）

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
# 然后用 tailscale ip -4 拿到的 100.x.y.z 访问： http://100.x.y.z:8787/?k=<口令>
```
这时 `.env` 要改成 `HOST=0.0.0.0`（或 `HOST=100.x.y.z`），否则只监听 127.0.0.1。

### 4.4 nginx 反代 + HTTPS（长期对外用）

```bash
sudo apt install -y nginx certbot python3-certbot-nginx
sudo cp deploy/nginx.conf /etc/nginx/conf.d/dramlyx.conf
sudo vi /etc/nginx/conf.d/dramlyx.conf     # 改 server_name、证书路径
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d 你的域名            # 自动签证书 + 加跳转
```

模板里已经处理了这套程序最需要的几个点：

- `proxy_buffering off` —— 不关的话视频要等下完一大块才开始播，表现为「转圈很久然后突然能看」；
- `Range` / `If-Range` 透传 —— 不传就拖不动进度条；
- 超时 3600s —— 下载一部剧几分钟，默认 60s 会中途 502；
- 首页 gzip —— 单文件 HTML 内嵌全部 JS，压完首屏快一截。

### 4.5 直接暴露 8787（能用，但不建议）

`.env` 里 `HOST=0.0.0.0` + 防火墙放行，**务必设 `API_TOKEN`**。没有 TLS，口令是明文传的。
境内云服务器还要在安全组里放行端口，且运营商侧 80/443 通常要备案——所以更推荐 4.2。

---

## 5. 把本地已有的档案搬过去

只要三个文件，**不用重下视频也能看到 40 组档案**：

```bash
# 本机（Windows Git Bash）
scp web/library.json web/auth.json user@服务器:/tmp/
```

放到对应位置：

| 方式 | 放哪 |
|---|---|
| Docker | `deploy/data/`（即容器里的 `/data`） |
| systemd | `/var/lib/dramlyx/` |

然后 `chown` 成服务用户（systemd 方式）：`sudo chown -R dramlyx:dramlyx /var/lib/dramlyx`

**⚠️ 一个坑**：`settings.json` 里记着 Windows 的 `outRoot: "D:/短剧"`，直接搬过去会让程序
往 `D:/短剧` 这个怪目录写。要么**不要搬它**，要么把内容改成 `{"outRoot": "/srv/dramas"}`
（Docker 则是 `/data/dramas`），或者干脆在网页「设置」里重新选一次目录。

视频文件本身可选。要搬就整目录搬，程序按「`日期 剧名 [渠道]`」认目录：

```bash
rsync -av --progress "/d/短剧/" user@服务器:/srv/dramas/
```

搬完在网页点一次「刷新档案」，`localCount` 会自动认出来。

---

## 6. 调优：让它跑得顺

### 6.1 按机器配置改 `.env`

| 配置 | `DL_CONCURRENCY` | `MemoryMax`（systemd） | 说明 |
|---|---|---|---|
| 1 核 1G | `2`～`3` | `1G` | 别开自动同步，同时只下一部 |
| 2 核 2G | `6`（默认） | `2G` | 常规够用 |
| 4 核 4G+ | `8` | `4G` | 可同时下两三部 |

`API_INTERVAL` **不要低于 0.6**：dramlyx 的 `/api/*` 是 120 次/60 秒，超了封 10 分钟（`429 / error code 1015`），
到时候整个界面都在报错，很容易误判成「代码坏了」。

### 6.2 出口代理（境内机器必看）

**只认 `PROXY`（新），`HTTPS_PROXY` 也兼容**。三种写法按场景选：

```bash
# ① 全部出站走一个 http 代理（Clash / mihomo 的混合端口最常见）
PROXY=http://127.0.0.1:7890

# ② socks5（需要 PySocks；socks5h = 让代理解析 DNS，境内 DNS 被污染时用这个）
PROXY=socks5h://127.0.0.1:7891

# ③ 只让部分域名走代理，CDN 直连（省代理流量，大文件尤其明显）
PROXY=http://127.0.0.1:7890
PROXY_RULES=narto-drama.com=socks5h://127.0.0.1:7891;*.crazymaplestudios.com=
#            └ 单独指定 ┘                                  └ 等号后留空 = 强制直连 ┘
```

规则细节：

- **分号分隔**，最长后缀优先；`域名=`（等号后留空）表示该域名强制直连。
- `NO_PROXY` 里本地地址（127.0.0.1 / localhost / ::1）和三个内网段是**恒定排除**的，
  所以服务自己探活不会绕进代理。
- 程序**不读**宿主机上遗留的 `ALL_PROXY`：`PROXY` 留空就是直连。
  这是故意的——不然一台机器上有历史代理变量，会在你不知情的时候接管全部流量。

改完 `systemctl restart dramlyx` / `docker compose restart`，然后：

```bash
# 看程序自己认为的出口配置（不发请求）
curl -s "http://127.0.0.1:8787/api/net?k=<口令>" | python3 -m json.tool

# 让它现测三条上游 + CDN（真的发请求，约 10 秒）
curl -s "http://127.0.0.1:8787/api/net?probe=1&k=<口令>" | python3 -m json.tool
```

返回里每条都有 `status`（HTTP 码）、`ms`（耗时）、`proxy`（这条走的代理还是直连）、
`error`。**这是判断「代理到底有没有生效」最快的方式**，比看日志强。

⚠️ **Docker 部署的坑**：容器里的 `127.0.0.1` 是容器自己。代理跑在宿主机时：

```bash
PROXY=http://host.docker.internal:7890        # compose.yaml 已加 host-gateway
# 或者写 docker0 网桥地址： ip -4 addr show docker0  （一般 172.17.0.1）
```
症状很好认：宿主机 `curl -x` 通，容器里全超时。**不要**在容器里写 `127.0.0.1:7890`。

### 6.3 磁盘

- 临时分片落在 `DATA_DIR/tmp`（不是 `/tmp`——有些发行版 `/tmp` 是内存盘，落几 G 分片会直接把机器搞崩，
  而且 `systemd-tmpfiles` 会定期清，下载中途被清就白下了）。
- 空间紧张时，`docker system prune -f` 清旧镜像，`/srv/dramas` 定期删看完的剧。

### 6.4 别做的事

| 别做 | 为什么 |
|---|---|
| `docker compose up --scale dramlyx=2` / gunicorn 多 worker | 任务状态（下载队列、抓取进度）在**进程内存**里，多副本会各算各的，界面一会儿有一会儿没有 |
| 把 `TMP_DIR` 指回 `/tmp` | 见 6.3 |
| 用 root 直接 `python run.py` 挂后台 | 没有自动重启，SSH 一断就没了；用 systemd 或 compose |
| 同时起两个实例占同一个端口 | 程序现在会自检并**拒绝启动**（Windows 上两层网卡都能绑成功，会把请求随机分给两边） |

---

## 7. 排错

| 现象 | 先查 | 处理 |
|---|---|---|
| 网页打不开 | `systemctl status dramlyx` / `docker compose ps`；`ss -ltnp \| grep 8787` | 服务没起看日志；起了但访问不到 → 防火墙/安全组/只听 127.0.0.1 |
| 启动打印「端口 8787 已经有服务在跑」 | 已有实例 | 这是**保护**，先停旧的：`ss -ltnp \| grep 8787` → `kill <pid>` |
| 首页 500 `index.html 不存在` | `DRAMLYX_INDEX` 指向哪 | 指到 `/opt/dramlyx/web/index.html`（Docker 镜像里是 `/app/web/index.html`） |
| 401「需要访问口令」 | 首次访问没带 `?k=` | 开 `/?k=<口令>` 一次即可 |
| 解析一直失败/超时 | `curl "/api/net?probe=1&k=<口令>"` 看是否可达 | 上游不可达 → 配 `PROXY`（6.2） |
| 配了代理还是不通 | `/api/net` 里 `net.proxy` 是不是空 | 空 = 没读到配置（`.env` 没被加载 / 改了没重启）；非空看 `probe[].error` |
| 只有某个渠道不通 | `PROXY_RULES` 是否把它排除成直连了 | 去掉那条规则或改成走代理 |
| `unknown url type: socks5` | 没装 PySocks | `pip3 install PySocks`，或把地址改成 `http://`（Clash 混合端口支持） |
| 容器里全部超时、宿主机正常 | 代理地址写成了 `127.0.0.1` | 改成 `host.docker.internal:7890` 或 `172.17.0.1`（见 6.2） |
| 解析报 429 | `API_INTERVAL` 太小 / 频繁点 | 等 10 分钟解封，`API_INTERVAL` 回到 0.6 |
| 点下载立刻失败 | `journalctl` 里有 `FileNotFoundError: ffmpeg` | 没装 ffmpeg，或 `FFMPEG_PATH` 指错 |
| 下载卡在 0% | `df -h` / 日志有无 403 | 磁盘满；或令牌过期（程序会自动重取，等一会） |
| 视频黑屏/报 `manifestParsingError` | 是不是直链剧 | 程序已按扩展名分流，若复现说明前端没刷新（看页脚「构建」戳） |
| 视频能播但拖不动 | nginx 是否透传 Range | 用 4.2 的模板 |
| 归档目录日期差一天 | `TZ` | `.env` 设 `TZ=Asia/Shanghai` |

---

## 8. 更新与备份

```bash
# Docker：传新代码后
cd /opt/dramlyx-src/deploy && docker compose up -d --build

# systemd：重跑安装脚本即可（会 rsync 新代码 + 重启，.env 保留）
sudo bash deploy/install.sh
```

```bash
# 备份（数据全在这一个目录）
tar czf dramlyx-$(date +%F).tgz -C /opt/dramlyx-src deploy/data
# 恢复：解回去，chown 成服务用户，重启
```

---

## 9. 语种识别（可选，不是服务的一部分）

档案库右上角那个 `CN` / `EN` / `JP` 角标。它**不调任何大模型、不联网、不花 token**，
本地跑一个 74MB 的 whisper.cpp tiny 模型听几段音频投票得出。

为什么需要它：源站的 `language` 字段本身经常是错的。yourchannel 上大量
「中文原声 + 英文字幕」的出海剧被标成 `language=0 / 英文`，标题简介也全英译，
照搬就错。只能直接听音频。

**它和服务是分开的**：主镜像不含 whisper，`docker compose up` 出来的服务照旧零依赖。
只有你要批量改角标时才需要下面这套。

### 9.1 先把模型拿下来（一次就够，74MB）

```bash
mkdir -p models
curl -L -o models/ggml-tiny.bin \
  https://hf-mirror.com/ggerganov/whisper.cpp/resolve/main/ggml-tiny.bin
```

`hf-mirror.com` 是 HuggingFace 的境内镜像；能直连 HF 的机器把域名换掉也行。

### 9.2 方式 A：Docker（推荐）

```bash
# 构建（会现场编译 whisper.cpp，约 3~6 分钟）
docker build -f deploy/Dockerfile.langdet -t dramlyx-langdet .

# 自检：先跑这个，一条命令看出缺什么
docker run --rm -v "$PWD/deploy/data:/data" -v "$PWD/models:/models" dramlyx-langdet --selftest

# 只看不改（先确认判得对）
docker run --rm -v "$PWD/deploy/data:/data" -v "$PWD/models:/models" dramlyx-langdet --lib --dry

# 真改
docker run --rm -v "$PWD/deploy/data:/data" -v "$PWD/models:/models" dramlyx-langdet --lib
```

容器直接改 `library.json`（走原子写），**不需要服务在跑，也不需要 API_TOKEN**。

### 9.3 方式 B：裸机（systemd 那套）

```bash
# 1) 编译 whisper.cpp（只要一个 whisper-cli 可执行文件）
git clone --depth 1 https://github.com/ggerganov/whisper.cpp /tmp/wc
cmake -S /tmp/wc -B /tmp/wc/build -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF
cmake --build /tmp/wc/build -j"$(nproc)" --target whisper-cli
sudo install -m755 /tmp/wc/build/bin/whisper-cli /usr/local/bin/whisper-cli

# 2) 自检
cd /opt/dramlyx-src
DRAMLYX_DATA=/opt/dramlyx/deploy/data \
WHISPER_MODEL=$PWD/models/ggml-tiny.bin \
python3 scripts/lang_detect.py --selftest

# 3) 跑
DRAMLYX_DATA=/opt/dramlyx/deploy/data WHISPER_MODEL=$PWD/models/ggml-tiny.bin \
python3 scripts/lang_detect.py --lib --dry
```

脚本**只用标准库**（不依赖 numpy / pywhispercpp / curl / requests），
所以系统 python3 直接跑就行，不用建虚拟环境。

> 想用 pip 那条路也可以：`pip install pywhispercpp`，脚本会自动优先用它（比 CLI 快一点）。
> 但它没有 aarch64 的预编译包，ARM 机器上会去编译源码，不如直接用 whisper-cli。

### 9.4 两个必须知道的限制

1. **别在服务器上跑全库**。一部剧 20~110 秒（要下载音频片段），5400 部就是几十小时，
   而且会和下载抢带宽。只跑档案库（`--lib`，通常几十到一百多条）才划算。
2. **`--dry` 先看一遍**。判错的典型是「某集片头是英文 recap」和「静音段」，
   前者靠多集加权投票压掉，后者靠能量检测挡掉，但偶尔还是会漏。改之前先 dry 看结果。

### 9.5 人工优先

前端点角标手动选的语种会标 `langManual: true`，自动检测**不会覆盖**它。
要强制重测加 `--force`。
