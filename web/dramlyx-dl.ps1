param(
    [Parameter(Mandatory=$true, Position=0)][string]$Url,
    [string]$OutRoot = "D:\短剧",
    [int]$MaxEpisodes = 0,
    [string]$Seqs = "",
    [int]$Concurrency = 6,
    [int]$MinApiIntervalMs = 700,
    [switch]$ListOnly,
    [switch]$Force
)

#  dramlyx-dl.ps1 — 给一个剧集链接，下载该剧全部「服务端已授权」的集
#  只下载 locked=false 的集；锁定集一律跳过并报告，不做任何绕过。

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
[Net.ServicePointManager]::DefaultConnectionLimit = 16

$UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
$HlsScript = Join-Path $PSScriptRoot "hls-fast.ps1"
if (-not (Test-Path -LiteralPath $HlsScript)) { throw "hls-fast.ps1 not found next to this script: $HlsScript" }

$script:LastApi = [datetime]::MinValue

# ---- 登录凭据（auth-common.ps1）：auth.json 加载 + 401 自动重登 ----
. (Join-Path $PSScriptRoot "auth-common.ps1")

function Wait-ApiSlot {
    $d = ([datetime]::UtcNow - $script:LastApi).TotalMilliseconds
    if ($d -lt $MinApiIntervalMs) { Start-Sleep -Milliseconds ([int]($MinApiIntervalMs - $d)) }
    $script:LastApi = [datetime]::UtcNow
}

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

# 加密清晰正片的 variant 一定带 #EXT-X-KEY；没有密钥行的明文流是模糊诱饵版
function Test-Decoy([string]$hls) {
    if ([string]::IsNullOrWhiteSpace($hls)) { return $false }
    $c = New-Object System.Net.WebClient
    try {
        $c.Headers.Add("User-Agent", $UA)
        if ($script:AuthCookie) { try { $c.Headers.Add("Cookie", $script:AuthCookie) } catch { } }
        $m = [Text.Encoding]::UTF8.GetString($c.DownloadData($hls))
        if ($m -match '#EXT-X-STREAM-INF') {
            $v = $null
            foreach ($ln in ($m -split "`n")) {
                $t = $ln.Trim()
                if ($t -ne "" -and -not $t.StartsWith("#")) { $v = $t; break }
            }
            if ($v) {
                $abs = ([Uri]::new([Uri]::new($hls), $v)).AbsoluteUri
                $m = [Text.Encoding]::UTF8.GetString($c.DownloadData($abs))
            }
        }
        if ($m.Contains("#EXTINF")) { return (-not $m.Contains("#EXT-X-KEY")) }
        return $false
    } catch { return $false } finally { $c.Dispose() }
}

function Get-Json([string]$url) {
    $try = 0
    $relogged = $false
    while ($true) {
        $try++
        Wait-ApiSlot
        $c = New-Object System.Net.WebClient
        $c.Headers.Add("User-Agent", $UA)
        Add-AuthHeader $c $url
        $c.Headers.Add("Accept", "application/json")
        try {
            $bytes = $c.DownloadData($url)
            $s = [Text.Encoding]::UTF8.GetString($bytes)
            return ($s | ConvertFrom-Json)
        } catch [System.Net.WebException] {
            $resp = $_.Exception.Response
            $code = 0
            $ra = 0
            if ($resp -ne $null) {
                $code = [int]$resp.StatusCode
                $h = $resp.Headers["Retry-After"]
                if ($h -match '^\d+$') { $ra = [int]$h }
            }
            if ($code -eq 429 -and $try -le 2) {
                $sec = 5
                if ($ra -gt 0) { $sec = $ra + 2 }
                if ($sec -gt 660) { throw "rate limited with Retry-After=$ra s, too long to wait" }
                Write-Host ("    [429] rate limited, waiting {0}s ..." -f $sec)
                Start-Sleep -Seconds $sec
                continue
            }
            if ($code -eq 401) {
                if (-not $relogged -and (Invoke-Relogin)) { $relogged = $true; continue }
                throw "TOKEN_EXPIRED::登录令牌已失效（服务端返回 401）且自动重登未生效，请在浏览器 F12 重新复制 Authorization 更新 web\auth.json"
            }
            if ($code -eq 403) { throw "403 FORBIDDEN (token expired or WAF) : $url" }
            if ($code -eq 404) { throw "404 NOT FOUND : $url" }
            throw ("HTTP {0} : {1}" -f $code, $url)
        } finally {
            $c.Dispose()
        }
    }
}

