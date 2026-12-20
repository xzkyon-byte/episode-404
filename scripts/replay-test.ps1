param(
    [string]$SampleFile = "D:\短剧\_地址清单\_换批测试\samples_before.txt",
    [string]$OutFile = "D:\短剧\_地址清单\_换批测试\replay_after.txt",
    [string]$WaitUntil = "03:01:20",
    [int]$SegProbe = 8
)
$ErrorActionPreference = "Continue"
$UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
$base = "https://dramlyx.com"

$outDir = Split-Path -Parent $OutFile
if (-not (Test-Path $outDir)) { New-Item -ItemType Directory -Force -Path $outDir | Out-Null }

# ---- wait until just after the batch rotation boundary ----
$target = [datetime]::Today.Add([TimeSpan]::Parse($WaitUntil))
if ($target -lt (Get-Date)) { $target = $target.AddDays(1) }
$wait = [int]($target - (Get-Date)).TotalSeconds
if ($wait -gt 0) {
    "waiting {0}s until {1}" -f $wait, $WaitUntil
    Start-Sleep -Seconds $wait
}
"replay start = " + (Get-Date -Format "yyyy-MM-dd HH:mm:ss")

function Probe([string]$url) {
    $tmp = Join-Path $env:TEMP ("probe_" + [guid]::NewGuid().ToString("N") + ".bin")
    $r = & curl.exe -sS -o $tmp -w "%{http_code}|%{size_download}|%{time_total}" -m 25 $url -H "user-agent: $UA" 2>$null
    $code = "ERR"; $size = 0
    if ($r -match '^(\d+)\|(\d+)\|') { $code = $Matches[1]; $size = [int]$Matches[2] }
    $head = ""
    if (Test-Path $tmp) {
        $b = [IO.File]::ReadAllBytes($tmp)
        if ($b.Length -ge 7) { $head = [Text.Encoding]::ASCII.GetString($b, 0, 7) }
        Remove-Item $tmp -Force -ErrorAction SilentlyContinue
    }
    return @{ Code = $code; Size = $size; Head = $head }
}

function Get-J([string]$url) {
    $t = Join-Path $env:TEMP ("rj_" + [guid]::NewGuid().ToString("N") + ".json")
    & curl.exe -sS -f -m 25 -o $t $url -H "user-agent: $UA" -H "accept: application/json" 2>$null
    if ($LASTEXITCODE -ne 0) { return $null }
    $s = [IO.File]::ReadAllText($t, [Text.Encoding]::UTF8)
    Remove-Item $t -Force -ErrorAction SilentlyContinue
    return ($s | ConvertFrom-Json)
}

# ---- did the pool actually rotate? ----
$f = Join-Path $env:TEMP "free_after.html"
& curl.exe -sS -f -m 30 "$base/free" -H "user-agent: $UA" -o $f 2>$null
$rotated = $false; $stillListed = 0; $batchDay = ""
if (Test-Path $f) {
    $html = [IO.File]::ReadAllText($f, [Text.Encoding]::UTF8)
    $m = [regex]::Match($html, '<script type="application/json" id="ssr-data">([\s\S]*?)</script>')
    if ($m.Success) {
        $j = $m.Groups[1].Value | ConvertFrom-Json
        $batchDay = $j.day
        $ids = @($j.dramas | ForEach-Object { $_.id })
        $sampleIds = @([IO.File]::ReadAllLines($SampleFile, [Text.Encoding]::UTF8) | Where-Object { $_ -like "DRAMA|*" } |
            ForEach-Object { ($_ -split '\|')[2] } | Select-Object -Unique)
        foreach ($id in $sampleIds) { if ($ids -contains $id) { $stillListed++ } }
        "pool after: day={0} count={1}  sampled dramas still listed = {2}/{3}" -f $batchDay, $j.count, $stillListed, $sampleIds.Count
        $rotated = ($stillListed -lt $sampleIds.Count)
    }
}
"pool rotated = $rotated"

# ---- replay every sampled address ----
$lines = @([IO.File]::ReadAllLines($SampleFile, [Text.Encoding]::UTF8) | Where-Object { $_ -like "DRAMA|*" })
"sample lines = {0}" -f $lines.Count

