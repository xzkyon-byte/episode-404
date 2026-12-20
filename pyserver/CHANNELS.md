# 渠道化架构（多来源）

同一个「短剧下载器」，现在可以挂多个**来源**。页面上每个来源是一个渠道：
侧栏切换渠道 → 目录 / 免费池 / 封面 / 取址 / 下载全部跟着换渠道；
档案（资源库）则是**跨渠道总览**，同名剧跨渠道合在一张卡片里。

当前注册了三个渠道：

| id | 名称 | 定位 | 免费池 | 加密 |
|---|---|---|---|---|
| `dramlyx` | Dramlyx | 主站，需令牌 | 有（`/api/free-pool`，60 分钟换批） | AES-128；**无 KEY 的明文流是诱饵，必须拒下** |
| `narto` | Narto | ReelShort 官方 CDN 镜像 | 无（按目录首屏取） | 明文，`static.vyntagetv.com/*.ts` |
| `yourchannel` | YourChannel | H5 短剧站，匿名可读 | 无（每部剧前 N 集免费） | 明文，`yc-static.ycbdabroad.com/*.ts`，无水印 |

## 一、为什么要「语义开关」而不只是接口

两个渠道最致命的差异不是接口长得不一样，而是**同一种流在两个站点含义相反**：

- dramlyx：m3u8 里没有 `#EXT-X-KEY` → 这是**模糊诱饵流**（拿来试探爬虫的），下载下来是糊的；
- narto：m3u8 里没有 `#EXT-X-KEY` → 这就是**正片**（ReelShort 原始 CDN，本来不加密）。

所以 `Channel.unkeyed_is_decoy` 是渠道私有属性，不是全局规则。写成全局规则必然写错一边。

其它同类差异都收敛到基类字段：

```python
class Channel:
    id = ""                      # 渠道 id，出现在所有 ?ch= 里
    name = ""                    # 显示名
    color = "#00e5ff"            # 角标/tab 的颜色
    caps = {"free": True, "all": True, "resolve": True, "download": True}
    unkeyed_is_decoy = True      # 见上
    media_hosts = ()             # 媒体代理只转发这些域名（防变成 SSRF 开放代理）
    has_auth = False             # 是否需要用户令牌
```

## 二、哪些页面跟渠道走，哪些是「复合」页

三个页面里只有**终端**是按渠道取数的：

| 页面 | 数据来源 | 切换渠道时 |
|---|---|---|
| 终端 `home` | `/api/free` + `/api/all`（带 `ch=`） | 重新拉当前渠道的免费池与目录 |
| 扫描 `parse` | `/api/resolve`、`/api/download`（**不带 `ch=`**） | 什么都不做，提示「终端页生效」 |
| 档案 `lib` | `/api/library`（**不吃 `ch=`**） | 什么都不做，列表不重绘 |

扫描页是「复合」的：粘哪家的链接，就让哪家接。服务端用 `channels.detect(url)`
按注册顺序让各渠道 `parse_key` 认领，认不出才用 `?ch=` 兜底 —— 所以在 Narto 渠道下
粘一条 dramlyx 链接也能正确解析成 dramlyx 的 60 集，反之亦然。

前端对应的是 `withCh()` 里的白名单 `NO_CH`：`/api/channels`、`/api/resolve`、`/api/download`
不加 `ch=`（前端的 `api()` 会给其它所有 `/api/` 请求自动补）。

在非终端页切渠道时只置一个 `homeDirty` 标记，回到终端页才真正按新渠道重载，
避免白跑请求、也避免把已经铺好的档案列表重画一遍（会跳滚动位置、白闪）。

## 三、统一数据结构

```
列表项  {id, slug, title, cover, epCount, freeCount, payMode, vip, heat, createdAt(ms), url}
免费池  {items:[…], rotate, next_at}
详情    {id, slug, title, cover, synopsis, tags[], categories[], epCount, payMode, url}
集列表  [{seq, id, dur, locked}]
取址    {hls, kind: "clear"|"decoy", dur}      # 或抛 DecoyStream/TokenExpired
```

**`url` 是前端「点卡片 / 提取地址」唯一的链接来源**，必须按条目所属渠道拼：

- 渠道子类给条目带 `url`（各自最准），`Channel.detail_url` 是模板兜底（`{slug}` 占位），
  `Channel.drama_url(slug)` 用它拼。老快照没有 `url` 字段，`/api/all`、`/api/free`
  就用 `ch.drama_url(slug)` 补上 —— 所以**加新渠道时两个都填**；
