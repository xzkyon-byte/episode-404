<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/readme/logo-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/readme/logo-light.svg">
    <img alt="EPISODE 404" src="docs/readme/logo-light.svg" width="360">
  </picture>
</p>

<p align="center">
  <a href="README.md">简体中文</a> · <b>繁體中文</b> · <a href="README.en.md">English</a> · <a href="README.ja.md">日本語</a>
</p>

<p align="center">
  <a href="#快速開始"><img src="https://img.shields.io/badge/Python-3.9%2B-0a84ff?style=flat-square" alt="Python 3.9+"></a>
  <a href="#快速開始"><img src="https://img.shields.io/badge/dependencies-0%20(stdlib)-5e5ce6?style=flat-square" alt="零第三方相依"></a>
  <a href="#配套專案">配套專案</a> ·
  <a href="#功能矩陣"><img src="https://img.shields.io/badge/channels-3-0a84ff?style=flat-square" alt="3 個頻道"></a>
  <a href="#功能矩陣"><img src="https://img.shields.io/badge/catalog-66%20萬筆-5e5ce6?style=flat-square" alt="目錄 66 萬筆"></a>
  <a href="#部署"><img src="https://img.shields.io/badge/deploy-Docker%20%7C%20systemd%20%7C%20Windows-111827?style=flat-square" alt="部署方式"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-5e5ce6?style=flat-square" alt="MIT License"></a>
</p>

<p align="center"><b>EPISODE 404 · 自託管短劇採集與歸檔平台 · 多來源解析、目錄索引、並發下載、本機歸檔。</b></p>

<p align="center">把短劇免費池 / 熱榜發掘、解析選集、並發下載、封面與簡介歸檔收進一個自託管服務。<br>面向個人自用、小團隊內部部署與二次開發：單一行程、零第三方相依、資料全部落在自己的磁碟上。</p>

<p align="center">
  <a href="#快速開始">快速開始</a> ·
  <a href="#核心能力">核心能力</a> ·
  <a href="#功能矩陣">功能矩陣</a> ·
  <a href="#架構">架構</a> ·
  <a href="#開發與測試">開發與測試</a> ·
  <a href="#部署">部署</a> ·
  <a href="#文件">文件</a> ·
  <a href="#作者與聯絡">聯絡作者</a>
</p>

---

EPISODE 404（倉庫名 `episode-404`，內部也稱「短劇下載器」）是一套自託管的短劇採集與歸檔服務。它把原本散落在多個腳本裡的能力收進一個網頁後台和一套 Python 服務：**3 個來源頻道**（範例採集網 / Narto / YourChannel）的目錄與取址、**66 萬筆**本機目錄索引與抓新熱、逐集下載與 ffmpeg 轉封裝、檔案庫與同名劇跨頻道合併、帳號權限、定時採集任務，以及可選的本機語種辨識。

和「寫個腳本一把梭」不同，這個專案從設計上就是 **伺服器可遷移、資料可帶著走** 優先：核心只相依 Python 標準庫 + ffmpeg，Windows 本機與 Linux 伺服器跑同一套程式碼；頁面、介面、資料檔格式完全一致。下載產物預設落在獨立歸檔目錄（可用 `--out` 或環境變數指定），不寫進程式目錄；真正的金鑰、權杖、使用者資料與目錄快照都不進版本庫。

> 現行主力是 **`pyserver/`（Python 版）**；`web/` + `scripts/*.ps1` 裡的 PowerShell 版是歷史實作，仍保留作為協定參考與舊資料相容。部署到伺服器請直接看 [`deploy/README.md`](deploy/README.md)。

<p align="center">
  <img src="docs/readme/preview.png" alt="EPISODE 404 介面預覽" width="860">
</p>

## 配套專案

