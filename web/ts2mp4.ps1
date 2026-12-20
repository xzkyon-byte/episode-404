param(
    [Parameter(Mandatory=$true)][string]$In,
    [Parameter(Mandatory=$true)][string]$Out,
    [string]$Ffmpeg = ""
)

#  ts2mp4.ps1  —  把 TS（H.264 + AAC-ADTS）无损转封装成 MP4
#  * 只做 remux（-c copy），不重编码，速度接近文件拷贝
#  * 找不到 ffmpeg 时返回退出码 2，调用方自行回退到 .ts
#  * ffmpeg 位置查找顺序：-Ffmpeg 参数 → 项目 tools\ffmpeg\bin → PATH

$ErrorActionPreference = "Stop"

function Find-Ffmpeg([string]$explicit) {
    if (-not [string]::IsNullOrWhiteSpace($explicit) -and (Test-Path -LiteralPath $explicit)) { return $explicit }
    $cands = @(
        (Join-Path $PSScriptRoot "..\tools\ffmpeg\bin\ffmpeg.exe"),
        (Join-Path $PSScriptRoot "tools\ffmpeg\bin\ffmpeg.exe"),
        (Join-Path $PSScriptRoot "ffmpeg.exe")
    )
    foreach ($c in $cands) {
        try {
            $full = [IO.Path]::GetFullPath($c)
            if (Test-Path -LiteralPath $full) { return $full }
        } catch { }
    }
    $g = Get-Command ffmpeg.exe -ErrorAction SilentlyContinue
    if ($g) { return $g.Source }
    return $null
}

$ff = Find-Ffmpeg $Ffmpeg
if (-not $ff) {
    Write-Host "ffmpeg not found (expected ..\tools\ffmpeg\bin\ffmpeg.exe)"
    exit 2
}
if (-not (Test-Path -LiteralPath $In)) {
    Write-Host ("input not found: " + $In)
    exit 1
}

$outDir = [IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($Out))
if ($outDir -and -not (Test-Path -LiteralPath $outDir)) { New-Item -ItemType Directory -Force -Path $outDir | Out-Null }
if (Test-Path -LiteralPath $Out) { Remove-Item -LiteralPath $Out -Force -Confirm:$false }

# -bsf:a aac_adtstoasc 把 ADTS 头改成 MP4 的 ASC；-movflags +faststart 让 moov 前置（网页/播放器首帧更快）
$ffArgs = @(
    "-y", "-hide_banner", "-loglevel", "error",
    "-i", $In,
    "-c", "copy",
    "-bsf:a", "aac_adtstoasc",
    "-movflags", "+faststart",
    "-f", "mp4", $Out
)

# 注意：不用 Start-Process —— 本机环境同时存在 HTTPS_PROXY / https_proxy 两个键，
# Start-Process 复制环境字典时会抛 "已添加项" 而失败；调用运算符（&）不受影响。
$logLines = @()
try {
    $logLines = & $ff @ffArgs 2>&1
    $code = $LASTEXITCODE
} catch {
    Write-Host ("ffmpeg invoke failed: " + $_.Exception.Message)
    exit 3
}
$errText = (($logLines | ForEach-Object { [string]$_ }) -join "`r`n")

if ($code -ne 0 -or -not (Test-Path -LiteralPath $Out) -or (Get-Item -LiteralPath $Out).Length -lt 1024) {
    if ($errText.Trim()) { Write-Host ($errText.Trim()) }
    if (Test-Path -LiteralPath $Out) { Remove-Item -LiteralPath $Out -Force -Confirm:$false -ErrorAction SilentlyContinue }
    Write-Host ("remux failed (exit=" + $code + ")")
    exit 1
}
Write-Host ("mp4 ok  {0:N2} MB" -f ((Get-Item -LiteralPath $Out).Length / 1MB))
exit 0