- 前端 `dramaUrl(it)` 只读 `it.url`，兜底才按渠道猜；
  **绝对不能在卡片/提取逻辑里写死 `https://dramlyx.com/drama/`**，否则在 narto
  渠道点「提取地址」会拿主站链接去解析（2026-12-09 的真 bug，症状就是解析页
  框里永远显示 dramlyx 链接、还报解析失败）。

dramlyx 的原始字段（`title_i18n` / `cover_path` / `ep_count` / ISO 时间串）在
`DramlyxChannel._uni()` 里一次性转成上面的形状，`server.py` 只管读统一字段。

## 四、跨渠道同名剧怎么合

`library_group.build_groups()`：

1. 剧名归一化 `norm_title()`：小写、去掉标点/空白/全角符号 → `fatalobsession`；
2. 归一化后相同的条目归一组；**同一渠道内**重复提取只留 `capturedAt` 最新的那条；
3. 组上带 `channels[]`（按注册顺序排），`channelCount` 就是「N 渠道」角标；
4. 组封面/目录/链接取组内第一条有值的。

前端表现：

- 档案封面右上角显示 `N 渠道` + N 个渠道色点；
- 点开详情，上方一条渠道 tab（`Dramlyx 60集` / `Narto 80集`），切换即换集列表，
  下载按钮跟着当前 tab 的渠道走。

### 同名 ≠ 同一部：`app/dedupe.py` 的二次校验

镜像站会把**不同的剧**用同一个名字上架。实测 `Fatal Obsession`：dramlyx 是 60 集，
讲 Isabella 与 Nicholas 因复仇而崩塌的婚姻；narto 是 80 集，讲 Alexis 为救哥哥被下药、
怀了 Damon 的孩子 —— 人物完全不同，只按剧名合组就是「假合并」，下载还会串片。

`dedupe.same_show(a, b)` 不发网络请求，只用 library.json 里已有的字段：

| 信号 | 规则 |
|---|---|
| 简介词集 Jaccard | ≥ `SAME_TEXT`(0.30) → 同一部 |
| 模糊区 0.15~0.30 | 再看集数比，≥ `SAME_EP`(0.85) 才判同一部 |
| 简介互不重合 < 0.15 | 直接判不同 |
| 一边是另一边的子串 | 截断版简介 → 同一部（返回 0.9~1.0） |
| 没有可比简介 | 集数比 ≥ `EP_ONLY`(0.60) 判同一部，否则判不同 |

实测区分度：不同剧 0.05~0.11，同剧改写版 0.36+，截断版 1.0。

拆开后：

- 同一剧名下会有多组，`key` 加 `#2` 后缀保证唯一，`sameNameCount` 告诉前端「同名共 N 部」；
- 每组 `splitReason` 记录没合并的原因（如「简介几乎不重合 0.11 · 集数 80/60」）；
- 档案卡片封面底部中间显示「同名·不同剧」小标，悬停看原因；
- `/api/lib-item` 找组**不能再用 `key == norm_title`**（只会命中第一组，siblings 串到别的剧），
  改成「组里是否含这条 item 的 id + 渠道」。

阈值都放在 `dedupe.py` 顶部，误拆/误合时只调那里。

### 归档目录按渠道分开（`store.folder_name` / `resolve_local_dir`）

Windows 文件名不分大小写，两个渠道的同名剧写进同一个「日期 剧名」会互相覆盖：
`force=0` 时后来的集被静默跳过，目录里留下的还是另一家的版本（集号还可能对不上）。
所以**非默认渠道**的目录带后缀：

```
D:\短剧\2026-12-09 fatal obsession          ← dramlyx（默认渠道，不加后缀，老目录原样）
D:\短剧\2026-12-09 fatal obsession [narto]  ← narto
```

- `dir_channel(ch)`：默认渠道（`channels.DEFAULT`）→ `""`，其余 → `ch`；
- `parse_dir_name()` 反解 `(剧名, 渠道)`，`resolve_local_dir(title, ch)` 必须**剧名与渠道同时匹配**
  （只按 `endswith(剧名)` 会让默认渠道认领到别的渠道那份，表现为「明明下过却显示未下载」）；
- 档案归并仍按剧名走，两个目录各记各的 `localCount`，组上「N 渠道」角标照旧；
- 前端所有 `folder` 预览/下载都带渠道，不要自己拼目录名。

