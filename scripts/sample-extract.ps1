param(
    [int]$PerDrama = 3,
    [string]$OutFile = "D:\短剧\_地址清单\_换批测试\samples_before.txt"
)
$ErrorActionPreference = "Stop"
$UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
$base = "https://dramlyx.com"

function Get-J([string]$url) {
    $t = Join-Path $env:TEMP ("gj_" + [guid]::NewGuid().ToString("N") + ".json")
    & curl.exe -sS -f -m 25 -o $t $url -H "user-agent: $UA" -H "accept: application/json" 2>$null
    if ($LASTEXITCODE -ne 0) { return $null }
    $s = [IO.File]::ReadAllText($t, [Text.Encoding]::UTF8)
    Remove-Item $t -Force -ErrorAction SilentlyContinue
    return ($s | ConvertFrom-Json)
}

$listFile = Join-Path $env:TEMP "free_now_list.json"
$all = ([IO.File]::ReadAllText($listFile, [Text.Encoding]::UTF8)) | ConvertFrom-Json
$arch = @(Get-ChildItem "D:\短剧" -Directory | Where-Object { $_.Name -match '^\d{4}-\d{2}-\d{2} ' } | ForEach-Object { $_.Name -replace '^\d{4}-\d{2}-\d{2} ','' })
$todo = @($all | Where-Object { $arch -notcontains $_.Title })
"dramas to sample = {0}" -f $todo.Count

$outDir = Split-Path -Parent $OutFile
if (-not (Test-Path $outDir)) { New-Item -ItemType Directory -Force -Path $outDir | Out-Null }

$sb = New-Object System.Text.StringBuilder
[void]$sb.AppendLine("# replay-test samples, extracted before batch rotation")
[void]$sb.AppendLine("# extracted_at = " + (Get-Date -Format "yyyy-MM-ddTHH:mm:sszzz"))
[void]$sb.AppendLine("")

$nDrama = 0; $nEp = 0; $fail = 0
foreach ($d in ($todo | Sort-Object Eps)) {
    $nDrama++
    $eps = Get-J "$base/api/dramas/$($d.Id)/episodes"
    if (-not $eps) { Write-Host ("[{0}] episodes FAILED" -f $d.Title); $fail++; continue }
    $free = @($eps | Where-Object { $_.locked -eq $false } | Sort-Object seq)
    if ($free.Count -eq 0) { Write-Host ("[{0}] no unlocked episodes" -f $d.Title); $fail++; continue }

    $idx = @()
    if ($free.Count -eq 1) { $idx = @(0) }
    elseif ($free.Count -eq 2) { $idx = @(0, 1) }
    else { $idx = @(0, [int][math]::Floor(($free.Count - 1) / 2), ($free.Count - 1)) }
    $idx = $idx | Select-Object -Unique

    foreach ($k in $idx) {
        $ep = $free[$k]
        $p = Get-J "$base/api/play/$($ep.id)"
        if (-not $p -or -not $p.hls_url) {
            [void]$sb.AppendLine(("DRAMA|{0}|{1}|SEQ|{2}|EP|{3}|MASTER|EMPTY|ELIGIBLE|{4}" -f $d.Title, $d.Id, $ep.seq, $ep.id, $(if($p -and $p.free_pool){$p.free_pool.eligible}else{"?"})))
            continue
        }
        [void]$sb.AppendLine(("DRAMA|{0}|{1}|SEQ|{2}|EP|{3}|MASTER|{4}|ELIGIBLE|{5}|EXPIRES|{6}" -f `
            $d.Title, $d.Id, $ep.seq, $ep.id, $p.hls_url, $(if($p.free_pool){$p.free_pool.eligible}else{"?"}), $p.play_expires_at))
        $nEp++
    }
    Write-Host ("[{0}/{1}] {2}  eps={3} sampled={4}" -f $nDrama, $todo.Count, $d.Title, $free.Count, $idx.Count)
}

[void]$sb.AppendLine("")
[void]$sb.AppendLine(("# counts: dramas={0} samples={1} failed={2}" -f $nDrama, $nEp, $fail))
[IO.File]::WriteAllText($OutFile, $sb.ToString(), (New-Object System.Text.UTF8Encoding($true)))
"written: {0}  ({1:N1} KB)  samples={2}  failed={3}" -f $OutFile, ((Get-Item $OutFile).Length/1KB), $nEp, $fail
