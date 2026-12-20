param(
    [int]$Port = 8787,
    [string]$OutRoot = "D:\短剧"
)

#  dramlyx-web / server.ps1  —  本地 Web 版下载器
#  打开 http://localhost:8787/ 输入剧集链接即可下载该剧全部「服务端已授权」的集。
#  仅下载 locked=false 的集；锁定集只展示、不绕过。

$ErrorActionPreference = "Stop"

# 输出被重定向（后台任务/日志采集）时统一用 UTF-8，否则中文路径与剧名会按 ANSI 变成乱码。
# 用户在真实控制台窗口里直接跑时不动它，避免和 cmd 的 GBK 代码页打架。
try {
    if ([Console]::IsOutputRedirected) {
        [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
    }
} catch { }
$Root = $PSScriptRoot
$DlScript = Join-Path $Root "dramlyx-dl.ps1"
$DlLibScript = Join-Path $Root "dl-lib.ps1"
$ExtractScript = Join-Path $Root "extract-lib.ps1"
$ExtractAllScript = Join-Path $Root "extract-all.ps1"
$LibFile = Join-Path $Root "library.json"
$HistoryFile = Join-Path $Root "downloads.json"
$IndexHtml = Join-Path $Root "index.html"
# 仅看 VIP：源站无 vip 过滤参数，需遍历全站筛出 vip:true 的剧；结果缓存到文件，避免每次重扫
$VipCacheFile = Join-Path $env:TEMP "dramlyx-vip-list.json"
if (-not (Test-Path -LiteralPath $DlScript)) { throw "dramlyx-dl.ps1 missing in $Root" }
if (-not (Test-Path -LiteralPath $DlLibScript)) { throw "dl-lib.ps1 missing in $Root" }
if (-not (Test-Path -LiteralPath $ExtractScript)) { throw "extract-lib.ps1 missing in $Root" }
if (-not (Test-Path -LiteralPath $ExtractAllScript)) { throw "extract-all.ps1 missing in $Root" }
if (-not (Test-Path -LiteralPath $IndexHtml)) { throw "index.html missing in $Root" }

$UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"

# 上一次服务被重启时，正在跑的提取子进程会变成孤儿：它仍在后台写 library.json，
# 而新服务完全不知道它的存在（$script:Extract 已重置）——页面会卡在最后一帧，
# 并且可能和新起的提取并发请求站点接口（两个进程叠加 → 直接撞 429 限流）。
# 启动时、以及每次起新提取任务前，都统一清一遍，保证同一时刻只有一个提取者。
function Clear-OrphanExtract {
    try {
        $orphans = @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
            Where-Object {
                $_.CommandLine -and
                ($_.CommandLine -match '(extract-(lib|all)\.ps1|libex_[0-9a-f]{8}|liball_[0-9a-f]{8})') -and
                ($_.ProcessId -ne $PID)
            })
        foreach ($o in $orphans) {
            try {
                Stop-Process -Id $o.ProcessId -Force -Confirm:$false -ErrorAction Stop
                Write-Host ("cleaned orphan extract pid " + $o.ProcessId)
            } catch { }
        }
        return $orphans.Count
    } catch { return 0 }
}
[void](Clear-OrphanExtract)

$script:Job = $null
$script:Pick = $null
$script:Extract = $null
# 最近一次 429 限流的解封时刻（UTC 毫秒）。任务记录丢失后（重启）仍要让页面能显示倒计时
$script:LimitUntil = [int64]0
$script:LimitFile = Join-Path $PSScriptRoot "limit.json"

