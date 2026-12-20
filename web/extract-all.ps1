param(
    [Parameter(Mandatory=$true)][string]$LibFile,
    [string]$Progress = "",
    [string]$StopFile = "",
    [int]$Limit = 0,
    [int]$MinApiIntervalMs = 900,
    [switch]$ForceReextract,
    [string]$UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)

#  extract-all.ps1  —  一键提取「当前限时免费」池里所有剧的已授权集地址，逐部写入 library.json
#  行为：
#   * 以 /free 的 SSR 数据为准（带 cache-buster，避免 CDN 旧缓存）
#   * 默认跳过已在库中的剧；-ForceReextract 则全部重提
#   * 每部提完立刻落盘，中途停止/崩溃也不会丢已完成的部分
#   * 只取 locked=false 的集；地址为 /m/ 令牌，10 分钟过期（下载时由 dl-lib.ps1 续期）
#   * 通过 StopFile 支持外部停止（每个请求前检查一次）

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$script:AllDone = 0
$script:AllTotal = 0
$script:DramaIndex = 0
$script:DramaTotal = 0
$script:DramaTitle = ""
$script:CurItemId = ""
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

function Write-Prog([string]$stage, [int]$done, [int]$total, [string]$msg) {
    if ([string]::IsNullOrWhiteSpace($Progress)) { return }
    $o = [ordered]@{
        stage       = $stage
        done        = $done
        total       = $total
        msg         = $msg
        itemId      = $script:CurItemId
        dramaIndex  = $script:DramaIndex
        dramaTotal  = $script:DramaTotal
        dramaTitle  = $script:DramaTitle
        allDone     = $script:AllDone
        allTotal    = $script:AllTotal
        limitedUntil= [int64]$script:LimitUntil
        at          = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
    }
    try { [IO.File]::WriteAllText($Progress, ($o | ConvertTo-Json -Compress), (New-Object System.Text.UTF8Encoding($false))) } catch { }
}

