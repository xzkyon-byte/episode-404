<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/readme/logo-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/readme/logo-light.svg">
    <img alt="EPISODE 404" src="docs/readme/logo-light.svg" width="360">
  </picture>
</p>

<p align="center">
  <a href="README.md">简体中文</a> · <a href="README.zh-TW.md">繁體中文</a> · <a href="README.en.md">English</a> · <b>日本語</b>
</p>

<p align="center">
  <a href="#クイックスタート"><img src="https://img.shields.io/badge/Python-3.9%2B-0a84ff?style=flat-square" alt="Python 3.9+"></a>
  <a href="#クイックスタート"><img src="https://img.shields.io/badge/dependencies-0%20(stdlib)-5e5ce6?style=flat-square" alt="外部依存なし"></a>
  <a href="#関連プロジェクト">関連プロジェクト</a> ·
  <a href="#機能マトリクス"><img src="https://img.shields.io/badge/channels-3-0a84ff?style=flat-square" alt="3 チャネル"></a>
  <a href="#機能マトリクス"><img src="https://img.shields.io/badge/catalog-66%20万件-5e5ce6?style=flat-square" alt="カタログ 66 万件"></a>
  <a href="#デプロイ"><img src="https://img.shields.io/badge/deploy-Docker%20%7C%20systemd%20%7C%20Windows-111827?style=flat-square" alt="デプロイ方法"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-5e5ce6?style=flat-square" alt="MIT License"></a>
</p>

<p align="center"><b>EPISODE 404 · セルフホスト型ショートドラマ収集・アーカイブ基盤 · マルチソース解析、カタログ索引、並列ダウンロード、ローカルアーカイブ。</b></p>

<p align="center">ショートドラマの無料プール / トレンド発見、エピソード選択、並列ダウンロード、カバー画像とあらすじのアーカイブを 1 つのセルフホストサービスにまとめました。<br>個人利用・小規模チームの社内運用・二次開発向け：単一プロセス、外部依存ゼロ、データはすべて自分のディスクに保存されます。</p>

<p align="center">
  <a href="#クイックスタート">クイックスタート</a> ·
  <a href="#コア機能">コア機能</a> ·
  <a href="#機能マトリクス">機能マトリクス</a> ·
  <a href="#アーキテクチャ">アーキテクチャ</a> ·
  <a href="#開発とテスト">開発とテスト</a> ·
  <a href="#デプロイ">デプロイ</a> ·
  <a href="#ドキュメント">ドキュメント</a> ·
  <a href="#作者と連絡先">連絡先</a>
</p>

---

EPISODE 404（リポジトリ名 `episode-404`、社内では「ショートドラマダウンローダー」とも呼ばれます）は、セルフホスト型のショートドラマ収集・アーカイブサービスです。かつて複数のスクリプトに散らばっていた機能を、Web コンソールと Python サービスにまとめました。**3 つの取得元チャネル**（サンプル収集サイト / Narto / YourChannel）のカタログと URL 解決、**66 万件**のローカルカタログ索引とトレンド取得、エピソード単位のダウンロードと ffmpeg によるリマックス、同名作品をチャネル横断で統合するライブラリ、アカウントと権限、定時収集タスク、そしてオプションのローカル言語判定を備えています。

使い捨てスクリプトとは違い、このプロジェクトは **サーバー移行しやすく、データを持ち運べる** ことを最初から重視しています。コアの依存は Python 標準ライブラリ + ffmpeg のみで、Windows のローカル環境と Linux サーバーで同じコードが動き、画面・API・データファイル形式も完全に一致します。ダウンロード結果は独立したアーカイブディレクトリ（`--out` または環境変数で指定）に保存され、プログラムディレクトリには書き込みません。本当の鍵・トークン・ユーザーデータ・カタログスナップショットはリポジトリに入りません。

> メイン実装は **`pyserver/`（Python 版）** です。`web/` と `scripts/*.ps1` の PowerShell 版は歴史的な実装で、プロトコルの参考および旧データとの互換のために残しています。サーバーへのデプロイは [`deploy/README.md`](deploy/README.md) を参照してください。

