param(
    [string]$ListFile = "$env:TEMP\free_now_list.json",
    [string]$OutFile = "D:\短剧\_地址清单\_换批测试\coverage_all_episodes.txt",
    [string]$WaitUntil = "03:01:30",
    [int]$Concurrency = 8,
    [int]$FreshSample = 30
)
$ErrorActionPreference = "Continue"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
[Net.ServicePointManager]::DefaultConnectionLimit = 16
$UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
$base = "https://dramlyx.com"

$outDir = Split-Path -Parent $OutFile
if (-not (Test-Path $outDir)) { New-Item -ItemType Directory -Force -Path $outDir | Out-Null }

function New-Http() { return $null }

function Batch-Get($http, [string[]]$urls) {
    $tasks = New-Object System.Collections.ArrayList
    $cls = New-Object System.Collections.ArrayList
    foreach ($u in $urls) {
        $c = New-Object System.Net.WebClient
        $c.Headers.Add("User-Agent", $UA)
        [void]$cls.Add($c)
        [void]$tasks.Add($c.DownloadStringTaskAsync($u))
    }
    $arr = $tasks.ToArray()
    try { [Threading.Tasks.Task]::WaitAll([Threading.Tasks.Task[]]$arr) } catch { }
    $res = New-Object System.Collections.ArrayList
    for ($k = 0; $k -lt $arr.Count; $k++) {
        $t = $arr[$k]
        $code = 0; $body = ""
        if ($t.IsCompleted -and -not $t.IsFaulted -and -not $t.IsCanceled) {
            try { $body = $t.Result; $code = 200 } catch { $code = 0 }
        } else {
            $code = -1
            try {
                $ex = $t.Exception.InnerException
                if ($ex -is [Net.WebException] -and $ex.Response) { $code = [int]$ex.Response.StatusCode }
            } catch { }
        }
        [void]$res.Add(@{ Code = $code; Body = $body })
        try { $cls[$k].Dispose() } catch { }
    }
    return $res
}

# ---------- phase 1: episode lists ----------
$all = ([IO.File]::ReadAllText($ListFile, [Text.Encoding]::UTF8)) | ConvertFrom-Json
$arch = @(Get-ChildItem "D:\短剧" -Directory | Where-Object { $_.Name -match '^\d{4}-\d{2}-\d{2} ' } | ForEach-Object { $_.Name -replace '^\d{4}-\d{2}-\d{2} ','' })
$todo = @($all | Where-Object { $arch -notcontains $_.Title } | Sort-Object Eps)
"dramas = {0}" -f $todo.Count

$items = New-Object System.Collections.ArrayList
$h = New-Http
foreach ($d in $todo) {
    $r = @(Batch-Get $h @("$base/api/dramas/$($d.Id)/episodes"))
    if ($r[0].Code -ne 200) { "  episodes http={0} for {1}" -f $r[0].Code, $d.Id; continue }
    $eps = $r[0].Body | ConvertFrom-Json
    $free = @($eps | Where-Object { $_.locked -eq $false } | Sort-Object seq)
    foreach ($e in $free) {
        [void]$items.Add([pscustomobject]@{
            Title = $d.Title; Id = $d.Id; Seq = [int]$e.seq; EpId = $e.id
            Url = ""; At = ""; PlayCode = 0; ReplayCode = -1; ReplayLen = 0; FreshAfter = "-"
        })
    }
    "  [{0}] eps={1} unlocked={2}" -f $d.Title, $eps.Count, $free.Count
}
"episodes to sign = {0}" -f $items.Count

# ---------- phase 2: sign every episode (urls stay in memory) ----------
$sw = [Diagnostics.Stopwatch]::StartNew()
$i = 0
while ($i -lt $items.Count) {
    $end = [Math]::Min($i + $Concurrency, $items.Count) - 1
    $urls = @()
    for ($k = $i; $k -le $end; $k++) { $urls += "$base/api/play/$($items[$k].EpId)" }
    $res = @(Batch-Get $h $urls)
    $stamp = (Get-Date).ToString("HH:mm:ss")
    for ($k = 0; $k -lt $res.Count; $k++) {
        $o = $items[$i + $k]
        $o.PlayCode = $res[$k].Code
        $o.At = $stamp
        if ($res[$k].Code -eq 200 -and $res[$k].Body) {
            try { $p = $res[$k].Body | ConvertFrom-Json; if ($p.hls_url) { $o.Url = $p.hls_url } } catch { }
        }
    }
    $i += [Math]::Max(1, $res.Count)
    if (($i % 160) -lt $Concurrency) { "  signed {0}/{1}  {2:N0}s" -f $i, $items.Count, $sw.Elapsed.TotalSeconds }
}
$signed = @($items | Where-Object { $_.Url -ne "" }).Count
"phase2 done: signed={0} empty={1}  {2:N0}s" -f $signed, ($items.Count - $signed), $sw.Elapsed.TotalSeconds

# ---------- phase 3: wait for rotation ----------
$target = [datetime]::Today.Add([TimeSpan]::Parse($WaitUntil))
if ($target -lt (Get-Date)) { $target = $target.AddDays(1) }
$wait = [int]($target - (Get-Date)).TotalSeconds
if ($wait -gt 0) { "waiting {0}s until {1}" -f $wait, $WaitUntil; Start-Sleep -Seconds $wait }
"replay start = " + (Get-Date -Format "HH:mm:ss")