function Stopped {
    if (-not [string]::IsNullOrWhiteSpace($StopFile) -and (Test-Path -LiteralPath $StopFile)) { return $true }
    return $false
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
        # 429 = 站点限流（120 次/60 秒，超了封 10 分钟）。继续重试只会延长封锁，
        # 还会把整部剧的集数全记成失败（资源库里 0 集就是这么来的）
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

function Get-Title($d) {
    $t = [string]$d.title_i18n.en
    if ([string]::IsNullOrWhiteSpace($t)) { $t = [string]$d.title_i18n.zh }
    if ([string]::IsNullOrWhiteSpace($t)) { $t = [string]$d.slug }
    return $t
}

try {
    Write-Prog "start" 0 0 "读取当前免费目录…"

    # ---- 1. 取免费池（带 cache-buster，避免 CDN 旧批次） ----
    # 站点已把数据从页面 SSR 挪到 /api/free-pool：SSR 里 dramas 恒为空时回退到该接口
    $freeUrl = "https://dramlyx.com/free?cb=" + [DateTime]::UtcNow.Ticks
    $html = Fetch $freeUrl
    $m = [regex]::Match($html, '<script type="application/json" id="ssr-data">([\s\S]*?)</script>')
    if (-not $m.Success) { throw "免费页结构变化，未找到 ssr-data" }
    $ssr = $m.Groups[1].Value | ConvertFrom-Json
    $dramas = @($ssr.dramas)
    if ($dramas.Count -eq 0) {
        $pj = Get-Json ("https://dramlyx.com/api/free-pool?cb=" + [DateTime]::UtcNow.Ticks)
        $dramas = @($pj.items)
    }
    if ($dramas.Count -eq 0) { throw "免费目录为空（站点 /free 与 /api/free-pool 都没有剧）" }

    # ---- 2. 过滤掉已在库里的剧 ----
    $items = Read-Items
    $have = @{}
    $order = @()                      # 库内原顺序（保序重写）
    foreach ($x in $items) {
        $hid = [string]$x.id
        if ($hid) { $have[$hid] = $x }
        $order += $x
    }

    $todo = @()
    $skipped = 0
    foreach ($dr in $dramas) {
        $id = [string]$dr.id
        if (-not $id) { continue }
        if (-not $ForceReextract -and $have.ContainsKey($id)) { $skipped++; continue }
        $todo += $dr
    }
    if ($Limit -gt 0 -and $todo.Count -gt $Limit) {
        $todo = @($todo | Select-Object -First $Limit)
    }

    if ($todo.Count -eq 0) {
        Write-Prog "done" 0 0 ("无需提取：免费池 " + $dramas.Count + " 部都已在库中")
        Write-Host "nothing to do"
        exit 0
    }

    $script:DramaTotal = $todo.Count
    $okDrama = 0
    $failDrama = 0

    # ---- 3. 逐部提取 ----
    for ($k = 0; $k -lt $todo.Count; $k++) {
        if (Stopped) {
            Write-Prog "stopped" $script:AllDone $script:AllTotal ("已停止：完成 " + $okDrama + " 部")
            Write-Host "stopped by flag"
            exit 0
        }
        $dr = $todo[$k]
        $script:DramaIndex = $k + 1
        $script:CurItemId = [string]$dr.id

        $title = Get-Title $dr
        $script:DramaTitle = $title
        Write-Prog "drama" 0 0 ("(" + $script:DramaIndex + "/" + $script:DramaTotal + ") 读取集数：" + $title)

        try {
            # 免费池 SSR 不含简介，单独取一次剧集元信息（同时校准标题/封面）
            $synopsis = ""
            $tagList = @()
            $catList = @()
            $coverPath = [string]$dr.cover_path
            if (Stopped) { Write-Prog "stopped" $script:AllDone $script:AllTotal "已停止"; exit 0 }
            try {
                $meta = Get-Json ("https://dramlyx.com/api/dramas/" + $dr.id)
                $sy = [string]$meta.desc_i18n.en
                if ([string]::IsNullOrWhiteSpace($sy)) { $sy = [string]$meta.desc_i18n.zh }
                $synopsis = $sy
                foreach ($t in @($meta.tags)) { if (-not [string]::IsNullOrWhiteSpace([string]$t)) { $tagList += [string]$t } }
                foreach ($t in @($meta.categories)) { if (-not [string]::IsNullOrWhiteSpace([string]$t)) { $catList += [string]$t } }
                if ([string]$meta.cover_path) { $coverPath = [string]$meta.cover_path }
            } catch {
                Write-Host ("  (简介读取失败: " + $_.Exception.Message + ")")
            }
            Start-Sleep -Milliseconds $MinApiIntervalMs

            $raw = Get-Json ("https://dramlyx.com/api/dramas/" + $dr.id + "/episodes")
            $all = @($raw)
            $targets = @($all | Where-Object { $_.locked -ne $true })
            $lockCount = $all.Count - $targets.Count
            if ($targets.Count -eq 0) { throw "全部集锁定" }

            $script:AllTotal += $targets.Count
            $eps = New-Object System.Collections.ArrayList
            $ok = 0
            $fail = 0
            $i = 0

            foreach ($e in $targets) {
                if (Stopped) {
                    Write-Prog "stopped" $script:AllDone $script:AllTotal ("已停止：" + $title)
                    Write-Host "stopped by flag (mid-drama)"
                    exit 0
                }
                $i++
                Write-Prog "play" ($i - 1) $targets.Count ("(" + $script:DramaIndex + "/" + $script:DramaTotal + ") " + $title + " · " + $i + "/" + $targets.Count)
                $hls = ""
                $st = "error"
                for ($try = 1; $try -le 2; $try++) {
                    try {
                        $p = Get-Play-Json ("https://dramlyx.com/api/play/" + $e.id)
                        if ($p.hls_url) { $hls = [string]$p.hls_url; $st = "ok" }
                        break
                    } catch {
                        if ([string]$_.Exception.Message -like '*RATE_LIMITED*') { throw "RATE_LIMITED" }
                        if ($try -lt 2) { Start-Sleep -Milliseconds 900 }
                    }
                }
                if ($hls) { $ok++; $script:AllDone++ } else { $fail++ }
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
            # 否则资源库里会多出一部「0 集可下」的空条目，下次批量还会被当成"已在库"跳过
            if ($ok -eq 0) {
                $script:AllTotal -= $targets.Count
                Write-Host ("[{0}/{1}] {2}  ok=0 -> 未入库（服务端未授权，可能已换批）" -f $script:DramaIndex, $script:DramaTotal, $title)
                Write-Prog "drama" 0 0 ("(" + $script:DramaIndex + "/" + $script:DramaTotal + ") 跳过（无可用地址）：" + $title)
                Start-Sleep -Milliseconds 300
                continue
            }

            $item = [ordered]@{
                id         = [string]$dr.id
                slug       = [string]$dr.slug
                title      = $title
                synopsis   = $synopsis
                tags       = @($tagList)
                categories = @($catList)
                cover      = $coverPath
                epCount    = [int]$dr.ep_count
                freeCount  = $ok
                lockCount  = $lockCount
                payMode    = [string]$dr.pay_mode
                capturedAt = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
                url        = "https://dramlyx.com/drama/" + [string]$dr.slug
                episodes   = @($eps)
            }

            # 每部完成即落盘（同 id 覆盖，其余保序）
            $items = Read-Items
            $kept = @()
            foreach ($x in $items) { if ([string]$x.id -ne [string]$item.id) { $kept += $x } }
            $kept += $item
            Save-Items $kept

            $okDrama++
            Write-Prog "drama" $ok $targets.Count ("完成 " + $script:DramaIndex + "/" + $script:DramaTotal + "：" + $title + "（" + $ok + " 集）")
            Write-Host ("[{0}/{1}] {2}  ok={3} locked={4} fail={5}" -f $script:DramaIndex, $script:DramaTotal, $title, $ok, $lockCount, $fail)
        } catch {
            $failDrama++
            $em = $_.Exception.Message
            Write-Host ("[{0}/{1}] {2}  FAILED: {3}" -f $script:DramaIndex, $script:DramaTotal, $title, $em)
            Write-Prog "drama" 0 0 ("(" + $script:DramaIndex + "/" + $script:DramaTotal + ") 跳过（" + $em + "）：" + $title)
            # 被限流就别再往下跑了：继续只会把剩下的剧全记成失败，并且把封锁越拖越长
            if ($em -like '*限流*' -or $em -like '*RATE_LIMITED*') {
                $msg2 = "已中止：被站点限流（429），任务已停止。已入库 " + $okDrama + " 部；约 " + (Fmt-Wait $script:LimitUntil) + " 后可重新点「一键提取全部」（已完成的不会重复提取）"
                Write-Prog "limited" $script:AllDone $script:AllTotal $msg2
                Write-Host $msg2
                exit 1
            }
            Start-Sleep -Milliseconds 800
        }
    }

    $msg = "全部完成：入库 " + $okDrama + " 部"
    if ($skipped -gt 0) { $msg += "，跳过已在库 " + $skipped + " 部" }
    if ($failDrama -gt 0) { $msg += "，失败 " + $failDrama + " 部" }
    if ($script:AllTotal -gt 0) { $msg += "，共 " + $script:AllDone + "/" + $script:AllTotal + " 集地址" }
    Write-Prog "done" $script:AllDone $script:AllTotal $msg
    Write-Host $msg
    exit 0
} catch {
    $m2 = [string]$_.Exception.Message
    if ($m2 -like '*RATE_LIMITED*') {
        $m2 = "已中止：被站点限流（429），任务已停止；约 " + (Fmt-Wait $script:LimitUntil) + " 后可重新提取"
        Write-Prog "limited" $script:AllDone $script:AllTotal $m2
    } else {
        Write-Prog "error" $script:AllDone $script:AllTotal $m2
    }
    Write-Host ("ERROR: " + $m2)
    exit 1
}