採集與歸檔之後，想讓內容直接有一個可存取的站點？配套倉庫 **[LIN.CRAZY DORAMA](https://github.com/xzkyon-byte/lin-crazy-dorama)** 是一套獨立的 Next.js 16 短劇網站：前台瀏覽 / 搜尋 / 詳情 / 播放、最小營運後台、本機劇庫與發布契約接入。它可以直接接收 EPISODE 404 推送的劇集事件（預設下架、人工發布），也可以脫離 404 獨立運行——兩個倉庫各自部署、資料互不依賴，按需組合成「採集歸檔 + 站點播放」的一整套。

## 核心能力

### 多來源頻道與統一目錄

- **範例採集網（預設頻道）**：主站免費池每小時輪換（`/api/free-pool`），AES-128 加密 HLS；支援權杖 / 帳密自動續期，鎖定集如實標記並略過。
- **Narto**：ReelShort 明文鏡像站，目錄約 66 萬筆（11 語種），支援 Hot / New 熱榜採集；SSR 裡 `play_url` 為空時走站點自己的 `refresh-source` 補源，不再誤判為鎖定。
- **YourChannel**：匿名 API 可直取前 N 集，明文無浮水印；支援依語種、分類、熱度在本機整庫排序。
- 前端側欄依頻道切換；同名劇在檔案庫裡跨頻道合併成一張卡片，可切換版本。

### 解析、下載與歸檔

- 貼上劇目連結 / 裸 ID 即可解析，顯示可下載集數與鎖定集；支援逐集或整部下載。
- HLS 並發下載（預設 6 路）、AES-128 解密、TS 校驗、ffmpeg 無損轉封裝為 MP4；失敗自動重試，任務進度即時可見。
- 歸檔規範：`<歸檔根>/YYYY-MM-DD 劇名/`，內含 `封面.jpg`、`簡介.txt`（中英分區）、`第001集.mp4`。
- 可選去浮水印（`delogo`）與內嵌字幕保留策略；已下架劇目自動沉底並標記。

### 抓新熱與目錄索引

- 一鍵「抓新熱」：Narto 抓 Hot / New 分欄，範例採集網取 `sort=hot` 前 N 頁，YourChannel 取熱度前 240；結果併入目錄快照並產生當日報表。
- 目錄快照支援 `all` / `latest` / `hot` 三種排序、搜尋、分頁與已下架過濾；大快照具備快取，首頁 / 翻頁毫秒級。
- 「抓全量」可重建整站目錄（Narto 約 2.75 萬頁 / 66 萬筆，支援續抓點）。

### 帳號、自動化與維運

- 預設開啟登入：`admin` / `operator` / `viewer` 三種角色；PBKDF2 密碼雜湊、HMAC 無狀態工作階段，重啟不掉線。
- **沒有固定預設密碼**：首次啟動隨機產生管理員初始密碼，只在啟動日誌列印一次；也可在啟動前用 `ADMIN_PASS` 指定。
- 行程內定時任務（側欄「自動化」）：例如 Narto 每日採集，日誌依任務落盤。
- 支援站點同步、伺服器模式、反向代理、Docker / systemd / Windows 守護行程三種執行方式。
- 可選本機語種辨識（whisper.cpp tiny，不連網、不呼叫大型模型），為檔案庫加上 CN / EN / JP 等角標；人工標記優先。

## 功能矩陣

### 頻道（3）

| 頻道 | 免費池 / 目錄 | 加密與取址 | 備註 |
|---|---|---|---|
| 範例採集網（預設頻道） | `/api/free-pool` 每小時換批 | AES-128 HLS；無 KEY 的串流判定為誘餌並拒絕 | 需要站點權杖或帳密（在設定頁填寫，不進倉庫） |
| Narto | 目錄約 66 萬筆；Hot / New 各 7 頁 | 明文 m3u8 / 直連 mp4；SSR 空源走 `refresh-source` 補源 | 只需要站點挑戰 cookie，無需帳號 |
| YourChannel | 匿名 API，全集目錄約 5700 部 | 明文 m3u8 | 免費判定 `serialNo < beginFeeNo` |

### 能力一覽

| 能力 | 說明 |
|---|---|
| 免費池 / 目錄瀏覽 | 依頻道顯示封面、集數、熱度、收錄日期；支援搜尋、排序、分頁 |
| 解析與選集 | 辨識連結所屬頻道，回傳可下載集與鎖定集；支援跨頻道同名合併 |
| 下載引擎 | HLS 並發、AES 解密、中斷重試、直連 Range、ffmpeg 轉封裝 |
| 歸檔 | 封面 / 簡介 / 逐集 MP4；簡介中英分區；可選去浮水印 |
| 檔案庫 | 已擷取劇集與逐集網址、已下載標記、語種角標（可人工修正） |
| 抓新熱 / 抓全量 | 背景執行緒 + 進度輪詢；失敗不寫成功日期，紅燈可重試 |
| 自動化 | 行程內排程（每日採集等），日誌可查 |
| 登入與帳號 | 三種角色；首次啟動隨機產生初始密碼；支援 `LOGIN=0` 關閉登入 |
| 語種辨識（可選） | whisper.cpp tiny 在本機聽音訊投票，不連網、不消耗 token |
| 站點同步（可選） | 把已歸檔劇集推送到外部站點（`/api/site/*` 同步金鑰） |

## 快速開始

**環境需求**：Python 3.9+（實測 3.13；只用標準庫，無需 `pip install`）；ffmpeg / ffprobe（Windows 用腳本下載 9.1 essentials，Linux 用系統套件）；現代瀏覽器。可選：Node.js 僅用於 `web/cdp-check.js` 瀏覽器驗收，語種辨識需要 whisper 模型。

```bash
# 1. 取得程式碼
git clone https://github.com/xzkyon-byte/episode-404.git
cd episode-404

# 2. 下載不進倉庫的大檔案（Windows：ffmpeg 9.1 + whisper tiny 模型；Linux 可略過 ffmpeg 改用系統套件）
python scripts/fetch_deps.py

# 3. 啟動（Windows 也可雙擊 启动.cmd 走背景守護；pyserver/启动-python.cmd 為前景版）
python pyserver/run.py --port 8787 --out "D:/dramas"
```

開啟 `http://127.0.0.1:8787/`：

1. **登入**：首次啟動自動建立管理員 `admin`（使用者名稱可用 `ADMIN_USER` 覆寫）。**沒有固定密碼**：設了 `ADMIN_PASS` 就用它，否則隨機產生並在啟動終端 / 日誌列印一次；登入後請立即在「使用者管理」修改密碼。不想開登入門可設 `LOGIN=0`。
2. **看目錄 / 免費池**：左側切換頻道；頂部可依收錄日期 / 熱度排序、搜尋、翻頁。
3. **解析下載**：貼上劇目連結或 ID → 解析 → 選集下載；進度在「下載任務」。
4. **抓新熱**：點右上角「抓新熱」；綠燈=今天跑過，紅燈=沒跑，黃燈閃=正在跑。首次使用可先「抓全量」建立目錄快照。
5. **設定權杖（範例採集網）**：在設定頁填寫站點權杖或帳密（只寫入本機資料目錄，不進倉庫）。

> 資料目錄預設是專案裡的 `web/`（`auth.json`、`library.json`、`users.json`、`catalog/` 等）；歸檔目錄用 `--out` 指定或在網頁裡選擇。想把資料目錄放到別處、或設定代理 / 並發，設定 `deploy/env.example` 裡列出的環境變數即可。

### Linux / 伺服器最短路徑

```bash
sudo apt-get install -y python3 ffmpeg        # 或 dnf install python3 ffmpeg
python3 pyserver/run.py --host 127.0.0.1 --port 8787 --out /srv/dramas
```

對外存取、Docker Compose、systemd、nginx、代理與除錯見 [`deploy/README.md`](deploy/README.md)。

## 架構

單一行程 Python 服務（`ThreadingHTTPServer`）+ 執行緒池任務；前端是單一 `web/index.html`（內嵌 CSS/JS）；資料落本機 JSON 檔；下載呼叫 ffmpeg。零第三方 Python 相依（僅可選 SFTP 需要 `paramiko`）。

| 模組 | 職責 |
|---|---|
| `pyserver/app/server.py` | HTTP 路由、驗證、靜態頁、所有 `/api/*` |
| `pyserver/app/channels/` | 頻道轉接器：預設採集頻道 / `narto.py` / `yourchannel.py` + 註冊表 |
| `pyserver/app/engine.py` | HLS 並發下載、AES 解密、本機 playlist、ffmpeg 轉封裝 |
| `pyserver/app/catalog.py` | 目錄快照、排序 / 搜尋快取、抓全量、下架標記 |
| `pyserver/app/jobs.py` | 擷取 / 下載 / 重試任務與進度 |
| `pyserver/app/store.py` / `site.py` / `sites.py` | 檔案庫、採集站協定、站點同步 |
| `pyserver/app/hotsync.py` / `tasks.py` | 抓新熱、行程內定時任務 |
| `pyserver/app/users.py` / `auth.py` | 帳號與工作階段、採集站權杖 |
| `pyserver/scripts/narto_daily.py` | Narto Hot/New 採集與日報 |
| `scripts/lang_detect.py` | 本機語種辨識（可選） |
| `scripts/fetch_deps.py` | 下載 ffmpeg / whisper 模型（不進倉庫的大檔案） |
| `scripts/smoke_test.py` | 離線冒煙驗收（暫存資料目錄啟動服務 + 登入 + 核心介面） |
| `web/index.html` / `login.html` | 前端單頁與登入頁 |
| `deploy/` | Dockerfile、compose、install.sh、systemd、nginx、env.example |
| `docs/` | 部署方案、第三方授權說明 |

### 專案結構

```text
episode-404/
├── pyserver/               # Python 服務（核心）
│   ├── app/                # 路由 / 頻道 / 引擎 / 目錄 / 任務 / 帳號
│   ├── scripts/            # 採集腳本（narto_daily 等）
│   ├── deploy/             # 舊版部署範例（與根目錄 deploy/ 並存）
│   └── run.py              # 啟動入口
├── web/                    # 前端頁面 + 本機資料目錄（執行期檔案已 gitignore）
├── scripts/                # 命令列腳本、語種辨識、相依下載、冒煙驗收
├── tools/whisper/          # whisper.cpp Windows 執行檔（4MB，隨倉庫提供）
├── models/                 # whisper 模型（gitignore，由 fetch_deps.py 下載）
├── deploy/                 # 部署腳本與說明
├── docs/                   # 部署方案、第三方授權說明、README 資源
├── _daemon.py              # Windows 背景守護（启动.cmd 呼叫）
├── 启动.cmd                # Windows 一鍵背景啟動
├── README.md               # 簡體中文
├── README.zh-TW.md         # 本檔案（繁體中文）
├── README.en.md / README.ja.md
└── LICENSE                 # MIT
```

## 安全與設計原則

- **預設登入**：`LOGIN=1` 時所有頁面與 `/api/*`（除 ping / 登入 / 登入提示 / 封面等白名單）都要工作階段；角色分 `admin` / `operator` / `viewer`。
- **無固定預設密碼**：首次啟動的管理員密碼隨機產生，只在啟動終端 / 日誌列印一次；`/api/login-info` 只回傳「是否仍為初始狀態」，絕不回顯密碼；雜湊儲存（PBKDF2-HMAC-SHA256，26 萬輪 + 每人獨立隨機鹽）。
- **憑證不進倉庫**：`web/auth.json`（站點權杖）、`web/users.json`（密碼雜湊與工作階段簽章金鑰）、`web/sites.json`（站點同步金鑰）、`web/settings.json` 均被 `.gitignore` 排除；倉庫裡只有 `deploy/env.example` 佔位。
- **只下載授權免費集**：鎖定集標記並略過，不繞過付費；採集站點的空 `play_url` 走站點自身播放器補源介面，不偽造來源。
- **資料與隱私**：使用者檔案庫、下載歷史、目錄快照、自動化日誌預設只在本地；缺失欄位不偽造（目錄無資料時如實顯示「已顯示」而非總數）。
- **單一行程限制**：下載佇列、抓取進度、排程器都在行程記憶體裡，禁止多副本 / 多 worker；Windows 守護使用單一實例互斥鎖。
- **最小權限**：伺服器模式可關閉 `/api/ls`、`/api/open`；`FS_ROOTS` 可限制網頁瀏覽目錄；上公網請設 `API_TOKEN` 並走反向代理 HTTPS。

## 開發與測試

```bash
# 語法檢查（全部 Python 原始碼）
python -m compileall -q pyserver scripts tools/site_receiver.py

# 離線冒煙驗收：暫存資料目錄啟動一份新服務，驗證登入頁、隨機/指定初始密碼不回顯、工作階段、頻道、抓新熱狀態、檔案庫、設定
python scripts/smoke_test.py

# 可選：語種辨識環境自檢（需要先跑 fetch_deps.py 下模型；有 ffmpeg + whisper 即可）
python scripts/lang_detect.py --selftest
python scripts/lang_detect.py --lib --dry     # 只看不改（需要已有檔案庫）
```

- 冒煙腳本不存取外部站點、不下載、不改倉庫資料；測試密碼每次執行隨機產生並透過 `ADMIN_PASS` 傳給暫存實例，結束自動清理暫存目錄。
- 需要真實瀏覽器的驗收用 `web/cdp-check.js`（Chrome 以 `--remote-debugging-port=9333` 啟動後執行，見 `pyserver/CHANNELS.md`）。
- 不要提交 `web/auth.json`、`web/users.json`、`web/library.json`、`web/catalog/` 等執行期檔案；`.gitignore` 已涵蓋。
- 本機資料目錄與歸檔目錄分離：歸檔預設 `~/Videos/短剧`（Windows）或 `~/dramas`（Linux/macOS），可用 `--out` 覆寫。

## 部署

- 推薦：單一實例 + 僅監聽 `127.0.0.1`，對外用 nginx / SSH 隧道 / Cloudflare Tunnel / Tailscale。
- Docker：`cd deploy && cp env.example .env && docker compose up -d --build`。
- systemd 一鍵：`sudo bash deploy/install.sh`（自動安裝 python3 / ffmpeg、建立使用者、安裝服務）。
- 環境變數（**不寫值**）：監聽（`HOST` / `PORT`）、存取權杖（`API_TOKEN`）、登入與初始管理員（`LOGIN` / `ADMIN_USER` / `ADMIN_PASS` / `SESSION_DAYS`）、資料 / 歸檔 / 暫存目錄、ffmpeg 路徑、對外代理（`PROXY` / `PROXY_RULES` / `NO_PROXY`）、並發與逾時（`DL_CONCURRENCY` / `NET_TIMEOUT`）等；完整清單與預設值見 `deploy/env.example` 與 `pyserver/README.md`。
- 備份：資料目錄（預設 `web/`）+ 歸檔根目錄；容器部署看 `deploy/README.md` 第 8 節。
- 不要開多副本；不要把暫存目錄指回 `/tmp`（tmpfs 可能吃滿記憶體，或被定時清理）。

## 文件

- [deploy/README.md](deploy/README.md) —— 伺服器部署完整步驟（Docker / systemd / 反向代理 / 代理 / 除錯 / 語種辨識）
- [pyserver/README.md](pyserver/README.md) —— Python 版介面、帳號、環境變數與已知限制
- [pyserver/CHANNELS.md](pyserver/CHANNELS.md) —— 頻道協定與「新增一個頻道要改哪裡」
- [docs/服务器部署改造方案.md](docs/服务器部署改造方案.md) —— 伺服器化改造設計紀錄
- [docs/THIRD-PARTY-NOTICES.md](docs/THIRD-PARTY-NOTICES.md) —— 第三方元件與授權說明

## 作者與聯絡

> **如果這個專案正好解決了你的問題，別只點 Star —— 來聊兩句。**
>
> 我是 Kyon，這個專案來自我們在短劇出海採集、歸檔與多來源適配裡踩過的坑。加微信 [**Kyon9988**](docs/readme/wechat-qr.png)（點擊看 QR Code），備註 **「短劇下載」+ 你想做的事**（例如：部署 / 二次開發 / 同行交流），我會直接發你：
>
> - 《從 0 到上線部署與避坑清單》（代理分流、限流、大快照與遷移）
> - 資料遷移清單與 `env.example` 設定範本
> - 後續版本更新與新頻道適配優先通知
>
> 不建群、不群發，只回覆真正在做事的人。只想要原始碼的話，倉庫裡都有，不必加；想把這套東西真正用到自己的業務裡，歡迎來對一下路子。

## 說明

- 本專案以 [MIT License](LICENSE) 開源；第三方元件遵循各自授權（ffmpeg 為 GPL，whisper.cpp 為 MIT，詳見 [docs/THIRD-PARTY-NOTICES.md](docs/THIRD-PARTY-NOTICES.md)）。
- 倉庫不包含：站點權杖與帳號、使用者檔案庫、下載歷史、目錄快照、自動化日誌、真實設定、ffmpeg 二進位檔（211MB）、whisper 模型（78MB）。這些檔案均可由程式首次啟動產生，或用 `scripts/fetch_deps.py` / 頁面設定重建。
- 本專案僅用於採集伺服器端已授權的免費內容；請遵守來源站點條款與當地法律，不要用於繞過付費或著作權保護。