## 五、加一个新渠道要改哪里

1. 写 `app/channels/<new>.py`，继承 `Channel`，实现：
   `parse_key(url)` / `resolve(key)` / `episodes(drama_id)` / `play(episode_id)` /
   `list_dramas(sort, offset, limit, q)`（`list_free()` 只在有免费池时写），
   再声明 `id/name/color/caps/media_hosts/unkeyed_is_decoy`，以及 **`detail_url`**
   （如 `"https://站点/drama/{slug}"`，用来给条目补链接，见「三、统一数据结构」）。
   抓取统一走 `self.get_bytes(url)` / `self.get_text(url)`（会带上本渠道的 UA/Cookie/Referer）。
2. 在 `app/channels/__init__.py` 里 `register(NewChannel())` —— 只此一处。
3. 前端不用改：侧栏、档案角标、详情 tab 都是按 `/api/channels` 返回的清单渲染的。

## 六、老数据兼容

老的 `library.json` 条目没有 `channel` 字段。`store.item_channel(x)` 缺省返回 `dramlyx`，
`store.migrate_channels()` 在 `serve()` 启动时幂等补写一次，所以历史 33 条直接可用。

## 六.5、YourChannel 渠道要点

- API 基址 `https://api.yourwebnovel.com/yourchannel`，**匿名可读**，只需 `platform: H5` +
  `Request-Time` + `content-type: application/json`，`Authorization` 留空也放行。
  （基址是从首页注入脚本 `startInitialEpisodeRequest` 抠出来的。）
- 详情 `/app/playlet/v4/{id}`（含首集），全集 `/app/playlet/v3/{id}?pageNo=1&pageSize=100`（一页装下）。
- **免费/付费由服务端明确标记**：剧级 `beginFeeNo` 是分界线，每集 `unlocked`+`price`。
  `episodes()` 如实上报 `locked = not unlocked`，下载器只取已授权集，锁定集跳过。
  实测《Fading Into Your Regret》beginFeeNo=7 → 前 6 集可下、后 4 集锁定。
- **明文无 KEY 是正片**（`unkeyed_is_decoy=False`），抽 5 帧确认**无水印**——
  去水印规则不适用本渠道（那是 Narto/ReelShort 专属）。
- 取址返回 m3u8Url 给下载引擎（MP4 直链虽然也能下，但引擎只吃 m3u8）。
- **全量目录 `/app/playlet/pagePlaylet?pageNo=N&pageSize=M`**（`total=5694`，与 sitemap
  的 5694 个 id 完全对上；pageSize 上限 200，记录自带 title/coverImage/episodeCount/
  views/createTime/tags_dictText/beginFeeNo，不用再逐部补详情）。
  ⚠️ `/app/home/position/data?positionCode=ShortDrama` 是**首页 5 个运营位**
  （Recommend Creator / POP / NEW / Most Popular / Premium Content），去重只有 **34 部**——
  早期版本拿它当目录，所以「抓全量」永远 34 部。别改回去。
- **该接口不吃 `keyword` / `tagId` / `orderBy` / `column` 任何排序或搜索参数**
  （逐个试过，返回完全一样），而且分页顺序既不是 createTime 也不是 views
  （全库最新那条不在第 1 页）。所以 `latest` / `hot` / 搜索都必须整库拉下来本地排：
  `_all_items()` 6 路并发拉 29 页（~11 秒，15 分钟缓存），抓全量翻页走它的内存切片，
  29 页 12 秒结束。`all`（站点原始顺序）才走单页直取。
- 媒体域名白名单：`yc-static.ycbdabroad.com`（流）、`images.yourwebnovel.com`（封面）、
  `video.yourwebnovel.com`（分集快照）。
- 集 id 格式 `<drama_id>|<seq>`，`play()` 靠 v3 结果缓存（5 分钟）按 seq 反查地址。

## 七、踩过的坑（改之前先看）

- **HTTP/1.1 keep-alive 复用 Handler 实例**：`_params` / `_ch` 是实例级缓存，
  必须在每条请求开头清掉（`Handler._reset_req_state()`）。不清的话第 2 条请求会拿到
  第 1 条的参数 —— 表现为封面错乱、详情报「资源库里没有这部剧」，而且**只在浏览器里复现，
  curl 永远正常**（curl 每条请求一个新连接）。
