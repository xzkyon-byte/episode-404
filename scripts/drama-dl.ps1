param(
    [Parameter(Mandatory=$true)][string]$DramaId,
    [string]$UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    [int]$MaxEp = 0,
    [switch]$SkipExisting
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root
$base = "https://dramlyx.com"

function Get-Json([string]$Url) {
    $tmp = Join-Path $env:TEMP ("dramlyx_" + [guid]::NewGuid().ToString("N") + ".json")
    & curl.exe -sS -f -o $tmp $Url -H "user-agent: $UA" -H "accept: application/json"
    if ($LASTEXITCODE -ne 0) { throw "request failed: $Url" }
    $txt = [IO.File]::ReadAllText($tmp, [Text.Encoding]::UTF8)
    Remove-Item $tmp -Force -ErrorAction SilentlyContinue
    return ($txt | ConvertFrom-Json)
}

Write-Host "[list] $DramaId"
$list = @(Get-Json "$base/api/dramas/$DramaId/episodes")

$free = @($list | Where-Object { -not $_.locked })
$paid = @($list | Where-Object { $_.locked })

Write-Host ("[list] total={0}  downloadable={1}  locked={2}" -f $list.Count, $free.Count, $paid.Count)
if ($paid.Count -gt 0) {
    $cost = 0
    foreach ($x in $paid) { $cost += [int]$x.unlock_price }
    Write-Host ("[skip] {0} paid episodes are NOT downloaded (unlock cost {1} coins total)" -f $paid.Count, $cost)
    Write-Host ("[skip] paid seq: " + (($paid | Sort-Object seq | ForEach-Object { $_.seq }) -join ","))
}

$targets = $free
if ($MaxEp -gt 0) { $targets = @($free | Select-Object -First $MaxEp) }

foreach ($ep in $targets) {
    $name    = "ep{0:d2}" -f $ep.seq
    $outFile = Join-Path $root "$name.ts"
    if ($SkipExisting -and (Test-Path $outFile) -and (Get-Item $outFile).Length -gt 0) {
        Write-Host "[skip] $name already exists"
        continue
    }
    Write-Host ("[play] seq={0} dur={1}s" -f $ep.seq, $ep.duration_sec)
    try {
        $p = Get-Json "$base/api/play/$($ep.id)"
    } catch {
        Write-Warning ("seq={0} play request failed" -f $ep.seq)
        continue
    }
    if (-not $p.hls_url) {
        Write-Warning ("seq={0} server returned no hls_url, skipped" -f $ep.seq)
        continue
    }
    & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root "hls-dl.ps1") `
        -Playlist $p.hls_url -OutDir ("dl_$name") -Output "$name.ts"
}

Write-Host ""
Write-Host "=== summary ==="
Get-ChildItem "$root\ep*.ts" -ErrorAction SilentlyContinue | Sort-Object Name | ForEach-Object {
    "  {0,-8} {1,7} MB" -f $_.Name, [math]::Round($_.Length / 1MB, 2)
}