function Safe-Name([string]$s) {
    $t = $s -replace '[\\/:*?"<>|]', "_"
    return $t.Trim().TrimEnd(".")
}

# ---------- 1. 解析链接 ----------
$key = $null
$m = [regex]::Match($Url, 'drama-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}')
if ($m.Success) {
    $key = $m.Value
} else {
    $m2 = [regex]::Match($Url, '\b(d-[0-9a-zA-Z]{3,})\b')
    if ($m2.Success) { $key = $m2.Groups[1].Value }
}
if (-not $key) { throw "cannot parse drama key from: $Url  (expect .../drama/d-xxxxxx or drama-<uuid>)" }

Write-Host ""
Write-Host "key = $key"
$drama = Get-Json ("https://dramlyx.com/api/dramas/" + $key)
if (-not $drama -or -not $drama.id) { throw "drama not found for key: $key" }

$title = $drama.title_i18n.en
if (-not $title) { $title = $key }
$safe = Safe-Name $title
$dir = Join-Path $OutRoot ((Get-Date -Format "yyyy-MM-dd") + " " + $safe)
$cover = $drama.cover_path

Write-Host ("title   = {0}" -f $title)
Write-Host ("id      = {0}" -f $drama.id)
Write-Host ("eps     = {0}   free_ep_count={1}   pay_mode={2}" -f $drama.ep_count, $drama.free_ep_count, $drama.pay_mode)

# ---------- 2. 分集与授权状态 ----------
$raw = Get-Json ("https://dramlyx.com/api/dramas/" + $drama.id + "/episodes")
$eps = New-Object System.Collections.ArrayList
foreach ($e in $raw) { [void]$eps.Add($e) }
if ($eps.Count -eq 0) { throw "episode list is empty" }

$free = New-Object System.Collections.ArrayList
$lock = New-Object System.Collections.ArrayList
foreach ($e in $eps) {
    if ($e.locked -eq $true) { [void]$lock.Add($e) } else { [void]$free.Add($e) }
}

Write-Host ("total   = {0}   unlocked = {1}   locked = {2}" -f $eps.Count, $free.Count, $lock.Count)
if ($lock.Count -gt 0) {
    $ls = ($lock | Sort-Object seq | ForEach-Object { $_.seq }) -join ","
    Write-Host ("locked seq (will be SKIPPED, no bypass): {0}" -f $ls)
}
if ($free.Count -eq 0) {
    Write-Host ""
    Write-Host "no unlocked episode for this drama - nothing to download."
    exit 2
}

$todo = $free | Sort-Object seq
if (-not [string]::IsNullOrWhiteSpace($Seqs)) {
    # 选集下载：只下用户勾选的集；锁定集即使被传进来也不下（$todo 已只含未锁定集）
    $wantSeqs = New-Object System.Collections.ArrayList
    foreach ($part in ($Seqs -split ',')) {
        $t = $part.Trim()
        if ($t -match '^\d+$') { [void]$wantSeqs.Add([int]$t) }
    }
    if ($wantSeqs.Count -gt 0) {
        $todo = @($todo | Where-Object { $wantSeqs -contains [int]$_.seq })
        Write-Host ("select  = {0} unlocked episode(s) from {1} requested" -f $todo.Count, $wantSeqs.Count)
        if ($todo.Count -eq 0) {
            Write-Host "none of the selected episodes are unlocked - nothing to download."
            exit 2
        }
    }
} elseif ($MaxEpisodes -gt 0) {
    $todo = $todo | Select-Object -First $MaxEpisodes
    Write-Host ("limit   = first {0} episode(s)" -f $MaxEpisodes)
}

$dir = $dir
Write-Host ("folder  = {0}" -f $dir)

if ($ListOnly) {
    Write-Host ""
    Write-Host "--- LIST ONLY ---"
    foreach ($e in $todo) { Write-Host ("  seq {0,3}  dur {1,4}s  id {2}" -f $e.seq, $e.duration_sec, $e.id) }
    exit 0
}