- **`/api/library` 不能被 `?ch=` 收窄**：档案是跨渠道总览，前端会给所有 `/api/` 请求自动加 `ch`，
  一收窄「2 渠道」角标就消失了。要看单渠道用 `?only=`。
- **narto 的 `episodeItemsRaw` 必须按 `number == seq` 匹配**：EP1 的 `play_url` 永远排在第一位，
  取「页面第一条」会把每一集都提成 EP1（症状：所有集下载下来大小一模一样）。
- **narto 的简介不能读 `og:description`**：它被截断到 ~160 字还接了站点口号。
  改读 SEO 段的 `<strong>Synopsis …</strong>`，并切掉 `Narto Drama - Watch Short Dramas…` 尾巴。
- **narto 的 `og:title` 带 HTML 实体**：剧名本身带引号时，页面里是
  `content="&quot;CONTRACT MAID: Ex-Fiance Comes Knocking &quot;"`，不解码就会把
  `&quot;` 当剧名写进文件夹（`D:\短剧\2026-12-09 &quot;CONTRACT MAID_ … &quot;`）。
  `_clean_title()` 现在第一步就 `_unescape()`，所有入口（详情/搜索/列表）都过它。
- **narto 没有「总共有多少部」**：只有 `?page=N`。`total` 返回 0 + `totalUnknown: true`，
  前端据此只显示「已显示 N 部」，不拿当前页长度冒充总数。
- **加第三个渠道后 ≤380px 渠道条会切名字**：≤860px 侧栏收成横向条，渠道按钮 `row` 排布，
  两个渠道时刚好，第三个（YourChannel）名字长 30px，320px 下只能看到「Your」。
  已在 `@media (max-width:380px)` 让 `.ch-list` 换行（375 宽够一行，380 是留余量）。
  **新增渠道后必须重跑 `shot-devices.js` 看 320 档**，别只看 390。
- **侧栏渠道徽标是「已入库数」不是「目录数」**：`/api/channels` 的 `libCount`。
  新渠道显示 0 是没下过剧，不是没抓到目录——目录数在 `/api/catalog` 的 `count`。
- **卡片链接一律走 `it.url` / `dramaUrl(it)`**：写死 `https://dramlyx.com/drama/` 会让
  narto 渠道的「提取地址 / 点卡片」把主站链接塞进解析框（2026-12-09 用户报的 bug，
  解析页永远显示 dramlyx 链接、解析必失败）。后端 `/api/all`、`/api/free` 已统一补 `url`。
- **narto 的集号只认 `route_episode_number`**：站点偶发把某集的 `number` 写成垃圾值
  （实测 387 集那部最后一集是 `route_episode_number: 387, number: 999`）。用 `number`
  当集号会凭空多出 EP999、还和 epCount 对不上。`_seq_of()` 两个函数共用，别只改一处。
- **narto 的 HTML 实体要 `html.unescape`**：站点混用 `&#39;`（带前导 0）与 `&#x27;` 写法，
  手写 `replace` 漏得干净（症状：标签显示成 `#Women&#039;s growth`）。

## 八、验证

`web/cdp-check.js` 用 CDP 驱动真实浏览器跑一遍：封面加载数、侧栏渠道与计数、切换渠道后
免费池是否隐藏、档案角标、详情渠道 tab 与切渠道后的集数。

```bash
# 1) 起一个带调试端口的 Chrome（在仓库根目录执行）
chrome --remote-debugging-port=9333 --user-data-dir=web/_cdpprof http://127.0.0.1:8787/
# 2) 跑检查
node web/cdp-check.js
```

> 注意：封面是 `loading="lazy"`，视口外的图不会加载。统计前必须先滚动一遍，
> 否则「视口外没加载」会被误判成「加载失败」（本文档作者在这里白排查了一轮）。

### 多档设备截图：`web/shot-devices.js`

```bash
node web/shot-devices.js http://127.0.0.1:8787/ docs/screenshots/regress
```

一次跑 1440 / 820 / 390 / 320 四档，用 `Emulation.setDeviceMetricsOverride` 做**真实设备模拟**，
输出 `docW/bodyW/sideW/网格列数/卡片数/封面成功数` 与超宽元素清单，截图走 `Page.captureScreenshot`。

**别用 `chrome --headless --screenshot --window-size=390,844` 验窄屏**：那个组合只改输出图尺寸，
布局视口仍是另一个宽度（实测按 ~500px 排版再裁到 390），会凭空「看到」横向溢出、
卡片掉单列——这是假阳性，本轮就为它白改了一版 CSS。

