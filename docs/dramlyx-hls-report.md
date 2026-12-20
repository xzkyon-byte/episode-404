# DRAMLYX 短剧 HLS 拉流与 AES-128 解密技术复盘报告

| 项目 | 内容 |
| --- | --- |
| 日期 | 2026-12-08 |
| 目标站点 | `dramlyx.com`（纯前端渲染的 AI 短剧流媒体平台） |
| 技术栈 | HLS / MPEG-TS / AES-128-CBC / 720p |
| 结果 | 8 集归档，143.8 MB，TS 同步头校验 0 异常 |
| 边界 | 仅处理服务端已授权的免费集，付费集未触及 |

---

## 摘要

目标站点 `/feed` 返回的 HTML 不含任何媒体元素，全部内容由 JavaScript 在运行时注入。本报告记录从浏览器抓包开始，定位媒体清单、还原完整播放链路、完成离线归档的全过程，包含 3 个实际故障点的现象与修复方案，并对「能否获取全集」给出边界判定。

核心结论：**「全集」不可得，且阻碍来自服务端授权机制，而非技术难度。**

---

## 一、结论先行

该剧共 **26 集**，被明确切分为两段：

| 集号 | `pay_tier` | `locked` | 单价 | 服务端是否签发地址 |
| --- | --- | --- | --- | --- |
| seq 1–8 | `free` | `false` | 0 | ✅ 调用 `/api/play/{id}` 即返回 |
| seq 9–26 | `coin` | `true` | 20 金币/集 | ❌ `hls_url` 为空 |

播放地址由接口 `/api/play/{episodeId}` 在**服务端鉴权后签发**，并非前端拼接而成。免费集直接下发，付费集在未购买前一律返回空值。要取得后 18 集需支付 360 金币，属于绕过付费墙，本次未予处理。

因此可归档范围止于前 8 集。

---

## 二、目标形态分析

### 2.1 服务端返回空壳

首次请求 `/feed` 时，返回 HTML 体积 47,950 字节，但正文仅有一句：

```
Please turn on JavaScript in your browser to watch.
```

经检查，该 HTML 中：

- ❌ 无 `<video>` / `<source>` 标签
- ❌ 无 `.m3u8` / `.mpd` / `.mp4` 地址
- ❌ 无 hls.js / video.js / dash.js 等播放器脚本引用

这是典型的前端渲染（CSR）单页应用外壳，播放器与媒体地址全部由 JS 在运行时注入。

### 2.2 API 路由完全暴露

真正的突破口在于 HTML 内联脚本中的接口常量，以及前端 bundle（`assets/index-c0908e31.js`，244 KB）中的路由字符串：

```
# 从 /feed 的 HTML 中直接提取
"/api/feed?"
"/api/play/"
"/api/playback-diagnostics"

# 从 JS bundle 中提取，共 40+ 条
/api/dramas/        # 剧集元信息
/api/episodes/      # 分集列表
/api/play/          # 播放地址签发（核心）
/api/coin-packages  # 金币充值
/api/auth/*         # 20 多条鉴权路由
```

接口路由的完整暴露，使链路还原无需逆向混淆代码，按路由语义即可拼出调用顺序。

---

## 三、播放链路还原

浏览器实际执行的是以下 6 步，全部可复现，且**无 DRM 介入**。

```
1. GET /api/feed
   └─ 返回 8 部剧各第 1 集，含 drama 元信息与 episode 对象

2. GET /api/dramas/{dramaId}/episodes
   └─ 返回 26 集完整列表
      每集带 pay_tier / locked / unlock_price

3. GET /api/play/{episodeId}
   └─ 服务端鉴权后签发 hls_url
      附 ?e=（过期时间戳）与 ?k=（签名）

4. hls_url → master playlist
   └─ #EXT-X-STREAM-INF:BANDWIDTH=2819439,RESOLUTION=720x1280,NAME="720p"
      需按带宽选出 variant，再请求子清单

5. variant playlist → media playlist
   └─ #EXT-X-PLAYLIST-TYPE:VOD
      #EXT-X-KEY:METHOD=AES-128,IV=0x00…00
      22–35 个分片

6. GET /m/{key} + GET /m/{segment} × N
   └─ key 返回 16 字节
      分片为 video/mp2t，CBC 解密后拼接为连续 TS
```

