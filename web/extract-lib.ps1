param(
    [Parameter(Mandatory=$true)][string]$Url,
    [Parameter(Mandatory=$true)][string]$LibFile,
    [string]$Progress = "",
    [int]$MinApiIntervalMs = 900,
    [string]$UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)

#  extract-lib.ps1  —  提取某部剧所有「已授权集」的播放地址，写入资源库 library.json
#  只处理 locked=false 的集；地址是 /m/ 令牌，10 分钟过期，过期后由 dl-lib.ps1 现场续期

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

# 被 429 限流时的解封时刻（UTC 毫秒）；0 = 未限流。前端拿它显示倒计时
$script:LimitUntil = [int64]0

# 把解封时刻落盘（与服务端同一份 limit.json），服务重启/页面刷新后倒计时也还在
function Save-LimitMark {
    try {
        if ($script:LimitUntil -le 0) { return }
        $lf = Join-Path ([IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($LibFile))) "limit.json"
        [IO.File]::WriteAllText($lf, ('{"until":' + $script:LimitUntil + '}'), (New-Object System.Text.UTF8Encoding($false)))
    } catch { }
}

function Write-Prog([string]$stage, [int]$done, [int]$total, [string]$msg, [string]$itemId = "") {
    if ([string]::IsNullOrWhiteSpace($Progress)) { return }
    $o = [ordered]@{
        stage        = $stage
        done         = $done
        total        = $total
        msg          = $msg
        itemId       = $itemId
        limitedUntil = [int64]$script:LimitUntil
        at           = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
    }
    try { [IO.File]::WriteAllText($Progress, ($o | ConvertTo-Json -Compress), (New-Object System.Text.UTF8Encoding($false))) } catch { }
}

# ---- 登录凭据（auth-common.ps1）：auth.json 加载 + 401 自动重登 ----
. (Join-Path $PSScriptRoot "auth-common.ps1")

function Fetch([string]$u) { return (Fetch-In $u $true) }
function Fetch-In([string]$u, [bool]$canRelogin) {
    $c = New-Object System.Net.WebClient
    $c.Headers.Add("User-Agent", $UA)
    Add-AuthHeader $c $u
    try { return [Text.Encoding]::UTF8.GetString($c.DownloadData($u)) }
    catch {
        # 429 = 站点限流（120 次/60 秒，超了封 10 分钟）。这时继续重试只会延长封锁、
        # 并把整部剧的集数全记成失败（就是资源库里 0 集的由来），必须立刻中断
        $code = 0
        $ra = $null
        try {
            $r = $_.Exception.Response
            if ($r -eq $null -and $_.Exception.InnerException -ne $null) { $r = $_.Exception.InnerException.Response }
            if ($r -ne $null) {
                $code = [int]$r.StatusCode
                if ($r.Headers -ne $null) { $ra = $r.Headers["Retry-After"] }
            }
        } catch { }
        if ($code -eq 429) {
            # 记下解封时刻，供前端倒计时；站点给 Retry-After（通常 600 秒），取不到就按 10 分钟
            $wait = 600
            if (-not [string]::IsNullOrWhiteSpace($ra)) {
                $n = 0
                if ([int]::TryParse([string]$ra, [ref]$n) -and $n -gt 0) { $wait = $n }
            }
            $script:LimitUntil = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() + ($wait * 1000)
            Save-LimitMark
            throw "RATE_LIMITED"
        }
        if ($code -eq 401) {
            if ($canRelogin -and (Invoke-Relogin)) { return (Fetch-In $u $false) }
            throw "TOKEN_EXPIRED::登录令牌已失效（服务端返回 401）且自动重登未生效，请更新 web\auth.json 里的令牌或配置 email/password"
        }
        throw
    }
    finally { $c.Dispose() }
}

