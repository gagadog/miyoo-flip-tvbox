# 架构与设计思路

## 目标与边界

Miyoo Flip 的 stock Buildroot 没有 Android runtime，内存也不适合 Electron/Chromium。
旧版用 QtWebEngine 能跑，但 runtime 约 470MB。v2 的目标是：

- 保持 TVBox 最有用的数据模型：`sites`、多仓/订阅、MacCMS、`lives`；
- 界面全部换成本地 QtWidgets/QPainter，**不加载 HTML**；
- 复用设备已有的 Kodi FFmpeg RKMPP 和 mpv 做硬解；
- 让手柄、640×480、原版 MainUI 的启动/退出流程都能工作。

**刻意不做**：Java/JS/Python Spider（type 3）、`2423` AES / `;pk;` 加密订阅、浏览器内核。
这些要么需要 Java/QuickJS 等独立运行时，要么不适合 96MB 的 Native UI。遇到它们只保存/列出，
不假装能播放。

## 进程模型：UI → player → UI

```text
MainUI (原版)
  └─ launch.sh 停 MainUI / 起 miyoo-inputd
       ├─ tvbox.py (Qt UI + 本地 JSON API)
       │     用户点一集 → POST /api/play → request_play()
       │       · Engine 取 detail（线路 + 集数，已有缓存）
       │       · 写 data/run/play.spec.json（sid/id/episodes/ep_idx/resume/title/route…）
       │       · 记 play_requested，UI 的 QTimer poll_ui 检测后 QCoreApplication.exit(0)
       ├─ launch.sh 看到 play.spec.json → player_runner.py（mpv）
       │      · 起 MediaProxy + 写 playlist.m3u
       │      · 起 mpv --input-ipc-server …，接管 miyoo-inputd socket
       │      · 回写 data/run/play_result.json，删除 play.spec.json
       └─ launch.sh continue → tvbox.py 重新起（读 last_result，更新历史/提示）
            UI 最终 exit → launch.sh 恢复原版 MainUI
```

为什么这样拆：

1. PyQt 进程退出后，内存和图形资源都释放；mpv 可以单独用 SDL 输出到 KMS/DRM 全屏，
   不会和 Qt Widgets 抢 framebuffer。
2. mpv 0.34 的 JSON IPC 和 Python 的 `select()` 循环配合简单：查询 `time-pos`、
   `paused-for-cache`、`playlist-playing-pos`，发送 `seek`、`set_property`、
   `playlist-play-index`、`osd-overlay` 等命令。
3. 播放器退出/重新进入 UI 时不需要在同一进程里重建整套 Qt 状态机；也就顺带解决
   “退出播放器回软件”的卡顿：`player_runner` 有 watchdog，UI 的 live 频道列表有磁盘缓存。

`launch.sh` 的细节：停止 `S60mainui`/`runmiyoo`/`MainUI`；把 cpufreq governor 设为
performance 并 `touch /tmp/stay_awake`；保留 `miyoo-inputd` 作为唯一输入桥；恢复时清理
Qt/runtime 环境变量再拉起 `runmiyoo.sh`。异常遗留的无结果 play.spec 会在下一次 launch 时清掉。
播放器返回后没有新 spec 时 UI 正常退出，最终恢复原版 MainUI。

## 分层

- **tvbox_core**
  - `config_parser.py`：TVBox 单仓/多仓、Base64、相对路径、配置字段标准化。
  - `maccms.py`：MacCMS JSON/XML 请求与归一化；播放线路解析 `parse_play_lines()`；
    `direct` 标记与 HTML 播放页/直链区分。
  - `importer.py`：订阅导入、递归多仓、增删改与 lives 解析。
  - `engine.py`：并发搜索、分类/列表/详情、缓存、测速；批量测速后的自动停用。
  - `store.py`：`data/*.json` 持久化（sources、subscriptions、settings、history、
    favorites、session、lives、live_cache）。
  - `live.py`：M3U/TXT/proxy 解析、频道分组、EPG 解析（JSON/XMLTV）、批量测速、
    live 解析结果的内存/磁盘缓存。
  - `mediaproxy.py`：localhost HTTP 媒体代理、HTTPS、HLS 改写、VOD 预取、live 模式。
  - `server.py`：`ThreadingHTTPServer` 的本地 JSON API，`ApiContext` 保存
    `play_requested`、`ui_events`、`last_result` 等内存协调状态。
  - `http.py` / `txt_subs.py`：容错 GET（gzip、编码、重定向、raw GitHub → jsDelivr 回退）
    与 `订阅.txt` 的读取/转换。