# ---------- 3. 目录与封面 ----------
$createdDir = $false
if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null; $createdDir = $true }
$coverFile = Join-Path $dir "封面.jpg"
if ($cover -and ((-not (Test-Path -LiteralPath $coverFile)) -or $Force)) {
    try {
        $cc = New-Object System.Net.WebClient
        $cc.Headers.Add("User-Agent", $UA)
        try { $cc.DownloadFile($cover, $coverFile) } finally { $cc.Dispose() }
        Write-Host ("cover   = 封面.jpg  ({0:N0} KB)" -f ((Get-Item $coverFile).Length / 1KB))
    } catch {
        Write-Host ("cover   = FAILED ({0})" -f $_.Exception.Message)
    }
} elseif (Test-Path -LiteralPath $coverFile) {
    Write-Host "cover   = 封面.jpg  (exists, skipped)"
}

# 简介.txt（提取时一起下来，方便归档时看剧情）
$synFile = Join-Path $dir "简介.txt"
$syn = [string]$drama.desc_i18n.en
if ([string]::IsNullOrWhiteSpace($syn)) { $syn = [string]$drama.desc_i18n.zh }
if (-not [string]::IsNullOrWhiteSpace($syn)) {
    $tgs = (@($drama.tags) | Where-Object { $_ }) -join " / "
    $cats = (@($drama.categories) | Where-Object { $_ }) -join " / "
    $lines = @()
    $lines += ("剧名: " + $title)
    if ($cats) { $lines += ("分类: " + $cats) }
    if ($tgs) { $lines += ("标签: " + $tgs) }
    $lines += ""
    $lines += "简介:"
    $lines += $syn
    [IO.File]::WriteAllText($synFile, ($lines -join "`r`n"), (New-Object System.Text.UTF8Encoding($true)))
    Write-Host ("desc    = 简介.txt  ({0} 字)" -f $syn.Length)
} else {
    Write-Host "desc    = 无简介（站点未提供）"
}

# ---------- 4. 逐集下载 ----------
$okList = New-Object System.Collections.ArrayList
$skipList = New-Object System.Collections.ArrayList
$failList = New-Object System.Collections.ArrayList
# 站点没签发播放地址：单独一类，否则会被当成「跳过即完成」
$nosecList = New-Object System.Collections.ArrayList
$swAll = [Diagnostics.Stopwatch]::StartNew()
$i = 0

foreach ($e in $todo) {
    $i++
    $seq = [int]$e.seq
    $dest = Join-Path $dir ("第{0:D3}集.mp4" -f $seq)
    Write-Host ("[{0}/{1}] seq {2} ... " -f $i, $todo.Count, $seq) -NoNewline

    if ((Test-Path -LiteralPath $dest) -and (-not $Force) -and ((Get-Item $dest).Length -gt 0)) {
        Write-Host "exists, skip"
        [void]$skipList.Add($seq)
        continue
    }

    $done = $false
    for ($attempt = 1; $attempt -le 2 -and -not $done; $attempt++) {
        try {
            $p = Get-Play-Json ("https://dramlyx.com/api/play/" + $e.id)
            $playUrl = $p.hls_url
            if (-not $playUrl) {
                Write-Host "NO-AUTH 站点没给播放地址（未授权/已下架）- 未下载"
                [void]$nosecList.Add($seq)
                break
            }
            if (Test-Decoy $playUrl) {
                Write-Host "BLURRED 站点只给模糊诱饵流（无加密密钥），跳过 - 可在「凭据」填站点 Cookie 后重试"
                [void]$nosecList.Add($seq)
                break
            }
            $out = & powershell -NoProfile -ExecutionPolicy Bypass -File $HlsScript -Playlist $playUrl -Output $dest -Concurrency $Concurrency 2>&1
            if ($LASTEXITCODE -ne 0) { throw ("hls-fast exit=" + $LASTEXITCODE + " :: " + (($out | Select-Object -Last 1) -join " ")) }
            $line = ($out | Where-Object { $_ -match '^\[ok\]' } | Select-Object -Last 1)
            if ($line) { Write-Host $line } else { Write-Host "ok" }
            $done = $true
            [void]$okList.Add($seq)
        } catch {
            $msg = $_.Exception.Message
            if ($attempt -lt 2) {
                Write-Host ("retry ({0}) ... " -f $msg) -NoNewline
                Start-Sleep -Seconds 2
            } else {
                Write-Host ("FAILED: {0}" -f $msg)
                [void]$failList.Add($seq)
                if (Test-Path -LiteralPath $dest) { Remove-Item -LiteralPath $dest -Force -Confirm:$false }
            }
        }
    }
}
$swAll.Stop()