$sb = New-Object System.Text.StringBuilder
[void]$sb.AppendLine("# replay test AFTER batch rotation")
[void]$sb.AppendLine("# replay_start = " + (Get-Date -Format "yyyy-MM-ddTHH:mm:sszzz"))
[void]$sb.AppendLine("# pool_after_day = $batchDay   sampled_dramas_still_listed = $stillListed")
[void]$sb.AppendLine("# columns: TITLE|SEQ|OLD_MASTER_CODE|OLD_MASTER_BYTES|FRESH_PLAY_URL|SEG_CODE|SEG_BYTES")
[void]$sb.AppendLine("")

$old200 = 0; $oldOther = 0
$freshEmpty = 0; $freshUrl = 0
$seg200 = 0; $segProbed = 0
$i = 0
foreach ($ln in $lines) {
    $i++
    $p = $ln -split '\|'
    $title = $p[1]; $seq = $p[5]; $epId = $p[7]; $master = $p[9]
    $r = Probe $master
    if ($r.Code -eq "200" -and $r.Head -like "*#EXTM3U*") { $old200++ } else { $oldOther++ }

    $fresh = Get-J "$base/api/play/$epId"
    $freshMark = "EMPTY"
    if ($fresh -and $fresh.hls_url) { $freshMark = "URL"; $freshUrl++ } else { $freshEmpty++ }

    $sc = "-"; $sb2 = 0
    if ($i -le $SegProbe -and $r.Code -eq "200") {
        $so = Join-Path $env:TEMP ("pl_" + [guid]::NewGuid().ToString("N") + ".m3u8")
        & curl.exe -sS -f -m 20 -o $so $master -H "user-agent: $UA" 2>$null
        if ($LASTEXITCODE -eq 0 -and (Test-Path $so)) {
            $txt = [IO.File]::ReadAllText($so)
            Remove-Item $so -Force -ErrorAction SilentlyContinue
            $su = ([regex]::Match($txt, '(?m)^https?://\S+$')).Value
            if (-not $su) {
                $vu = ([regex]::Match($txt, '#EXT-X-STREAM-INF:[^\r\n]*\r?\n([^\r\n#]+)')).Groups[1].Value.Trim()
                if ($vu) {
                    $so2 = Join-Path $env:TEMP ("vt_" + [guid]::NewGuid().ToString("N") + ".m3u8")
                    & curl.exe -sS -f -m 20 -o $so2 $vu -H "user-agent: $UA" 2>$null
                    if (Test-Path $so2) {
                        $txt2 = [IO.File]::ReadAllText($so2)
                        Remove-Item $so2 -Force -ErrorAction SilentlyContinue
                        $su = ([regex]::Match($txt2, '(?m)^https?://\S+$')).Value
                    }
                }
            }
            if ($su) {
                $segProbed++
                $rs = Probe $su
                $sc = $rs.Code; $sb2 = $rs.Size
                if ($rs.Code -eq "200" -and $rs.Size -gt 1000) { $seg200++ }
            }
        }
    }

    [void]$sb.AppendLine(("{0}|{1}|{2}|{3}|{4}|{5}|{6}" -f $title, $seq, $r.Code, $r.Size, $freshMark, $sc, $sb2))
    if ($i % 10 -eq 0) { "  {0}/{1}" -f $i, $lines.Count }
}

[void]$sb.AppendLine("")
[void]$sb.AppendLine(("# old_master 200 = {0} / other = {1}" -f $old200, $oldOther))
[void]$sb.AppendLine(("# fresh /api/play EMPTY = {0} / returned URL = {1}" -f $freshEmpty, $freshUrl))
[void]$sb.AppendLine(("# segment probe: 200 = {0} of {1} probed" -f $seg200, $segProbed))

[IO.File]::WriteAllText($OutFile, $sb.ToString(), (New-Object System.Text.UTF8Encoding($true)))

""
"=== SUMMARY ==="
"old master still 200      : {0} / {1}" -f $old200, $lines.Count
"fresh /api/play EMPTY     : {0} / {1}" -f $freshEmpty, $lines.Count
"segment still 200         : {0} / {1}" -f $seg200, $segProbed
"written: $OutFile"
