param(
    [string]$Playlist = "playlist.m3u8",
    [string]$OutDir   = "dl",
    [string]$Output   = "output.ts"
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path

function Resolve-Local([string]$p) {
    if ([IO.Path]::IsPathRooted($p)) { return $p }
    return (Join-Path $root $p)
}

# -Playlist may be a local file path or a direct m3u8 URL
if ($Playlist -match "^https?://") {
    $tmp = Join-Path $root "playlist.m3u8"
    & curl.exe -sS -f -o $tmp $Playlist
    if ($LASTEXITCODE -ne 0) { throw "playlist download failed: $Playlist" }
    $Playlist = $tmp
}
$Playlist = Resolve-Local $Playlist
$OutDir   = Resolve-Local $OutDir
$Output   = Resolve-Local $Output

if (-not (Test-Path $Playlist)) { throw "playlist not found: $Playlist" }
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

$lines = Get-Content -LiteralPath $Playlist

# If this is a master playlist, resolve the highest-bandwidth variant first
$variants = @()
for ($i = 0; $i -lt $lines.Count; $i++) {
    if ($lines[$i] -match "#EXT-X-STREAM-INF:(.+)") {
        $attrs = $Matches[1]
        $url = $null
        for ($j = $i + 1; $j -lt $lines.Count; $j++) {
            $t = $lines[$j].Trim()
            if ($t -eq "" -or $t.StartsWith("#")) { continue }
            $url = $t
            break
        }
        if ($url) {
            $bw = 0
            $mb = [regex]::Match($attrs, "BANDWIDTH=(\d+)")
            if ($mb.Success) { $bw = [int]$mb.Groups[1].Value }
            $variants += [pscustomobject]@{ Url = $url; Bandwidth = $bw }
        }
    }
}
if ($variants.Count -gt 0) {
    $best = $variants | Sort-Object Bandwidth -Descending | Select-Object -First 1
    Write-Host ("[master] {0} variant(s), selected BANDWIDTH={1}" -f $variants.Count, $best.Bandwidth)
    $vfile = Join-Path $OutDir "variant.m3u8"
    & curl.exe -sS -f -o $vfile $best.Url
    if ($LASTEXITCODE -ne 0) { throw "variant playlist download failed" }
    $lines = @(Get-Content -LiteralPath $vfile)
}

if (-not ($lines | Where-Object { $_ -like "*#EXT-X-ENDLIST*" })) {
    Write-Warning "no ENDLIST found, live stream may be truncated"
}

# ---- step 1: AES-128 key ----
$keyLine = $lines | Where-Object { $_ -like "*#EXT-X-KEY*" } | Select-Object -First 1
$keyBytes = $null
$iv = New-Object byte[] 16
if ($keyLine) {
    if ($keyLine -notmatch "METHOD=AES-128") { throw "unsupported cipher: $keyLine" }
    $keyUri = [regex]::Match($keyLine, "URI=`"([^`"]+)`"").Groups[1].Value
    $ivHex  = [regex]::Match($keyLine, "IV=0x([0-9A-Fa-f]+)").Groups[1].Value
    if ($ivHex) {
        $hex = $ivHex.PadLeft(32, "0")
        for ($i = 0; $i -lt 16; $i++) { $iv[$i] = [Convert]::ToByte($hex.Substring($i * 2, 2), 16) }
    } else {
        Write-Host "[key] no IV in playlist, using zero IV (sequence-number IV not implemented)"
    }
    $keyFile = Join-Path $OutDir "key.bin"
    if (-not (Test-Path $keyFile)) {
        & curl.exe -sS -f -o $keyFile $keyUri
        if ($LASTEXITCODE -ne 0) { throw "key download failed: $keyUri" }
    }
    $keyBytes = [IO.File]::ReadAllBytes($keyFile)
    if ($keyBytes.Length -ne 16) { throw "bad key length: $($keyBytes.Length)" }
    Write-Host "[key] $($keyBytes.Length) bytes, IV=$ivHex"
} else {
    Write-Host "[key] playlist is NOT encrypted"
}

# ---- step 2: download segments ----
$segs = @($lines | Where-Object { $_ -match "^https?://" })
Write-Host "[seg] total $($segs.Count) segments"

for ($i = 0; $i -lt $segs.Count; $i++) {
    $f = Join-Path $OutDir ("seg_{0:d4}.ts" -f $i)
    if ((Test-Path $f) -and ((Get-Item $f).Length -gt 0)) { continue }
    & curl.exe -sS -f -o $f $segs[$i]
    if ($LASTEXITCODE -ne 0) { throw "segment $i failed" }
    if ($i % 10 -eq 0) { Write-Host ("  {0}/{1}" -f $i, $segs.Count) }
}
Write-Host "  download done"

# ---- step 3: decrypt + concat ----
$aes = $null
if ($keyBytes) {
    $aes = [Security.Cryptography.Aes]::Create()
    $aes.Mode    = [Security.Cryptography.CipherMode]::CBC
    $aes.Padding = [Security.Cryptography.PaddingMode]::None
    $aes.Key     = $keyBytes
    $aes.IV      = $iv
}

# Each segment starts on a TS packet boundary but its tail may hold an
# incomplete trailing packet. Keep only whole 188-byte packets per segment
# and drop the remainder, otherwise every following segment shifts by a few
# bytes and the whole file desyncs.
$fs = [IO.File]::Create($Output)
$total = 0
try {
    for ($i = 0; $i -lt $segs.Count; $i++) {
        $f = Join-Path $OutDir ("seg_{0:d4}.ts" -f $i)
        $data = [IO.File]::ReadAllBytes($f)
        if ($aes) {
            if ($data.Length % 16 -ne 0) {
                $pad = 16 - ($data.Length % 16)
                $tmp = New-Object byte[] ($data.Length + $pad)
                [Array]::Copy($data, $tmp, $data.Length)
                $data = $tmp
            }
            $data = $aes.CreateDecryptor().TransformFinalBlock($data, 0, $data.Length)
        }

        $n = [int]([math]::Floor($data.Length / 188)) * 188
        if ($n -gt 0) { $fs.Write($data, 0, $n); $total += $n }
    }
}
finally { $fs.Close() }

# ---- step 4: sanity check ----
$chk = [IO.File]::ReadAllBytes($Output)
$ok = 0; $bad = 0
for ($p = 0; $p + 187 -lt $chk.Length; $p += 188) {
    if ($chk[$p] -eq 0x47) { $ok++ } else { $bad++ }
}
$mb = [math]::Round($total / 1MB, 2)
Write-Host ""
Write-Host "[done] $Output  ($mb MB)"
Write-Host "[check] TS sync byte 0x47 -> ok=$ok bad=$bad"
if ($bad -gt 0) { Write-Warning "decrypt may be wrong, check IV settings" }