## 全量目录快照（`app/catalog.py`）

`/api/all` 默认从 `web/catalog/<渠道>.json` 分页，不再每次都打上游：

- `POST/GET /api/catalog-sync?ch=<渠道>` 启动后台抓取（92 页 × 96 条/页，约 90 秒）
- `GET /api/catalog` 看各渠道快照概况与进度（`count/raw/dups/pages/running/error`）
- `?src=live` 强制打上游（前端「刷新更新」用它，否则新上架的剧会被快照挡住）
- 快照不存在或上次没抓完（`complete=false`）时自动回落实时接口，不会把功能绑死

**去重**：`norm_title()` 抹掉标点和配音语言后缀后比剧名。镜像站会把同一部剧重复上架成
`$1 Bonus? ...` / `$1 Bonus_ ...`、`X` / `X (English-dubbed)`，这些合并成一条，
其余记进 `variants`，前端在封面右上角显示「N 版本」。
`(Animated Drama)` 前缀故意**不**归一化——那是另一个片子（动画版）。

## 去水印（`engine._probe_size` + delogo）

`/api/download`、`/api/lib-download` 支持 `delogo=1`：

- 水印是 ReelShort 的半透明 R logo，左上/右下轮流停约 50 秒 → 两处一起抹
- 坐标在 540×960 上量的（左上 38,56 / 右下 424,826，框 78），按实际分辨率等比缩放
- 必须重编码（`libx264 -preset veryfast -crf 20`），单集慢 1–3 倍，不能再 `-c copy`
- 分辨率探测**必须读 local.m3u8**：dramlyx 的分片是 AES-128 密文，直接探 .ts 会
  `Invalid data found when processing input`
- 干净片源开着去水印会在两角留下方块涂抹痕，所以做成默认关闭的勾选项

## 直链整文件（narto 的 `direct_play_url`）

一部分 narto 剧的 `play_url` 是空串、`is_playable` 是 false，但同一集里有
`direct_play_url = …/nd4/<id>/<ep>/epN-xxxx.mp4`（实测
`my-divorce-made-me-a-billionaire` 54 集全这样）。只看 `play_url` 会把整部剧
判成「可下载 0」。

- `narto._play_of(e)`：`play_url or direct_play_url`，`episodes()` / `play()` 都走它；
  `locked = is_playable is False and not direct_play_url`（有直链就算能下）
- `engine._is_file_url()` 按扩展名判断：`.mp4/.m4v/.mov/.mkv/.webm/.flv` → 走
  `_download_direct()`（整文件落盘 → 同一个 `_ffmpeg_to_mp4()`），否则按 playlist 拆片
- **`-allowed_extensions ALL` 只在输入是 playlist 时才加**：它是 hls 解复用器的私有选项，
  喂给 mp4 会直接 `Option allowed_extensions not found`（已踩）
- `/api/hls` 预览代理对 `.mp4` 回 `Content-Type: video/mp4`：原来一律 `video/mp2t`，
  `<video>` 拿到会不出画

### 直链集**不能**喂给 hls.js

`playEp()` 原来拿到地址就直接 `hls.loadSource('/api/hls?u=…')`。直链剧的地址是
`…/epN-xxxx.mp4`，hls.js 只认 m3u8 文本，拿到 mp4 字节必报
**`manifestParsingError`**（下载正常、播放全挂，2026-12-09 用户报的就是这个）。

- 前端按扩展名分流：`/\.(mp4|m4v|mov|mkv|webm|flv)(\?|$)/` 命中 → `v.src = 代理地址` 原生播放，
  不加载 hls.js；否则才走 hls.js
- 代理必须支持 **Range**，否则 `<video>` 拖不动进度（还会整部重下）：
  `Channel.media_range(url, start, end)` 返回 `(数据, 总长)`；narto 覆盖它，
  带 `Range` 头向上游取段并从 `Content-Range` 里读出总长（其余渠道走基类默认：整取后切片）
- `r_hls` 命中直链就转 `_proxy_media_file()`：转发 Range → 回 `206` + `Content-Range` +
  `Accept-Ranges: bytes`；上游不给总长度时退化成 `200` 整段（能播，拖不动）
- 实测：`Range: bytes=0-1023` → `206 / Content-Range: bytes 0-1023/4001486`；
  `<video>` 出 720×1280、时长 100.6s、拖到 60% 正常

## 前端改了但「刷新了还是老行为」

