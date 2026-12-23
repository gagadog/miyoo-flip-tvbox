# 更新记录（公开无源版）

本项目最初是 Miyoo Flip 上的 TVBox/QtWebEngine 网页试验版，v2.1 起改成原生 QtWidgets
界面。公开仓库只保留源代码、文档和测试；Release 提供不带片源配置的完整可运行包。

## v2.4.0 — 2026-12-23（当前 Release）

### 直播

- 新增「直播」tab 和首页入口；消费订阅配置的 `lives`：
  M3U/M3U8、TXT、`proxy://do=live…&ext=<base64>`、localhost 中继地址展开；
  频道分组、logo/EPG 字段。
- 直播全屏播放；`↑/↓` 换台；`A / START / Return` 呼出「电视直播 · 频道列表」：
  `←/→` 切分类、`↑/↓` 选台、A 收看、B 关闭；无面板 B 退出直播。
- 直播中方向键选台复用同一个 mpv 进程：`playlist-play-index` 而非重启；
  换台前 2 秒 GET 预检、坏 host 缓存、5 秒网络超时、成功后按 mpv 实际
  `playlist-playing-pos` 同步台号；连续找不到可播频道因此不会无限重试。
- 直播源页加入「批量测速直播源」：可以拉取并解析出频道的保留，失败项标记
  `disabled=true` 从列表隐藏；「恢复已停用」一键恢复。全部测不通时不会停用任何源。
- 新增直播源磁盘缓存 `data/live_cache.json`（最多 3 个、30 分钟）：
  退出播放器后新 UI 进程可直接使用已解析的频道表，不再重新联网下载。
- 后端已有 EPG 的 JSON/XMLTV 解析与 `GET /api/live/epg`（v2.4.0 UI 暂未接入节目表）。

### 退出播放器卡顿修复

- `player_runner.py` 新增 quit watchdog：向 mpv 发 `quit` 后 0.8 秒未退则 terminate，
  再过 0.6 秒 kill；强制 QUIT 为 0.3 秒 grace。旧版在直播流收尾时 mpv 不回应 quit，
  主循环会无限等待，表现为设备卡死。
- 退出后重启 UI 时 live 频道分类从磁盘缓存恢复，通常几百毫秒显示。

### 播放修复与 UI

- MediaProxy 在请求前对 URL 做 IDNA host + path/query percent-encode；
  修复中文 m3u8 路径导致 urllib 抛错。
- MacCMS 线路识别直链（m3u8/mp4/flv/ts）与 HTML 播放页；详情默认优先直链，
  点网页线路时 `/api/play` 自动选择同集的可直放线路；只有网页页则给中文提示。
- MacCMS 全部测速：明确失败且至少有一个成功的源自动停用；全部失败或未测完的不停用。
- 首页再次按 B 弹「退出 TVBox 影视？」确认框；默认焦点「取消」，B 取消；
  确认后退出并恢复原版 MainUI。
- 直播页与首页新增「直播」入口；顶栏调整为 6 个 tab。

### 真机记录

- 直播源批量测速：28 个启用源 → 17 个可用、11 个自动停用；「恢复已停用」回到 28。
- 设置页全部测速：38 个已启用 MacCMS 源 → 19 个可用、19 个自动停用；全部失败保护、
  incomplete 单列逻辑另有 6 项离线测试覆盖。
- 退出播放器复测：进入 CCTV1 后按 B，`play_result` 于同一秒回 UI；
  `/api/live/channels?idx=…` 在回 UI 后约 251ms 响应。
- 仍需注意：第三方频道可能本身就是停滞的 HLS 清单或编码不兼容；不能保证每个源
  任意时刻都有画面。切换/回退逻辑在坏源上能工作，健康源上的长期流畅性由源站决定。

## v2.3.0 — 2026-12-22

- App 列表图标改为 80×80 RGBA，`config.json` 对齐原厂字段。
- 删除源/订阅前加入确认遮罩，默认焦点取消；危险按钮需右移 + A。
- 增加「全部启用」MacCMS 源。
- 搜索页按 START 收起键盘并触发搜索。

## v2.2.0 — 2026-12-22

- 播放器 OSD 改为 `osd-overlay(ass-events)` 矢量管理：底部控制卡、进度条、
  快退/快进、播放/暂停、0.5×–2× chips、旋转点等待卡与缓冲百分比。
- A 呼出面板，B 关闭/退出，X 下一集，Y 字幕，SELECT 截图，START 面板。

## v2.1.0 — 原生 QtWidgets 重写起点

- 解决旧 QtWebEngine 版 runtime 约 470MB 的问题：原生 QtWidgets 界面、96MB 精简
  runtime、独立 mpv + Kodi FFmpeg RKMPP 硬解、本地 MediaProxy 补 TLS/HLS。
- 保留 MacCMS 订阅解析、并发搜索、收藏历史、`miyoo-inputd` 输入桥。

## 已知限制

- 仅实现 MacCMS type 0/1；Spider（JS/Java/Python）和加密订阅不支持。
- 仓库和 Release 不提供任何源地址或订阅内容；需要用户自行导入合法订阅。
- v2.4.0 的 EPG 只有后端解析与接口，没有 UI 节目单；直播源的频道表是时点快照。
