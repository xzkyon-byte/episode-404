param(
    [Parameter(Mandatory=$true)][string]$LibFile,
    [Parameter(Mandatory=$true)][string]$ItemId,
    [string]$Seqs = "all",
    [Parameter(Mandatory=$true)][string]$OutRoot,
    [int]$Concurrency = 6,
    [switch]$Force,
    [int]$MinApiIntervalMs = 900,
    [string]$UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)

#  dl-lib.ps1  —  按资源库里的剧集清单下载指定集
#  地址有效期 10 分钟：库里存的地址若超过 8 分钟，现场用 /api/play/{episodeId} 续期，避免 403

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$HlsScript = Join-Path $PSScriptRoot "hls-fast.ps1"
if (-not (Test-Path -LiteralPath $HlsScript)) { throw "hls-fast.ps1 not found next to this script: $HlsScript" }

# ---- 登录凭据（auth-common.ps1）：auth.json 加载 + 401 自动重登 ----
. (Join-Path $PSScriptRoot "auth-common.ps1")

function Fetch([string]$u) { return (Fetch-In $u $true) }
function Fetch-In([string]$u, [bool]$canRelogin) {
    $c = New-Object System.Net.WebClient
    $c.Headers.Add("User-Agent", $UA)
    Add-AuthHeader $c $u
    try { return [Text.Encoding]::UTF8.GetString($c.DownloadData($u)) }
    catch {
        # 401 = 登录令牌被服务端作废（通常是浏览器里重新登录过，旧令牌即失效）。
        # auth.json 里配了 email/password 时自动重新登录换新令牌并重试一次
        $code = 0
        try {
            $r = $_.Exception.Response
            if ($r -eq $null -and $_.Exception.InnerException -ne $null) { $r = $_.Exception.InnerException.Response }
            if ($r -ne $null) { $code = [int]$r.StatusCode }
        } catch { }
        if ($code -eq 401) {
            if ($canRelogin -and (Invoke-Relogin)) { return (Fetch-In $u $false) }
            throw "TOKEN_EXPIRED::登录令牌已失效（服务端返回 401）且自动重登未生效，请在浏览器 F12 重新复制 Authorization 更新 web\auth.json（或在 auth.json 配置 email/password 启用自动重登）"
        }
        throw
    } finally { $c.Dispose() }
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

# 站点分流判别：加密清晰正片的 variant 一定带 #EXT-X-KEY；明文没有密钥行 = 模糊诱饵流。
# 是诱饵流就别下，下了也是一整片糊的（用户已多次反馈「画面像碎片」就是这个）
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

function Safe-Name([string]$s) {
    return ($s -replace '[\\/:*?"<>|]', "_").Trim().TrimEnd(".")
}

function Read-Items {
    $list = @()
    if (Test-Path -LiteralPath $LibFile) {
        try {
            $txt = [IO.File]::ReadAllText($LibFile, [Text.Encoding]::UTF8)
            $o = $txt | ConvertFrom-Json
            foreach ($x in @($o.items)) { if ($x -ne $null) { $list += $x } }
        } catch { $list = @() }
    }
    return ,$list
}

function Now-Ms { return [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() }

# ---------- 读取条目 ----------
$items = Read-Items
$item = $null
foreach ($x in $items) {
    if ([string]$x.id -eq $ItemId -or [string]$x.slug -eq $ItemId) { $item = $x; break }
}
if ($item -eq $null) { throw "资源库里找不到: $ItemId" }

$title = [string]$item.title
$dir = Join-Path $OutRoot ((Get-Date -Format "yyyy-MM-dd") + " " + (Safe-Name $title))
$createdDir = $false
if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null; $createdDir = $true }

Write-Host ("folder  = {0}" -f $dir)
Write-Host ("title   = {0}" -f $title)

$allEps = @($item.episodes)
$want = New-Object System.Collections.ArrayList
if ($Seqs -eq "all") {
    foreach ($e in $allEps) { if ($e.hls -or $e.id) { [void]$want.Add($e) } }
} else {
    $set = @()
    foreach ($t in ($Seqs -split ',')) {
        $t = $t.Trim()
        if ($t -match '^\d+$') { $set += [int]$t }
    }
    foreach ($e in $allEps) { if ($set -contains [int]$e.seq) { [void]$want.Add($e) } }
}
if ($want.Count -eq 0) { throw "没有匹配到要下载的集（检查 seq 清单）" }

Write-Host ("plan    : {0} 集" -f $want.Count)

# ---------- 封面 ----------
$coverFile = Join-Path $dir "封面.jpg"
if ((-not (Test-Path -LiteralPath $coverFile)) -or $Force) {
    $coverUrl = [string]$item.cover
    for ($try = 0; $try -lt 2; $try++) {
        if ([string]::IsNullOrWhiteSpace($coverUrl)) { break }
        try {
            $c = New-Object System.Net.WebClient
            $c.Headers.Add("User-Agent", $UA)
            try { $c.DownloadFile($coverUrl, $coverFile) } finally { $c.Dispose() }
            Write-Host ("cover   = 封面.jpg  ({0:N0} KB)" -f ((Get-Item -LiteralPath $coverFile).Length / 1KB))
            break
        } catch {
            if ($try -eq 0) {
                # 封面令牌过期 -> 用剧集元信息重新取一次
                try { $d = Get-Json ("https://dramlyx.com/api/dramas/" + [string]$item.id); $coverUrl = [string]$d.cover_path } catch { $coverUrl = "" }
                Start-Sleep -Milliseconds 400
            } else {
                Write-Host ("cover   = FAILED ({0})" -f $_.Exception.Message)
            }
        }
    }
} elseif (Test-Path -LiteralPath $coverFile) {
    Write-Host "cover   = 封面.jpg  (exists, skipped)"
}

# ---------- 简介 ----------
$synFile = Join-Path $dir "简介.txt"
$syn = [string]$item.synopsis
if (([string]::IsNullOrWhiteSpace($syn)) -or $Force) {
    try {
        $dm = Get-Json ("https://dramlyx.com/api/dramas/" + [string]$item.id)
        $s2 = [string]$dm.desc_i18n.en
        if ([string]::IsNullOrWhiteSpace($s2)) { $s2 = [string]$dm.desc_i18n.zh }
        if (-not [string]::IsNullOrWhiteSpace($s2)) { $syn = $s2 }
        Start-Sleep -Milliseconds 300
    } catch { }
}
if (-not [string]::IsNullOrWhiteSpace($syn)) {
    $tgs = (@($item.tags) | Where-Object { $_ }) -join " / "
    $cats = (@($item.categories) | Where-Object { $_ }) -join " / "
    $lines = @()
    $lines += ("剧名: " + $title)
    if ($cats) { $lines += ("分类: " + $cats) }
    if ($tgs) { $lines += ("标签: " + $tgs) }
    $lines += ""
    $lines += "简介:"
    $lines += $syn
    $text = ($lines -join "`r`n")
    [IO.File]::WriteAllText($synFile, $text, (New-Object System.Text.UTF8Encoding($true)))
    Write-Host ("desc    = 简介.txt  ({0} 字)" -f $syn.Length)
} elseif (Test-Path -LiteralPath $synFile) {
    Write-Host "desc    = 简介.txt  (exists, kept)"
} else {
    Write-Host "desc    = 无简介（站点未提供）"
}

# ---------- 逐集下载 ----------
$okList = New-Object System.Collections.ArrayList
$failList = New-Object System.Collections.ArrayList
$skipList = New-Object System.Collections.ArrayList
# 站点没签发播放地址（不在免费池 / 已下架 / 未授权）—— 既不是「已存在跳过」，也不是下载报错，
# 单独一类：以前混在 skipList 里导致 exit 0，服务端把它当成「完成」。
$nosecList = New-Object System.Collections.ArrayList
$total = $want.Count

for ($i = 0; $i -lt $total; $i++) {
    $e = $want[$i]
    $seq = [int]$e.seq
    $tag = "[{0}/{1}]" -f ($i + 1), $total
    $dest = Join-Path $dir ("第{0:D3}集.mp4" -f $seq)
    $legacyTs = Join-Path $dir ("第{0:D3}集.ts" -f $seq)

    if ((Test-Path -LiteralPath $dest) -and (-not $Force)) {
        $sz = (Get-Item -LiteralPath $dest).Length
        if ($sz -gt 102400) {
            Write-Host ("{0} ep{1:D3} exists ({2:N1} MB) - skipped" -f $tag, $seq, ($sz / 1MB))
            [void]$okList.Add($seq)
            continue
        }
    }

    # 旧的 .ts 直接本地转封装成 .mp4，不重新下载
    if ((Test-Path -LiteralPath $legacyTs) -and (-not (Test-Path -LiteralPath $dest))) {
        $tsz = (Get-Item -LiteralPath $legacyTs).Length
        if ($tsz -gt 102400) {
            Write-Host ("{0} ep{1:D3} remux local ts -> mp4 ... " -f $tag, $seq) -NoNewline
            $rr = & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "ts2mp4.ps1") -In $legacyTs -Out $dest 2>&1
            if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $dest)) {
                Remove-Item -LiteralPath $legacyTs -Force -Confirm:$false -ErrorAction SilentlyContinue
                Write-Host ("ok  {0:N2} MB" -f ((Get-Item -LiteralPath $dest).Length / 1MB))
                [void]$okList.Add($seq)
                continue
            }
            Write-Host "failed, will download instead"
        }
    }

    # 地址续期：超过 8 分钟或状态异常就重新取
    $hls = [string]$e.hls
    $at = 0
    if ($e.at) { $at = [int64]$e.at }
    $fresh = ($hls -ne "" -and $at -gt 0 -and ((Now-Ms) - $at) -lt (8 * 60 * 1000) -and [string]$e.state -eq "ok")
    if (-not $fresh) {
        $hls = ""
        for ($try = 1; $try -le 3; $try++) {
            try {
                $p = Get-Play-Json ("https://dramlyx.com/api/play/" + [string]$e.id)
                if ($p.hls_url) { $hls = [string]$p.hls_url; break }
                break
            } catch {
                if ($try -lt 3) { Start-Sleep -Milliseconds (700 * $try) }
            }
        }
        Start-Sleep -Milliseconds $MinApiIntervalMs
    }
    if (-not $hls) {
        Write-Host ("{0} ep{1:D3} NO-AUTH 站点没给播放地址（未授权/已退出免费池）- 未下载" -f $tag, $seq)
        [void]$nosecList.Add($seq)
        continue
    }
    if (Test-Decoy $hls) {
        Write-Host ("{0} ep{1:D3} BLURRED 站点只给模糊诱饵流（无加密密钥），跳过 - 可在「凭据」填站点 Cookie 后重试" -f $tag, $seq)
        [void]$nosecList.Add($seq)
        continue
    }

    $okThis = $false
    for ($attempt = 1; $attempt -le 2 -and -not $okThis; $attempt++) {
        try {
            $out = & powershell -NoProfile -ExecutionPolicy Bypass -File $HlsScript -Playlist $hls -Output $dest -Concurrency $Concurrency 2>&1
            if ($LASTEXITCODE -ne 0) { throw ("hls-fast exit=" + $LASTEXITCODE + " :: " + (($out | Select-Object -Last 1) -join " ")) }
            $line = ($out | Where-Object { $_ -match '^\[ok\]' } | Select-Object -Last 1)
            if ($line) { Write-Host ("{0} ep{1:D3} {2}" -f $tag, $seq, ($line -replace '^\[ok\]\s*', '')) }
            else { Write-Host ("{0} ep{1:D3} ok" -f $tag, $seq) }
            $okThis = $true
            [void]$okList.Add($seq)
        } catch {
            $m = $_.Exception.Message
            if ($attempt -lt 2) {
                Write-Host ("{0} ep{1:D3} retry ({2}) ..." -f $tag, $seq, $m)
                Start-Sleep -Seconds 2
            } else {
                Write-Host ("{0} ep{1:D3} FAILED: {2}" -f $tag, $seq, $m)
                [void]$failList.Add($seq)
                if (Test-Path -LiteralPath $dest) { Remove-Item -LiteralPath $dest -Force -Confirm:$false }
            }
        }
    }
}

