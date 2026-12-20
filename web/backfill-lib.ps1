param(
    [Parameter(Mandatory=$true)][string]$LibFile,
    [string]$Progress = "",
    [int]$MinApiIntervalMs = 850,
    [string]$UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)

#  backfill-lib.ps1  —  资源库全集补全
#  背景：绑邮箱登录令牌（auth.json）生效后，非 SVIP 剧全集解锁（paywall_reason=sign_in_free）。
#  旧条目是游客时期提取的，只存了当时的免费集。本脚本逐条扫描库内剧目：
#    - /episodes 重新读全集清单（带令牌）
#    - 只对「库里没有的集」调 /api/play 拿地址（已存集原样保留，地址过期由 dl-lib 现场续期）
#    - 更新 epCount / freeCount / lockCount / capturedAt，每部完成立即落盘
#  遇 429 立即中断（已完成的部保留），等解封后重跑即可（幂等：已在库的集不会重复请求）

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$script:LimitUntil = [int64]0
$script:StopFile = $LibFile + ".stopbf"

function Write-Prog([string]$stage, [int]$dramaIndex, [int]$dramaTotal, [string]$msg, [int]$done, [int]$total) {
    if ([string]::IsNullOrWhiteSpace($Progress)) { return }
    $o = [ordered]@{
        mode         = "backfill"
        stage        = $stage
        dramaIndex   = $dramaIndex
        dramaTotal   = $dramaTotal
        msg          = $msg
        done         = $done
        total        = $total
        limitedUntil = [int64]$script:LimitUntil
        at           = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
    }
    try { [IO.File]::WriteAllText($Progress, ($o | ConvertTo-Json -Compress), (New-Object System.Text.UTF8Encoding($false))) } catch { }
}

# ---- 登录令牌（auth-common.ps1 共享模块）----
. (Join-Path $PSScriptRoot "auth-common.ps1")
if (-not $script:AuthToken) { Write-Host "ERROR: auth.json 无令牌，补全需要登录令牌才能解锁全集"; exit 3 }

function Add-AuthHeader($c, [string]$u) {
    if ($u -match '^https://dramlyx\.com/api/') {
        try { $c.Headers.Add("Authorization", "Bearer " + $script:AuthToken) } catch { }
    }
}

function Fetch([string]$u) {
    $c = New-Object System.Net.WebClient
    $c.Headers.Add("User-Agent", $UA)
    Add-AuthHeader $c $u
    try { return [Text.Encoding]::UTF8.GetString($c.DownloadData($u)) }
    catch {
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
            $wait = 600
            if (-not [string]::IsNullOrWhiteSpace($ra)) {
                $n = 0
                if ([int]::TryParse([string]$ra, [ref]$n) -and $n -gt 0) { $wait = $n }
            }
            $script:LimitUntil = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() + ($wait * 1000)
            throw "RATE_LIMITED"
        }
        throw
    }
    finally { $c.Dispose() }
}

