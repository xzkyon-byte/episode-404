# ---- 共享登录凭据模块 ----
# auth.json 字段：token=当前令牌；email/password=可选，配置后令牌失效(401)时自动用账密重新登录换新令牌
$script:AuthFile = Join-Path $PSScriptRoot "auth.json"
$script:AuthToken = $null
$script:AuthEmail = $null
$script:AuthPassword = $null
$script:AuthCookie = $null

function Load-AuthJson {
    try {
        if (Test-Path -LiteralPath $script:AuthFile) {
            $a = ([IO.File]::ReadAllText($script:AuthFile, [Text.Encoding]::UTF8)) | ConvertFrom-Json
            $script:AuthToken = [string]$a.token
            $script:AuthEmail = [string]$a.email
            $script:AuthPassword = [string]$a.password
            $script:AuthCookie = [string]$a.cookie
        }
    } catch {
        $script:AuthToken = $null; $script:AuthEmail = $null; $script:AuthPassword = $null; $script:AuthCookie = $null
    }
}
Load-AuthJson

function Save-AuthField([string]$field, [string]$val) {
    # 更新 auth.json 单个字段（token/email/password），UTF-8 BOM 写回；文件不存在则创建
    try {
        if (Test-Path -LiteralPath $script:AuthFile) {
            $o = ([IO.File]::ReadAllText($script:AuthFile, [Text.Encoding]::UTF8)) | ConvertFrom-Json
        } else {
            $o = New-Object PSObject
            $o | Add-Member -NotePropertyName token -NotePropertyValue ""
        }
        $o | Add-Member -NotePropertyName $field -NotePropertyValue $val -Force
        [IO.File]::WriteAllText($script:AuthFile, ($o | ConvertTo-Json -Depth 5), (New-Object System.Text.UTF8Encoding($true)))
        return $true
    } catch { return $false }
}

function Save-AuthToken([string]$tok) {
    [void](Save-AuthField "token" $tok)
}

function Invoke-Relogin {
    # 用 auth.json 里的 email/password 重新登录（POST /api/auth/login）换取新令牌；
    # 成功则更新内存令牌并写回 auth.json，返回 $true
    if (-not $script:AuthEmail -or -not $script:AuthPassword) { return $false }
    try {
        $c = New-Object System.Net.WebClient
        $c.Headers.Add("User-Agent", $UA)
        $c.Headers.Add("Content-Type", "application/json")
        $body = @{ email = $script:AuthEmail; password = $script:AuthPassword } | ConvertTo-Json -Compress
        $resp = $c.UploadData("https://dramlyx.com/api/auth/login", "POST", [Text.Encoding]::UTF8.GetBytes($body))
        $c.Dispose()
        $o = [Text.Encoding]::UTF8.GetString($resp) | ConvertFrom-Json
        $tok = [string]$o.token
        if ($tok) {
            $script:AuthToken = $tok
            Save-AuthToken $tok
            return $true
        }
    } catch { }
    return $false
}

function Add-AuthHeader($c, [string]$u) {
    if ($script:AuthToken -and $u -match '^https://dramlyx\.com/api/') {
        try { $c.Headers.Add("Authorization", "Bearer " + $script:AuthToken) } catch { }
    }
    # 浏览器 Cookie：网关按「请求像不像浏览器」分流 —— 只有 API 令牌时下发模糊诱饵流，
    # 带上站点 Cookie 才有机会拿到加密清晰流（主要影响超出免费窗口的集）
    if ($script:AuthCookie -and $u -match '^https://(dramlyx\.com|media\.dramlyx\.com)/') {
        try { $c.Headers.Add("Cookie", $script:AuthCookie) } catch { }
    }
}