$szTotal = 0
foreach ($f in (Get-ChildItem -LiteralPath $dir -File -ErrorAction SilentlyContinue)) { $szTotal += $f.Length }

Write-Host ""
Write-Host ("folder      : {0}" -f $dir)
Write-Host ("downloaded  : {0} / {1}" -f $okList.Count, $total)
if ($skipList.Count -gt 0) { Write-Host ("skipped     : {0}" -f (($skipList | Sort-Object) -join ", ")) }
if ($nosecList.Count -gt 0) { Write-Host ("no-auth     : {0}" -f (($nosecList | Sort-Object) -join ", ")) }
if ($failList.Count -gt 0) { Write-Host ("failed      : {0}" -f (($failList | Sort-Object) -join ", ")) }
Write-Host ("total size  : {0:N2} MB" -f ($szTotal / 1MB))

# 机器可读摘要：服务端 /api/status 按行解析，格式别动（ok=成功  nosec=无权限  fail=下载出错）
Write-Host ("summary     : ok={0} nosec={1} fail={2} total={3}" -f $okList.Count, $nosecList.Count, $failList.Count, $total)
# 提示要指名道姓：用户点哪一集的 ↓，就说哪一集没下成，不能只说「1 集」
function Format-EpList($Seqs) {
    $a = @($Seqs | Sort-Object)
    if ($a.Count -eq 0) { return "" }
    $s = ($a | Select-Object -First 8 | ForEach-Object { ('第{0:D3}集' -f [int]$_) }) -join '、'
    if ($a.Count -gt 8) { $s += (" 等 {0} 集" -f $a.Count) }
    return $s
}
$why = @()
if ($nosecList.Count -gt 0) { $why += ((Format-EpList $nosecList) + " 站点没有授权（不在限时免费池里，或已下架），没有下载") }
if ($failList.Count -gt 0) { $why += ((Format-EpList $failList) + " 下载出错（网络或分片校验失败）") }
if ($okList.Count -gt 0 -and ($nosecList.Count -gt 0 -or $failList.Count -gt 0)) { $why += ("已下好 {0} 集" -f $okList.Count) }
if ($why.Count -gt 0) { Write-Host ("reason      : {0}" -f ($why -join "；")) }

# 一集都没下成（全是没授权）时别留一个只有封面+简介的空文件夹；只删本次自己创建的、且里面没有剧集文件的目录
if ($okList.Count -eq 0 -and $createdDir -and $nosecList.Count -gt 0 -and $failList.Count -eq 0) {
    $left = @(Get-ChildItem -LiteralPath $dir -File -ErrorAction SilentlyContinue |
              Where-Object { $_.Name -ne '封面.jpg' -and $_.Name -ne '简介.txt' })
    if ($left.Count -eq 0) {
        Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction SilentlyContinue
        Write-Host "cleanup     : 没有下到任何一集，已删掉本次创建的目录"
    }
}

# 只要有集没下成就不算成功：宁可报「失败」也不要让界面显示「已完成」
if ($failList.Count -gt 0 -or $nosecList.Count -gt 0) { exit 1 }
exit 0