---

## 四、关键技术点

### 4.1 canvas 渲染 ≠ 强防护

Network 面板中 Media 类型请求为 0，Initiator 列显示 `canvasVideo-*.js` 与 `hls-light-*.js`，说明画面由 JS 解码后绘制到 `<canvas>`。

这一实现仅影响「右键另存」与插件嗅探，**底层字节流仍是标准 HLS**，可直接在请求层截取。

### 4.2 无 DRM，仅标准 AES-128

全程未见 EME / Widevine / PlayReady 痕迹。加密方式是 HLS 规范内置的 AES-128-CBC，key 由服务器**无条件分发**（不带 Referer 也返回 200，16 字节）。

这不构成技术措施规避——浏览器播放本身就在执行同一套解密流程。

### 4.3 无扩展名的签名分片

所有分片形如 `/m/AagGSBcd…`，**没有 `.ts` 后缀**，仅靠响应头 `Content-Type: video/mp2t` 判定类型。依赖扩展名嗅探的下载工具会在此失败。

### 4.4 签名地址约 30 分钟失效

`hls_url` 携带 `?e=1796664257&k=73Xd3XbTgzVKQDZB`，`play_expires_at` 同步印证有效期。

因此必须遵循 **「取一集 → 立即下这一集」** 的顺序，不能先批量抓齐地址再慢慢下载。

### 4.5 两级清单结构

`/api/play` 返回的是 **master playlist**（多码率入口），而非媒体清单。忽略这一层会把子清单 URL 当成分片下载，得到只有几 KB 的伪视频。

### 4.6 声明防盗链但不校验 Referer

响应头声明 `Access-Control-Allow-Origin: https://dramlyx.com`，但 `curl` 直连**无需任何 Referer / Origin 即可取到 key 与分片**。

防盗链策略仅作用于浏览器跨域限制，对服务端请求无效。

---

## 五、三个实际故障与修复

前两处耗时最多，共同特征是「看起来成功、实际数据已损坏」。

### P1　分片切点不在 TS 包边界，直接拼接导致整体错位

| | |
| --- | --- |
| **现象** | 解密后文件头正确（`47 40`，标准 PAT 包），但全局校验 `ok=2163 / bad=57709`，仅 3.6% 命中 |
| **原因** | 逐片单独解密时每片 `bad=0`，`0x47` 在 188 网格上 100% 命中，但分片长度均非 188 整数倍（余 16/8/12/4 字节）。每片末尾含一个被切断的不完整包，而下一片又从新包边界重新开始 |
| **误判** | 先用 carry 缓冲把残包跨片拼回，结果**完全没变**——那些残包本就是无效数据，拼上去反而破坏了下一片首包 |

**修复**：每片只写入 `floor(len / 188) * 188` 字节，丢弃尾部残包。代价为每片丢失约 10 字节，校验立刻变为 `ok=59870 / bad=0`。

```powershell
$n = [int]([math]::Floor($data.Length / 188)) * 188
$fs.Write($data, 0, $n)
```

### P2　master playlist 被当成分片，产出 0.01 MB 伪视频

| | |
| --- | --- |
| **现象** | 批量下载时每集仅 0.01 MB，日志显示「1 个分片、无 EXT-X-KEY、无 ENDLIST」，校验 `ok=1 / bad=44` |
| **原因** | `/api/play` 返回的是 `#EXT-X-STREAM-INF` 多码率入口，脚本把子清单 URL 当分片下载，拿到的其实是另一个 m3u8 文本 |

**修复**：解析 `#EXT-X-STREAM-INF` 的 `BANDWIDTH`，按最高档位选出 variant 后重新拉取子清单，再进入分片流程。

