param(
    [Parameter(Mandatory=$true)][string]$ListFile,
    [Parameter(Mandatory=$true)][string]$OutDir,
    [int]$Concurrency = 6,
    [int]$StartSeq = 1,
    [int]$EndSeq = 999
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$hls = Join-Path $root "hls-fast.ps1"
if (-not (Test-Path $hls)) { throw "hls-fast.ps1 not found next to driver: $hls" }
if (-not (Test-Path $OutDir)) { New-Item -ItemType Directory -Force -Path $OutDir | Out-Null }

$txt = [IO.File]::ReadAllText($ListFile, [Text.Encoding]::UTF8)
$blocks = [regex]::Matches($txt, '第(\d{3})集[\s\S]*?(?=第\d{3}集|$)')

$jobs = @()
foreach ($m in $blocks) {
    $seq = [int]$m.Groups[1].Value
    $body = $m.Value
    $u = [regex]::Match($body, '(?m)^\s+(https://\S+)\s*$')
    if (-not $u.Success) { throw "seq=$seq no variant URL in list file" }
    $jobs += [pscustomobject]@{ Seq = $seq; Url = $u.Groups[1].Value }
}
$jobs = @($jobs | Where-Object { $_.Seq -ge $StartSeq -and $_.Seq -le $EndSeq } | Sort-Object Seq)
"=== {0} episodes queued  (concurrency={1})" -f $jobs.Count, $Concurrency

$done = 0; $skip = 0; $fail = @()
foreach ($j in $jobs) {
    $out = Join-Path $OutDir ("第{0:D3}集.ts" -f $j.Seq)
    if ((Test-Path $out) -and (Get-Item $out).Length -gt 0) {
        "  seq={0} exists, skip" -f $j.Seq
        $skip++
        continue
    }
    $t0 = [Diagnostics.Stopwatch]::StartNew()
    try {
        & powershell -NoProfile -ExecutionPolicy Bypass -File $hls -Playlist $j.Url -Output $out -Concurrency $Concurrency
        if ($LASTEXITCODE -ne 0) { throw "hls-fast exit $LASTEXITCODE" }
        $done++
    } catch {
        $t0.Stop()
        "  seq={0} FAILED: {1}" -f $j.Seq, $_.Exception.Message
        $fail += $j.Seq
    }
}

""
"=== summary: done={0} skip={1} fail={2} ({3})" -f $done, $skip, $fail.Count, (($fail | Sort-Object) -join ",")
Get-ChildItem -LiteralPath $OutDir -Filter "*.ts" | Sort-Object Name | ForEach-Object {
    "  {0,-14} {1,8:N2} MB" -f $_.Name, ($_.Length / 1MB)
}