- **tvbox_native.py**：单窗口 QWidget UI，`QMainWindow` + 一个常驻 `QScrollArea`，
  每次路由替换 widget。`_focusables()` 驱动方向键几何聚焦；`VirtualInput` 把
  `miyoo-inputd` 的 `b 0/1`、`k Name` 文本事件发成鼠标点击/QKeyEvent。
- **tvbox.py**：只 import `tvbox_native.main()`，保证不 import QtWebEngine。

## 本地 API

UI 自己启动一个只绑定 `127.0.0.1` 的 HTTP JSON 服务（18765 起找空闲端口），
UI 通过 `urllib.request` 调它；API 与 UI 构造器使用同一个 `ApiContext(store)`。
常见路由：

- `GET /api/bootstrap`、`/api/sources`、`/api/latest`、`/api/classes`、
  `/api/classes_all`、`/api/list`、`/api/search`、`/api/detail`、`/api/history`、
  `/api/favorites`、`/api/subscriptions`、`/api/txt_subs`、`/api/lives`、
  `/api/live/channels`、`/api/live/epg`
- `POST /api/play`、`/api/live/play`、`/api/probe`、`/api/live/probe_all`、
  `/api/live/enable_disabled`、`/api/source/enable_all`、`/api/favorite/toggle`、
  `/api/subscription/refresh`、`/api/subscription/remove`、`/api/source/toggle` 等

所有耗时网络/磁盘逻辑在工作线程；Qt 主线程只做布局、动画与拉取结果队列。
本地 API 不做认证，因为只 loopback；不要在不可信网络上暴露 18765 端口。

## 来源与线路模型

- 订阅记录保存在 `subscriptions.json`；每个导入的站保存在 `sources.json`。
  同 API 的站按规范化 URL 去重并合并别名。
- 一条 MacCMS 详情可以有多条“线路”（`vod_play_from` / `vod_play_url`），
  每条线路有集数 `[{name,url}]`。界面默认选择/优先选择 **direct** 线路
  （`.m3u8/.mp4/.flv/.ts` 等直链）；如果用户点到 HTML 播放页线路，
  `/api/play` 在**同集**找可直放线路，不改集数。全部是网页页时会中文化提示，
  不盲启动 mpv。空 URL、javascript: 等不会进入线路。
- 中文 URL 在 MediaProxy 发请求前会做 IDNA host + path/query percent-encode；
  显示和缓存仍用原 URL。这是某类“集数列表能加载，播放器打不开”的真实原因之一。

## MediaProxy：为什么需要它

Kodi 19.4 的 FFmpeg 4.4 有 RKMPP 解码器，但**没有 TLS 协议**（也没有浏览器式
youtube-dl），所以不能直接把 HTTPS m3u8 扔给 mpv。解法是：

1. `player_runner` 收到 spec 后先起一个 `127.0.0.1:0` 的 `MediaProxy`；
   对每个集/频道 URL 生成 `http://127.0.0.1:<port>/p?u=<quote(原URL)>`。
2. 代理用标准库 urllib 带 UA/Referer/HTTPS 拉上游，把 HLS 清单里所有 URI
   （master 的 variant、media 的 segment、`#EXT-X-KEY` 的 URI、`#EXT-X-MAP`）
   用绝对 URL 重新解析并改写成 `/p?u=...`，mpv 就能连 key/segment。
3. VOD：清单解析出 segment/duration，`_Prefetch` 从当前位置预取多段（少量线程，
   64MB LRU 缓存），同时 mpv 本身 `--demuxer-readahead-secs=30`；这治好了 2 秒
   HLS 分片在旧 mpv 默认 readahead=1 时的反复欠载。MP4/Range 请求直通不预取。
4. 直播：`live_mode=True` 时不预取、不缓存滚动清单（每次都回源取新 HLS），
   清单响应 `Cache-Control: no-store`；网络超时缩短到 5 秒，VOD 仍 20 秒。
5. 直播换台：同一个 mpv 进程内用 `playlist-play-index <n>`；切台前用约 2 秒的小 GET
   做候选预检（HTML 页面/超时判失败），按 host 缓存坏线路并跳到下一个好 host；
   成功进入新频道后按 `playlist-playing-pos` 校准台号。
   连续找不到可播频道时留在原台并 `show-text` 提示。

