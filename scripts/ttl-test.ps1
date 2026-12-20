param(
    [string]$OutFile = "D:\短剧\_地址清单\_换批测试\ttl_test.txt",
    [int]$ExtraWait = 150
)
$ErrorActionPreference = "Continue"
$UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
$base = "https://dramlyx.com"
$outDir = Split-Path -Parent $OutFile
if (-not (Test-Path $outDir)) { New-Item -ItemType Directory -Force -Path $outDir | Out-Null }

function Probe([string]$url) {
    $tmp = Join-Path $env:TEMP ("tt_" + [guid]::NewGuid().ToString("N") + ".bin")
    $r = & curl.exe -sS -o $tmp -w "%{http_code}|%{size_download}" -m 25 $url -H "user-agent: $UA" 2>$null
    $code = "ERR"; $size = 0
    if ("$r" -match '^(\d+)\|(\d+)$') { $code = $Matches[1]; $size = [int]$Matches[2] }
    $head = ""
    if (Test-Path $tmp) {
        $b = [IO.File]::ReadAllBytes($tmp)
        if ($b.Length -ge 7) { $head = ([Text.Encoding]::ASCII.GetString($b, 0, 7)) -replace '[^\x20-\x7E]', '.' }
        Remove-Item $tmp -Force -ErrorAction SilentlyContinue
    }
    return "$code|$size|$head"
}

$sb = New-Object System.Text.StringBuilder
[void]$sb.AppendLine("# TTL / cache test: sign now, probe immediately, probe again AFTER the 10-min expiry")
[void]$sb.AppendLine("# start = " + (Get-Date -Format "yyyy-MM-ddTHH:mm:sszzz"))

$f = Join-Path $env:TEMP "free_ttl.html"
& curl.exe -sS -f -m 30 "$base/free" -H "user-agent: $UA" -o $f 2>$null
$html = [IO.File]::ReadAllText($f, [Text.Encoding]::UTF8)
$j = ([regex]::Match($html, '<script type="application/json" id="ssr-data">([\s\S]*?)</script>')).Groups[1].Value | ConvertFrom-Json
[void]$sb.AppendLine("# batch_day = " + $j.day + "  dramas = " + $j.count)

$picks = @($j.dramas | Select-Object -First 3)
$recs = @()
foreach ($d in $picks) {
    $ef = Join-Path $env:TEMP ("ep_" + [guid]::NewGuid().ToString("N") + ".json")
    & curl.exe -sS -f -m 25 "$base/api/dramas/$($d.id)/episodes" -H "user-agent: $UA" -H "accept: application/json" -o $ef 2>$null
    if ($LASTEXITCODE -ne 0) { continue }
    $eps = ([IO.File]::ReadAllText($ef, [Text.Encoding]::UTF8)) | ConvertFrom-Json
    Remove-Item $ef -Force -ErrorAction SilentlyContinue
    $ep = @($eps | Where-Object { $_.locked -eq $false } | Sort-Object seq) | Select-Object -First 1
    if (-not $ep) { continue }
    $pf = Join-Path $env:TEMP ("pl_" + [guid]::NewGuid().ToString("N") + ".json")
    & curl.exe -sS -f -m 25 "$base/api/play/$($ep.id)" -H "user-agent: $UA" -H "accept: application/json" -o $pf 2>$null
    if ($LASTEXITCODE -ne 0) { continue }
    $p = ([IO.File]::ReadAllText($pf, [Text.Encoding]::UTF8)) | ConvertFrom-Json
    Remove-Item $pf -Force -ErrorAction SilentlyContinue
    if (-not $p.hls_url) { [void]$sb.AppendLine(("drama={0} seq={1} SIGN_EMPTY" -f $d.title_i18n.en, $ep.seq)); continue }
    $recs += [pscustomobject]@{ Title = $d.title_i18n.en; Seq = $ep.seq; Url = $p.hls_url; Exp = $p.play_expires_at }
    Start-Sleep -Milliseconds 400
}
[void]$sb.AppendLine("# signed = " + $recs.Count)

# ---- probe immediately, and grab one segment per sample ----
$segs = @{}
for ($i = 0; $i -lt $recs.Count; $i++) {
    $r = $recs[$i]
    $m1 = Probe $r.Url
    $segInfo = "n/a"
    $so = Join-Path $env:TEMP ("pm_" + [guid]::NewGuid().ToString("N") + ".m3u8")
    $mc = & curl.exe -sS -f -o $so -m 20 $r.Url -H "user-agent: $UA" 2>$null
    if ($LASTEXITCODE -eq 0 -and (Test-Path $so)) {
        $txt = [IO.File]::ReadAllText($so)
        Remove-Item $so -Force -ErrorAction SilentlyContinue
        $su = ([regex]::Match($txt, '(?m)^https?://\S+$')).Value
        if (-not $su) {
            $vu = ([regex]::Match($txt, '#EXT-X-STREAM-INF:[^\r\n]*\r?\n([^\r\n#]+)')).Groups[1].Value.Trim()
            if ($vu) {
                $s2 = Join-Path $env:TEMP ("pv_" + [guid]::NewGuid().ToString("N") + ".m3u8")
                & curl.exe -sS -f -o $s2 -m 20 $vu -H "user-agent: $UA" 2>$null
                if (Test-Path $s2) { $su = ([regex]::Match(([IO.File]::ReadAllText($s2)), '(?m)^https?://\S+$')).Value; Remove-Item $s2 -Force -ErrorAction SilentlyContinue }
            }
        }
        if ($su) { $segs[$i] = $su; $segInfo = Probe $su }
    }
    [void]$sb.AppendLine(("T0|{0}|seq{1}|exp={2}|master={3}|seg={4}" -f $r.Title, $r.Seq, $r.Exp, $m1, $segInfo))
    "T0 {0} -> {1}" -f $r.Title, $m1
}

# ---- wait past expiry ----
$exp = [datetime]::Parse($recs[0].Exp, $null, [Globalization.DateTimeStyles]::AdjustToUniversal -bor [Globalization.DateTimeStyles]::AssumeUniversal)
$wait = [int](($exp.ToLocalTime() - (Get-Date)).TotalSeconds) + $ExtraWait
if ($wait -gt 0) { "waiting {0}s past expiry" -f $wait; Start-Sleep -Seconds $wait }
$tag = (Get-Date -Format "HH:mm:ss")
[void]$sb.AppendLine("# probe2_at = $tag (past expiry by ${ExtraWait}s)")

# ---- probe again after TTL ----
for ($i = 0; $i -lt $recs.Count; $i++) {
    $r = $recs[$i]
    $m2 = Probe $r.Url
    $s2info = "n/a"
    if ($segs.ContainsKey($i)) { $s2info = Probe $segs[$i] }
    [void]$sb.AppendLine(("T1|{0}|seq{1}|exp={2}|master={3}|seg={4}" -f $r.Title, $r.Seq, $r.Exp, $m2, $s2info))
    "T1 {0} -> {1}  seg -> {2}" -f $r.Title, $m2, $s2info
    Start-Sleep -Milliseconds 300
}

[void]$sb.AppendLine("# done = " + (Get-Date -Format "yyyy-MM-ddTHH:mm:sszzz"))
[IO.File]::WriteAllText($OutFile, $sb.ToString(), (New-Object System.Text.UTF8Encoding($true)))
"written: $OutFile"