function Get-Json([string]$u) { return ((Fetch $u) | ConvertFrom-Json) }
# ---- 播放地址优先匿名取（清晰加密流）；匿名拿不到再回退带令牌（可能只有模糊流） ----
function Get-Json-Anon([string]$u) {
    $c = New-Object System.Net.WebClient
    $c.Headers.Add("User-Agent", $UA)
    $c.Headers.Add("Accept", "application/json")
    try { return ([Text.Encoding]::UTF8.GetString($c.DownloadData($u)) | ConvertFrom-Json) }
    catch { return $null }
}
function Get-Play-Json([string]$u) {
    $p = Get-Json-Anon $u
    if ($p -ne $null -and $p.hls_url) { return $p }
    return (Get-Json $u)
}

function Fmt-Wait([int64]$untilMs) {
    $s = [int][Math]::Round(($untilMs - [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()) / 1000)
    if ($s -lt 0) { $s = 0 }
    if ($s -ge 60) { return ("{0} 分 {1} 秒" -f [int][Math]::Floor($s / 60), ($s % 60)) }
    return ("{0} 秒" -f $s)
}

function Parse-Key([string]$s) {
    $m = [regex]::Match($s, 'drama-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}')
    if ($m.Success) { return $m.Value }
    $m2 = [regex]::Match($s, '\b(d-[0-9a-zA-Z]{3,})\b')
    if ($m2.Success) { return $m2.Groups[1].Value }
    return $null
}

function Read-Items {
    $txt = $null
    for ($i = 0; $i -lt 5; $i++) {
        if (-not (Test-Path -LiteralPath $LibFile)) { return @() }
        try {
            $t = [IO.File]::ReadAllText($LibFile, [Text.Encoding]::UTF8)
            if (-not [string]::IsNullOrWhiteSpace($t)) { $txt = $t; break }
        } catch { }
        Start-Sleep -Milliseconds 150
    }
    if ($txt -eq $null) { return @() }
    try {
        $o = $txt | ConvertFrom-Json
        $list = @()
        foreach ($x in @($o.items)) { if ($x -ne $null) { $list += $x } }
        return ,$list
    } catch {
        # 有内容但读不懂：绝不当空库，否则保存时会把原有条目全抹掉
        throw ("library.json 解析失败，本次不写入以免覆盖数据（原文 " + $txt.Length + " 字符保留原样）")
    }
}

function Save-Items($items) {
    $parts = @()
    foreach ($x in @($items)) {
        if ($x -eq $null) { continue }
        $parts += ($x | ConvertTo-Json -Depth 10 -Compress)
    }
    $json = '{"items":[' + ($parts -join ',') + ']}'
    $tmp = $LibFile + ".tmp"
    [IO.File]::WriteAllText($tmp, $json, (New-Object System.Text.UTF8Encoding($false)))
    $bak = Join-Path ([IO.Path]::GetDirectoryName($LibFile)) "library.bak.json"
    if (Test-Path -LiteralPath $LibFile) {
        $done = $false
        for ($i = 0; $i -lt 6 -and (-not $done); $i++) {
            try { [IO.File]::Replace($tmp, $LibFile, $bak); $done = $true }
            catch { Start-Sleep -Milliseconds 120 }
        }
        if (-not $done) {
            try { [IO.File]::Copy($LibFile, $bak, $true) } catch { }
            [IO.File]::Copy($tmp, $LibFile, $true)
            try { [IO.File]::Delete($tmp) } catch { }
        }
    } else {
        [IO.File]::Move($tmp, $LibFile)
    }
}

try {
    Write-Prog "start" 0 0 "解析链接…"
    $key = Parse-Key $Url
    if (-not $key) { throw "无法从链接解析剧集标识（需要 d-xxxxxxx 或 drama-<uuid>）" }

    $d = Get-Json ("https://dramlyx.com/api/dramas/" + $key)
    if (-not $d.id) { throw "剧集不存在: $key" }

    $title = [string]$d.title_i18n.en
    if ([string]::IsNullOrWhiteSpace($title)) { $title = [string]$d.title_i18n.zh }
    if ([string]::IsNullOrWhiteSpace($title)) { $title = [string]$d.slug }

    $synopsis = [string]$d.desc_i18n.en
    if ([string]::IsNullOrWhiteSpace($synopsis)) { $synopsis = [string]$d.desc_i18n.zh }
    $tagList = @()
    foreach ($t in @($d.tags)) { if (-not [string]::IsNullOrWhiteSpace([string]$t)) { $tagList += [string]$t } }
    $catList = @()
    foreach ($t in @($d.categories)) { if (-not [string]::IsNullOrWhiteSpace([string]$t)) { $catList += [string]$t } }

    Write-Prog "episodes" 0 0 ("读取集数：" + $title) ([string]$d.id)
    $raw = Get-Json ("https://dramlyx.com/api/dramas/" + $d.id + "/episodes")

    $all = @($raw)
    $targets = @($all | Where-Object { $_.locked -ne $true })
    $lockedCount = $all.Count - $targets.Count

    if ($targets.Count -eq 0) { throw "这部剧没有任何已授权的集（全部锁定）" }

    $eps = New-Object System.Collections.ArrayList
    $ok = 0
    $fail = 0
    $i = 0

    foreach ($e in $targets) {
        $i++
        Write-Prog "play" ($i - 1) $targets.Count ("提取 " + $i + " / " + $targets.Count + " 集地址") ([string]$d.id)
        $hls = ""
        $st = "error"
        for ($try = 1; $try -le 2; $try++) {
            try {
                $p = Get-Play-Json ("https://dramlyx.com/api/play/" + $e.id)
                if ($p.hls_url) { $hls = [string]$p.hls_url; $st = "ok" }
                break
            } catch {
                if ([string]$_.Exception.Message -like '*RATE_LIMITED*') { throw "RATE_LIMITED" }
                if ($try -lt 2) { Start-Sleep -Milliseconds 900 } else { $st = "error" }
            }
        }
        if ($hls) { $ok++ } else { $fail++ }
        [void]$eps.Add([ordered]@{
            seq   = [int]$e.seq
            id    = [string]$e.id
            dur   = [int]$e.duration_sec
            hls   = $hls
            at    = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
            state = $st
        })
        Start-Sleep -Milliseconds $MinApiIntervalMs
    }

    # 一集地址都没拿到（通常已退出免费池 / 服务端不再授权）：不入库，
    # 否则资源库里会多出一部「0 集可下」的空条目
    if ($ok -eq 0) {
        Write-Prog "error" 0 $targets.Count ("这一部没有可下集（服务端未授权，可能已换批），未入库")
        Write-Host ("title  = {0}" -f $title)
        Write-Host "no usable episode -> not saved"
        exit 2
    }

    $item = [ordered]@{
        id         = [string]$d.id
        slug       = [string]$d.slug
        title      = $title
        synopsis   = $synopsis
        tags       = @($tagList)
        categories = @($catList)
        cover      = [string]$d.cover_path
        epCount    = [int]$d.ep_count
        freeCount  = $ok
        lockCount  = $lockedCount
        payMode    = [string]$d.pay_mode
        capturedAt = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
        url        = "https://dramlyx.com/drama/" + [string]$d.slug
        episodes   = @($eps)
    }

    $items = Read-Items
    $kept = @()
    foreach ($x in $items) { if ([string]$x.id -ne [string]$item.id) { $kept += $x } }
    $kept += $item
    Save-Items $kept

    Write-Prog "done" $ok $targets.Count ("已入库：可下 " + $ok + " 集" + $(if ($lockedCount -gt 0) { "，锁定 " + $lockedCount + " 集" } else { "" })) ([string]$d.id)
    Write-Host ("title  = {0}" -f $title)
    Write-Host ("item   = {0}" -f $d.id)
    Write-Host ("episodes = {0} / locked {1} / failed {2}" -f $ok, $lockedCount, $fail)
    exit 0
} catch {
    $m = [string]$_.Exception.Message
    if ($m -like '*RATE_LIMITED*') {
        $m = "被站点限流（429），提取已停止（未入库）；约 " + (Fmt-Wait $script:LimitUntil) + " 后可重新提取"
        Write-Prog "limited" 0 0 $m
    } else {
        Write-Prog "error" 0 0 $m
    }
    Write-Host ("ERROR: " + $m)
    exit 1
}