<p align="center">
  <img src="docs/readme/preview.png" alt="EPISODE 404 画面プレビュー" width="860">
</p>

## 関連プロジェクト

収集・アーカイブしたコンテンツをすぐに見られるサイトにしたい場合は、関連リポジトリ **[LIN.CRAZY DORAMA](https://github.com/xzkyon-byte/lin-crazy-dorama)** をご利用ください。独立した Next.js 16 のショートドラマサイトで、フロントの閲覧 / 検索 / 詳細 / 再生、最小限の管理画面、ローカル劇庫、公開契約による取り込みを備えています。EPISODE 404 からプッシュされた作品イベントを受け取ることも（既定は非公開、運営が手動で公開）、404 なしで単独運用することもできます。2 つのリポジトリはそれぞれ独立してデプロイでき、データも共有しません。必要に応じて「収集・アーカイブ + サイト再生」の一式として組み合わせて使えます。

## コア機能

### マルチソースチャネルと統一カタログ

- **サンプル収集サイト（デフォルトチャネル）**：無料プールが 1 時間ごとに切り替わり（`/api/free-pool`）、AES-128 暗号化 HLS を使用。トークン / アカウント認証の自動更新に対応し、ロックされたエピソードはそのまま表示してスキップします。
- **Narto**：ReelShort の平文ミラーサイトで、カタログは約 66 万件（11 言語）。Hot / New のトレンド収集に対応。SSR で `play_url` が空の場合は、サイト自身の `refresh-source` で URL を補完し、ロック扱いにはしません。
- **YourChannel**：匿名 API から先頭 N エピソードを平文・透かしなしで取得可能。言語・カテゴリ・人気順の並べ替えはローカルで全件に対して行います。
- サイドバーでチャネルを切り替えられます。ライブラリでは同名作品がチャネル横断で 1 枚のカードに統合され、バージョンを切り替えられます。

### 解析・ダウンロード・アーカイブ

- 作品リンクまたは ID を貼るだけで解析し、ダウンロード可能なエピソードとロックされたエピソードを表示。1 話ずつでも作品全体でもダウンロードできます。
- HLS 並列ダウンロード（既定 6 並列）、AES-128 復号、TS 検証、ffmpeg によるロスレス MP4 リマックス。失敗時は自動リトライし、進捗はリアルタイムに表示されます。
- アーカイブ規則：`<アーカイブ根>/YYYY-MM-DD 作品名/` に `封面.jpg`、`简介.txt`（中国語 / 英語セクション）、`第001集.mp4` を保存。
- 透かし除去（`delogo`）と埋め込み字幕の保持ポリシーをオプションで選択可能。配信終了した作品は自動的に下へ沈められ、マークされます。

### トレンド取得とカタログ索引

- ワンクリックの「トレンド取得」：Narto は Hot / New タブ、サンプル収集サイトは `sort=hot` の先頭 N ページ、YourChannel は人気上位 240 件を取得。結果はカタログスナップショットに統合され、当日の日報を生成します。
- カタログスナップショットは `all` / `latest` / `hot` の並べ替え、検索、ページング、配信終了フィルタに対応。大きなスナップショットはキャッシュされ、トップページやページ送りはミリ秒単位で応答します。
- 「全件取得」でサイト全体のカタログを再構築できます（Narto は約 2.75 万ページ / 66 万件、途中再開に対応）。

### アカウント・自動化・運用

- 既定でログイン有効：`admin` / `operator` / `viewer` の 3 ロール。PBKDF2 によるパスワードハッシュと HMAC のステートレスセッションで、再起動してもログイン状態が切れません。
- **固定のデフォルトパスワードはありません**：初回起動時に管理者の初期パスワードをランダム生成し、起動ログに 1 回だけ表示します。起動前に `ADMIN_PASS` で指定することもできます。
- プロセス内スケジューラ（サイドバーの「自動化」）：Narto の毎日収集など。ログはタスクごとに保存されます。
- サイト同期、サーバーモード、リバースプロキシ、Docker / systemd / Windows デーモンの 3 通りの運用に対応。
- オプションのローカル言語判定（whisper.cpp tiny、ネットワーク不要・LLM 呼び出しなし）で、ライブラリに CN / EN / JP などのバッジを付与。手動指定が常に優先されます。

## 機能マトリクス

### チャネル（3）

| チャネル | 無料プール / カタログ | 暗号化と URL 解決 | 備考 |
|---|---|---|---|
| サンプル収集サイト（デフォルト） | `/api/free-pool` が 1 時間ごとに切替 | AES-128 HLS。KEY のないストリームはデコイと判定して拒否 | サイトのトークンまたはアカウント情報が必要（設定画面で入力、リポジトリには保存しない） |
| Narto | カタログ約 66 万件。Hot / New 各 7 ページ | 平文 m3u8 / 直接 mp4。SSR が空の場合は `refresh-source` で補完 | サイトのチャレンジ cookie のみで可、アカウント不要 |
| YourChannel | 匿名 API、全カタログ約 5,700 作品 | 平文 m3u8 | `serialNo < beginFeeNo` を無料と判定 |

### 機能一覧

| 機能 | 説明 |
|---|---|
| 無料プール / カタログ閲覧 | チャネルごとにカバー、話数、人気度、収録日を表示。検索・並べ替え・ページング対応 |
| 解析とエピソード選択 | リンクのチャネルを判定し、ダウンロード可能話とロック話を返す。チャネル横断の同名統合に対応 |
| ダウンロードエンジン | HLS 並列、AES 復号、再開リトライ、直接リンクの Range 要求、ffmpeg リマックス |
| アーカイブ | カバー / あらすじ / エピソード別 MP4。あらすじは中英 2 セクション、透かし除去はオプション |
| ライブラリ | 抽出済み作品と話別 URL、ダウンロード済みマーク、言語バッジ（手動修正可） |
| トレンド取得 / 全件取得 | バックグラウンドスレッド + 進捗ポーリング。失敗時は成功日を書き込まず、再試行可能 |
| 自動化 | プロセス内スケジューラ（毎日収集など）、ログ閲覧可 |
| ログインとアカウント | 3 ロール。初回起動時に初期パスワードをランダム生成。`LOGIN=0` でログイン無効化 |
| 言語判定（オプション） | whisper.cpp tiny がローカルで音声を判定。ネット不要・トークン消費なし |
| サイト同期（オプション） | アーカイブ済み作品を外部サイトへ推送（`/api/site/*` 同期キー） |

## クイックスタート

**動作環境**：Python 3.9+（3.13 で検証済み。標準ライブラリのみで `pip install` 不要）、ffmpeg / ffprobe（Windows はスクリプトで 9.1 essentials を取得、Linux はシステムパッケージ）、モダンブラウザ。オプション：Node.js は `web/cdp-check.js` のブラウザ検証のみで使用、言語判定には whisper モデルが必要です。

```bash
# 1. コードを取得
git clone https://github.com/xzkyon-byte/episode-404.git
cd episode-404

# 2. リポジトリに含まれない大容量ファイルを取得（Windows：ffmpeg 9.1 + whisper tiny モデル。Linux は ffmpeg をスキップしてシステムパッケージでも可）
python scripts/fetch_deps.py

# 3. 起動（Windows では 启动.cmd をダブルクリックしてバックグラウンド起動も可。pyserver/启动-python.cmd はフォアグラウンド版）
python pyserver/run.py --port 8787 --out "D:/dramas"
```

`http://127.0.0.1:8787/` を開きます：

1. **ログイン**：初回起動時に管理者 `admin` を自動作成（ユーザー名は `ADMIN_USER` で変更可）。**固定パスワードはありません**：`ADMIN_PASS` を設定すればそれを使用し、未設定ならランダム生成して起動ターミナル / ログに 1 回だけ表示します。ログイン後すぐに「ユーザー管理」で変更してください。ログインを無効にするには `LOGIN=0` を設定します。
2. **カタログ / 無料プールを見る**：左側でチャネルを切り替え、上部で収録日 / 人気度の並べ替え、検索、ページ送りができます。
3. **解析してダウンロード**：作品リンクまたは ID を貼り付け → 解析 → エピソードを選択してダウンロード。進捗は「ダウンロードタスク」に表示されます。
4. **トレンド取得**：右上の「トレンド取得」をクリック。緑 = 本日実行済み、赤 = 未実行、黄点滅 = 実行中。初回は「全件取得」でカタログスナップショットを作るとよいでしょう。
5. **トークンの設定（サンプル収集サイト）**：設定画面でサイトのトークンまたはアカウント情報を入力します（ローカルのデータディレクトリにのみ保存され、リポジトリには入りません）。

> データディレクトリの既定はプロジェクト内の `web/`（`auth.json`、`library.json`、`users.json`、`catalog/` など）です。アーカイブ先は `--out` または Web 画面で指定します。データディレクトリを別の場所に置きたい場合や、プロキシ / 並列数を設定したい場合は、`deploy/env.example` に記載された環境変数を設定してください。

### Linux / サーバーでの最短手順

```bash
sudo apt-get install -y python3 ffmpeg        # または dnf install python3 ffmpeg
python3 pyserver/run.py --host 127.0.0.1 --port 8787 --out /srv/dramas
```

外部公開、Docker Compose、systemd、nginx、プロキシ、トラブルシューティングは [`deploy/README.md`](deploy/README.md) を参照してください。

## アーキテクチャ

単一プロセスの Python サービス（`ThreadingHTTPServer`）+ スレッドプールのタスク。フロントエンドは CSS / JS を内蔵した単一の `web/index.html`。データはローカルの JSON ファイルに保存し、ダウンロード時は ffmpeg を呼び出します。外部 Python 依存はゼロ（オプションの SFTP のみ `paramiko` が必要）。

| モジュール | 役割 |
|---|---|
| `pyserver/app/server.py` | HTTP ルーティング、認証、静的ページ、すべての `/api/*` |
| `pyserver/app/channels/` | チャネルアダプタ：デフォルト収集チャネル / `narto.py` / `yourchannel.py` + レジストリ |
| `pyserver/app/engine.py` | HLS 並列ダウンロード、AES 復号、ローカル playlist、ffmpeg リマックス |
| `pyserver/app/catalog.py` | カタログスナップショット、並べ替え / 検索キャッシュ、全件取得、配信終了マーク |
| `pyserver/app/jobs.py` | 抽出 / ダウンロード / リトライのタスクと進捗 |
| `pyserver/app/store.py` / `site.py` / `sites.py` | ライブラリ、収集サイトのプロトコル、サイト同期 |
| `pyserver/app/hotsync.py` / `tasks.py` | トレンド取得、プロセス内スケジューラ |
| `pyserver/app/users.py` / `auth.py` | アカウントとセッション、収集サイトのトークン |
| `pyserver/scripts/narto_daily.py` | Narto Hot/New 収集と日報 |
| `scripts/lang_detect.py` | ローカル言語判定（オプション） |
| `scripts/fetch_deps.py` | ffmpeg / whisper モデルの取得（リポジトリに入れない大容量ファイル） |
| `scripts/smoke_test.py` | オフラインスモークテスト（一時データディレクトリで起動 + ログイン + 主要 API） |
| `web/index.html` / `login.html` | SPA とログインページ |
| `deploy/` | Dockerfile、compose、install.sh、systemd、nginx、env.example |
| `docs/` | デプロイ資料、サードパーティライセンス資料 |

### プロジェクト構成

```text
episode-404/
├── pyserver/               # Python サービス（コア）
│   ├── app/                # ルーティング / チャネル / エンジン / カタログ / タスク / アカウント
│   ├── scripts/            # 収集スクリプト（narto_daily など）
│   ├── deploy/             # 旧デプロイサンプル（ルートの deploy/ と併存）
│   └── run.py              # エントリポイント
├── web/                    # フロントエンド + ローカルデータディレクトリ（実行時ファイルは gitignore）
├── scripts/                # CLI スクリプト、言語判定、依存取得、スモークテスト
├── tools/whisper/          # whisper.cpp の Windows 実行ファイル（4MB、リポジトリに同梱）
├── models/                 # whisper モデル（gitignore、fetch_deps.py で取得）
├── deploy/                 # デプロイスクリプトと手順書
├── docs/                   # デプロイ資料、サードパーティライセンス、README 用素材
├── _daemon.py              # Windows バックグラウンドデーモン（启动.cmd から呼び出し）
├── 启动.cmd                # Windows ワンクリックバックグラウンド起動
├── README.md               # 簡体字中国語
├── README.zh-TW.md / README.en.md / README.ja.md
└── LICENSE                 # MIT
```

## セキュリティと設計方針

- **既定でログイン必須**：`LOGIN=1` のとき、すべてのページと `/api/*`（ping / ログイン / ログイン情報 / カバー画像などの許可リストを除く）にセッションが必要です。ロールは `admin` / `operator` / `viewer` の 3 種。
- **固定のデフォルトパスワードなし**：初回起動時の管理者パスワードはランダム生成され、起動ターミナル / ログに 1 回だけ表示されます。`/api/login-info` は「初期状態かどうか」のみを返し、パスワードは絶対に返しません。保存は PBKDF2-HMAC-SHA256（26 万回 + ユーザーごとのランダムソルト）のハッシュです。
- **認証情報をリポジトリに入れない**：`web/auth.json`（サイトトークン）、`web/users.json`（パスワードハッシュとセッション署名鍵）、`web/sites.json`（サイト同期キー）、`web/settings.json` はすべて `.gitignore` で除外されています。リポジトリにあるのは `deploy/env.example` の雛形だけです。
- **許可された無料エピソードのみ**：ロックされたエピソードはマークしてスキップし、課金を回避しません。収集サイトの `play_url` が空の場合は、サイト自身のプレイヤー用エンドポイントで補完し、取得元を偽装しません。
- **データとプライバシー**：ライブラリ、ダウンロード履歴、カタログスナップショット、自動化ログは既定でローカルにのみ存在します。欠けている項目を捏造せず、カタログにデータがない場合は総数ではなく「表示済み件数」をそのまま表示します。
- **単一プロセスの制約**：ダウンロードキュー、取得進捗、スケジューラはすべてプロセスメモリ上にあるため、複数レプリカ / 複数ワーカーは禁止です。Windows デーモンは単一インスタンスのミューテックスを使用します。
- **最小権限**：サーバーモードでは `/api/ls` と `/api/open` を無効化できます。`FS_ROOTS` で Web 画面から閲覧できるディレクトリを制限できます。インターネットに公開する場合は `API_TOKEN` を設定し、リバースプロキシで HTTPS を終端してください。

## 開発とテスト

```bash
# 構文チェック（すべての Python ソース）
python -m compileall -q pyserver scripts tools/site_receiver.py

# オフラインスモークテスト：一時データディレクトリで新規インスタンスを起動し、ログインページ、ランダム / 指定の初期パスワードが返らないこと、セッション、チャネル、トレンド状態、ライブラリ、設定を検証
python scripts/smoke_test.py

# オプション：言語判定の環境セルフテスト（先に fetch_deps.py でモデルを取得。ffmpeg と whisper があれば可）
python scripts/lang_detect.py --selftest
python scripts/lang_detect.py --lib --dry     # 確認のみで変更なし（既存のライブラリが必要）
```

- スモークテストは外部サイトにアクセスせず、ダウンロードも行わず、リポジトリのデータも変更しません。テスト用パスワードは実行ごとにランダム生成し、`ADMIN_PASS` で一時インスタンスに渡します。終了後は一時ディレクトリを自動で削除します。
- 実ブラウザでの検証には `web/cdp-check.js` を使用します（Chrome を `--remote-debugging-port=9333` で起動してから実行。詳細は `pyserver/CHANNELS.md`）。
- `web/auth.json`、`web/users.json`、`web/library.json`、`web/catalog/` などの実行時ファイルはコミットしないでください。`.gitignore` で除外済みです。
- データディレクトリとアーカイブディレクトリは分離されています。アーカイブの既定は `~/Videos/短剧`（Windows）または `~/dramas`（Linux/macOS）で、`--out` で上書きできます。

## デプロイ

- 推奨：単一インスタンスを `127.0.0.1` にのみバインドし、外部へは nginx / SSH トンネル / Cloudflare Tunnel / Tailscale 経由で公開。
- Docker：`cd deploy && cp env.example .env && docker compose up -d --build`。
- systemd ワンショット：`sudo bash deploy/install.sh`（python3 / ffmpeg の導入、ユーザー作成、サービス登録を自動化）。
- 環境変数（**値は書きません**）：待ち受け（`HOST` / `PORT`）、アクセストークン（`API_TOKEN`）、ログインと初期管理者（`LOGIN` / `ADMIN_USER` / `ADMIN_PASS` / `SESSION_DAYS`）、データ / アーカイブ / 一時ディレクトリ、ffmpeg パス、外向きプロキシ（`PROXY` / `PROXY_RULES` / `NO_PROXY`）、並列数とタイムアウト（`DL_CONCURRENCY` / `NET_TIMEOUT`）など。完全な一覧と既定値は `deploy/env.example` と `pyserver/README.md` を参照。
- バックアップ：データディレクトリ（既定 `web/`）とアーカイブのルートディレクトリ。コンテナ運用は `deploy/README.md` の第 8 節を参照。
- 複数レプリカは起動しないでください。一時ディレクトリを `/tmp` に戻さないでください（tmpfs がメモリを圧迫したり、定期的に削除されたりします）。

## ドキュメント

- [deploy/README.md](deploy/README.md) — サーバーデプロイの完全手順（Docker / systemd / リバースプロキシ / プロキシ / トラブルシューティング / 言語判定）
- [pyserver/README.md](pyserver/README.md) — Python 版の API、アカウント、環境変数、既知の制限
- [pyserver/CHANNELS.md](pyserver/CHANNELS.md) — チャネルのプロトコルと「新しいチャネルを追加するときに触る場所」
- [docs/服务器部署改造方案.md](docs/服务器部署改造方案.md) — サーバー向け改修の設計メモ
- [docs/THIRD-PARTY-NOTICES.md](docs/THIRD-PARTY-NOTICES.md) — サードパーティ製コンポーネントとライセンス

## 作者と連絡先

> **このプロジェクトがあなたの問題を解決したなら、Star だけでなくぜひ一言どうぞ。**
>
> Kyon と申します。このプロジェクトは、ショートドラマの海外展開における収集・アーカイブ・複数ソース対応で私たちが踏んだ落とし穴から生まれました。WeChat [**Kyon9988**](docs/readme/wechat-qr.png)（クリックで QR コード）を追加し、**「短剧下载」+ やりたいこと**（例：デプロイ / 二次開発 / 業界交流）とメモしてください。以下をすぐにお送りします：
>
> - 『ゼロから本番公開までのデプロイと落とし穴チェックリスト』（プロキシ分流、レート制限、巨大スナップショットと移行）
> - データ移行チェックリストと `env.example` 設定テンプレート
> - 今後のバージョンアップと新チャネル対応の先行通知
>
> グループチャットや一斉配信はしません。本当に手を動かしている人にだけ返信します。ソースだけ欲しい方はリポジトリに全部あるので追加不要です。これを自分の業務に本当に活かしたい方は、ぜひ一度話しましょう。

## 備考

- 本プロジェクトは [MIT License](LICENSE) で公開しています。サードパーティ製コンポーネントはそれぞれのライセンスに従います（ffmpeg は GPL、whisper.cpp は MIT。詳細は [docs/THIRD-PARTY-NOTICES.md](docs/THIRD-PARTY-NOTICES.md)）。
- リポジトリに含まれないもの：サイトのトークンとアカウント、ユーザーライブラリ、ダウンロード履歴、カタログスナップショット、自動化ログ、実際の設定、ffmpeg バイナリ（211MB）、whisper モデル（78MB）。これらは初回起動時に生成されるか、`scripts/fetch_deps.py` や設定画面から再構築できます。
- 本プロジェクトは、配信元サーバーが許可した無料コンテンツの収集にのみ使用してください。各サイトの利用規約と現地の法律を守り、課金や著作権保護の回避には使用しないでください。