`index.html` 是单文件、内嵌全部 JS，早期没声明缓存策略，浏览器会继续用内存里的旧页面
（2026-12-09：链接已改成按渠道拼，用户那边点出来还是 dramlyx 链接，白排查一轮）。

- `_index()` 现在回 `Cache-Control: no-store, must-revalidate` + `Pragma: no-cache`
- 页脚打构建戳（`构建 MM-DD HH:MM`，取 index.html 的 mtime）：看到旧戳就是页面没刷新
- `/api/resolve` 加了兜底：域名和 slug 对不上时（把 narto 的 slug 拼到了主站域名下），
  拿最后一段路径当裸标识逐渠道试，真能解析出剧才认领 —— 老书签/老页面也不会直接报错

## 简介.txt 的格式（中英分区，2026-12-09 定稿）

用户要求「中文在上、English 在下，绝不混排」，`jobs.write_desc()` 按这个来：

```
剧名
━━━━━━━ 中文 ━━━━━━━
剧名: <titleZh，和英文同名时省略>
分类: 豪门逆袭 / 婚恋家庭
标签: 替嫁 / 隐藏身份
集数: 共 60 集，已存 31 集
归档: 2026-12-09

【剧情】
<中文梗概>
━━━━━━━ English ━━━━━━
Title: ...
Categories: Action · Historical
Tags: Revenge · Hidden Identity
Episodes: 60 total, 31 archived

【Synopsis】
<英文简介>
```

- **分流靠 `_cjk()`**：分类/标签里含中文的进中文区，不含的进 English 区。
  dramlyx 的 `categories` 本身是中文（「豪门逆袭」体系），不分流就会跑到 English 段里混排。
- 中文字段只有 dramlyx 有（详情 `title_i18n` / `desc_i18n`），`Channel.resolve()` 里已抽成
  `titleZh` / `synopsisZh`，提取入库时一起存进 library.json；narto / yourchannel 为空，
  此时中文区只剩「集数 / 归档」这类中文标签，不拿英文凑数。
- **必须用 `write_bytes` 写**：`Path.write_text` 在 Windows 会把 `\n` 再翻成 `\r\n`，
  传进去的 `"\r\n"` 变成 `\r\r\n`，打开是每行之间一个大空行（踩过）。
- 编码仍是 UTF-8 BOM + CRLF，和旧文件一致（记事本友好）。

## 站点已下架标记（`app/gone.py` + `catalog` 的差集）

档案/目录里会有「站点已经删了、我们这边还留着」的剧：点进去 404，分不清是网络还是剧没了。

两路信号，都只认**明确**证据：

| 来源 | 写法 | 显示 |
|---|---|---|
| 解析/下载撞 404 | `gone.mark(ch, key)` 写 `DATA_DIR/gone.json` | 档案卡右下角灰标「站点已下架」/「Narto 已下架」 |
| 抓全量少了一批 | `catalog._crawl` 比对上一份快照，缺的保留并打 `goneAt` | 目录卡右下角灰标「已下架」+ 封面上灰 |

- **限流 429、401、超时、连接重置一律不记**（`gone.looks_gone()` 只认 404/410/「不存在」），
  否则一次网络抖动就把好剧标死，用户会直接删条目。
- 解析成功一次就 `gone.clear()`，站点重新上架 / 之前误判都能自愈。
- 目录那路有两个前提：本次 `complete=True` **且** 条数 ≥ 上次的 80%。半途断掉或某页返回空
  会把半库剧误标成下架，比不标更糟。
- `gone.json` 只是「我们看到的信号」，不是权威状态：删掉它就等于全部复位。

## 启动脚本 `启动.cmd`（带看门狗）

根目录那个是 pyserver 版（不是老的 `web\server.ps1`）。双击后它是**循环**，不是一次性启动：

1. 子进程延迟 3 秒开浏览器（服务这时才 listen 起来），只在开头开一次；
2. 每一轮先 `netstat -ano | findstr LISTENING | findstr ":8787 "` 清掉占端口的残留监听者 ——
   关窗口/任务管理器强杀时 python 可能还活着，不清就会 "Address already in use" 然后空转；
3. 前台跑 `python pyserver\run.py --port 8787 --out "D:\短剧"`，日志直接可见；
4. **进程退出后 `timeout /t 3` 再 `goto svc` 重启**，窗口标题写着「看门狗」。
   要彻底停服务就关窗口；Ctrl+C 只会让它再起一轮。