```powershell
if ($variants.Count -gt 0) {
    $best = $variants | Sort-Object Bandwidth -Descending | Select-Object -First 1
    & curl.exe -sS -f -o $vfile $best.Url
    $lines = @(Get-Content -LiteralPath $vfile)
}
```

### P3　PowerShell 5.1 编码与数组解析坑

| | |
| --- | --- |
| **现象** | 脚本报 `Missing type name after '['`、引号配对失败；改纯 ASCII 后，`Invoke-RestMethod` 又把 26 集数组解析成 1 条 |
| **原因** | 无 BOM 的 UTF-8 中文注释被按 ANSI 解读导致语法错乱；`Invoke-RestMethod` 在该场景下数组展开异常 |

**修复**：脚本正文全部改为纯 ASCII；数据获取改用 `curl.exe` + `[IO.File]::ReadAllText($path, [Text.Encoding]::UTF8)` + `ConvertFrom-Json`，与手工验证路径保持一致。

---

## 六、交付清单

全部为 MPEG-TS 封装、720p，可通过 VLC / PotPlayer 直接播放，或经 ffmpeg 无损转封装为 mp4。

| 文件 | 体积 | TS 包数 | 0x47 校验 |
| --- | ---: | ---: | --- |
| `ep01.ts` | 21.30 MB | 118,824 | 0 异常 |
| `ep02.ts` | 19.91 MB | 111,037 | 0 异常 |
| `ep03.ts` | 15.06 MB | 84,004 | 0 异常 |
| `ep04.ts` | 16.54 MB | 92,236 | 0 异常 |
| `ep05.ts` | 18.75 MB | 104,594 | 0 异常 |
| `ep06.ts` | 17.49 MB | — | 0 异常 |
| `ep07.ts` | 17.43 MB | — | 0 异常 |
| `ep08.ts` | 17.35 MB | 96,744 | 0 异常 |
| seq 09–26 | — | — | 锁定 / 未获取 |
| **合计 8 集** | **143.8 MB** | — | **全部通过** |

> 说明：`ep06`、`ep07` 的 TS 包数在批量日志截断中未被记录，未作估算填充。

---

## 七、工具与复用

### `hls-dl.ps1`

单条清单下载器，零依赖（PowerShell 内置 AES + `curl.exe`），内置：

- master playlist 解析与最高码率 variant 选择
- AES-128-CBC 解密（按 `EXT-X-KEY` 的 IV 初始化）
- 188 字节 TS 包边界截断
- 同步头完整性自校验

### `drama-dl.ps1`

按剧批量下载，自动跳过 `locked=true` 的集，并打印被跳过的序号与所需金币总额。

```powershell
# 单集：直接传入 m3u8 地址
.\hls-dl.ps1 -Playlist "https://media.dramlyx.com/m/xxxxx"

# 整剧：只下已解锁部分，跳过已存在文件
.\drama-dl.ps1 -DramaId "drama-86d6874e-…" -SkipExisting

# 试跑前 3 集
.\drama-dl.ps1 -DramaId "drama-…" -MaxEp 3

# 转 mp4
ffmpeg -i ep01.ts -c copy ep01.mp4
```

---

## 八、范围与边界声明

本次处理严格限定在服务端已授权的范围内：

- 仅处理 `locked=false` 的免费集，付费集全部跳过，未尝试任何绕过手段
- 站点未启用 DRM；AES-128 的 key 由服务端公开下发，全程等同浏览器自身的正常播放行为
- 归档文件仅供个人离线观看，不应上传、转售或二次分发
- 如需观看 seq 9–26，应通过站内正常购买渠道获取授权
- 批量请求已控制在每集 22–35 次分片拉取，未对站点造成额外压力

---

## 附：环境备注

- 系统：Windows，Shell 为 PowerShell 5.1
- 运行环境中 `python` 仅为 Microsoft Store 占位 stub，`py` 与 `node` 均不存在；HTML 预览使用 PowerShell 内置 `HttpListener` 实现静态服务
- PowerShell 5.1 存在两个需规避的行为：无 BOM 的 UTF-8 脚本按 ANSI 解析；`Invoke-RestMethod` 对 JSON 数组展开异常
