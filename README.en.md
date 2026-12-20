<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/readme/logo-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/readme/logo-light.svg">
    <img alt="EPISODE 404" src="docs/readme/logo-light.svg" width="360">
  </picture>
</p>

<p align="center">
  <a href="README.md">简体中文</a> · <a href="README.zh-TW.md">繁體中文</a> · <b>English</b> · <a href="README.ja.md">日本語</a>
</p>

<p align="center">
  <a href="#quick-start"><img src="https://img.shields.io/badge/Python-3.9%2B-0a84ff?style=flat-square" alt="Python 3.9+"></a>
  <a href="#quick-start"><img src="https://img.shields.io/badge/dependencies-0%20(stdlib)-5e5ce6?style=flat-square" alt="Zero third-party dependencies"></a>
  <a href="#companion-project">Companion Project</a> ·
  <a href="#feature-matrix"><img src="https://img.shields.io/badge/channels-3-0a84ff?style=flat-square" alt="3 channels"></a>
  <a href="#feature-matrix"><img src="https://img.shields.io/badge/catalog-660k%20entries-5e5ce6?style=flat-square" alt="660k catalog entries"></a>
  <a href="#deployment"><img src="https://img.shields.io/badge/deploy-Docker%20%7C%20systemd%20%7C%20Windows-111827?style=flat-square" alt="Deployment options"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-5e5ce6?style=flat-square" alt="MIT License"></a>
</p>

<p align="center"><b>EPISODE 404 · Self-hosted short-drama collection and archiving platform · multi-source resolving, catalog indexing, concurrent download, local archive.</b></p>

<p align="center">Short-drama free pools / trending discovery, episode selection, concurrent downloads and cover/synopsis archiving in one self-hosted service.<br>Built for personal use, small-team internal deployment and secondary development: single process, zero third-party dependencies, all data stays on your own disk.</p>

<p align="center">
  <a href="#quick-start">Quick Start</a> ·
  <a href="#core-capabilities">Core Capabilities</a> ·
  <a href="#feature-matrix">Feature Matrix</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#development-and-testing">Development and Testing</a> ·
  <a href="#deployment">Deployment</a> ·
  <a href="#documentation">Documentation</a> ·
  <a href="#author-and-contact">Contact</a>
</p>

---

EPISODE 404 (repository name `episode-404`, also known as the "short-drama downloader") is a self-hosted short-drama collection and archiving service. It folds capabilities that used to live in scattered scripts into a web console and a Python service: catalog and stream resolution for **3 source channels** (Example Source Site / Narto / YourChannel), a local catalog index of **660,000 entries** with trending sync, per-episode downloading with ffmpeg remuxing, an archive library that merges the same show across channels, accounts and roles, scheduled collection tasks, and optional local language detection.

Unlike a one-off script, the project is designed around **portable deployments and data you can take with you**: the core only depends on the Python standard library + ffmpeg, and the same code runs on Windows desktops and Linux servers with identical pages, APIs and data formats. Downloads land in a separate archive root (set via `--out` or environment variables) rather than inside the program directory; real keys, tokens, user data and catalog snapshots never enter version control.

> **`pyserver/` (Python) is the primary implementation**; the PowerShell version under `web/` and `scripts/*.ps1` is kept as a historical reference for protocols and legacy data compatibility. For server deployments, read [`deploy/README.md`](deploy/README.md).

<p align="center">
  <img src="docs/readme/preview.png" alt="EPISODE 404 console preview" width="860">
</p>

## Companion Project