# 读 limit.json（子进程撞 429 时也会写这份），返回仍是未来的解封时刻，否则 0
function Read-LimitFile {
    try {
        if (-not (Test-Path -LiteralPath $script:LimitFile)) { return [int64]0 }
        $o = [IO.File]::ReadAllText($script:LimitFile, [Text.Encoding]::UTF8) | ConvertFrom-Json
        $v = [int64]$o.until
        if ($v -gt [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()) { return $v }
    } catch { }
    return [int64]0
}

function Save-LimitUntil {
    try {
        $nowMs = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
        if ($script:LimitUntil -gt $nowMs) {
            [IO.File]::WriteAllText($script:LimitFile, ('{"until":' + $script:LimitUntil + '}'), (New-Object System.Text.UTF8Encoding($false)))
        } elseif (Test-Path -LiteralPath $script:LimitFile) {
            try { [IO.File]::Delete($script:LimitFile) } catch { }
        }
    } catch { }
}

# 重启后先按落盘的解封时刻恢复，避免「服务重启 → 限流倒计时丢失」
$script:LimitUntil = Read-LimitFile

# ---- 保存目录（可自定义，落盘记忆） ----
$SettingsFile = Join-Path $Root "settings.json"
$DefaultOutRoot = $OutRoot

function Normalize-Dir([string]$p) {
    if ([string]::IsNullOrWhiteSpace($p)) { return $null }
    $p = $p.Trim().Trim('"').Trim()
    $p = $p.Replace('/', '\')                              # 允许粘贴正斜杠路径
    if ($p -match '^[A-Za-z]:$') { return $null }          # 不允许直接落到盘根
    if ($p -notmatch '^[A-Za-z]:\\' -and $p -notmatch '^\\\\') { return $null }
    try { $full = [IO.Path]::GetFullPath($p) } catch { return $null }
    $full = $full.TrimEnd('\')
    if ($full -match '^[A-Za-z]:$') { return $null }
    try {
        $root = [IO.Path]::GetPathRoot($full)
        if (-not $root -or -not (Test-Path -LiteralPath $root)) { return $null }   # 盘符/共享不存在
    } catch { return $null }
    return $full
}

function Save-Settings {
    try {
        $o = [ordered]@{ outRoot = [string]$script:OutRoot }
        $json = $o | ConvertTo-Json
        [IO.File]::WriteAllText($SettingsFile, $json, (New-Object System.Text.UTF8Encoding($false)))
    } catch { }
}

function Apply-Dir([string]$raw) {
    if ([string]::IsNullOrWhiteSpace($raw)) { return 0 }
    $n = Normalize-Dir $raw
    if (-not $n) { return -1 }
    $script:OutRoot = $n
    Save-Settings
    return 1
}

# 启动时读取上次选的目录
if (Test-Path -LiteralPath $SettingsFile) {
    try {
        $saved = ([IO.File]::ReadAllText($SettingsFile, [Text.Encoding]::UTF8)) | ConvertFrom-Json
        $n = Normalize-Dir ([string]$saved.outRoot)
        if ($n) { $script:OutRoot = $n }
    } catch { }
}

# ---- 登录凭据（auth-common.ps1）：auth.json 加载 + 401 自动重登，账号有金币/SVIP 时按权益签发 ----
. (Join-Path $Root "auth-common.ps1")

function Http-GetBytes([string]$url, [string]$accept, [switch]$NoAuth) {
    $c = New-Object System.Net.WebClient
    $c.Headers.Add("User-Agent", $UA)
    if (-not $NoAuth) { Add-AuthHeader $c $url }
    if ($accept) { $c.Headers.Add("Accept", $accept) }
    try { return $c.DownloadData($url) } finally { $c.Dispose() }
}

# 匿名取 JSON（不带 Authorization）：媒体网关对「API 令牌请求」下发的是明文模糊诱饵流，
# 而匿名签发的是 AES-128 加密的清晰正片 —— 所以取播放地址要优先匿名
function Api-Json-Anon([string]$url) {
    return (([Text.Encoding]::UTF8.GetString((Http-GetBytes $url "application/json" -NoAuth))) | ConvertFrom-Json)
}

# 取某一集的播放地址：先匿名（清晰加密流），失败再带令牌（可能只有模糊流）
function Get-PlayUrl([string]$epId) {
    $u = "https://dramlyx.com/api/play/" + [Uri]::EscapeDataString($epId)
    try {
        $p = Api-Json-Anon $u
        if ($p.hls_url) { return @{ hls = [string]$p.hls_url; anon = $true; locked = [bool]$p.locked } }
    } catch { }
    $p = Api-Json $u
    if ($p.hls_url) { return @{ hls = [string]$p.hls_url; anon = $false; locked = [bool]$p.locked } }
    return @{ hls = ""; anon = $false; locked = $true }
}

# 判别一条播放地址给的是「加密清晰正片」还是「明文模糊诱饵流」：
# 清晰的 master -> variant 一定带 #EXT-X-KEY（AES-128）；诱饵流没有密钥行。
# 返回 clear / decoy / unknown（网络异常时 unknown，不误判）
function Test-StreamKind([string]$hls) {
    if ([string]::IsNullOrWhiteSpace($hls)) { return "unknown" }
    try {
        $m = [Text.Encoding]::UTF8.GetString((Http-GetBytes $hls "*/*" -NoAuth))
        $pl = $m
        if ($m -match '#EXT-X-STREAM-INF') {
            $v = $null
            foreach ($ln in ($m -split "`n")) {
                $t = $ln.Trim()
                if ($t -ne "" -and -not $t.StartsWith("#")) { $v = $t; break }
            }
            if (-not $v) { return "unknown" }
            $abs = ([Uri]::new([Uri]::new($hls), $v)).AbsoluteUri
            $pl = [Text.Encoding]::UTF8.GetString((Http-GetBytes $abs "*/*" -NoAuth))
        }
        if ($pl.Contains("#EXT-X-KEY")) { return "clear" }
        if ($pl.Contains("#EXTINF")) { return "decoy" }
        return "unknown"
    } catch { return "unknown" }
}

function Get-Text([string]$url) {    return [Text.Encoding]::UTF8.GetString((Http-GetBytes $url "text/html,application/json;q=0.9,*/*;q=0.8"))
}

function Api-Json([string]$url) { return (Api-Json-In $url $true) }
function Api-Json-In([string]$url, [bool]$canRelogin) {
    try {
        return ((Get-Text $url) | ConvertFrom-Json)
    } catch {
        # 401 = 登录令牌被服务端作废；auth.json 配了 email/password 时自动重登换新令牌并重试一次
        $code = 0
        try {
            $r = $_.Exception.Response
            if ($r -eq $null -and $_.Exception.InnerException -ne $null) { $r = $_.Exception.InnerException.Response }
            if ($r -ne $null) { $code = [int]$r.StatusCode }
        } catch { }
        if ($code -eq 401) {
            if ($canRelogin -and (Invoke-Relogin)) { return (Api-Json-In $url $false) }
            throw "TOKEN_EXPIRED::登录令牌已失效（服务端返回 401）且自动重登未生效，请在浏览器 F12 重新复制 Authorization 更新 web\auth.json"
        }
        throw
    }
}

# ---- 封面缓存：/m/ 令牌 10 分钟过期，所以首字节落地后按剧 id 长期缓存 ----
$CoverDir = Join-Path $env:TEMP "dramlyx-covers"

function Get-CoverFile([string]$id) {
    if ($id -notmatch '^[0-9a-zA-Z_-]{3,80}$') { return $null }
    New-Item -ItemType Directory -Force -Path $CoverDir | Out-Null
    return (Join-Path $CoverDir ($id + ".img"))
}

$script:CoverWrites = 0

# 封面缓存总量控制：文件数超过 Max 时，按最后访问时间删到 Keep，避免「全部短剧」翻页把磁盘吃满
function Trim-CoverCache([int]$Max, [int]$Keep) {
    try {
        $files = @(Get-ChildItem -LiteralPath $CoverDir -File -ErrorAction SilentlyContinue)
        if ($files.Count -le $Max) { return }
        $drop = $files.Count - $Keep
        $files | Sort-Object LastWriteTime | Select-Object -First $drop | ForEach-Object {
            try { Remove-Item -LiteralPath $_.FullName -Force -Confirm:$false } catch { }
        }
    } catch { }
}

function Parse-Key([string]$url) {
    $m = [regex]::Match($url, 'drama-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}')
    if ($m.Success) { return $m.Value }
    $m2 = [regex]::Match($url, '\b(d-[0-9a-zA-Z]{3,})\b')
    if ($m2.Success) { return $m2.Groups[1].Value }
    return $null
}

function Safe-Name([string]$s) {
    return ($s -replace '[\\/:*?"<>|]', "_").Trim().TrimEnd(".")
}

# 资源库 library.json：{"items":[ {...}, ... ]}
# 三个硬规则（否则更新/重启后会出现「库被清空」）：
#   1) 读到的内容解析失败时，**绝不当成空库**，抛错阻止写回
#   2) 写盘用临时文件 + Replace 原子替换，并自动把上一版留成 library.bak.json
#   3) 读盘带重试，避开别人 WriteAllText「先截断后写」的瞬间
$LibBak = Join-Path $Root "library.bak.json"

function Read-LibText {
    for ($i = 0; $i -lt 5; $i++) {
        if (-not (Test-Path -LiteralPath $LibFile)) { return $null }
        try {
            $t = [IO.File]::ReadAllText($LibFile, [Text.Encoding]::UTF8)
            if (-not [string]::IsNullOrWhiteSpace($t)) { return $t }
        } catch { }
        Start-Sleep -Milliseconds 150
    }
    return $null
}

function Read-LibItems {
    $txt = Read-LibText
    if ($txt -eq $null) { return @() }
    try {
        $o = $txt | ConvertFrom-Json
        $list = @()
        foreach ($x in @($o.items)) { if ($x -ne $null) { $list += $x } }
        return ,$list
    } catch {
        $bad = Join-Path $Root ("library.corrupt-" + (Get-Date -Format "yyyyMMdd-HHmmss") + ".json")
        try { [IO.File]::WriteAllText($bad, $txt, (New-Object System.Text.UTF8Encoding($false))) } catch { }
        throw ("library.json 解析失败（已另存 " + (Split-Path $bad -Leaf) + "），为避免覆盖数据，本次不写入")
    }
}

function Write-LibItems($items) {
    $parts = @()
    foreach ($x in @($items)) {
        if ($x -eq $null) { continue }
        $parts += ($x | ConvertTo-Json -Depth 10 -Compress)
    }
    $json = '{"items":[' + ($parts -join ',') + ']}'
    $tmp = $LibFile + ".tmp"
    [IO.File]::WriteAllText($tmp, $json, (New-Object System.Text.UTF8Encoding($false)))
    if (Test-Path -LiteralPath $LibFile) {
        $done = $false
        for ($i = 0; $i -lt 6 -and (-not $done); $i++) {
            try { [IO.File]::Replace($tmp, $LibFile, $LibBak); $done = $true }
            catch { Start-Sleep -Milliseconds 120 }
        }
        if (-not $done) {
            try { [IO.File]::Copy($LibFile, $LibBak, $true) } catch { }
            [IO.File]::Copy($tmp, $LibFile, $true)
            try { [IO.File]::Delete($tmp) } catch { }
        }
    } else {
        [IO.File]::Move($tmp, $LibFile)
    }
}

# 「0 集」条目是历史遗留（早期受限流/换批影响，一集地址都没拿到也照样入库）。
# 这种条目没有任何可下载内容，点开只看得到一个空集数列表，还要在批量提取时被误判成"已入库"跳过。
# 启动时统一清掉（写库是原子替换，旧版本会留在 library.bak.json 里）。
function Remove-EmptyLibItems {
    try {
        if (-not (Test-Path -LiteralPath $LibFile)) { return 0 }
        $items = Read-LibItems
        if ($items.Count -eq 0) { return 0 }
        $keep = @()
        $dropped = @()
        foreach ($x in $items) {
            $n = 0
            foreach ($e in @($x.episodes)) { if ($e.hls) { $n++ } }
            if ($n -gt 0) { $keep += $x } else { $dropped += [string]$x.title }
        }
        if ($dropped.Count -eq 0) { return 0 }
        Write-LibItems $keep
        foreach ($t in $dropped) { Write-Host ("dropped empty lib item: " + $t) }
        return $dropped.Count
    } catch {
        Write-Host ("prune lib failed: " + $_.Exception.Message)
        return 0
    }
}
[void](Remove-EmptyLibItems)

function Now-Ms { return [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() }

# ---- 仅看 VIP：分片扫描全站筛出 vip:true 的剧 ----
# 源站 /api/dramas 无 vip 过滤参数（vip_only=true 返回空，因为 vip 剧都是 vip_only:false），
# 只能遍历全站 ~89 页。为避免单次 HTTP 请求太久，每次 /api/vip-list 只扫 8 页，前端轮询推进。
# 结果缓存到 %TEMP% 文件 30 分钟，避免反复全站扫描。
$script:VipScan = @{ page = 0; totalPages = 89; items = New-Object System.Collections.ArrayList; done = $false; started = 0 }
function Read-VipCache {
    try {
        if (-not (Test-Path -LiteralPath $VipCacheFile)) { return $null }
        $j = [IO.File]::ReadAllText($VipCacheFile, [Text.Encoding]::UTF8) | ConvertFrom-Json
        if (-not $j -or -not $j.cachedAt -or ((Now-Ms) - [long]$j.cachedAt) -gt 1800000) { return $null }
        return $j.items
    } catch { return $null }
}
function Write-VipCache($items) {
    try {
        $obj = @{ cachedAt = (Now-Ms); count = @($items).Count; items = @($items) }
        [IO.File]::WriteAllText($VipCacheFile, ($obj | ConvertTo-Json -Depth 6 -Compress), [Text.Encoding]::UTF8)
    } catch { }
}
function Map-VipItem($d) {
    $t = [string]$d.title_i18n.en
    if ([string]::IsNullOrWhiteSpace($t)) { $t = [string]$d.title_i18n.zh }
    if ([string]::IsNullOrWhiteSpace($t)) { $t = [string]$d.slug }
    $createdMs = 0
    if (-not [string]::IsNullOrWhiteSpace([string]$d.created_at)) {
        try { $createdMs = ([DateTimeOffset]::Parse([string]$d.created_at, [Globalization.CultureInfo]::InvariantCulture).ToUnixTimeMilliseconds()) } catch { }
    }
    return @{
        id = [string]$d.id; slug = [string]$d.slug; title = $t
        cover = [string]$d.cover_path; epCount = [int]$d.ep_count
        createdAt = $createdMs; heat = [int]$d.heat
    }
}

# ---- 下载历史（downloads.json）：右上角任务面板的「历史下载」数据源 ----
# 记录结构：{ id, title, total, done, folder, kind, status, started, ended, elapsed, bytes }
# status: running / done / fail / stopped
function Read-History {
    $list = New-Object System.Collections.ArrayList
    if (-not (Test-Path -LiteralPath $script:HistoryFile)) { return ,$list }
    try {
        $t = [IO.File]::ReadAllText($script:HistoryFile, [Text.Encoding]::UTF8)
        if (-not [string]::IsNullOrWhiteSpace($t)) {
            $o = $t | ConvertFrom-Json
            foreach ($x in @($o.items)) { if ($x -ne $null) { [void]$list.Add($x) } }
        }
    } catch { }
    return ,$list
}

function Save-History($list) {
    $parts = @()
    foreach ($x in @($list)) { if ($x -ne $null) { $parts += ($x | ConvertTo-Json -Depth 6 -Compress) } }
    $json = '{"items":[' + ($parts -join ',') + ']}'
    $tmp = $script:HistoryFile + ".tmp"
    try {
        [IO.File]::WriteAllText($tmp, $json, (New-Object System.Text.UTF8Encoding($false)))
        if (Test-Path -LiteralPath $script:HistoryFile) { [IO.File]::Copy($tmp, $script:HistoryFile, $true) } else { [IO.File]::Move($tmp, $script:HistoryFile) }
        if (Test-Path -LiteralPath $tmp) { [IO.File]::Delete($tmp) }
    } catch { }
}

function Add-History($rec) {
    $l = Read-History
    $l.Insert(0, $rec)
    while ($l.Count -gt 100) { $l.RemoveAt($l.Count - 1) }
    Save-History $l
}

function Update-History($id, $patch) {
    if ([string]::IsNullOrWhiteSpace([string]$id)) { return }
    $l = Read-History
    for ($i = 0; $i -lt $l.Count; $i++) {
        if ([string]$l[$i].id -eq [string]$id) {
            foreach ($k in $patch.Keys) {
                $val = $patch[$k]
                if ($l[$i].PSObject.Properties[$k]) { $l[$i].$k = $val }
                else { $l[$i] | Add-Member -NotePropertyName $k -NotePropertyValue $val -Force }
            }
            break
        }
    }
    Save-History $l
}

# 服务重启后，上次没跑完的任务记录会永远停在 running：启动时统一标成「已中断」
try {
    $h0 = Read-History
    $touched = $false
    foreach ($x in $h0) {
        if ([string]$x.status -eq "running") { $x.status = "stopped"; $x.ended = (Now-Ms); $touched = $true }
    }
    if ($touched) { Save-History $h0 }
} catch { }

function Write-Bytes($ctx, [byte[]]$bytes, [string]$ctype) {    $res = $ctx.Response
    $res.StatusCode = 200
    $res.ContentType = $ctype
    $res.Headers.Add("Cache-Control", "no-store")
    $res.ContentLength64 = $bytes.Length
    $res.OutputStream.Write($bytes, 0, $bytes.Length)
    $res.Close()
}

function Write-Json($ctx, $obj) {
    $json = $obj | ConvertTo-Json -Depth 6 -Compress
    Write-Bytes $ctx ([Text.Encoding]::UTF8.GetBytes($json)) "application/json; charset=utf-8"
}

# HttpListener 的 QueryString 按系统 ANSI(GBK) 解码，中文参数会变乱码；
# 这里取原始 Query 自己按 UTF-8 解。
function Get-Param($ctx, [string]$name) {
    $raw = [string]$ctx.Request.Url.Query
    if ([string]::IsNullOrEmpty($raw)) { return "" }
    if ($raw.StartsWith("?")) { $raw = $raw.Substring(1) }
    foreach ($pair in $raw.Split("&")) {
        if ([string]::IsNullOrEmpty($pair)) { continue }
        $i = $pair.IndexOf("=")
        if ($i -lt 0) { $k = $pair; $v = "" } else { $k = $pair.Substring(0, $i); $v = $pair.Substring($i + 1) }
        if ([Uri]::UnescapeDataString($k) -eq $name) { return [Uri]::UnescapeDataString($v) }
    }
    return ""
}

function Write-Fail($ctx, [string]$msg, [int]$code = 400) {
    $res = $ctx.Response
    $res.StatusCode = $code
    $res.ContentType = "application/json; charset=utf-8"
    $json = @{ ok = $false; msg = $msg } | ConvertTo-Json -Compress
    $b = [Text.Encoding]::UTF8.GetBytes($json)
    $res.ContentLength64 = $b.Length
    $res.OutputStream.Write($b, 0, $b.Length)
    $res.Close()
}

function Find-LocalFolder([string]$title) {
    try {
        $sn = Safe-Name ($title)
        if ([string]::IsNullOrWhiteSpace($sn)) { return "" }
        $root = [string]$script:OutRoot
        if ([string]::IsNullOrWhiteSpace($root) -or -not (Test-Path -LiteralPath $root)) { return "" }
        foreach ($d in (Get-ChildItem -LiteralPath $root -Directory -ErrorAction SilentlyContinue)) {
            if ($d.Name.EndsWith($sn)) { return $d.FullName }
        }
    } catch { }
    return ""
}

# 列目录版：/api/library 要一次判定 28 部的目录是否存在，逐个跑 Get-ChildItem 太亏，
# 先取一次根目录清单，再在内存里按「目录名以剧名结尾」匹配。
function Get-LocalDirs {
    $map = @{}
    try {
        $root = [string]$script:OutRoot
        if ([string]::IsNullOrWhiteSpace($root) -or -not (Test-Path -LiteralPath $root)) { return $map }
        foreach ($d in (Get-ChildItem -LiteralPath $root -Directory -ErrorAction SilentlyContinue)) {
            $map[$d.Name] = $d.FullName
        }
    } catch { }
    return $map
}

function Resolve-LocalDir($Dirs, [string]$Title) {
    try {
        if ($Dirs -eq $null) { return "" }
        $sn = Safe-Name ($Title)
        if ([string]::IsNullOrWhiteSpace($sn)) { return "" }
        # 注意：写成 [string]$k.EndsWith($sn) 会被解析成 [string](布尔)，永远是 "True"/"False"，
        # if 拿到非空字符串就成立，结果所有剧都匹配到第一个目录。必须先落到变量再比较。
        foreach ($k in @($Dirs.Keys)) {
            $name = [string]$k
            if ($name.EndsWith($sn)) { return [string]$Dirs[$k] }
        }
    } catch { }
    return ""
}

function Count-LocalEps([string]$Dir) {
    $n = 0
    if ([string]::IsNullOrWhiteSpace($Dir)) { return 0 }
    try {
        foreach ($f in (Get-ChildItem -LiteralPath $Dir -File -ErrorAction SilentlyContinue)) {
            if ($f.Name -match '^第(\d{3})集\.(mp4|ts)$') { $n++ }
        }
    } catch { }
    return $n
}

# 本地已下载的集：用来在「站点已不再授权」时仍能播放/确认自己有没有下过这一集。
# 目录命名是 `YYYY-MM-DD <Safe-Name(title)>`，日期不固定，所以按「目录名以剧名结尾」匹配。
function Find-LocalEpisode([string]$itemId, [int]$seq) {
    try {
        $it = $null
        foreach ($x in (Read-LibItems)) { if ([string]$x.id -eq $itemId) { $it = $x; break } }
        if ($it -eq $null) { return "" }
        $dir = Find-LocalFolder ([string]$it.title)
        if ([string]::IsNullOrWhiteSpace($dir)) { return "" }
        $base = "第" + $seq.ToString("000") + "集"
        foreach ($ext in @(".mp4", ".ts")) {
            $f = Join-Path $dir ($base + $ext)
            if (Test-Path -LiteralPath $f) { return $f }
        }
    } catch { }
    return ""
}

# 本机文件流式输出，支持 Range（否则浏览器里拖不动进度条）
function Send-VideoFile($ctx, [string]$path) {
    $res = $ctx.Response
    $fs = $null
    try {
        $fs = [IO.File]::Open($path, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite)
        $len = $fs.Length
        $start = [int64]0
        $end = $len - 1
        $partial = $false
        $range = [string]$ctx.Request.Headers["Range"]
        if ($range -and ($range -match 'bytes=(\d*)-(\d*)')) {
            $s1 = $Matches[1]
            $s2 = $Matches[2]
            if ($s1 -ne '') { $start = [int64]$s1 }
            if ($s2 -ne '') { $end = [int64]$s2 }
            if ($end -ge $len) { $end = $len - 1 }
            if ($start -gt $end) { $start = 0; $end = $len - 1 }
            $partial = $true
        }
        if ($len -le 0) { $res.StatusCode = 404; $res.Close(); return }
        if ($partial) { $res.StatusCode = 206 } else { $res.StatusCode = 200 }
        if ($path.EndsWith(".ts")) { $res.ContentType = "video/mp2t" } else { $res.ContentType = "video/mp4" }
        $res.AddHeader("Accept-Ranges", "bytes")
        if ($partial) { $res.AddHeader("Content-Range", ("bytes {0}-{1}/{2}" -f $start, $end, $len)) }
        $res.ContentLength64 = $end - $start + 1
        $fs.Position = $start
        $buf = New-Object byte[] 262144
        $remain = $end - $start + 1
        while ($remain -gt 0) {
            $want = [int][Math]::Min([int64]$buf.Length, $remain)
            $read = $fs.Read($buf, 0, $want)
            if ($read -le 0) { break }
            $res.OutputStream.Write($buf, 0, $read)
            $remain -= $read
        }
    } catch {
        # 用户拖进度条时连接被主动断开会走到这里，属正常，不必报错
    } finally {
        if ($fs) { try { $fs.Close() } catch { } }
        try { $res.OutputStream.Close() } catch { }
    }
}

$listener = New-Object System.Net.HttpListener
$listener.Prefixes.Add("http://localhost:$Port/")
$listener.Prefixes.Add("http://127.0.0.1:$Port/")

# 端口已被占用时不要抛异常：那会让后台启动得到 exit 1，看起来像崩溃（实际只是已有实例在跑）。
# 先探 TCP，再尝试 Start；两种情况都打印一条友好信息后以 exit 0 结束。
function Test-PortOccupied([int]$p) {
    $c = $null
    try {
        $c = New-Object System.Net.Sockets.TcpClient
        $iar = $c.BeginConnect("127.0.0.1", $p, $null, $null)
        if (-not $iar.AsyncWaitHandle.WaitOne(800)) { return $false }
        $c.EndConnect($iar)
        return $true
    } catch { return $false }
    finally { if ($c) { try { $c.Close() } catch { } } }
}

if (Test-PortOccupied $Port) {
    Write-Host ""
    Write-Host ("  port " + $Port + " is already in use")
    Write-Host ("  another downloader is probably running: http://localhost:" + $Port + "/")
    Write-Host "  close that one first if you want to restart"
    Write-Host ""
    exit 0
}

try {
    $listener.Start()
} catch {
    Write-Host ""
    Write-Host ("  cannot listen on port " + $Port + ": " + $_.Exception.Message)
    Write-Host "  another instance may still be shutting down, retry in a few seconds"
    Write-Host ""
    exit 0
}
Write-Host ""
Write-Host "  dramlyx web downloader running"
Write-Host "  open:  http://localhost:$Port/"
Write-Host "  out:   $OutRoot"
Write-Host "  (close this window or press Ctrl+C to stop)"
Write-Host ""

while ($listener.IsListening) {
    $ctx = $null
    try {
        $ctx = $listener.GetContext()
        $remote = $ctx.Request.RemoteEndPoint
        if ($remote -ne $null -and -not [System.Net.IPAddress]::IsLoopback($remote.Address)) {
            $ctx.Response.StatusCode = 403
            $b = [Text.Encoding]::UTF8.GetBytes("loopback only")
            $ctx.Response.ContentLength64 = $b.Length
            $ctx.Response.OutputStream.Write($b, 0, $b.Length)
            $ctx.Response.Close()
            continue
        }
        $path = $ctx.Request.Url.AbsolutePath
        $q = $ctx.Request.QueryString

        switch ($path) {

            "/" {
                $html = [IO.File]::ReadAllText($IndexHtml, [Text.Encoding]::UTF8)
                Write-Bytes $ctx ([Text.Encoding]::UTF8.GetBytes($html)) "text/html; charset=utf-8"
            }

            "/api/ping" {
                Write-Json $ctx @{ ok = $true; port = $Port }
            }

            # ---- 登录凭据管理：网页端直接填令牌/账密，不用再手动改 auth.json ----
            "/api/auth-get" {
                $tok = [string]$script:AuthToken
                $masked = ""
                if ($tok.Length -gt 40) { $masked = $tok.Substring(0, 24) + "…" + $tok.Substring($tok.Length - 10) }
                elseif ($tok) { $masked = $tok }
                $exp = ""
                try {
                    $pp = $tok.Split('.')
                    if ($pp.Count -ge 2) {
                        $b = $pp[1].Replace('-', '+').Replace('_', '/')
                        switch ($b.Length % 4) { 2 { $b += '==' } 3 { $b += '=' } }
                        $j = ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b)) | ConvertFrom-Json)
                        if ($j.exp) { $exp = [DateTimeOffset]::FromUnixTimeSeconds([long]$j.exp).ToLocalTime().ToString("yyyy-MM-dd HH:mm") }
                    }
                } catch { }
                Write-Json $ctx @{
                    ok          = $true
                    hasToken    = [bool]$tok
                    tokenMasked = $masked
                    exp         = $exp
                    email       = [string]$script:AuthEmail
                    hasPassword = [bool]$script:AuthPassword
                    hasCookie   = [bool]$script:AuthCookie
                    cookieLen   = ([string]$script:AuthCookie).Length
                }
            }

            "/api/auth-set" {
                $tok = (Get-Param $ctx "token").Trim()
                $em  = (Get-Param $ctx "email").Trim()
                $pw  = Get-Param $ctx "password"
                $ck  = Get-Param $ctx "cookie"
                if ($tok) {
                    if ($tok -match '^(?i)Bearer\s+(.+)$') { $tok = $Matches[1].Trim() }
                    if ($tok -notmatch '^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$') {
                        Write-Fail $ctx "令牌格式不对：应是 eyJhbGci... 开头的三段式 JWT（可连 Bearer 前缀一起粘贴）"; break
                    }
                    [void](Save-AuthField "token" $tok)
                }
                if ($em) { [void](Save-AuthField "email" $em) }
                if ($pw) {
                    if ($pw -eq "-CLEAR-") { [void](Save-AuthField "password" "") } else { [void](Save-AuthField "password" $pw) }
                }
                if ($ck -ne "" -and $ck -ne $null) {
                    if ($ck.Trim() -eq "-CLEAR-") {
                        [void](Save-AuthField "cookie" "")
                    } else {
                        # 允许整段粘贴（"dl_sess=xxx; other=y"）或只粘一个值
                        $c1 = $ck.Trim().Trim('"').Trim("'")
                        $c1 = ($c1 -replace '[\r\n]+', ' ')
                        if ($c1 -notmatch '=') { $c1 = "dl_sess=" + $c1 }
                        [void](Save-AuthField "cookie" $c1)
                    }
                }
                Load-AuthJson   # 刷新内存里的令牌/凭据，立即生效（无需重启）
                Write-Json $ctx @{ ok = $true; saved = $true }
            }

            "/api/settings" {
                $p = (Get-Param $ctx "outRoot")
                if (-not [string]::IsNullOrWhiteSpace($p)) {
                    $n = Normalize-Dir $p
                    if (-not $n) { Write-Fail $ctx "目录无效，需要绝对路径（如 D:\短剧）"; break }
                    $script:OutRoot = $n
                    Save-Settings
                }
                Write-Json $ctx @{ ok = $true; outRoot = [string]$script:OutRoot; default = [string]$DefaultOutRoot }
            }

            # 页内目录浏览（原生 FolderBrowserDialog 在服务被非交互进程拉起时弹不到桌面，改用页面内弹窗）
            "/api/ls" {
                $dir = (Get-Param $ctx "dir")
                if ([string]::IsNullOrWhiteSpace($dir)) {
                    $drv = New-Object System.Collections.ArrayList
                    try {
                        foreach ($d in [IO.DriveInfo]::GetDrives()) {
                            if (-not $d.IsReady) { continue }
                            $lbl = ""
                            try { $lbl = [string]$d.VolumeLabel } catch { }
                            [void]$drv.Add(@{ name = [string]$d.Name; label = $lbl; path = [string]$d.RootDirectory.FullName })
                        }
                    } catch { }
                    Write-Json $ctx @{ ok = $true; path = ""; parent = ""; dirs = @(); drives = $drv }
                    break
                }
                $n = Normalize-Dir $dir
                if (-not $n) { $n = $dir.Trim().Trim('"') }
                $n = $n.TrimEnd('\')
                if ($n -match '^[A-Za-z]:$') { $n = $n + "\" }
                if (-not (Test-Path -LiteralPath $n -PathType Container)) {
                    Write-Fail $ctx ("目录不存在或无法访问: " + $dir)
                    break
                }
                $list = @(Get-ChildItem -LiteralPath $n -Directory -Force -ErrorAction SilentlyContinue |
                          Where-Object { -not ($_.Attributes -band [IO.FileAttributes]::System) } |
                          Sort-Object Name)
                $out = New-Object System.Collections.ArrayList
                $cnt = 0
                foreach ($e in $list) {
                    [void]$out.Add(@{ name = [string]$e.Name; path = [string]$e.FullName })
                    $cnt++
                    if ($cnt -ge 400) { break }
                }
                $parent = ""
                try { $parent = [string][IO.Path]::GetDirectoryName($n) } catch { $parent = "" }
                if ($parent -match '^[A-Za-z]:\\?$') { $parent = "" }   # 盘根的上一步回到盘符列表
                Write-Json $ctx @{ ok = $true; path = $n; parent = $parent; dirs = $out; total = $list.Count }
            }

            "/api/free" {
                try {
                    # 必须带 cache-buster：/free 的 HTML 会被 CDN 缓存，不加会一直拿到上一批
                    $cb = [DateTime]::UtcNow.Ticks
                    $html = Get-Text ("https://dramlyx.com/free?cb=" + $cb)
                    $m = [regex]::Match($html, '<script type="application/json" id="ssr-data">([\s\S]*?)</script>')
                    if (-not $m.Success) { Write-Fail $ctx "免费页结构变化，未找到 ssr-data"; break }
                    $ssr = $m.Groups[1].Value | ConvertFrom-Json

                    # 站点已把免费池数据从页面 SSR 挪到 /api/free-pool（ssr-data.dramas 现在恒为空数组），
                    # 所以 SSR 里没有剧时回退到该接口取同一批数据
                    $poolItems = @($ssr.dramas)
                    $dayStr = [string]$ssr.day
                    $rotate = 60
                    if ($ssr.rotate -match '^\d+$') { $rotate = [int]$ssr.rotate }
                    $nextAtUtc = $null
                    $source = "ssr"
                    if ($poolItems.Count -eq 0) {
                        $pj = Api-Json ("https://dramlyx.com/api/free-pool?cb=" + [DateTime]::UtcNow.Ticks)
                        $poolItems = @($pj.items)
                        $source = "free-pool"
                        $dayStr = [string]$pj.day
                        if ($pj.rotate_minutes -match '^\d+$') { $rotate = [int]$pj.rotate_minutes }
                        if (-not [string]::IsNullOrWhiteSpace([string]$pj.next_at)) {
                            try {
                                $nextAtUtc = [datetime]::Parse([string]$pj.next_at, [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::AdjustToUniversal)
                            } catch { $nextAtUtc = $null }
                        }
                    }

                    # 已下载过的剧（按目录名结尾匹配）
                    $dirs = @()
                    if (Test-Path -LiteralPath $OutRoot) {
                        foreach ($d0 in (Get-ChildItem -LiteralPath $OutRoot -Directory -ErrorAction SilentlyContinue)) {
                            $dirs += [string]$d0.Name
                        }
                    }

                    $items = New-Object System.Collections.ArrayList
                    foreach ($d in $poolItems) {
                        $t = [string]$d.title_i18n.en
                        if ([string]::IsNullOrWhiteSpace($t)) { $t = [string]$d.title_i18n.zh }
                        if ([string]::IsNullOrWhiteSpace($t)) { $t = [string]$d.slug }
                        $dl = $false
                        foreach ($n in $dirs) { if ($n.EndsWith($t)) { $dl = $true; break } }
                        [void]$items.Add(@{
                            id         = [string]$d.id
                            slug       = [string]$d.slug
                            title      = $t
                            cover      = [string]$d.cover_path
                            epCount    = [int]$d.ep_count
                            freeCount  = [int]$d.free_ep_count
                            payMode    = [string]$d.pay_mode
                            vip        = (($d.vip -eq $true) -or ($d.vip_only -eq $true))
                            downloaded = $dl
                        })
                    }

                    # 换批倒计时：优先用站点给的 next_at；否则按 day（UTC 整点窗口起点）+ rotate 推算
                    $nextUtc = $null
                    $startLocal = ""
                    if ($nextAtUtc -ne $null) {
                        $nextUtc = $nextAtUtc
                        $nowUtc0 = [datetime]::UtcNow
                        $g0 = 0
                        while ($nextUtc -le $nowUtc0 -and $g0 -lt 100000) {
                            $nextUtc = $nextUtc.AddMinutes($rotate)
                            $g0++
                        }
                        if ($dayStr) {
                            try { $startLocal = [datetime]::SpecifyKind([datetime]::Parse($dayStr), [DateTimeKind]::Utc).ToLocalTime().ToString("HH:mm") } catch { }
                        }
                    } elseif ($dayStr) {
                        try {
                            $startUtc = [datetime]::SpecifyKind([datetime]::Parse($dayStr), [DateTimeKind]::Utc)
                            $nextUtc = $startUtc.AddMinutes($rotate)
                            $nowUtc = [datetime]::UtcNow
                            $guard = 0
                            while ($nextUtc -le $nowUtc -and $guard -lt 100000) {
                                $nextUtc = $nextUtc.AddMinutes($rotate)
                                $guard++
                            }
                            $startLocal = $startUtc.ToLocalTime().ToString("HH:mm")
                        } catch { $nextUtc = $null }
                    }

                    $nowMs = ([DateTimeOffset]([datetime]::UtcNow)).ToUnixTimeMilliseconds()
                    $endsAt = 0
                    $endsAtLocal = ""
                    if ($nextUtc -ne $null) {
                        $endsAt = ([DateTimeOffset]$nextUtc).ToUnixTimeMilliseconds()
                        $endsAtLocal = $nextUtc.ToLocalTime().ToString("HH:mm")
                    }

                    Write-Json $ctx @{
                        ok            = $true
                        source        = $source
                        count         = $items.Count
                        rotate        = $rotate
                        windowStart   = $startLocal
                        windowEnd     = $endsAtLocal
                        endsAt        = $endsAt
                        now           = $nowMs
                        stale         = ($endsAt -gt 0 -and ($endsAt - $nowMs) -le 0)
                        items         = $items
                    }
                } catch {
                    Write-Fail $ctx ("读取免费目录失败: " + $_.Exception.Message)
                }
            }

            # 站点全量短剧目录：/api/dramas 支持 sort(latest|hot) + offset + limit（上限约 100）+ q 关键字
            "/api/all" {
                try {
                    $sort = Get-Param $ctx "sort"
                    if ($sort -ne "hot" -and $sort -ne "latest") { $sort = "latest" }

                    $offset = 0
                    $o = Get-Param $ctx "offset"
                    if ($o -match '^\d+$') { $offset = [int]$o }

                    $limit = 48
                    $l = Get-Param $ctx "limit"
                    if ($l -match '^\d+$') { $limit = [int]$l }
                    if ($limit -lt 1) { $limit = 48 }
                    if ($limit -gt 96) { $limit = 96 }

                    $q = Get-Param $ctx "q"
                    $q = ([string]$q).Trim()

                    $u = "https://dramlyx.com/api/dramas?sort=" + $sort +
                         "&offset=" + $offset + "&limit=" + $limit +
                         "&cb=" + [DateTime]::UtcNow.Ticks
                    if ($q.Length -gt 0) { $u += ("&q=" + [Uri]::EscapeDataString($q)) }

                    $pj = Api-Json $u

                    # 已下载过的剧（目录名以剧名结尾）
                    $dirs = @()
                    if (Test-Path -LiteralPath $OutRoot) {
                        foreach ($d0 in (Get-ChildItem -LiteralPath $OutRoot -Directory -ErrorAction SilentlyContinue)) {
                            $dirs += [string]$d0.Name
                        }
                    }

                    $items = New-Object System.Collections.ArrayList
                    foreach ($d in @($pj.items)) {
                        $t = [string]$d.title_i18n.en
                        if ([string]::IsNullOrWhiteSpace($t)) { $t = [string]$d.title_i18n.zh }
                        if ([string]::IsNullOrWhiteSpace($t)) { $t = [string]$d.slug }
                        $dl = $false
                        foreach ($n in $dirs) { if ($n.EndsWith($t)) { $dl = $true; break } }

                        $createdMs = 0
                        if (-not [string]::IsNullOrWhiteSpace([string]$d.created_at)) {
                            try {
                                $createdMs = ([DateTimeOffset]::Parse([string]$d.created_at,
                                    [Globalization.CultureInfo]::InvariantCulture).ToUnixTimeMilliseconds())
                            } catch { $createdMs = 0 }
                        }

                        [void]$items.Add(@{
                            id         = [string]$d.id
                            slug       = [string]$d.slug
                            title      = $t
                            cover      = [string]$d.cover_path
                            epCount    = [int]$d.ep_count
                            freeCount  = [int]$d.free_ep_count
                            payMode    = [string]$d.pay_mode
                            vip        = (($d.vip -eq $true) -or ($d.vip_only -eq $true))
                            heat       = [int]$d.heat
                            createdAt  = $createdMs
                            downloaded = $dl
                        })
                    }

                    $total = [int]$pj.total
                    $hasMore = ($pj.has_more -eq $true)

                    Write-Json $ctx @{
                        ok      = $true
                        sort    = $sort
                        q       = $q
                        offset  = $offset
                        limit   = $limit
                        total   = $total
                        hasMore = $hasMore
                        count   = $items.Count
                        now     = ([DateTimeOffset]([datetime]::UtcNow)).ToUnixTimeMilliseconds()
                        items   = $items
                    }
                } catch {
                    Write-Fail $ctx ("读取全部短剧失败: " + $_.Exception.Message)
                }
            }

            # 仅看 VIP：分片扫描全站筛出 vip:true 的剧；前端轮询 progress 直到 done
            "/api/vip-list" {
                try {
                    $force = ((Get-Param $ctx "force") -eq "1")
                    $cached = $null
                    if (-not $force) { $cached = Read-VipCache }
                    if ($cached -ne $null) {
                        Write-Json $ctx @{ ok = $true; done = $true; progress = 100; count = @($cached).Count; items = @($cached) }
                        break
                    }
                    if ($script:VipScan.done -and -not $force) {
                        $all = @($script:VipScan.items)
                        Write-VipCache $all
                        Write-Json $ctx @{ ok = $true; done = $true; progress = 100; count = $all.Count; items = $all }
                        break
                    }
                    if ($force -or $script:VipScan.started -eq 0) {
                        $script:VipScan = @{ page = 0; totalPages = 89; items = New-Object System.Collections.ArrayList; done = $false; started = (Now-Ms) }
                    }
                    # 每批扫描 8 页，间隔 550ms（限流 120/60s 之下）
                    $batch = 0
                    while ($script:VipScan.page -lt $script:VipScan.totalPages -and $batch -lt 8) {
                        $off = $script:VipScan.page * 100
                        $u = "https://dramlyx.com/api/dramas?sort=latest&offset=" + $off +
                             "&limit=100&cb=" + [DateTime]::UtcNow.Ticks
                        try {
                            $pj = Api-Json $u
                            foreach ($d in @($pj.items)) {
                                $isVip = (($d.vip -eq $true) -or ($d.vip_only -eq $true))
                                if ($isVip) { [void]$script:VipScan.items.Add((Map-VipItem $d)) }
                            }
                            if ($pj.has_more -ne $true) { $script:VipScan.totalPages = $script:VipScan.page + 1 }
                        } catch { }
                        $script:VipScan.page++
                        $batch++
                        if ($script:VipScan.page -lt $script:VipScan.totalPages) { Start-Sleep -Milliseconds 550 }
                    }
                    $done = ($script:VipScan.page -ge $script:VipScan.totalPages)
                    $prog = [int](100 * $script:VipScan.page / $script:VipScan.totalPages)
                    if ($done) {
                        $all = @($script:VipScan.items)
                        $script:VipScan.done = $true
                        Write-VipCache $all
                        Write-Json $ctx @{ ok = $true; done = $true; progress = 100; count = $all.Count; items = $all }
                    } else {
                        Write-Json $ctx @{ ok = $true; done = $false; progress = $prog; page = $script:VipScan.page; totalPages = $script:VipScan.totalPages; count = $script:VipScan.items.Count }
                    }
                } catch {
                    Write-Fail $ctx ("仅看 VIP 扫描失败: " + $_.Exception.Message)
                }
            }

            "/api/cover" {
                $id = (Get-Param $ctx "id")
                $u = (Get-Param $ctx "u")
                $cache = Get-CoverFile $id
                if ($cache -ne $null -and (Test-Path -LiteralPath $cache)) {
                    try {
                        $bytes = [IO.File]::ReadAllBytes($cache)
                        $res = $ctx.Response
                        $res.StatusCode = 200
                        $res.ContentType = "image/jpeg"
                        $res.Headers.Add("Cache-Control", "max-age=604800")
                        $res.ContentLength64 = $bytes.Length
                        $res.OutputStream.Write($bytes, 0, $bytes.Length)
                        $res.Close()
                        break
                    } catch { }
                }
                if ([string]::IsNullOrWhiteSpace($u) -or $u -notmatch '^https://media\.dramlyx\.com/') {
                    Write-Fail $ctx "bad cover url" 400; break
                }
                try {
                    $bytes = Http-GetBytes $u "image/avif,image/webp,image/*,*/*;q=0.8"
                    if ($cache -ne $null) {
                        try { [IO.File]::WriteAllBytes($cache, $bytes) } catch { }
                        # 封面缓存按剧 id 长期留存，但「全部短剧」翻页会不断引入新剧，
                        # 单张 200KB 上下，必须限总量，否则长期跑下来会吃掉几个 G
                        $script:CoverWrites = [int]$script:CoverWrites + 1
                        if (($script:CoverWrites % 40) -eq 0) { Trim-CoverCache 1200 900 }
                    }
                    $res = $ctx.Response
                    $res.StatusCode = 200
                    $res.ContentType = "image/jpeg"
                    $res.Headers.Add("Cache-Control", "max-age=604800")
                    $res.ContentLength64 = $bytes.Length
                    $res.OutputStream.Write($bytes, 0, $bytes.Length)
                    $res.Close()
                } catch {
                    Write-Fail $ctx ("封面读取失败: " + $_.Exception.Message) 502
                }
            }

            # HLS 预览代理：媒体域名对非本站 Origin 直接 403，浏览器直连播不了，统一走本地转发
            "/api/hls" {
                $u = (Get-Param $ctx "u")
                if ([string]::IsNullOrWhiteSpace($u) -or $u -notmatch '^https://media\.dramlyx\.com/') {
                    Write-Fail $ctx "bad media url" 400; break
                }
                try { $bytes = Http-GetBytes $u "*/*" }
                catch { Write-Fail $ctx ("媒体读取失败: " + $_.Exception.Message) 502; break }

                $head = ""
                try { $head = [Text.Encoding]::ASCII.GetString($bytes, 0, [Math]::Min(200, $bytes.Length)) } catch { }

                if ($head.Contains("#EXTM3U")) {
                    $txt = [Text.Encoding]::UTF8.GetString($bytes)
                    $base = New-Object System.Uri($u)
                    $rx = [regex]'URI="([^"]+)"'
                    $outLines = @()
                    foreach ($ln0 in ($txt -split "`n")) {
                        $ln = $ln0.TrimEnd("`r")
                        $t = $ln.Trim()
                        if ($t -eq "") { $outLines += ""; continue }
                        if ($t.StartsWith("#")) {
                            $sb = New-Object System.Text.StringBuilder
                            $pos = 0
                            foreach ($m in $rx.Matches($ln)) {
                                [void]$sb.Append($ln.Substring($pos, $m.Index - $pos))
                                $abs = ([Uri]::new($base, $m.Groups[1].Value)).AbsoluteUri
                                [void]$sb.Append('URI="/api/hls?u=' + [Uri]::EscapeDataString($abs) + '"')
                                $pos = $m.Index + $m.Length
                            }
                            [void]$sb.Append($ln.Substring($pos))
                            $outLines += $sb.ToString()
                            continue
                        }
                        $abs = ([Uri]::new($base, $t)).AbsoluteUri
                        $outLines += ("/api/hls?u=" + [Uri]::EscapeDataString($abs))
                    }
                    $body = [Text.Encoding]::UTF8.GetBytes(($outLines -join "`n"))
                    $res = $ctx.Response
                    $res.StatusCode = 200
                    $res.ContentType = "application/vnd.apple.mpegurl"
                    $res.Headers.Add("Cache-Control", "no-store")
                    $res.ContentLength64 = $body.Length
                    $res.OutputStream.Write($body, 0, $body.Length)
                    $res.Close()
                    break
                }

                $ctype = "video/mp2t"
                if ($u -match '\.m4s(\?|$)') { $ctype = "video/iso.segment" }
                elseif ($u -match '\.(key|bin)(\?|$)') { $ctype = "application/octet-stream" }
                $res = $ctx.Response
                $res.StatusCode = 200
                $res.ContentType = $ctype
                $res.Headers.Add("Cache-Control", "max-age=1800")
                $res.ContentLength64 = $bytes.Length
                $res.OutputStream.Write($bytes, 0, $bytes.Length)
                $res.Close()
            }

            "/api/resolve" {
                $url = (Get-Param $ctx "url")
                if ([string]::IsNullOrWhiteSpace($url)) { Write-Fail $ctx "missing url"; break }
                if ((Apply-Dir ((Get-Param $ctx "dir"))) -eq -1) {
                    Write-Fail $ctx "保存目录无效：需要已存在的绝对路径（如 D:\短剧）"
                    break
                }
                $key = Parse-Key $url
                if (-not $key) { Write-Fail $ctx "无法从链接解析剧集标识，请给 https://dramlyx.com/drama/d-xxxxxxx 形式的链接"; break }
                try {
                    $d = Api-Json ("https://dramlyx.com/api/dramas/" + $key)
                    if (-not $d.id) { Write-Fail $ctx "剧集不存在: $key"; break }
                    $raw = Api-Json ("https://dramlyx.com/api/dramas/" + $d.id + "/episodes")
                    $eps = New-Object System.Collections.ArrayList
                    $freeCnt = 0
                    $lockCnt = 0
                    foreach ($e in $raw) {
                        $lk = ($e.locked -eq $true)
                        if ($lk) { $lockCnt++ } else { $freeCnt++ }
                        if ($eps.Count -lt 300) {
                            # 带上 episode id：解析页可据此现场取播放地址（不依赖是否已入库）
                            [void]$eps.Add(@{ seq = [int]$e.seq; dur = [int]$e.duration_sec; locked = $lk; id = [string]$e.id })
                        }
                    }
                    $title = $d.title_i18n.en
                    $synopsis = [string]$d.desc_i18n.en
                    if ([string]::IsNullOrWhiteSpace($synopsis)) { $synopsis = [string]$d.desc_i18n.zh }
                    $tagList = @()
                    foreach ($t in @($d.tags)) { if (-not [string]::IsNullOrWhiteSpace([string]$t)) { $tagList += [string]$t } }
                    $catList = @()
                    foreach ($c in @($d.categories)) { if (-not [string]::IsNullOrWhiteSpace([string]$c)) { $catList += [string]$c } }
                    $folder = Join-Path $OutRoot ((Get-Date -Format "yyyy-MM-dd") + " " + (Safe-Name $title))
                    Write-Json $ctx @{
                        ok         = $true
                        key        = $key
                        id         = $d.id
                        title      = $title
                        cover      = $d.cover_path
                        epCount    = [int]$d.ep_count
                        freeCount  = $freeCnt
                        lockCount  = $lockCnt
                        payMode    = $d.pay_mode
                        synopsis   = $synopsis
                        tags       = $tagList
                        categories = $catList
                        folder     = $folder
                        episodes   = $eps
                    }
                } catch {
                    Write-Fail $ctx ("解析失败: " + $_.Exception.Message)
                }
            }

            # ---------- 资源库 ----------
            "/api/library" {
                $items = Read-LibItems
                $dirs = Get-LocalDirs
                $out = New-Object System.Collections.ArrayList
                foreach ($x in $items) {
                    $n = 0
                    foreach ($e in @($x.episodes)) { if ($e.hls) { $n++ } }
                    # 兜底：0 集条目一律不返回（启动时已清，这里防止老脚本并发写回来）
                    if ($n -le 0) { continue }
                    # 目录被删/改名的条目照样列出来，但前端灰显「目录已不在」，由用户决定是否移除
                    $ldir = Resolve-LocalDir $dirs ([string]$x.title)
                    [void]$out.Add(@{
                        id           = [string]$x.id
                        slug         = [string]$x.slug
                        title        = [string]$x.title
                        synopsis     = [string]$x.synopsis
                        cover        = [string]$x.cover
                        epCount      = [int]$x.epCount
                        freeCount    = $n
                        lockCount    = [int]$x.lockCount
                        capturedAt   = [int64]$x.capturedAt
                        folderExists = (-not [string]::IsNullOrWhiteSpace($ldir))
                        localCount   = (Count-LocalEps $ldir)
                    })
                }
                Write-Json $ctx @{ ok = $true; count = $out.Count; items = $out; hasBak = (Test-Path -LiteralPath $LibBak) }
            }

            # 从上一版备份恢复（写库现在是原子替换，每次保存都会把旧版本留在 library.bak.json）
            "/api/lib-restore" {
                if (-not (Test-Path -LiteralPath $LibBak)) { Write-Fail $ctx "没有备份可恢复"; break }
                try {
                    $t = [IO.File]::ReadAllText($LibBak, [Text.Encoding]::UTF8)
                    $o = $t | ConvertFrom-Json
                    $list = @()
                    foreach ($x in @($o.items)) { if ($x -ne $null) { $list += $x } }
                    if ($list.Count -eq 0) { Write-Fail $ctx "备份是空的，未恢复"; break }
                    # 备份里可能带着早期的「0 集」条目，恢复时一并剔除
                    $clean = @()
                    foreach ($x in $list) {
                        $n = 0
                        foreach ($e in @($x.episodes)) { if ($e.hls) { $n++ } }
                        if ($n -gt 0) { $clean += $x }
                    }
                    if ($clean.Count -eq 0) { Write-Fail $ctx "备份里没有可用条目，未恢复"; break }
                    Write-LibItems $clean
                    $dropped = $list.Count - $clean.Count
                    Write-Json $ctx @{ ok = $true; count = $clean.Count; dropped = $dropped }
                } catch {
                    Write-Fail $ctx ("恢复失败: " + $_.Exception.Message) 500
                }
            }

            "/api/lib-item" {
                $id = (Get-Param $ctx "id")
                $items = Read-LibItems
                $it = $null
                foreach ($x in $items) { if ([string]$x.id -eq $id -or [string]$x.slug -eq $id) { $it = $x; break } }
                if ($it -eq $null) { Write-Fail $ctx "资源库里没有这部剧"; break }
                # 先把本地目录读出来，后面逐集标 have（本地已有就不再提示下载）
                $lfolder = Find-LocalFolder ([string]$it.title)
                $localSeqs = @()
                if (-not [string]::IsNullOrWhiteSpace($lfolder)) {
                    foreach ($f in (Get-ChildItem -LiteralPath $lfolder -File -ErrorAction SilentlyContinue)) {
                        if ($f.Name -match '^第(\d{3})集\.(mp4|ts)$') { $localSeqs += [int]$Matches[1] }
                    }
                }
                $now = Now-Ms
                $eps = New-Object System.Collections.ArrayList
                foreach ($e in @($it.episodes)) {
                    $fresh = $false
                    if ([string]$e.hls -ne "" -and [int64]$e.at -gt 0 -and (([int64]$e.at) + (8 * 60 * 1000)) -gt $now) { $fresh = $true }
                    [void]$eps.Add(@{
                        seq     = [int]$e.seq
                        id      = [string]$e.id
                        dur     = [int]$e.dur
                        state   = [string]$e.state
                        expired = (-not $fresh)
                        have    = ($localSeqs -contains [int]$e.seq)
                    })
                }
                $folder = if ([string]::IsNullOrWhiteSpace($lfolder)) {
                    Join-Path $OutRoot ((Get-Date -Format "yyyy-MM-dd") + " " + (Safe-Name ([string]$it.title)))
                } else { $lfolder }
                Write-Json $ctx @{
                    ok         = $true
                    id         = [string]$it.id
                    slug       = [string]$it.slug
                    title      = [string]$it.title
                    synopsis   = [string]$it.synopsis
                    tags       = @($it.tags)
                    categories = @($it.categories)
                    cover      = [string]$it.cover
                    epCount    = [int]$it.epCount
                    freeCount  = $eps.Count
                    lockCount  = [int]$it.lockCount
                    capturedAt = [int64]$it.capturedAt
                    url        = [string]$it.url
                    folder     = $folder
                    localSeqs  = @($localSeqs | Sort-Object)
                    episodes   = $eps
                }
            }

            "/api/lib-extract" {
                $url = (Get-Param $ctx "url")
                if ([string]::IsNullOrWhiteSpace($url)) { Write-Fail $ctx "missing url"; break }
                if ($script:Extract -ne $null) {
                    $alive = $false
                    try { $alive = -not $script:Extract.Process.HasExited } catch { $alive = $false }
                    if ($alive) { Write-Fail $ctx "已有提取任务在运行，请稍等"; break }
                }
                # 起新任务前再清一次残留提取进程：重启后 $script:Extract 被清空，
                # 上一轮的子进程可能还活着，两个一起打站点接口必然叠加撞 429
                [void](Clear-OrphanExtract)
                $jobDir = Join-Path $env:TEMP ("libex_" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
                New-Item -ItemType Directory -Force -Path $jobDir | Out-Null
                $progFile = Join-Path $jobDir "progress.json"
                $logFile = Join-Path $jobDir "extract.log"
                $launcher = Join-Path $jobDir "run.ps1"

                $body = @"
`$ErrorActionPreference = 'Continue'
& '$ExtractScript' -Url '$url' -LibFile '$LibFile' -Progress '$progFile' *>&1 | ForEach-Object {
    `$line = [string]`$_
    Add-Content -LiteralPath '$logFile' -Value `$line -Encoding UTF8 -ErrorAction SilentlyContinue
    Write-Host `$line
}
exit `$LASTEXITCODE
"@
                [IO.File]::WriteAllText($launcher, $body, (New-Object System.Text.UTF8Encoding($true)))
                $psi = New-Object System.Diagnostics.ProcessStartInfo
                $psi.FileName = "powershell.exe"
                $psi.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$launcher`""
                $psi.UseShellExecute = $false
                $psi.CreateNoWindow = $true
                $proc = [Diagnostics.Process]::Start($psi)
                $script:Extract = @{ Process = $proc; Progress = $progFile; Log = $logFile; JobDir = $jobDir; Url = $url; Started = (Get-Date); Mode = "one" }
                Write-Json $ctx @{ ok = $true; started = $true; pid = $proc.Id; mode = "one" }
            }

            # 一键提取当前免费池里的所有剧（跳过已在库的，可 Force 重提）
            "/api/lib-extract-all" {
                if ($script:Extract -ne $null) {
                    $alive = $false
                    try { $alive = -not $script:Extract.Process.HasExited } catch { $alive = $false }
                    if ($alive) { Write-Fail $ctx "已有提取任务在运行，请稍等"; break }
                }
                # 起新任务前再清一次残留提取进程：重启后 $script:Extract 被清空，
                # 上一轮的子进程可能还活着，两个一起打站点接口必然叠加撞 429
                [void](Clear-OrphanExtract)
                $forceAll = ((Get-Param $ctx "force") -eq "1")
                $limAll = 0
                $lm = (Get-Param $ctx "limit")
                if ($lm -match '^\d+$') { $limAll = [int]$lm }

                $jobDir = Join-Path $env:TEMP ("liball_" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
                New-Item -ItemType Directory -Force -Path $jobDir | Out-Null
                $progFile = Join-Path $jobDir "progress.json"
                $logFile = Join-Path $jobDir "extract.log"
                $stopFile = Join-Path $jobDir "stop.flag"
                $launcher = Join-Path $jobDir "run.ps1"

                $forceArg = if ($forceAll) { " -ForceReextract" } else { "" }
                $limArg = if ($limAll -gt 0) { " -Limit $limAll" } else { "" }
                $body = @"
`$ErrorActionPreference = 'Continue'
& '$ExtractAllScript' -LibFile '$LibFile' -Progress '$progFile' -StopFile '$stopFile'$forceArg$limArg *>&1 | ForEach-Object {
    `$line = [string]`$_
    Add-Content -LiteralPath '$logFile' -Value `$line -Encoding UTF8 -ErrorAction SilentlyContinue
    Write-Host `$line
}
exit `$LASTEXITCODE
"@
                [IO.File]::WriteAllText($launcher, $body, (New-Object System.Text.UTF8Encoding($true)))
                $psi = New-Object System.Diagnostics.ProcessStartInfo
                $psi.FileName = "powershell.exe"
                $psi.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$launcher`""
                $psi.UseShellExecute = $false
                $psi.CreateNoWindow = $true
                $proc = [Diagnostics.Process]::Start($psi)
                $script:Extract = @{ Process = $proc; Progress = $progFile; Log = $logFile; JobDir = $jobDir; StopFile = $stopFile; Url = "free-pool"; Started = (Get-Date); Mode = "all" }
                Write-Json $ctx @{ ok = $true; started = $true; pid = $proc.Id; mode = "all"; force = $forceAll }
            }

            # 停止正在跑的提取（单个或批量）
            "/api/lib-stop" {
                if ($script:Extract -eq $null) { Write-Json $ctx @{ ok = $true; idle = $true }; break }
                $sf = [string]$script:Extract["StopFile"]
                if ([string]::IsNullOrWhiteSpace($sf)) {
                    $jd = [string]$script:Extract["JobDir"]
                    if ($jd) { $sf = Join-Path $jd "stop.flag" }
                }
                if ([string]::IsNullOrWhiteSpace($sf)) { Write-Fail $ctx "当前任务不支持停止"; break }
                try { [IO.File]::WriteAllText($sf, "1", (New-Object System.Text.UTF8Encoding($false))) } catch { }
                Write-Json $ctx @{ ok = $true; stopping = $true }
            }

            "/api/lib-status" {
                # 子进程撞 429 会自己写 limit.json，这里每次轮询都补读一次，内存里没有也能拿到
                $now0 = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
                if ($script:LimitUntil -le $now0) {
                    $fromFile = Read-LimitFile
                    if ($fromFile -gt 0) { $script:LimitUntil = $fromFile }
                }
                if ($script:Extract -eq $null) {
                    $nowMs = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
                    if ($script:LimitUntil -le $nowMs) {
                        if ($script:LimitUntil -gt 0) { $script:LimitUntil = [int64]0; Save-LimitUntil }
                        else { $script:LimitUntil = [int64]0 }
                    }
                    Write-Json $ctx @{ ok = $true; idle = $true; limited = ($script:LimitUntil -gt 0); limitedUntil = [int64]$script:LimitUntil }
                    break
                }
                $x = $script:Extract
                $prog = @{ stage = "start"; done = 0; total = 0; msg = "准备中…" }
                $pf = [string]$x["Progress"]
                if (Test-Path -LiteralPath $pf) {
                    try {
                        $t = [IO.File]::ReadAllText($pf, [Text.Encoding]::UTF8)
                        if (-not [string]::IsNullOrWhiteSpace($t)) { $prog = $t | ConvertFrom-Json }
                    } catch { }
                }
                # 429 解封时刻：进度文件里带过来，服务端缓存一份，任务记录没了也能回显
                $lu = [int64]0
                try { $lu = [int64]$prog.limitedUntil } catch { $lu = [int64]0 }
                # 子进程没写 limitedUntil（旧进度文件）时，用「进度写入时刻 + 10 分钟」兜底，别把倒计时丢了
                if ($lu -le 0 -and [string]$prog.stage -eq 'limited') {
                    try { $atMs = [int64]$prog.at; if ($atMs -gt 0) { $lu = $atMs + 600000 } } catch { }
                }
                $nowMs = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
                if ($lu -gt $nowMs) {
                    if ($lu -gt $script:LimitUntil) { $script:LimitUntil = $lu; Save-LimitUntil }
                } else { $lu = [int64]0 }
                # 与缓存取较晚者：服务重启后进度文件可能已被清，但缓存里还有解封时刻
                if ($script:LimitUntil -gt $nowMs -and $script:LimitUntil -gt $lu) { $lu = $script:LimitUntil }
                $running = $false
                $exit = $null
                try {
                    $proc = $x["Process"]
                    if ($proc -ne $null) {
                        if (-not $proc.HasExited) { $running = $true } else { $exit = $proc.ExitCode }
                    }
                } catch { }
                $logTail = @()
                $lf = [string]$x["Log"]
                if ($lf -and (Test-Path -LiteralPath $lf)) {
                    try {
                        $raw = [IO.File]::ReadAllLines($lf, [Text.Encoding]::UTF8)
                        $st = [Math]::Max(0, $raw.Count - 6)
                        for ($i = $st; $i -lt $raw.Count; $i++) { $logTail += [string]$raw[$i] }
                    } catch { }
                }
                Write-Json $ctx @{
                    ok          = $true
                    running     = $running
                    exit        = $exit
                    mode        = [string]$x["Mode"]
                    stage       = [string]$prog.stage
                    done        = [int]$prog.done
                    total       = [int]$prog.total
                    msg         = [string]$prog.msg
                    itemId      = [string]$prog.itemId
                    dramaIndex  = [int]$prog.dramaIndex
                    dramaTotal  = [int]$prog.dramaTotal
                    dramaTitle  = [string]$prog.dramaTitle
                    allDone     = [int]$prog.allDone
                    allTotal    = [int]$prog.allTotal
                    url         = [string]$x["Url"]
                    limited     = ($lu -gt 0)
                    limitedUntil= $lu
                    elapsed     = [math]::Round(((Get-Date) - $x["Started"]).TotalSeconds, 1)
                    log         = $logTail
                }
            }

            "/api/lib-del" {
                $id = (Get-Param $ctx "id")
                if ([string]::IsNullOrWhiteSpace($id)) { Write-Fail $ctx "missing id"; break }
                $items = Read-LibItems
                $kept = @()
                $removed = 0
                foreach ($x in $items) {
                    if ([string]$x.id -eq $id -or [string]$x.slug -eq $id) { $removed++ } else { $kept += $x }
                }
                Write-LibItems $kept
                Write-Json $ctx @{ ok = $true; removed = $removed; count = $kept.Count }
            }

            "/api/lib-download" {
                $id = (Get-Param $ctx "id")
                $seqs = (Get-Param $ctx "seqs")
                if ([string]::IsNullOrWhiteSpace($seqs)) { $seqs = "all" }
                if ([string]::IsNullOrWhiteSpace($id)) { Write-Fail $ctx "missing id"; break }
                if ((Apply-Dir ((Get-Param $ctx "dir"))) -eq -1) {
                    Write-Fail $ctx "保存目录无效：需要已存在的绝对路径（如 D:\短剧）"
                    break
                }
                if ($script:Job -ne $null) {
                    $alive = $false
                    try { $alive = -not $script:Job.Process.HasExited } catch { $alive = $false }
                    if ($alive) { Write-Fail $ctx "已有任务在运行，请等待完成或先停止"; break }
                }
                $force = ((Get-Param $ctx "force") -eq "1")

                $items = Read-LibItems
                $it = $null
                foreach ($x in $items) { if ([string]$x.id -eq $id -or [string]$x.slug -eq $id) { $it = $x; break } }
                if ($it -eq $null) { Write-Fail $ctx "资源库里没有这部剧"; break }

                $epAll = @($it.episodes)
                $total = 0
                if ($seqs -eq "all") { $total = $epAll.Count }
                else {
                    $set = @()
                    foreach ($t in ($seqs -split ',')) { if ($t.Trim() -match '^\d+$') { $set += [int]$t.Trim() } }
                    foreach ($e in $epAll) { if ($set -contains [int]$e.seq) { $total++ } }
                }
                if ($total -eq 0) { Write-Fail $ctx "没有匹配到要下载的集"; break }

                $title = [string]$it.title
                $folder = Join-Path $OutRoot ((Get-Date -Format "yyyy-MM-dd") + " " + (Safe-Name $title))

                $jobDir = Join-Path $env:TEMP ("dljob_" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
                New-Item -ItemType Directory -Force -Path $jobDir | Out-Null
                $logFile = Join-Path $jobDir "job.log"
                $launcher = Join-Path $jobDir "run.ps1"

                $dlArgs = @("-LibFile", ("'" + $LibFile + "'"), "-ItemId", ("'" + $id + "'"),
                            "-Seqs", ("'" + $seqs + "'"), "-OutRoot", ("'" + $OutRoot + "'"), "-Concurrency", "6")
                if ($force) { $dlArgs += "-Force" }

                $body = @"
`$ErrorActionPreference = 'Continue'
& '$DlLibScript' $($dlArgs -join ' ') *>&1 | ForEach-Object {
    `$line = [string]`$_
    Add-Content -LiteralPath '$logFile' -Value `$line -Encoding UTF8 -ErrorAction SilentlyContinue
    Write-Host `$line
}
exit `$LASTEXITCODE
"@
                [IO.File]::WriteAllText($launcher, $body, (New-Object System.Text.UTF8Encoding($true)))
                $psi = New-Object System.Diagnostics.ProcessStartInfo
                $psi.FileName = "powershell.exe"
                $psi.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$launcher`""
                $psi.UseShellExecute = $false
                $psi.CreateNoWindow = $true
                $proc = [Diagnostics.Process]::Start($psi)

                $jobId = [Guid]::NewGuid().ToString("N").Substring(0, 10)
                $script:Job = @{
                    Id        = $jobId
                    Kind      = "lib"
                    Process   = $proc
                    Log       = $logFile
                    JobDir    = $jobDir
                    Url       = $id
                    Started   = (Get-Date)
                    StartedMs = (Now-Ms)
                    MaxN      = 0
                    Folder    = $folder
                    Title     = $title
                    Total     = $total
                    Speed     = 0.0
                    LastBytes = 0
                    LastAt    = 0
                    Stopped   = $false
                    Finalized = $false
                }
                Add-History @{
                    id      = $jobId
                    title   = $title
                    total   = $total
                    done    = 0
                    folder  = $folder
                    kind    = "lib"
                    status  = "running"
                    started = (Now-Ms)
                    ended   = 0
                    elapsed = 0
                    bytes   = 0
                    retry   = @{ kind = "lib"; id = $id; seqs = $seqs; dir = [string]$OutRoot; force = $force }
                }
                Write-Json $ctx @{ ok = $true; started = $true; pid = $proc.Id; total = $total; folder = $folder; title = $title; jobId = $jobId }
            }

            # 解析页预览用：按 episode id 现场取播放地址，不依赖这部剧是否已入库。
            # 站点签名地址 10 分钟过期，所以每次点都重新取，不用缓存。
            "/api/ep-play" {
                $epId = (Get-Param $ctx "epId")
                if ([string]::IsNullOrWhiteSpace($epId)) { Write-Fail $ctx "missing epId"; break }
                try {
                    $pr = Get-PlayUrl $epId
                    if (-not $pr.hls) { Write-Fail $ctx "服务端未授权这一集（需付费或已退出免费池）"; break }
                    $kind = Test-StreamKind ([string]$pr.hls)
                    Write-Json $ctx @{ ok = $true; hls = [string]$pr.hls; anon = [bool]$pr.anon; stream = $kind }
                } catch {
                    Write-Fail $ctx ("取播放地址失败: " + $_.Exception.Message) 502
                }
            }

            # 预览用：每次现取一集的播放地址（库里的地址 10 分钟就过期）
            "/api/lib-play" {
                $id = (Get-Param $ctx "id")
                $seq = (Get-Param $ctx "seq")
                if ($seq -notmatch '^\d+$') { Write-Fail $ctx "missing seq"; break }
                $items = Read-LibItems
                $it = $null
                foreach ($x in $items) { if ([string]$x.id -eq $id -or [string]$x.slug -eq $id) { $it = $x; break } }
                if ($it -eq $null) { Write-Fail $ctx "资源库里没有这部剧"; break }
                $ep = $null
                foreach ($e in @($it.episodes)) { if ([int]$e.seq -eq [int]$seq) { $ep = $e; break } }
                if ($ep -eq $null) { Write-Fail $ctx ("没有第 " + $seq + " 集"); break }
                try {
                    $pr = Get-PlayUrl ([string]$ep.id)
                    if (-not $pr.hls) { Write-Fail $ctx "服务端未授权这一集（需付费或登录）"; break }
                    $kind = Test-StreamKind ([string]$pr.hls)
                    Write-Json $ctx @{ ok = $true; seq = [int]$seq; hls = [string]$pr.hls; anon = [bool]$pr.anon; stream = $kind; dur = [int]$ep.dur; title = [string]$it.title }
                } catch {
                    Write-Fail $ctx ("取播放地址失败: " + $_.Exception.Message) 502
                }
            }

            # 这一集本地有没有下载过：有就本地播，完全不依赖站点是否还在免费池
            "/api/lib-local" {
                $id = (Get-Param $ctx "id")
                $seq = (Get-Param $ctx "seq")
                if ($seq -notmatch '^\d+$') { Write-Fail $ctx "missing seq"; break }
                $f = Find-LocalEpisode $id ([int]$seq)
                if (-not $f) { Write-Json $ctx @{ ok = $false }; break }
                $fi = Get-Item -LiteralPath $f
                Write-Json $ctx @{
                    ok   = $true
                    url  = ("/api/local-video?id=" + [Uri]::EscapeDataString($id) + "&seq=" + $seq)
                    name = [string]$fi.Name
                    mb   = [math]::Round($fi.Length / 1MB, 2)
                    ext  = [string]$fi.Extension
                }
            }

            "/api/local-video" {
                $id = (Get-Param $ctx "id")
                $seq = (Get-Param $ctx "seq")
                if ($seq -notmatch '^\d+$') { Write-Fail $ctx "missing seq"; break }
                $f = Find-LocalEpisode $id ([int]$seq)
                if (-not $f) { Write-Fail $ctx "本地没有这一集" 404; break }
                Send-VideoFile $ctx $f
            }

            "/api/download" {
                $url = (Get-Param $ctx "url")
                if ([string]::IsNullOrWhiteSpace($url)) { Write-Fail $ctx "missing url"; break }
                if ((Apply-Dir ((Get-Param $ctx "dir"))) -eq -1) {
                    Write-Fail $ctx "保存目录无效：需要已存在的绝对路径（如 D:\短剧）"
                    break
                }
                if ($script:Job -ne $null) {
                    $alive = $false
                    try { $alive = -not $script:Job.Process.HasExited } catch { $alive = $false }
                    if ($alive) { Write-Fail $ctx "已有任务在运行，请等待完成或先停止"; break }
                }
                $maxN = 0
                if ((Get-Param $ctx "max") -match '^\d+$') { $maxN = [int](Get-Param $ctx "max") }
                $force = ((Get-Param $ctx "force") -eq "1")

                $jobDir = Join-Path $env:TEMP ("dljob_" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
                New-Item -ItemType Directory -Force -Path $jobDir | Out-Null
                $logFile = Join-Path $jobDir "job.log"
                $launcher = Join-Path $jobDir "run.ps1"

                $dlArgs = @("-Url", ("'" + $url + "'"), "-OutRoot", ("'" + $OutRoot + "'"))
                $seqsParam = (Get-Param $ctx "seqs")
                if (-not [string]::IsNullOrWhiteSpace($seqsParam) -and $seqsParam -match '^[0-9,]+$') {
                    $dlArgs += @("-Seqs", ("'" + $seqsParam + "'"))
                } elseif ($maxN -gt 0) {
                    $dlArgs += @("-MaxEpisodes", "$maxN")
                }
                if ($force) { $dlArgs += "-Force" }

                $jobFolder = (Get-Param $ctx "folder")
                $jobTitle = (Get-Param $ctx "title")
                $jobTotal = 0
                if ((Get-Param $ctx "total") -match '^\d+$') { $jobTotal = [int](Get-Param $ctx "total") }

                $body = @"
`$ErrorActionPreference = 'Continue'
& '$DlScript' $($dlArgs -join ' ') *>&1 | ForEach-Object {
    `$line = [string]`$_
    Add-Content -LiteralPath '$logFile' -Value `$line -Encoding UTF8 -ErrorAction SilentlyContinue
    Write-Host `$line
}
exit `$LASTEXITCODE
"@
                [IO.File]::WriteAllText($launcher, $body, (New-Object System.Text.UTF8Encoding($true)))

                $psi = New-Object System.Diagnostics.ProcessStartInfo
                $psi.FileName = "powershell.exe"
                $psi.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$launcher`""
                $psi.UseShellExecute = $false
                $psi.CreateNoWindow = $true
                $proc = [Diagnostics.Process]::Start($psi)

                $jobId = [Guid]::NewGuid().ToString("N").Substring(0, 10)
                $script:Job = @{
                    Id        = $jobId
                    Kind      = "parse"
                    Process   = $proc
                    Log       = $logFile
                    JobDir    = $jobDir
                    Url       = $url
                    Started   = (Get-Date)
                    StartedMs = (Now-Ms)
                    MaxN      = $maxN
                    Folder    = $jobFolder
                    Title     = $jobTitle
                    Total     = $jobTotal
                    Speed     = 0.0
                    LastBytes = 0
                    LastAt    = 0
                    Stopped   = $false
                    Finalized = $false
                }
                Add-History @{
                    id      = $jobId
                    title   = $(if ($jobTitle) { $jobTitle } else { $url })
                    total   = $jobTotal
                    done    = 0
                    folder  = $jobFolder
                    kind    = "parse"
                    status  = "running"
                    started = (Now-Ms)
                    ended   = 0
                    elapsed = 0
                    bytes   = 0
                    retry   = @{ kind = "parse"; url = $url; max = $maxN; seqs = $seqsParam; dir = [string]$OutRoot; force = $force }
                }
                Write-Json $ctx @{ ok = $true; started = $true; pid = $proc.Id; jobId = $jobId }
            }

            # 重新下载：按历史记录里保存的参数快照原样重发（dl-lib 对已存在的集自动跳过，
            # 所以重试只补失败的/缺的集）。老记录没有快照时回退：lib 按标题回资源库找；
            # parse 只有 title 本身是链接时才回得去
            "/api/retry" {
                $rid = (Get-Param $ctx "id")
                if ([string]::IsNullOrWhiteSpace($rid)) { Write-Fail $ctx "missing id"; break }
                $rec = $null
                foreach ($x in (Read-History)) { if ([string]$x.id -eq [string]$rid) { $rec = $x; break } }
                if ($rec -eq $null) { Write-Fail $ctx "找不到这条下载记录"; break }
                if ([string]$rec.status -eq "running") { Write-Fail $ctx "该任务还在运行中，不用重试"; break }
                if ($script:Job -ne $null) {
                    $alive = $false
                    try { $alive = -not $script:Job.Process.HasExited } catch { $alive = $false }
                    if ($alive) { Write-Fail $ctx "已有任务在运行，请等待完成或先停止"; break }
                }

                $rk = ""; $rId = ""; $rSeqs = "all"; $rUrl = ""; $rMax = 0
                $rDir = [string]$OutRoot; $rForce = $false
                if ($rec.PSObject.Properties["retry"] -and $rec.retry) {
                    $rk = [string]$rec.retry.kind
                    $rId = [string]$rec.retry.id
                    $s2 = [string]$rec.retry.seqs; if ($s2) { $rSeqs = $s2 }
                    $rUrl = [string]$rec.retry.url
                    try { if ($rec.retry.max -match '^\d+$') { $rMax = [int]$rec.retry.max } } catch { }
                    $d2 = [string]$rec.retry.dir; if ($d2 -and (Test-Path -LiteralPath $d2)) { $rDir = $d2 }
                    $rForce = ($rec.retry.force -eq $true -or [string]$rec.retry.force -eq "True")
                }
                if (-not $rk) {
                    # 老记录回退
                    $t = [string]$rec.title
                    if ([string]$rec.kind -eq "lib") {
                        $found = $null
                        foreach ($x in (Read-LibItems)) { if ([string]$x.title -eq $t) { $found = $x; break } }
                        if ($found -ne $null) { $rk = "lib"; $rId = [string]$found.id; $rSeqs = "all" }
                    } elseif ($t -match '^https?://') {
                        $rk = "parse"; $rUrl = $t
                    }
                }
                if (-not $rk) { Write-Fail $ctx "这条记录太老、缺重试参数，请从资源库或解析页重新发起下载"; break }

                # 失败集精修：失败信息里明确「下载出错」的（网络/分片校验），只重下这些集；
                # 「站点没有授权」类的失败重试也拿不到地址，保持原范围（已存在的集会被跳过）
                $m = [string]$rec.msg
                if ($m -match '下载出错') {
                    $fseqs = @()
                    foreach ($mm in [regex]::Matches($m, '第(\d{1,4})集')) {
                        $n = [int]$mm.Groups[1].Value
                        if ($fseqs -notcontains $n) { $fseqs += $n }
                    }
                    if ($fseqs.Count -gt 0) { $rSeqs = ($fseqs -join ',') }
                }

                if ($rk -eq "lib") {
                    $it = $null
                    foreach ($x in (Read-LibItems)) { if ([string]$x.id -eq $rId -or [string]$x.slug -eq $rId) { $it = $x; break } }
                    if ($it -eq $null) { Write-Fail $ctx "资源库里已没有这部剧，无法重试"; break }
                    $title = [string]$it.title
                    $epAll = @($it.episodes)
                    $total = $epAll.Count
                    if ($rSeqs -ne "all") {
                        $set = @()
                        foreach ($t2 in ($rSeqs -split ',')) { if ($t2.Trim() -match '^\d+$') { $set += [int]$t2.Trim() } }
                        $total = 0
                        foreach ($e in $epAll) { if ($set -contains [int]$e.seq) { $total++ } }
                    }
                    if ($total -eq 0) { Write-Fail $ctx "没有匹配到要下载的集"; break }
                    $folder = Join-Path $rDir ((Get-Date -Format "yyyy-MM-dd") + " " + (Safe-Name $title))
                    $dlArgs = @("-LibFile", ("'" + $LibFile + "'"), "-ItemId", ("'" + $rId + "'"),
                                "-Seqs", ("'" + $rSeqs + "'"), "-OutRoot", ("'" + $rDir + "'"), "-Concurrency", "6")
                } else {
                    $title = [string]$rec.title
                    $total = 0
                    try { $total = [int]$rec.total } catch { }
                    $folder = [string]$rec.folder
                    $dlArgs = @("-Url", ("'" + $rUrl + "'"), "-OutRoot", ("'" + $rDir + "'"))
                    if ($rSeqs -match '^[0-9,]+$' -and $rSeqs -ne "all") { $dlArgs += @("-Seqs", ("'" + $rSeqs + "'")) }
                    elseif ($rMax -gt 0) { $dlArgs += @("-MaxEpisodes", "$rMax") }
                }
                if ($rForce) { $dlArgs += "-Force" }

                $jobDir = Join-Path $env:TEMP ("dljob_" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
                New-Item -ItemType Directory -Force -Path $jobDir | Out-Null
                $logFile = Join-Path $jobDir "job.log"
                $launcher = Join-Path $jobDir "run.ps1"
                $childScript = $(if ($rk -eq "lib") { $DlLibScript } else { $DlScript })
                $jobKind = $(if ($rk -eq "lib") { "lib" } else { "parse" })

                $body = @"
`$ErrorActionPreference = 'Continue'
& '$childScript' $($dlArgs -join ' ') *>&1 | ForEach-Object {
    `$line = [string]`$_
    Add-Content -LiteralPath '$logFile' -Value `$line -Encoding UTF8 -ErrorAction SilentlyContinue
    Write-Host `$line
}
exit `$LASTEXITCODE
"@
                [IO.File]::WriteAllText($launcher, $body, (New-Object System.Text.UTF8Encoding($true)))
                $psi = New-Object System.Diagnostics.ProcessStartInfo
                $psi.FileName = "powershell.exe"
                $psi.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$launcher`""
                $psi.UseShellExecute = $false
                $psi.CreateNoWindow = $true
                $proc = [Diagnostics.Process]::Start($psi)

                $jobId = [Guid]::NewGuid().ToString("N").Substring(0, 10)
                $script:Job = @{
                    Id        = $jobId
                    Kind      = $jobKind
                    Process   = $proc
                    Log       = $logFile
                    JobDir    = $jobDir
                    Url       = $(if ($rk -eq "lib") { $rId } else { $rUrl })
                    Started   = (Get-Date)
                    StartedMs = (Now-Ms)
                    MaxN      = $rMax
                    Folder    = $folder
                    Title     = $title
                    Total     = $total
                    Speed     = 0.0
                    LastBytes = 0
                    LastAt    = 0
                    Stopped   = $false
                    Finalized = $false
                }
                Add-History @{
                    id      = $jobId
                    title   = $title
                    total   = $total
                    done    = 0
                    folder  = $folder
                    kind    = $jobKind
                    status  = "running"
                    started = (Now-Ms)
                    ended   = 0
                    elapsed = 0
                    bytes   = 0
                    retry   = $(if ($rk -eq "lib") { @{ kind = "lib"; id = $rId; seqs = $rSeqs; dir = [string]$rDir; force = $rForce } } else { @{ kind = "parse"; url = $rUrl; max = $rMax; seqs = $rSeqs; dir = [string]$rDir; force = $rForce } })
                }
                Write-Json $ctx @{ ok = $true; started = $true; jobId = $jobId; pid = $proc.Id; title = $title; folder = $folder }
            }

            "/api/status" {
                if ($script:Job -eq $null) { Write-Json $ctx @{ ok = $true; running = $false; idle = $true }; break }
                $j = $script:Job
                $running = $false
                $exit = $null
                try {
                    $proc = $j["Process"]
                    if ($proc -ne $null) {
                        if (-not $proc.HasExited) { $running = $true } else { $exit = $proc.ExitCode }
                    }
                } catch { }

                $logPath = [string]$j["Log"]
                $lines = @()
                if ($logPath -and (Test-Path -LiteralPath $logPath)) {
                    try {
                        $raw = [IO.File]::ReadAllLines($logPath, [Text.Encoding]::UTF8)
                        foreach ($ln in $raw) { $lines += [string]$ln }
                    } catch { }
                }
                $total = 0; $done = 0
                for ($i = $lines.Count - 1; $i -ge 0; $i--) {
                    $m = [regex]::Match([string]$lines[$i], '\[(\d+)/(\d+)\]')
                    if ($m.Success) { $done = [int]$m.Groups[1].Value; $total = [int]$m.Groups[2].Value; break }
                }
                # 脚本收尾会打一行 summary/reason（机器可读）：比数 [i/total] 靠谱——
                # 没权限的集也会打 [i/total]，按那个算会把「没下成」显示成「已完成」。
                $sumOk = -1; $sumNo = 0; $sumFail = 0; $reason = ""
                foreach ($l in $lines) {
                    $s0 = [string]$l
                    $ms = [regex]::Match($s0, '^summary\s+:\s*ok=(\d+)\s+nosec=(\d+)\s+fail=(\d+)\s+total=(\d+)')
                    if ($ms.Success) {
                        $sumOk = [int]$ms.Groups[1].Value
                        $sumNo = [int]$ms.Groups[2].Value
                        $sumFail = [int]$ms.Groups[3].Value
                        $total = [int]$ms.Groups[4].Value
                        continue
                    }
                    $mr = [regex]::Match($s0, '^reason\s+:\s*(.+)$')
                    if ($mr.Success) { $reason = $mr.Groups[1].Value.Trim() }
                }
                if ($sumOk -ge 0) { $done = $sumOk }
                $notDone = $sumNo + $sumFail
                $folder = ""
                $title = ""
                foreach ($l in $lines) {
                    $s1 = [string]$l
                    $m = [regex]::Match($s1, '^folder\s+=\s*(.+)$')
                    if ($m.Success) { $folder = $m.Groups[1].Value.Trim() }
                    $m2 = [regex]::Match($s1, '^title\s+=\s*(.+)$')
                    if ($m2.Success) { $title = $m2.Groups[1].Value.Trim() }
                }
                $files = @()
                $bytes = [int64]0
                if (-not $folder) { $folder = [string]$j["Folder"] }
                if (-not $title) { $title = [string]$j["Title"] }
                if ($total -eq 0) { $total = [int]$j["Total"] }
                if ($folder -and (Test-Path -LiteralPath $folder)) {
                    foreach ($f in (Get-ChildItem -LiteralPath $folder -File | Sort-Object Name)) {
                        $files += @{ name = [string]$f.Name; mb = [math]::Round($f.Length / 1MB, 2) }
                        $bytes += [int64]$f.Length
                    }
                }
                # 速度：目录总字节数两次采样之差 / 时间差，再和上次结果做 EMA 平滑。
                # .part.ts 换成 .mp4 时总字节几乎连续，不会有明显掉点；真掉了就钳到 0。
                $nowMs = Now-Ms
                $speed = [double]$j["Speed"]
                $lastAt = [int64]$j["LastAt"]
                $lastB = [int64]$j["LastBytes"]
                if ($lastAt -le 0) {
                    $j["LastBytes"] = $bytes
                    $j["LastAt"] = $nowMs
                } else {
                    $dt = ([double]($nowMs - $lastAt)) / 1000.0
                    # 采样间隔太短（多客户端同时轮询、或页面刚刷新连打）时不算速度，
                    # 否则 6KB/0.25s 会被放大成几十 KB/s 之类的假读数；等下一次够间隔再算
                    if ($dt -ge 0.6) {
                        $inst = ([double]($bytes - $lastB)) / $dt
                        if ($inst -lt 0) { $inst = 0 }
                        if ($speed -gt 0) { $speed = ($speed * 0.55) + ($inst * 0.45) } else { $speed = $inst }
                        $j["Speed"] = $speed
                        $j["LastBytes"] = $bytes
                        $j["LastAt"] = $nowMs
                    }
                }
                if (-not $running) { $speed = 0 }
                if ($done -eq 0) {
                    $tsDone = 0
                    foreach ($f in $files) { if ($f["name"] -like "*.ts") { $tsDone++ } }
                    if ($tsDone -gt 0) { $done = $tsDone }
                }
                $tail = @()
                $st = [Math]::Max(0, $lines.Count - 40)
                for ($i = $st; $i -lt $lines.Count; $i++) { $tail += [string]$lines[$i] }

                $elapsed = [math]::Round(((Get-Date) - $j["Started"]).TotalSeconds, 1)
                # 目录里可能本来就有之前下好的集：以任务开始时的体积为基线，界面上的「已接收」才不是假的
                $base = [int64]0
                if ($j.ContainsKey("BaseBytes") -and $j["BaseBytes"] -ne $null) { $base = [int64]$j["BaseBytes"] }
                else { $j["BaseBytes"] = $bytes; $base = $bytes }
                $recv = $bytes - $base
                if ($recv -lt 0) { $recv = [int64]0 }
                # 只结算一次：把结果写回历史记录
                if (-not $running -and -not [bool]$j["Finalized"]) {
                    $j["Finalized"] = $true
                    $stt = "fail"
                    if ([bool]$j["Stopped"]) { $stt = "stopped" }
                    elseif ($exit -eq 0 -and $notDone -eq 0) { $stt = "done" }
                    if ($stt -eq "fail" -and [string]::IsNullOrWhiteSpace($reason)) {
                        if ($notDone -gt 0) { $reason = ($notDone.ToString() + " 集没有下载成功（多半是站点没授权）") }
                        elseif ($exit -ne 0) { $reason = ("下载脚本退出码 " + [string]$exit) }
                    }
                    Update-History ([string]$j["Id"]) @{
                        status  = $stt
                        done    = $done
                        total   = $total
                        bytes   = $bytes
                        elapsed = $elapsed
                        ended   = $nowMs
                        title   = $title
                        folder  = $folder
                        msg     = $reason
                    }
                }

                Write-Json $ctx @{
                    ok      = $true
                    running = $running
                    exit    = $exit
                    done    = $done
                    total   = $total
                    folder  = [string]$folder
                    title   = [string]$title
                    elapsed = $elapsed
                    speed   = [math]::Round($speed, 0)
                    bytes   = $bytes
                    recv    = $recv
                    msg     = $reason
                    jobId   = [string]$j["Id"]
                    kind    = [string]$j["Kind"]
                    files   = $files
                    log     = $tail
                }
            }

            "/api/stop" {
                if ($script:Job -eq $null) { Write-Json $ctx @{ ok = $true; msg = "no job" }; break }
                try {
                    $script:Job["Stopped"] = $true
                    if (-not $script:Job.Process.HasExited) { $script:Job.Process.Kill() }
                    Write-Json $ctx @{ ok = $true; msg = "stopped" }
                } catch { Write-Fail $ctx ("停止失败: " + $_.Exception.Message) }
            }

            # 右上角任务面板的「历史下载」
            "/api/history" {
                $l = Read-History
                $arr = @()
                foreach ($x in $l) { $arr += $x }
                Write-Json $ctx @{ ok = $true; items = $arr }
            }

            "/api/open" {
                $folder = (Get-Param $ctx "folder")
                if ([string]::IsNullOrWhiteSpace($folder)) {
                    if ($script:Job -ne $null -and $script:Job.Folder) { $folder = $script:Job.Folder } else { Write-Fail $ctx "no folder"; break }
                }
                if (Test-Path -LiteralPath $folder) {
                    & explorer.exe $folder | Out-Null
                    Write-Json $ctx @{ ok = $true }
                } else { Write-Fail $ctx "文件夹不存在: $folder" }
            }

            "/favicon.ico" {
                $ctx.Response.StatusCode = 204
                $ctx.Response.Close()
            }

            default {
                Write-Fail $ctx ("not found: " + $path) 404
            }
        }
    } catch {
        if ($ctx -ne $null) {
            try { Write-Fail $ctx ("server error: " + $_.Exception.Message) 500 } catch { }
        }
    }
}
