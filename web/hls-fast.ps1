param(
    [Parameter(Mandatory=$true)][string]$Playlist,
    [Parameter(Mandatory=$true)][string]$Output,
    [int]$Concurrency = 6,
    [string]$UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    [string]$TempRoot = $env:TEMP
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
[Net.ServicePointManager]::DefaultConnectionLimit = 16

function Get-Text([string]$url) {
    $c = New-Object System.Net.WebClient
    $c.Headers.Add("User-Agent", $UA)
    try { return $c.DownloadString($url) } finally { $c.Dispose() }
}

$sw0 = [Diagnostics.Stopwatch]::StartNew()

# ---------- 1. playlist (master -> highest bandwidth variant) ----------
$txt = Get-Text $Playlist
$baseUri = [Uri]$Playlist
if ($txt -match '#EXT-X-STREAM-INF') {
    $ls = $txt -split "\r?\n"
    $bestBw = 0; $bestUrl = $null
    for ($i = 0; $i -lt $ls.Count; $i++) {
        if ($ls[$i] -match '#EXT-X-STREAM-INF:.*BANDWIDTH=(\d+)') {
            $bw = [int]$Matches[1]
            for ($j = $i + 1; $j -lt $ls.Count; $j++) {
                $t = $ls[$j].Trim()
                if ($t -eq "" -or $t.StartsWith("#")) { continue }
                if ($bw -gt $bestBw) { $bestBw = $bw; $bestUrl = $t }
                break
            }
        }
    }
    if (-not $bestUrl) { throw "no variant in master playlist" }
    $baseUri = [Uri]::new($baseUri, $bestUrl)
    $txt = Get-Text $baseUri.AbsoluteUri
}

# ---------- 2. key ----------
$keyBytes = $null
$iv = New-Object byte[] 16
$keyLine = ($txt -split "\r?\n" | Where-Object { $_ -match '#EXT-X-KEY' } | Select-Object -First 1)
if ($keyLine) {
    if ($keyLine -notmatch "METHOD=AES-128") { throw "unsupported cipher: $keyLine" }
    $keyUri = [regex]::Match($keyLine, 'URI="([^"]+)"').Groups[1].Value
    if ($keyUri -notmatch '^https?://') { $keyUri = ([Uri]::new($baseUri, $keyUri)).AbsoluteUri }
    $ivHex = [regex]::Match($keyLine, "IV=0x([0-9A-Fa-f]+)").Groups[1].Value
    if ($ivHex) {
        $hex = $ivHex.PadLeft(32, "0")
        for ($i = 0; $i -lt 16; $i++) { $iv[$i] = [Convert]::ToByte($hex.Substring($i * 2, 2), 16) }
    }
    $kc = New-Object System.Net.WebClient
    $kc.Headers.Add("User-Agent", $UA)
    try { $keyBytes = $kc.DownloadData($keyUri) } finally { $kc.Dispose() }
    if ($keyBytes.Length -ne 16) { throw "bad key length: $($keyBytes.Length)" }
}

# ---------- 3. segment list ----------
$segs = New-Object System.Collections.ArrayList
foreach ($line in ($txt -split "\r?\n")) {
    $t = $line.Trim()
    if ($t -eq "" -or $t.StartsWith("#")) { continue }
    $u = $t
    if ($u -notmatch '^https?://') { $u = ([Uri]::new($baseUri, $u)).AbsoluteUri }
    [void]$segs.Add($u)
}
$n = $segs.Count
if ($n -eq 0) { throw "no segments found" }

# ---------- 4. concurrent download (sliding window) ----------
$tag = [IO.Path]::GetFileNameWithoutExtension($Output)
$tmp = Join-Path $TempRoot ("hlsfast_" + $tag)
if (Test-Path $tmp) { Remove-Item -LiteralPath $tmp -Recurse -Force -Confirm:$false }
New-Item -ItemType Directory -Force -Path $tmp | Out-Null

$queue = New-Object System.Collections.Queue
for ($i = 0; $i -lt $n; $i++) { $queue.Enqueue($i) }
$running = @{}
$failed = New-Object System.Collections.ArrayList
$next = 0

function Start-Seg($idx) {
    $dest = Join-Path $tmp ("seg_{0:d4}.ts" -f $idx)
    $wc = New-Object System.Net.WebClient
    $wc.Headers.Add("User-Agent", $UA)
    $task = $wc.DownloadFileTaskAsync($segs[$idx], $dest)
    return @{ Task = $task; Client = $wc; Dest = $dest; Index = $idx }
}

while ($queue.Count -gt 0 -or $running.Count -gt 0) {
    while ($running.Count -lt $Concurrency -and $queue.Count -gt 0) {
        $idx = [int]$queue.Dequeue()
        $h = Start-Seg $idx
        $running[$h.Task] = $h
    }
    Start-Sleep -Milliseconds 30
    foreach ($t in @($running.Keys)) {
        if (-not $t.IsCompleted) { continue }
        $h = $running[$t]
        if ($t.IsFaulted -or $t.IsCanceled) {
            [void]$failed.Add($h.Index)
        } elseif (-not (Test-Path $h.Dest)) {
            [void]$failed.Add($h.Index)
        } elseif ((Get-Item $h.Dest).Length -eq 0) {
            [void]$failed.Add($h.Index)
        }
        $h.Client.Dispose()
        $running.Remove($t)
    }
    if ($sw0.Elapsed.TotalSeconds -gt 900) { throw "timeout while downloading segments" }
}

# retry failures, up to 3 rounds, serial curl
$round = 0
while ($failed.Count -gt 0 -and $round -lt 3) {
    $round++
    $still = New-Object System.Collections.ArrayList
    foreach ($i in $failed) {
        $dest = Join-Path $tmp ("seg_{0:d4}.ts" -f $i)
        & curl.exe -sS -f --retry 2 -m 60 -o $dest $segs[$i] -H "user-agent: $UA" 2>$null
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $dest) -or (Get-Item $dest).Length -eq 0) {
            [void]$still.Add($i)
        }
    }
    $failed = $still
}
if ($failed.Count -gt 0) { throw ("{0} segments failed: {1}" -f $failed.Count, (($failed | Sort-Object) -join ",")) }

