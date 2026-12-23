# PandaTv 源实现调研 — 2026-12-22

参考仓库：<https://github.com/7788dev/PandaTv>（master，MIT）。调研基于该仓库的 README、兼容性报告、`src/shared/` 的规则代码、`resources/play-sources.json` 和 Android TV 的 Live 相关 Kotlin 文件（未下载整仓）。

## 一句话

PandaTv 是一个 Electron/Android/TV 多端客户端，源层不是“一个源地址”，而是**线路管理器 + 可执行 Spider 运行时 + 代理/健康/回退**。它能读 TVBox 配置，但真正让 TVBox 源能跑的是 Android 里的 QuickJS/WASM 与 Java 插件；我们 96MB 纯 Python runtime 不适合照搬。

## 它的“源”有几层

1. **内置 MacCMS 线路**：`resources/play-sources.json`（version 7）列出 14 个 MacCMS API，带 `enabled`、`priority`、`adPaths`、`fingerprints`、`excludedRecordIds`。说明来源有优先级、测速/禁播记录和广告切片指纹。
2. **DRPY 可执行线路**：默认内置 DRPY 线路「爱看」，也允许用户上传 `.js` 或 HTTPS 脚本地址；`docs/drpy-source-guide.md`、`resources/drpy/templates/{api,html}.js`、`drpy-management` 等。JS 脚本是主要“自定义源”，不是纯 JSON。
3. **TVBox 兼容（Android）**：单仓、多仓、相对路径、Base64、十六进制加密配置；支持 XML/JSON 采集 type0/1/4、HTTP Spider、**QuickJS WASM 里的 JavaScript Spider（type3）**、**Android JAR 插件**（独立进程/授权/SHA-256），以及根 JAR 的 CatVod Json/Mix 反射入口。桌面/iOS 用局域网配对网关替代 JAR。
4. **线路选择与回退**：每条线路带启用顺序与健康/延迟统计；自动模式记住同一部剧上次成功线路，失败时先重连、缺集/重连失败再换下一启用线路；`source-health-archive/model/rank`、`playback-rules`、`playback-calibration`（首段/首帧/卡顿与偏移观测）。
5. **媒体代理**：`src/main/playback/proxy.ts` / `service.ts` 会带请求头、转发 HLS 清单/密钥/分片、做媒体嗅探准入、Range/预热缓存等。我们已有的 `MediaProxy` 对应的是其中一小部分。

## 直播（TV 端，参考最多）

- 直播数据模型 `LiveModels.kt`：`LiveSourceEntry`、`TvBoxLiveSpec {name,type,url,userAgent,headers,epg,logo,inlineChannels}`、频道 `LiveChannel {id,name,group,logo,number,tvgId,epg,lines}`，每个频道支持 `LiveStreamLine`（URL/UA/Referer/headers/catchup）。
- `LivePlaylistParser.kt` 支持 M3U（`#EXTINF` attrs、`#EXTVLCOPT`、`#KODIPROP`、`http://...|User-Agent=…&Referer=…`）、TXT（`分组,#genre#` / `频道,url$线路`）、`proxy://do=live…&ext=<base64>`；同名同分组频道合并为多条 failover 线路。
- TV 播放器交互（`LivePlayerScreen.kt`）：直播中 **↑/↓/CHANNEL_UP/DOWN 直接换台**；**确认键/中心键打开频道抽屉**（分类+频道列表）；**←/→ 切频道内的线路**；返回先关抽屉，再退出直播。另有顶部频道名/节目提示、节目单抽屉、多线路失败自动重试等。
- 节目单（`LiveGuide.kt`）：读取 `epg` 模板（`{name}`/`{date}`），兼容 CCTV epg JSON、112114 风格 JSON（`epg_data` 的 title/start/end）和 XMLTV（`programme@start/stop/title`），支持今天/昨天/明天跨日、当播放中高亮和回看。
- 它的直播不是“只显示文字”：它有频道抽屉的图文/网格、节目面板、频道信息 OSD；我们参考其协议和操作方式，但自己用 QPainter/ASS 画。

## 我们能用的 / 不能直接搬的

- **能借鉴并已在本 App 使用**：直链优先、按源线路顺序回退；直播源从 `lives` 解析 M3U/TXT/proxy 地址；直播中 ↑↓ 换台、A 打开分类频道抽屉、B 关抽屉/退出；播放器内用同一个进程换频道；频道号/名字 banner；EPG 解析接口（json/XMLTV）。
- **不能直接搬**：QuickJS WASM Spider、Java JAR 插件、FongMi 反射 Json/Mix、完整源健康体系、带 headers 的复杂代理。我们的运行时不带 Node/QuickJS/Java（96MB）；若要做 DRPY/JS Spider，需另加 JS 引擎（明显增包），本次不包含。
- **代码许可证**：PandaTv 是 MIT；我们只参考设计与交互、未复制其实现代码。

## 本次对应改动

- 新增 `tvbox_core/live.py`（M3U/TXT/proxy 解析、频道/分组、EPG 解析、播放 spec 生成）。
- 新增 `GET /api/lives`、`GET /api/live/channels`、`GET /api/live/epg`、`POST /api/live/play`；原生 UI 新增「直播」tab + 首页按钮 + 直播源/分类/频道页。
- `player_runner.py` 新增 live spec 分支与 ASS 频道选择抽屉、频道 banner；↑↓ 通过 `playlist-play-index` 换台。
- 新增 `maccms.is_direct_media_url` 和播放时直链自动回退：HTML 播放页线路不会导致黑屏/马上失败，有 m3u8 线路则自动切换。
- MediaProxy 修中文 URL 编码（`_ascii_url`）并支持 `live_mode`（直播不缓存/不预取滚动 HLS 清单）。