$rr = @(Batch-Get $h @("$base/free"))
$batchDay = ""; $stillListed = 0
if ($rr[0].Code -eq 200) {
    $mm = [regex]::Match($rr[0].Body, '<script type="application/json" id="ssr-data">([\s\S]*?)</script>')
    if ($mm.Success) {
        $js = $mm.Groups[1].Value | ConvertFrom-Json
        $batchDay = $js.day
        $idsAfter = @($js.dramas | ForEach-Object { $_.id })
        foreach ($d in $todo) { if ($idsAfter -contains $d.Id) { $stillListed++ } }
    }
}
"pool after: day={0}  dramas still listed={1}/{2}" -f $batchDay, $stillListed, $todo.Count

# ---------- phase 4: replay every signed url ----------
$i = 0
while ($i -lt $items.Count) {
    $end = [Math]::Min($i + $Concurrency, $items.Count) - 1
    $idx = @(); $urls = @()
    for ($k = $i; $k -le $end; $k++) { if ($items[$k].Url -ne "") { $idx += $k; $urls += $items[$k].Url } }
    if ($urls.Count -gt 0) {
        $res = @(Batch-Get $h $urls)
        for ($j = 0; $j -lt $idx.Count; $j++) {
            $items[$idx[$j]].ReplayCode = $res[$j].Code
            $items[$idx[$j]].ReplayLen = $res[$j].Body.Length
        }
    }
    $i += $Concurrency
}
"replay done = " + (Get-Date -Format "HH:mm:ss")

# fresh play on a sample
$fresh = [Math]::Min($FreshSample, $items.Count)
for ($k = 0; $k -lt $fresh; $k++) {
    $r2 = @(Batch-Get $h @("$base/api/play/$($items[$k].EpId)"))
    $mark = "OTHER"
    if ($r2[0].Code -eq 200) {
        try { $pp = $r2[0].Body | ConvertFrom-Json; if ($pp.hls_url) { $mark = "URL" } else { $mark = "EMPTY" } } catch { }
    }
    $items[$k].FreshAfter = $mark
}

# ---------- phase 5: report ----------
$sb = New-Object System.Text.StringBuilder
[void]$sb.AppendLine("# per-episode coverage test: ALL episodes of 28 dramas")
[void]$sb.AppendLine("# finished_at = " + (Get-Date -Format "yyyy-MM-ddTHH:mm:sszzz"))
[void]$sb.AppendLine("# pool_after_day = $batchDay   dramas_still_listed = $stillListed / $($todo.Count)")
[void]$sb.AppendLine("# columns: TITLE|SEQ|PLAY_CODE|URL_AT_EXTRACT|SIGN_TIME|REPLAY_CODE|REPLAY_LEN|FRESH_AFTER")
[void]$sb.AppendLine("")

$r200 = 0; $r403 = 0; $rother = 0; $rempty = 0
foreach ($o in $items) {
    $uae = "EMPTY"; if ($o.Url -ne "") { $uae = "YES" }
    if ($o.Url -eq "") { $rempty++ }
    elseif ($o.ReplayCode -eq 200) { $r200++ }
    elseif ($o.ReplayCode -eq 403 -or $o.ReplayCode -eq 401 -or $o.ReplayCode -eq 404) { $r403++ }
    else { $rother++ }
    [void]$sb.AppendLine(("{0}|{1}|{2}|{3}|{4}|{5}|{6}|{7}" -f $o.Title, $o.Seq, $o.PlayCode, $uae, $o.At, $o.ReplayCode, $o.ReplayLen, $o.FreshAfter))
}

$sb2 = New-Object System.Text.StringBuilder
[void]$sb2.AppendLine("")
[void]$sb2.AppendLine(("# total_episodes = {0}" -f $items.Count))
[void]$sb2.AppendLine(("# signed_at_extract = {0}   empty_at_extract = {1}" -f $signed, $rempty))
[void]$sb2.AppendLine(("# replay_200 = {0}   replay_401_403_404 = {1}   replay_other = {2}" -f $r200, $r403, $rother))
$fe = @($items | Where-Object { $_.FreshAfter -eq "EMPTY" }).Count
$fu = @($items | Where-Object { $_.FreshAfter -eq "URL" }).Count
[void]$sb2.AppendLine(("# fresh_play_sample: EMPTY = {0}  URL = {1}  of {2}" -f $fe, $fu, $fresh))
[void]$sb2.AppendLine(("# file contains no media urls by design" ))

$final = $sb.ToString() + $sb2.ToString()
[IO.File]::WriteAllText($OutFile, $final, (New-Object System.Text.UTF8Encoding($true)))

""
"=== SUMMARY ==="
"episodes total        : {0}" -f $items.Count
"signed at extract     : {0}  (empty {1})" -f $signed, $rempty
"replay 200            : {0}" -f $r200
"replay 401/403/404    : {0}" -f $r403
"replay other          : {0}" -f $rother
"fresh play EMPTY      : {0}  URL: {1}  (of {2})" -f $fe, $fu, $fresh
"pool after day        : {0}  still listed {1}/{2}" -f $batchDay, $stillListed, $todo.Count
"written: $OutFile"