# ---------- 5. decrypt + concat (keep whole 188-byte packets) ----------
$aes = $null
if ($keyBytes) {
    $aes = [Security.Cryptography.Aes]::Create()
    $aes.Mode = [Security.Cryptography.CipherMode]::CBC
    $aes.Padding = [Security.Cryptography.PaddingMode]::None
    $aes.Key = $keyBytes
    $aes.IV = $iv
}

$outFull = [IO.Path]::GetFullPath($Output)
$wantMp4 = ($outFull -match '\.mp4$')
$tsFull = if ($wantMp4) { $outFull + ".part.ts" } else { $outFull }
$outDir = [IO.Path]::GetDirectoryName($outFull)
if (-not (Test-Path $outDir)) { New-Item -ItemType Directory -Force -Path $outDir | Out-Null }
$fs = [IO.File]::Create($tsFull)
$total = 0
try {
    for ($i = 0; $i -lt $n; $i++) {
        $f = Join-Path $tmp ("seg_{0:d4}.ts" -f $i)
        $data = [IO.File]::ReadAllBytes($f)
        if ($aes) {
            if ($data.Length % 16 -ne 0) {
                $pad = 16 - ($data.Length % 16)
                $buf = New-Object byte[] ($data.Length + $pad)
                [Array]::Copy($data, $buf, $data.Length)
                $data = $buf
            }
            $data = $aes.CreateDecryptor().TransformFinalBlock($data, 0, $data.Length)
        }
        $m = [int]([math]::Floor($data.Length / 188)) * 188
        if ($m -gt 0) { $fs.Write($data, 0, $m); $total += $m }
    }
}
finally { $fs.Close(); $aes.Dispose() }

Remove-Item -LiteralPath $tmp -Recurse -Force -Confirm:$false

# ---------- 6. verify ----------
$chk = [IO.File]::ReadAllBytes($tsFull)
$ok = 0; $bad = 0
for ($p = 0; $p -lt $chk.Length - 187; $p += 188) {
    if ($chk[$p] -eq 0x47) { $ok++ } else { $bad++ }
}
if ($bad -gt 0) {
    if ($wantMp4) { Remove-Item -LiteralPath $tsFull -Force -Confirm:$false -ErrorAction SilentlyContinue }
    throw "TS sync check FAILED (ok=$ok bad=$bad)"
}

# ---------- 7. remux -> mp4（只换封装，不重编码） ----------
if ($wantMp4) {
    $remux = Join-Path $PSScriptRoot "ts2mp4.ps1"
    $rOut = & powershell -NoProfile -ExecutionPolicy Bypass -File $remux -In $tsFull -Out $outFull 2>&1
    $rCode = $LASTEXITCODE
    if ($rCode -ne 0) {
        # ffmpeg 不可用/失败：保留 TS 交付，不让整集白下
        $fallback = [IO.Path]::ChangeExtension($outFull, ".ts")
        Move-Item -LiteralPath $tsFull -Destination $fallback -Force
        $sw0.Stop()
        "[warn] mp4 remux failed (exit={0}) -> kept TS: {1}  {2:N2} MB  {3:N1}s" -f `
            $rCode, [IO.Path]::GetFileName($fallback), ((Get-Item -LiteralPath $fallback).Length / 1MB), $sw0.Elapsed.TotalSeconds
        exit 0
    }
    Remove-Item -LiteralPath $tsFull -Force -Confirm:$false -ErrorAction SilentlyContinue
}

$sw0.Stop()
$finalPath = if ($wantMp4) { $outFull } else { $tsFull }
$finalSize = (Get-Item -LiteralPath $finalPath).Length
"[ok] {0}  {1:N2} MB  segs={2}  head={3:X2}{4:X2}  TS ok={5} bad={6}  {7:N1}s" -f `
    [IO.Path]::GetFileName($finalPath), ($finalSize / 1MB), $n, $chk[0], $chk[1], $ok, $bad, $sw0.Elapsed.TotalSeconds