`_ascii_url`、urllib SSL 关闭验证等细节只适用于公开的普通 HTTPS 源；不涉及 DRM/破解。

## 直播（lives）细节

- 解析 M3U/M3U8：`#EXTINF` 的属性（`tvg-logo`、`group-title`、`tvg-id`、`x-tvg-url`）、
  `#EXTVLCOPT` 的 UA/Referer、`url|Header=x` 的行内头；TXT：`分组,#genre#` 和
  `频道,url1#url2$线路`。`proxy://do=live&type=txt&ext=<base64>` 和
  `127.0.0.1:9978/proxy?do=live&url=...` 会展开为真实 URL。
- 相同 group+name 的多条 URL 合并成同一频道的 failover lines；后端模型是
  `channels: [{id,name,group,logo,tvg_id,epg,number,lines}]` 与 `groups`。
- 内存缓存 `_CACHE` 180 秒；另有 `data/live_cache.json` 保留最近最多 3 个源 30 分钟。
  UI 进程退出再启动后能立即显示分组/频道，不再重新下载；`/api/live/channels?idx=`
  复测约 250ms。
- `probe_all_lives()` 对每个**启用**的 lives 入口并发拉取并按是否解析出频道判定成败。
  在有至少一个成功源时把失败项 `disabled=true`（附 `disabled_reason/at`）从列表隐藏；
  UI 有「恢复已停用 (N)」；全部失败则不写任何 disabled（防断网误杀）。
- 直播中的 EPG：已实现 112114 风格 JSON 和 XMLTV 解析与 `/api/live/epg`；
  v2.4.0 界面尚未把节目表挂到频道面板，属于下一步工作。

## UI/输入与 OSD

- 路由表/历史栈；B 回上页，首页（没有历史）按 B 弹退出确认，默认焦点「取消」。
  删除源/订阅也先走同一个 `_show_confirm` 遮罩；只有右移到危险按钮 + A 才执行。
- 焦点用几何邻接搜索，而不是 Qt Tab order；滚动用 QScrollArea 保证选中项可见。
- `miyoo-inputd` 协议是 Unix datagram `/tmp/qtbrowser.sock`：`b 0/1 1` = A/B，
  `k NAME` = 方向/字符键，`m x y` 摇杆，`w/v` 等。UI 的 `VirtualInput` 解析；
  player 绑定同一个 socket，把 A/B/方向/START 映射成 mpv 命令。
- 虚拟键盘是原 QtBrowser 的 `KeyButton` 网格（pinyin.json 输入法）。搜索页 START
  先收键盘再触发搜索按钮。
- 播放器 OSD 用 `osd-overlay 11/12 ass-events 640 480 z=2`；id 11 是面板/频道抽屉，
  id 12 是 spinner/频道 banner。状态相同的数据不会重复发送，减少低端 SoC 的负担。

## 发布设计和“不带源”

- 本仓库只保存代码、测试和自写文档，**不提交**真实 `sources_seed.json`、`订阅.txt`、
  `lives.json`、`subscriptions.json` 种子、下载缓存、out/screenshots、用户数据。
- 发布 zip 从干净包再做一次过滤，去掉 `assets/sources_seed.json`、`订阅.txt`
  和包含具体公开源地址/订阅读音的旧说明文档，改成空种子模板。
- `data/live_cache.json` 不是源清单，它只是用户**自己播放过的频道**的地址缓存，不会随
  仓库或新 zip 分发。

## 设计选择与取舍

- **不用桌面 QtWebEngine**：骤减体积与内存，稳定 linuxfb；代价是 UI 要用 QWidget/QPainter
  重写，还要自己画 OSD。
- **不用自行调用 RKMPP 的 C API**：FFmpeg+mpv 已有硬解、demux、cache、音频、字幕；
  自己接 RKMPP 还要处理解码帧参数、KMS overlay/DRM 和音频同步，复杂度远高于收益。
- **不直接搬 PandaTv 的 DRPY/QuickJS/JAR**：那是另一套运行时；只参考了它的“线路优先级/
  健康回退、直播 ↑↓ 换台、A 弹频道抽屉、←→ 切线路”等交互和设计。
- **不预置源**：源地址寿命很短，且不应由源码仓库分发；用户应自行提供合法订阅。