实测：`taskkill /F` 杀掉 python → 日志出现 `exit code 1` → 3 秒后 `[run 2]` → 新 PID 正常应答。

> 为什么不挂在 agent 的后台任务里：那些任务会被运行时回收、进程连带被杀（这个项目上发生过 3 次，
> 表现为 8787 突然返回 000）。要看门狗生效，必须让用户自己开这个窗口。

## 简介回填 `scripts/backfill_desc.py`

以**目录为准**扫 `D:\短剧\*`，所以早期没进 `library.json` 的目录也能一起整理：

```
python scripts/backfill_desc.py --dry      # 体检：谁要重排、谁缺简介、谁已是新格式
python scripts/backfill_desc.py            # 重排（旧文件先备份到 web/desc_bak/<目录名>/）
python scripts/backfill_desc.py --fetch    # 额外联网取中文梗概（目前无意义，见下）
```

- 信息优先级：`library.json` → 目录名 + 旧 `简介.txt`（旧格式 `剧名:/分类:/标签:/简介:`）→
  目录快照按 `norm_title` 补 id / 集数。
- **dramlyx 上游没有中文**：`title_i18n` / `desc_i18n` 实测只有 `en` 一个键（抽样 6 部全如此），
  所以中文区永远拿不到【剧情】，只有分类/标签/集数/归档。中文梗概要人工写或 AI 翻译，
  别指望 `resolve()` 里那几个 zh 字段。
- 已经是新格式（含 `━━━ 中文`）的一律跳过：再解析会歧义（「集数:」「归档:」会被当成正文塞进简介）。
- narto 标签是 `#Music` 形式，`jobs.write_desc` 写入时已 `lstrip("#")`。

### 顺手修掉的 bug：`site.synopsis_of()` 只认原始字典

`write_desc` 的兜底路径是 `synopsis_of(channel.resolve(id))`，而 `resolve()` 返回的 dict
**没有** `desc_i18n`（原文塞在 `raw` 里），于是这条兜底永远返回空、打印「无简介（站点未提供）」，
而上游其实有 600 多字。现在两种入参都认：先看 `d["synopsis"]`，再退回 `desc_i18n`。


## `/api/hot-sync` 的 GET 就是启动（只读请带 `status=1`）

这条路径**没有「访问即查询」的语义**：不带参数 GET 一次就等于点了一次「抓新热」，
浏览器地址栏一敲、探活脚本一打就会真去抓上游。已踩过两次（一次让 narto 白跑 25 秒 7 页）。

```
GET /api/hot-sync?ch=narto&status=1   → 只回状态，绝不启动（推荐探活用这个）
GET /api/hot-sync?ch=narto            → 启动抓取（前端按钮走这条）
GET /api/catalog                      → 三渠道目录概况 + 各自 hot 状态（另一条只读路）
```

`status=1` 认 `1 / true / yes`，返回 `hotsync.status(ch)`：`running / phase / date / newly /
freshSlugs / count / elapsed`，与 `/api/catalog` 里那段 `hot` 字段同源。

## 重复启动会被拒绝（`serve()` 的端口自检）

Windows 的 `SO_REUSEADDR` 允许**两个进程同时 bind 同一个端口，而且两次都成功**。
后果不是「第二个起不来」，而是两个服务同时活着：请求被随机分给其中一个，各自一份内存状态
（下载队列、抓取进度、任务 id 全对不上），日志也分裂在两份里。踩过两次，表现是
「刚下的任务一会儿能查到、一会儿查不到」。

现在 `serve()` 在 listen 之前先 connect 探一次（不用 bind 探测，避免残留 TIME_WAIT 误判）：

```
$ python pyserver/run.py --port 8787
  !! 端口 8787 已经有服务在跑，本次启动放弃。
```

- 退出码 **2**，提示里直接给 `netstat` / `taskkill` 命令。
- `启动.cmd` 每轮开头会先清端口残留，所以它的循环重启不会被这道闸拦住。
- 探活/脚本里判断「服务是否已起」不要看进程数，看 `/api/ping`。

## 部署到服务器（2026-12-09 重做）

完整指南在 **`deploy/README.md`**，这里只留几条「改代码时别踩回去」的约束：