Want a real site to show what you have archived? The companion repository **[LIN.CRAZY DORAMA](https://github.com/xzkyon-byte/lin-crazy-dorama)** is an independent Next.js 16 short-drama website: storefront browsing / search / details / playback, a minimal admin console, a local catalog and publication-contract ingestion. It can receive drama events pushed from EPISODE 404 (unpublished drafts by default, published manually) or run completely standalone — each repo deploys on its own with no shared data, and together they form a full "collect & archive + stream on a site" stack.

## Core Capabilities

### Multi-source channels and a unified catalog

- **Example Source Site (default channel)**: its free pool rotates hourly (`/api/free-pool`) and streams use AES-128 encrypted HLS; tokens or credentials are renewed automatically, and locked episodes are marked as such and skipped.
- **Narto**: a plaintext mirror of ReelShort with roughly 660,000 catalog entries across 11 languages, supporting Hot / New collection. When SSR leaves `play_url` empty, the site's own `refresh-source` endpoint resolves a fresh URL instead of treating the episode as locked.
- **YourChannel**: an anonymous API exposes the first N episodes in plaintext with no watermark; language, category and popularity sorting run locally over the whole catalog.
- The sidebar switches between channels; in the archive library, the same show from different channels is merged into one card where you can pick a variant.

### Resolve, download and archive

- Paste a drama link or bare ID to resolve it, see downloadable and locked episodes, then download one episode or the whole show.
- Concurrent HLS downloads (6 workers by default), AES-128 decryption, TS validation and lossless ffmpeg remux to MP4; failures retry automatically and progress is visible in real time.
- Archive layout: `<archive-root>/YYYY-MM-DD Show Title/` containing `封面.jpg`, `简介.txt` (Chinese/English sections) and `第001集.mp4`.
- Optional watermark removal (`delogo`) and embedded-subtitle retention policies; delisted shows sink to the bottom and get flagged.

### Trending sync and catalog index

- One-click "fetch trending": Narto collects its Hot / New tabs, Example Source Site takes the first N pages of `sort=hot`, and YourChannel takes the top 240 by popularity; results merge into the catalog snapshot and produce a daily report.
- The catalog snapshot supports `all` / `latest` / `hot` sorting, search, pagination and delisted filtering; large snapshots are cached so the home page and pagination respond in milliseconds.
- "Fetch full catalog" rebuilds the site index (Narto: about 27,500 pages / 660,000 entries, resumable).

### Accounts, automation and operations

- Login is enabled by default with `admin` / `operator` / `viewer` roles; PBKDF2 password hashing and HMAC stateless sessions survive restarts.
- **No fixed default password**: the first run generates a random admin password and prints it once in the startup log; you can also set `ADMIN_PASS` before the first start.
- In-process scheduled tasks (sidebar "Automation"), such as daily Narto collection, with per-task logs on disk.
- Site sync, server mode, reverse proxies, and three run modes: Docker / systemd / Windows background daemon.
- Optional local language detection (whisper.cpp tiny, offline, no LLM calls) that tags the archive with CN / EN / JP badges; manual overrides always win.

## Feature Matrix

### Channels (3)

| Channel | Free pool / catalog | Encryption and resolution | Notes |
|---|---|---|---|
| Example Source Site (default) | `/api/free-pool` rotates hourly | AES-128 HLS; streams without a KEY are treated as decoys and rejected | Requires a site token or credentials (entered in Settings, never committed) |
| Narto | ~660,000 catalog entries; 7 pages each for Hot / New | Plaintext m3u8 / direct mp4; empty SSR sources go through `refresh-source` | Only needs the site challenge cookie, no account |
| YourChannel | Anonymous API, ~5,700 titles in total | Plaintext m3u8 | Free when `serialNo < beginFeeNo` |

### Capability overview

| Capability | Description |
|---|---|
| Free pool / catalog browsing | Covers, episode counts, popularity and added dates per channel; search, sorting and pagination |
| Resolve and select | Detects the channel behind a link and lists downloadable vs. locked episodes; merges same-title shows across channels |
| Download engine | Concurrent HLS, AES decryption, resume/retry, direct-link Range requests, ffmpeg remux |
| Archive | Cover / synopsis / per-episode MP4, bilingual synopsis sections, optional watermark removal |
| Library | Extracted shows with per-episode URLs, downloaded markers and language badges (manually editable) |
| Trending / full fetch | Background threads with progress polling; failures never record a success date and can be retried |
| Automation | In-process scheduler (daily collection, etc.) with queryable logs |
| Login and accounts | Three roles; random initial password on first run; `LOGIN=0` disables login |
| Language detection (optional) | whisper.cpp tiny votes locally on audio; offline, no tokens spent |
| Site sync (optional) | Push archived shows to an external site (`/api/site/*` with a sync key) |

## Quick Start

**Requirements**: Python 3.9+ (tested on 3.13; standard library only, no `pip install`); ffmpeg / ffprobe (on Windows the helper script downloads 9.1 essentials, on Linux use your package manager); a modern browser. Optional: Node.js only for the `web/cdp-check.js` browser check; language detection needs the whisper model.

```bash
# 1. Get the code
git clone https://github.com/xzkyon-byte/episode-404.git
cd episode-404

# 2. Download large files that are not committed (Windows: ffmpeg 9.1 + whisper tiny model; Linux can skip ffmpeg and use the system package)
python scripts/fetch_deps.py

# 3. Start (on Windows you can also double-click 启动.cmd for the background daemon; pyserver/启动-python.cmd runs in the foreground)
python pyserver/run.py --port 8787 --out "D:/dramas"
```

Open `http://127.0.0.1:8787/`:

1. **Log in**: the first run creates the admin `admin` (override the username with `ADMIN_USER`). **There is no fixed password**: if `ADMIN_PASS` is set it is used, otherwise a random password is generated and printed once in the startup terminal / log. Change it in "Users" right after logging in. Set `LOGIN=0` to disable login entirely.
2. **Browse catalog / free pool**: switch channels in the sidebar; sort by added date or popularity, search and paginate from the top bar.
3. **Resolve and download**: paste a drama link or ID, resolve it, pick episodes and download; progress shows under "Downloads".
4. **Fetch trending**: click "Fetch Trending" at the top right; green = ran today, red = not run, blinking yellow = running. For a first run, use "Fetch Full Catalog" to build the catalog snapshot.
5. **Configure the token (Example Source Site)**: enter the site token or credentials on the Settings page (stored only in your local data directory, never committed).

> The data directory defaults to `web/` inside the project (`auth.json`, `library.json`, `users.json`, `catalog/`, etc.); set the archive root with `--out` or in the web UI. To relocate the data directory or configure proxies / concurrency, set the environment variables listed in `deploy/env.example`.

### Shortest path on Linux / servers

```bash
sudo apt-get install -y python3 ffmpeg        # or: dnf install python3 ffmpeg
python3 pyserver/run.py --host 127.0.0.1 --port 8787 --out /srv/dramas
```

Public access, Docker Compose, systemd, nginx, proxies and troubleshooting are covered in [`deploy/README.md`](deploy/README.md).

## Architecture

A single-process Python service (`ThreadingHTTPServer`) with a thread-pool for tasks; the frontend is a single `web/index.html` with inline CSS/JS; data lives in local JSON files; downloads shell out to ffmpeg. Zero third-party Python dependencies (only optional SFTP needs `paramiko`).

| Module | Responsibility |
|---|---|
| `pyserver/app/server.py` | HTTP routing, authentication, static pages, all `/api/*` endpoints |
| `pyserver/app/channels/` | Channel adapters: default source channel / `narto.py` / `yourchannel.py` + registry |
| `pyserver/app/engine.py` | Concurrent HLS downloads, AES decryption, local playlists, ffmpeg remux |
| `pyserver/app/catalog.py` | Catalog snapshots, sort / search caches, full fetch, delisted marking |
| `pyserver/app/jobs.py` | Extract / download / retry jobs and progress |
| `pyserver/app/store.py` / `site.py` / `sites.py` | Archive library, source-site protocol, site sync |
| `pyserver/app/hotsync.py` / `tasks.py` | Trending sync, in-process scheduler |
| `pyserver/app/users.py` / `auth.py` | Accounts and sessions, source-site tokens |
| `pyserver/scripts/narto_daily.py` | Narto Hot/New collection and daily reports |
| `scripts/lang_detect.py` | Local language detection (optional) |
| `scripts/fetch_deps.py` | Downloads ffmpeg / whisper model (large files not in the repo) |
| `scripts/smoke_test.py` | Offline smoke test (temp data dir + login + core APIs) |
| `web/index.html` / `login.html` | Single-page frontend and login page |
| `deploy/` | Dockerfile, compose, install.sh, systemd, nginx, env.example |
| `docs/` | Deployment notes and third-party notices |

### Project layout

```text
episode-404/
├── pyserver/               # Python service (core)
│   ├── app/                # routing / channels / engine / catalog / jobs / accounts
│   ├── scripts/            # collection scripts (narto_daily etc.)
│   ├── deploy/             # legacy deploy samples (alongside root deploy/)
│   └── run.py              # entry point
├── web/                    # frontend pages + local data dir (runtime files are gitignored)
├── scripts/                # CLI scripts, language detection, dependency fetch, smoke test
├── tools/whisper/          # whisper.cpp Windows binaries (4MB, shipped in the repo)
├── models/                 # whisper models (gitignored, downloaded by fetch_deps.py)
├── deploy/                 # deployment scripts and guides
├── docs/                   # deployment notes, third-party notices, README assets
├── _daemon.py              # Windows background daemon (called by 启动.cmd)
├── 启动.cmd                # one-click background start on Windows
├── README.md               # Simplified Chinese
├── README.zh-TW.md / README.en.md / README.ja.md
└── LICENSE                 # MIT
```

## Security and Design Principles

- **Login by default**: with `LOGIN=1`, every page and `/api/*` endpoint (except the ping / login / login-info / cover allowlist) requires a session; roles are `admin` / `operator` / `viewer`.
- **No fixed default password**: the first-run admin password is randomly generated and printed once to the startup terminal / log; `/api/login-info` only reports whether the account is still in its initial state and never echoes the password. Passwords are stored as PBKDF2-HMAC-SHA256 hashes (260,000 iterations, unique random salt per user).
- **Credentials never enter the repo**: `web/auth.json` (site token), `web/users.json` (password hashes and session signing key), `web/sites.json` (site sync keys) and `web/settings.json` are all excluded by `.gitignore`; the repo only ships the `deploy/env.example` template.
- **Authorized free episodes only**: locked episodes are flagged and skipped, never bypassed; empty `play_url` values are resolved through the source site's own player endpoint rather than fabricating a source.
- **Data and privacy**: library entries, download history, catalog snapshots and automation logs stay local by default; missing fields are never fabricated (an empty catalog reports "shown so far" rather than a made-up total).
- **Single-process constraint**: download queues, crawl progress and the scheduler live in process memory, so multiple replicas / workers are not supported; the Windows daemon uses a single-instance mutex.
- **Least privilege**: server mode can disable `/api/ls` and `/api/open`; `FS_ROOTS` restricts which directories the web UI can browse; set `API_TOKEN` and put HTTPS in front before exposing to the internet.

## Development and Testing

```bash
# Syntax check (all Python sources)
python -m compileall -q pyserver scripts tools/site_receiver.py

# Offline smoke test: boots a fresh instance on a temp data dir and checks the login page, non-echo of random/specified initial password, session, channels, trending status, library and settings
python scripts/smoke_test.py

# Optional: language-detection environment self-test (run fetch_deps.py first for the model; needs ffmpeg + whisper)
python scripts/lang_detect.py --selftest
python scripts/lang_detect.py --lib --dry     # inspect only, no writes (needs an existing library)
```

- The smoke test never touches external sites, downloads nothing and does not modify repository data; the test password is generated randomly on each run and passed to the temp instance via `ADMIN_PASS`, and the temp directory is cleaned up afterwards.
- For real-browser checks use `web/cdp-check.js` (start Chrome with `--remote-debugging-port=9333` first; see `pyserver/CHANNELS.md`).
- Never commit runtime files such as `web/auth.json`, `web/users.json`, `web/library.json` or `web/catalog/`; `.gitignore` already covers them.
- The data directory is separate from the archive root: archives default to `~/Videos/短剧` (Windows) or `~/dramas` (Linux/macOS) and can be overridden with `--out`.

## Deployment

- Recommended: a single instance bound to `127.0.0.1`, exposed through nginx / an SSH tunnel / Cloudflare Tunnel / Tailscale.
- Docker: `cd deploy && cp env.example .env && docker compose up -d --build`.
- systemd one-shot: `sudo bash deploy/install.sh` (installs python3 / ffmpeg, creates a user and installs the service).
- Environment variables (**names only**): listener (`HOST` / `PORT`), access token (`API_TOKEN`), login and initial admin (`LOGIN` / `ADMIN_USER` / `ADMIN_PASS` / `SESSION_DAYS`), data / archive / temp directories, ffmpeg path, outbound proxy (`PROXY` / `PROXY_RULES` / `NO_PROXY`), concurrency and timeouts (`DL_CONCURRENCY` / `NET_TIMEOUT`), and more. See `deploy/env.example` and `pyserver/README.md` for the full list and defaults.
- Backups: the data directory (default `web/`) plus the archive root; for containers see section 8 of `deploy/README.md`.
- Do not run multiple replicas; do not point the temp directory back at `/tmp` (tmpfs can exhaust memory or be cleaned up periodically).

## Documentation

- [deploy/README.md](deploy/README.md) — full server deployment guide (Docker / systemd / reverse proxy / proxy / troubleshooting / language detection)
- [pyserver/README.md](pyserver/README.md) — Python edition APIs, accounts, environment variables and known limits
- [pyserver/CHANNELS.md](pyserver/CHANNELS.md) — channel protocols and "what to touch when adding a channel"
- [docs/服务器部署改造方案.md](docs/服务器部署改造方案.md) — design notes for the server-oriented refactor
- [docs/THIRD-PARTY-NOTICES.md](docs/THIRD-PARTY-NOTICES.md) — third-party components and licenses

## Author and Contact

> **If this project solves a problem for you, don't just star it — come say hi.**
>
> I'm Kyon. This project grew out of the pitfalls we hit collecting, archiving and adapting multiple sources for overseas short dramas. Add me on WeChat [**Kyon9988**](docs/readme/wechat-qr.png) (click for the QR code) with the note **"短剧下载 + what you want to do"** (e.g. deployment / secondary development / industry chat), and I'll send you:
>
> - *From Zero to Production: Deployment and Pitfall Checklist* (proxy routing, rate limits, large snapshots and migration)
> - The data migration checklist and the `env.example` configuration template
> - Early notice of new releases and new channel adapters
>
> No group chats, no mass messages — I only reply to people actually building things. If you just want the source, it's all here and you don't need to add me; if you want to put this to work in your own business, let's compare notes.

## Notes

- Released under the [MIT License](LICENSE); third-party components keep their own licenses (ffmpeg is GPL, whisper.cpp is MIT — see [docs/THIRD-PARTY-NOTICES.md](docs/THIRD-PARTY-NOTICES.md)).
- Not included in the repo: site tokens and accounts, user libraries, download history, catalog snapshots, automation logs, real settings, the ffmpeg binaries (211MB) and the whisper model (78MB). All of these are generated on first run or can be rebuilt via `scripts/fetch_deps.py` and the Settings page.
- Use this project only to collect free content that the source server has authorized; follow each source site's terms and local laws, and never use it to bypass paywalls or copyright protection.
