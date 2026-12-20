param(
    [int]$SpacingMs = 400,
    [int]$Total = 140,
    [string]$OutFile = "D:\短剧\_地址清单\_换批测试\ratelimit_probe.txt"
)

$ErrorActionPreference = "Continue"
$UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
$ep = ([IO.File]::ReadAllText("$env:TEMP\ep_now.txt")).Trim()
$base = "https://dramlyx.com/api/play/$ep"

function Get-Status([string]$url) {
    $wc = New-Object System.Net.WebClient
    $wc.Headers.Add("User-Agent", $UA)
    $wc.Headers.Add("Accept", "application/json")
    try {
        $null = $wc.DownloadString($url)
        return @{ Code = 200; RetryAfter = "" }
    } catch [System.Net.WebException] {
        $ex = $_.Exception
        if ($ex.Response -ne $null) {
            $code = [int]$ex.Response.StatusCode
            $ra = $ex.Response.Headers["Retry-After"]
            return @{ Code = $code; RetryAfter = [string]$ra }
        }
        return @{ Code = 0; RetryAfter = "ERR:" + $ex.Message.Substring(0, [Math]::Min(40, $ex.Message.Length)) }
    } finally {
        $wc.Dispose()
    }
}

$log = New-Object System.Text.StringBuilder
[void]$log.AppendLine("# rate-limit probe  spacing=${SpacingMs}ms  total=$Total")
[void]$log.AppendLine("# started = " + (Get-Date -Format "yyyy-MM-dd HH:mm:ss"))
[void]$log.AppendLine("#")

# ---------- 阶段1: 等待解封 ----------
[void]$log.AppendLine("## PHASE 1 wait for unblock")
Write-Host "phase1: waiting for unblock"
$t0 = Get-Date
$unblocked = $false
while (((Get-Date) - $t0).TotalSeconds -lt 1500) {
    $r = Get-Status $base
    $line = "  {0}  code={1}  retry_after={2}" -f (Get-Date -Format "HH:mm:ss"), $r.Code, $r.RetryAfter
    [void]$log.AppendLine($line)
    Write-Host $line
    if ($r.Code -eq 200) { $unblocked = $true; break }
    $wait = 60
    if ($r.RetryAfter -match '^\d+$' -and [int]$r.RetryAfter -lt 60) { $wait = [int]$r.RetryAfter + 3 }
    Start-Sleep -Seconds $wait
}
if (-not $unblocked) {
    [void]$log.AppendLine("## STILL BLOCKED after 1500s, abort")
    [IO.File]::WriteAllText($OutFile, $log.ToString(), (New-Object System.Text.UTF8Encoding($true)))
    Write-Host "STILL BLOCKED - aborted"
    exit 1
}
[void]$log.AppendLine("## unblocked at " + (Get-Date -Format "HH:mm:ss"))
Start-Sleep -Seconds 5

# ---------- 阶段2: 固定速率压测 ----------
[void]$log.AppendLine("")
[void]$log.AppendLine("## PHASE 2 paced burst  spacing=${SpacingMs}ms (~" + [math]::Round(1000 / $SpacingMs, 2) + " req/s)")
Write-Host "phase2: pacing $Total requests"

$sw = [Diagnostics.Stopwatch]::StartNew()
$results = New-Object System.Collections.ArrayList
for ($i = 1; $i -le $Total; $i++) {
    $target = ($i - 1) * $SpacingMs
    while ($sw.ElapsedMilliseconds -lt $target) { Start-Sleep -Milliseconds 5 }

    $r = Get-Status $base
    [void]$results.Add([pscustomobject]@{
        Idx   = $i
        Ms    = $sw.ElapsedMilliseconds
        Code  = $r.Code
        Retry = $r.RetryAfter
    })
    if ($r.Code -ne 200) {
        [void]$log.AppendLine("  FIRST_BAD idx=$i  t=$($sw.ElapsedMilliseconds)ms  code=$($r.Code)  retry_after=$($r.RetryAfter)")
        Write-Host "  FIRST_BAD idx=$i code=$($r.Code)"
        # 继续少量请求，确认是持续封锁还是偶发
        for ($k = 1; $k -le 3; $k++) {
            Start-Sleep -Milliseconds 300
            $r2 = Get-Status $base
            [void]$log.AppendLine("  CONFIRM idx=$($i+$k)  code=$($r2.Code)  retry_after=$($r2.RetryAfter)")
        }
        break
    }
}
$sw.Stop()

# ---------- 汇总 ----------
$ok = @($results | Where-Object { $_.Code -eq 200 })
$bad = @($results | Where-Object { $_.Code -ne 200 })
[void]$log.AppendLine("")
[void]$log.AppendLine("## SUMMARY")
[void]$log.AppendLine("  spacing_ms      = $SpacingMs  (target " + [math]::Round(1000 / $SpacingMs, 2) + " req/s)")
[void]$log.AppendLine("  issued          = $($results.Count)")
[void]$log.AppendLine("  200_count       = $($ok.Count)")
[void]$log.AppendLine("  non200_count    = $($bad.Count)")
if ($bad.Count -gt 0) {
    $f = $bad[0]
    [void]$log.AppendLine("  first_non200_at = #$($f.Idx)  t=$($f.Ms)ms  code=$($f.Code)  retry_after=$($f.Retry)")
    [void]$log.AppendLine("  wall_until_trip = " + [math]::Round($f.Ms / 1000, 1) + " s")
    [void]$log.AppendLine("  rate_at_trip    = " + [math]::Round($f.Idx / ($f.Ms / 1000), 2) + " req/s")
}
if ($ok.Count -gt 1) {
    $span = ($ok[-1].Ms - $ok[0].Ms) / 1000
    [void]$log.AppendLine("  ok_span_s       = " + [math]::Round($span, 1))
    [void]$log.AppendLine("  ok_rate         = " + [math]::Round($ok.Count / $span, 2) + " req/s")
}
[void]$log.AppendLine("# finished = " + (Get-Date -Format "yyyy-MM-dd HH:mm:ss"))

[IO.File]::WriteAllText($OutFile, $log.ToString(), (New-Object System.Text.UTF8Encoding($true)))
Write-Host ""
Write-Host "written: $OutFile"
Write-Host ("  200={0}  non200={1}" -f $ok.Count, $bad.Count)
if ($bad.Count -gt 0) { Write-Host ("  first_bad=#{0} at {1}ms code={2} retry={3}" -f $bad[0].Idx, $bad[0].Ms, $bad[0].Code, $bad[0].Retry) }