- **`DRAMLYX_TMP` 默认已改到数据目录下**（Linux `DATA_DIR/tmp`，Windows 仍是 `%TEMP%`）。
  不要再默认 `/tmp`：有些发行版 `/tmp` 是 tmpfs，落几个 G 分片会吃满内存；而且
  `systemd-tmpfiles` 会定期清，下载中途被清等于白下。service 里还开了 `PrivateTmp=true`。
- **`DRAMLYX_DATA` 为空时首页必须有兜底**：`config.INDEX_HTML` 找不到 `DATA_DIR/index.html`
  会退回代码自带的 `web/index.html`。服务器数据盘里不会有这个文件，没兜底就是首屏 500。
- **服务是单进程、任务状态在内存**：不能多副本、不能 gunicorn 多 worker，
  否则下载队列/抓取进度会各算各的（和「双进程抢端口」是同一类问题，只是换了层）。
- **启动会自检 ffmpeg**（`_check_ffmpeg()`）：装了 python 没装 ffmpeg 时，服务能起、能浏览、
  一点下载才炸，报错还埋在日志里。现在开机横幅直接告警。
- 容器里 `HOST` 必须 `0.0.0.0`（端口映射才通）；裸机默认 `127.0.0.1` + nginx 反代。
  反代必须透传 `Range` / `If-Range` 并关 `proxy_buffering`，否则视频拖不动、开头转圈很久。

## 出站网络层 `app/net.py`（2026-12-09，为「服务器可能在境内」而加）

**所有对外请求必须走 `net.urlopen(req, timeout=…)`，不要直接写 `urllib.request.urlopen`。**
现在 site / auth / narto / yourchannel / narto_daily 六处都已改过来；`serve()` 启动时
还会 `net.install()` 装一次全局 opener，兜住以后新加的代码和第三方库。

配置（`.env`）：

| 变量 | 作用 |
|---|---|
| `PROXY` | 全局出口。空 = 直连。兼容老写法 `HTTPS_PROXY` / `HTTP_PROXY` |
| `PROXY_RULES` | `a.com=http://x;b.com=socks5h://y;*.cdn.com=` —— 最长后缀优先，**等号后留空 = 该域名强制直连** |
| `NO_PROXY` | 追加永不代理的主机；`127.0.0.1/localhost/::1` + 三个内网段是恒定排除 |
| `NET_TIMEOUT` | 默认超时（调用点传了 timeout 就以调用点为准） |

三个**踩过就不要再踩**的坑：

1. **socks 分支必须同时塞 `ProxyHandler({})`**。不塞的话 `build_opener` 会加默认的
   `ProxyHandler()`，它读环境变量，于是请求先被宿主机的 `HTTP_PROXY` 接走 —— 症状极迷惑：
   SOCKS 握手都成功了，但服务端看到的目标是 `127.0.0.1:2026`（宿主机的代理）。
2. **HTTPS 走 socks 必须继承 `HTTPSConnection`**，不能继承 `HTTPConnection` 再自己包 TLS。
   urllib 的 `do_open(..., context=…)` 会把 `context` 透传给构造函数，`HTTPConnection`
   没有这个参数 → `TypeError: unexpected keyword argument 'context'`。
3. **本地地址恒定直连**。不然「服务起来了但自检失败」「watchdog 把活着的进程判死反复重启」，
   排查方向会被完全带偏（`scripts/watchdog.py` 另外用 `ProxyHandler({})` 做了双保险）。

排错入口：`GET /api/net`（配置 + 运行环境）、`GET /api/net?probe=1`（现测三条上游 + CDN，
逐条返回 status / ms / proxy / error）。**探活用 `/api/ping`，别用 probe。**

`deploy/preflight.sh` 是同一套判定在装服务之前跑：系统/架构/python/ffmpeg/端口/连通性/推荐参数，
输出末尾直接给 `.env` 草案。

## 复用：接新站点

新站点接入照 `pyserver/app/channels/base.py` 的接口实现 `list / resolve / episodes / play / get_bytes`，
在 `pyserver/app/channels/__init__.py` 里 `register()` 注册，再按上面的验收清单过一遍。
边界不变：**锁定集一律跳过**，只碰服务端已授权的免费集；改代码前先读 `base.py` 的渠道语义开关。

## 部署（见 `deploy/README.md`）

拿到机器 → `bash deploy/preflight.sh` → 按输出决定要不要代理 → `install.sh` 或 compose。
临时终端会话里起的进程在会话结束后可能被回收，所以服务器上必须用 systemd / compose，
本地用 `启动.cmd`（后台守护），别用 `nohup python run.py &`。