# ---------- 5. 汇总 ----------
Write-Host ""
Write-Host "================ SUMMARY ================"
Write-Host ("folder      : {0}" -f $dir)
Write-Host ("downloaded  : {0}  {1}" -f $okList.Count, (($okList | Sort-Object) -join ","))
if ($skipList.Count -gt 0) { Write-Host ("skipped     : {0}  {1}" -f $skipList.Count, (($skipList | Sort-Object) -join ",")) }
if ($nosecList.Count -gt 0) { Write-Host ("no-auth     : {0}  {1}" -f $nosecList.Count, (($nosecList | Sort-Object) -join ",")) }
if ($failList.Count -gt 0)   { Write-Host ("FAILED      : {0}  {1}" -f $failList.Count, (($failList | Sort-Object) -join ",")) }
if ($lock.Count -gt 0) {
    Write-Host ("locked(paid): {0}  {1}   <- not downloaded, by design" -f $lock.Count, (($lock | Sort-Object seq | ForEach-Object { $_.seq }) -join ","))
}
Write-Host ("elapsed     : {0:N1}s" -f $swAll.Elapsed.TotalSeconds)

if ($okList.Count -gt 0) {
    $files = Get-ChildItem -LiteralPath $dir -File | Sort-Object Name
    $size = ($files | Measure-Object Length -Sum).Sum
    Write-Host ("files       : {0}  total {1:N2} MB" -f $files.Count, ($size / 1MB))
}

# 「已存在跳过」算已完成，真正没下成的只有 nosec / fail
$okN = $okList.Count + $skipList.Count
# 机器可读摘要：服务端 /api/status 按行解析，格式别动
Write-Host ("summary     : ok={0} nosec={1} fail={2} total={3}" -f $okN, $nosecList.Count, $failList.Count, $todo.Count)
# 提示要指名道姓：说清楚是哪一集没下成，不能只说「1 集」
function Format-EpList($Seqs) {
    $a = @($Seqs | Sort-Object)
    if ($a.Count -eq 0) { return "" }
    $s = ($a | Select-Object -First 8 | ForEach-Object { ('第{0:D3}集' -f [int]$_) }) -join '、'
    if ($a.Count -gt 8) { $s += (" 等 {0} 集" -f $a.Count) }
    return $s
}
$why = @()
if ($nosecList.Count -gt 0) { $why += ((Format-EpList $nosecList) + " 站点没有授权（未授权或已下架），没有下载") }
if ($failList.Count -gt 0) { $why += ((Format-EpList $failList) + " 下载出错（网络或分片校验失败）") }
if ($okN -gt 0 -and ($nosecList.Count -gt 0 -or $failList.Count -gt 0)) { $why += ("已下好 {0} 集" -f $okN) }
if ($why.Count -gt 0) { Write-Host ("reason      : {0}" -f ($why -join "；")) }

# 一集都没下成时别留空目录（只删本次创建、且里面只有封面/简介的）
if ($okN -eq 0 -and $createdDir -and $nosecList.Count -gt 0 -and $failList.Count -eq 0) {
    $left = @(Get-ChildItem -LiteralPath $dir -File -ErrorAction SilentlyContinue |
              Where-Object { $_.Name -ne '封面.jpg' -and $_.Name -ne '简介.txt' -and $_.Name -ne '下载地址.txt' })
    if ($left.Count -eq 0) {
        Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction SilentlyContinue
        Write-Host "cleanup     : 没有下到任何一集，已删掉本次创建的目录"
    }
}

if ($failList.Count -gt 0 -or $nosecList.Count -gt 0) { exit 1 }
exit 0