function Get-Json([string]$u) { return ((Fetch $u) | ConvertFrom-Json) }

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
        throw ("library.json 解析失败，不写入以免覆盖数据（原文 " + $txt.Length + " 字符保留原样）")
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
    $items = Read-Items
    $total = @($items).Count
    if ($total -eq 0) { Write-Host "library.json 为空，无事可做"; exit 0 }

    Write-Prog "start" 0 $total ("开始补全 " + $total + " 部剧") 0 0
    Write-Host ("backfill start: {0} dramas" -f $total)

    $script:LimitUntil = 0
    $gi = 0
    $totAdded = 0

    foreach ($item in @($items)) {
        $gi++
        $iid = [string]$item.id
        $title = [string]$item.title
        if ($item.PSObject.Properties.Name -contains 'PSObject') { }

        # 外部停止开关：库文件同名 .stopbf 存在则中断（已完成部保留）
        if (Test-Path -LiteralPath $script:StopFile) {
            Write-Prog "stopped" ($gi - 1) $total "收到停止信号，已完成的部保留" $totAdded 0
            Write-Host "STOPPED by stop flag"
            break
        }

        # 已成功入库的集不再重复请求；state=error（当时取址失败）的集会重取并替换
        $storedIds = @{}
        foreach ($e in @($item.episodes)) {
            if ($e -ne $null -and [string]$e.state -eq "ok" -and $e.hls) { $storedIds[[string]$e.id] = $true }
        }

        Write-Prog "episodes" $gi $total ("[" + $gi + "/" + $total + "] 读集数：" + $title) $totAdded 0

        $raw = Get-Json ("https://dramlyx.com/api/dramas/" + $iid + "/episodes")
        $all = @($raw)
        if ($all.Count -eq 0) {
            Write-Host ("[{0}/{1}] {2} : episodes 为空，跳过" -f $gi, $total, $title)
            continue
        }

        $targets = @($all | Where-Object { $_.locked -ne $true -and -not $storedIds.ContainsKey([string]$_.id) })
        $lockedCount = @($all | Where-Object { $_.locked -eq $true }).Count

        $added = 0
        $ok = 0
        $j = 0
        foreach ($e in $targets) {
            $j++
            Write-Prog "play" $gi $total ("[" + $gi + "/" + $total + "] " + $title + " 补第 " + $e.seq + " 集（新 " + $added + "/" + $targets.Count + "）") $totAdded $targets.Count
            $hls = ""
            $st = "error"
            for ($try = 1; $try -le 2; $try++) {
                try {
                    $p = Get-Json ("https://dramlyx.com/api/play/" + $e.id)
                    if ($p.hls_url) { $hls = [string]$p.hls_url; $st = "ok" }
                    break
                } catch {
                    if ([string]$_.Exception.Message -like '*RATE_LIMITED*') { throw "RATE_LIMITED" }
                    if ($try -lt 2) { Start-Sleep -Milliseconds 900 } else { $st = "error" }
                }
            }
            if ($hls) { $ok++ }
            $newEp = [ordered]@{
                seq   = [int]$e.seq
                id    = [string]$e.id
                dur   = [int]$e.duration_sec
                hls   = $hls
                at    = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
                state = $st
            }
            # 追加进原条目的 episodes：先剔除同 id 的旧（失败）条目再追加，避免重复
            $arr = @()
            foreach ($x in @($item.episodes)) { if ($x -ne $null -and [string]$x.id -ne [string]$e.id) { $arr += $x } }
            $arr += $newEp
            $item.episodes = $arr
            $added++
            Start-Sleep -Milliseconds $MinApiIntervalMs
        }

        # 统一按 seq 排序重写 episodes
        $sorted = @($item.episodes | Sort-Object { [int]($_.seq) })
        $item.episodes = $sorted

        # 更新统计字段
        $newFree = @($sorted).Count
        if ($item.PSObject.Properties.Name -contains 'epCount') {
            if ([int]$item.epCount -lt $all.Count) { $item.epCount = $all.Count }
        } else { $item | Add-Member -NotePropertyName epCount -NotePropertyValue $all.Count }
        $item.freeCount = $newFree
        $item.lockCount = $lockedCount
        $item.capturedAt = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()

        $totAdded += $added
        Save-Items $items

        $msg = ("[{0}/{1}] {2} : 新增 {3} 集，现可下 {4} / 总 {5}（锁 {6}）" -f $gi, $total, $title, $added, $newFree, $all.Count, $lockedCount)
        Write-Host $msg
        Write-Prog "progress" $gi $total $msg $totAdded 0
    }

    Write-Prog "done" $total $total ("补全完成：共新增 " + $totAdded + " 集") $totAdded 0
    Write-Host ("backfill done: +{0} episodes across {1} dramas" -f $totAdded, $total)
    exit 0
} catch {
    $m = [string]$_.Exception.Message
    if ($m -like '*RATE_LIMITED*') {
        Write-Prog "limited" 0 0 ("被站点限流（429），补全中断（已完成部已落盘）；10 分钟后可重跑") 0 0
        Write-Host "ERROR: RATE_LIMITED (completed dramas already saved)"
        exit 4
    }
    Write-Prog "error" 0 0 $m 0 0
    Write-Host ("ERROR: " + $m)
    exit 1
}
