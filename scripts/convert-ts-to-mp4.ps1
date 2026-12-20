param(
    [Parameter(Mandatory=$true)][string]$Path,
    [switch]$DeleteTs,
    [switch]$Recurse,
    [switch]$DryRun
)

#  convert-ts-to-mp4.ps1  —  把已有归档里的 .ts 批量转封装成 .mp4
#  * 只换封装（-c copy），不重编码，时长/画质不变
#  * 默认**不删** .ts（加 -DeleteTs 才删，且只在 mp4 校验通过后删）
#  * 已经存在同名 .mp4 的跳过（除非加 -Force，本脚本不实现 Force，避免误覆盖）
#  * 若文件夹里有 简介.txt / 封面.jpg 不受影响；不会碰其它文件

$ErrorActionPreference = "Stop"

$candidates = @(
    (Join-Path $PSScriptRoot "ts2mp4.ps1"),
    (Join-Path $PSScriptRoot "..\web\ts2mp4.ps1"),
    (Join-Path (Split-Path $PSScriptRoot -Parent) "web\ts2mp4.ps1")
)
$converter = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $converter) { throw ("ts2mp4.ps1 not found, looked in: " + ($candidates -join " | ")) }
$converter = [IO.Path]::GetFullPath($converter)

$root = [IO.Path]::GetFullPath($Path)
if (-not (Test-Path -LiteralPath $root)) { throw "path not found: $root" }

$files = if ($Recurse) {
    Get-ChildItem -LiteralPath $root -Recurse -File -Filter "*.ts"
} else {
    Get-ChildItem -LiteralPath $root -File -Filter "*.ts"
}
if (-not $files) { Write-Output "no .ts found"; exit 0 }

$ok = 0; $skip = 0; $fail = 0
foreach ($f in $files) {
    $mp4 = [IO.Path]::ChangeExtension($f.FullName, ".mp4")
    if (Test-Path -LiteralPath $mp4) {
        Write-Output ("skip (mp4 exists): " + $f.Name)
        $skip++
        continue
    }
    if ($DryRun) {
        Write-Output ("would convert: " + $f.FullName)
        continue
    }
    Write-Output ("convert: " + $f.Name + " ...")
    $r = & powershell -NoProfile -ExecutionPolicy Bypass -File $converter -In $f.FullName -Out $mp4 2>&1
    if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $mp4)) {
        $ok++
        Write-Output ("  -> ok {0:N2} MB" -f ((Get-Item -LiteralPath $mp4).Length / 1MB))
        if ($DeleteTs) {
            Remove-Item -LiteralPath $f.FullName -Force -Confirm:$false
            Write-Output "  -> ts removed"
        }
    } else {
        $fail++
        Write-Output ("  -> FAILED: " + (($r | Select-Object -Last 1) -join " "))
        if (Test-Path -LiteralPath $mp4) { Remove-Item -LiteralPath $mp4 -Force -Confirm:$false -ErrorAction SilentlyContinue }
    }
}

Write-Output ""
Write-Output ("done: ok={0}  skip={1}  fail={2}  ts kept={3}" -f $ok, $skip, $fail, (-not $DeleteTs))
