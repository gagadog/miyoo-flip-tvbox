# TVBox 影视 for Miyoo Flip

**Miyoo Flip（RK3566 / 原厂 Buildroot / 640×480）上的原生 TVBox 客户端。**
不是把 Android TVBox 整个搬过来，而是把它「订阅 / MacCMS / lives」这套数据模型，
用 96MB 的精简 QtWidgets 运行时和独立 mpv 硬件解码进程重新实现了一遍。

- **原生 QtWidgets 界面**：不加载网页，不需要 QtWebEngine / Chromium。
- **RKMPP 硬解**：独立 mpv 进程使用 Kodi 19.4 的 FFmpeg 4.4 RKMPP 库，`--hwdec=rkmpp-copy`。
- **手柄直通**：复用 Miyoo 的 `miyoo-inputd` Unix socket，方向键/A/B/SELECT/START 全可用。
- **无源发布**：本仓库和 Release **不包含任何片源配置、订阅地址、直播源或预置订阅**。
  首次打开是空的，请在「设置 → 添加订阅 / 配置」或「订阅.txt 清单」里导入你自己准备的订阅。

> 最新版本：**v2.4.0** → [GitHub Releases](https://github.com/gagadog/miyoo-flip-tvbox/releases/tag/v2.4.0)

## 最新无源安装包

| 文件 | 说明 |
|---|---|
| `TVBox-MiyooFlip-v2.4.0-native-nosource.zip` | **推荐**：精简 runtime、mpv、RKMPP 库、字体都在包内，约 55MB |
| `TVBox-MiyooFlip-v2.4.0-native-lite-nosource.zip` | 不带 runtime；机器上已有 QtBrowser 运行时的人使用，约 18MB |

两个包都没有 `sources_seed.json` 的真实内容、`订阅.txt`、`lives.json`、预置订阅或 `data/`。
解压到 SD 卡根目录、覆盖合并后，重进 MainUI 点「TVBox 影视」即可。首次打开没有片源，
按「设置 → 添加订阅 / 配置」导入自己的合法订阅；导入后点「刷新」/「切到这套」才会启用。

## 功能

- TVBox 配置解析：单仓、多仓 `urls` / `storeHouse`、`8位码**Base64`、相对地址、JSON 注释、
  16KB 大小限制保护；支持 MacCMS **type 1 JSON** 和 **type 0 XML**。
  不支持 Java / JS Spider（type 3）、`2423` AES / `;pk;` 加密订阅。
- 多源聚合（按启用源）：分类、最新、跨源搜索、换源搜索、详情、选集、历史、收藏；
  源管理有逐条启停、全部启用、全部测速并自动停用失效项（全部失败时不停用，
  未测完的不算失败）。
- 播放：Kodi FFmpeg RKMPP 硬解；自动续播、选集、字幕开关、倍速、截图、
  `osd-overlay` 绘制的图形控制卡（ASS 矢量，不是文字控制台）。
- 电视直播：消费订阅的 `lives`（M3U/M3U8、TXT、`proxy://do=live…&ext=<base64>`、
  localhost 中继地址展开）；频道分组、上下键换台、A/START/Return 呼出频道抽屉。
  直播源页可「批量测速直播源」：自动停用读不出频道的源，可一键恢复；全部失败不停用。
- 主菜单的 B：返回首页后再按一次，弹「退出 TVBox 影视？」确认窗，默认焦点在「取消」。

完整按键、菜单、导入和故障排查见 [docs/USAGE.md](docs/USAGE.md)。

## 设计思路（一句话版）

1. **UI 与播放器分进程**：UI 发起播放后把 `play.spec.json` 写好并退出 Qt 进程；
   `launch.sh` 看到 spec 就启动 `player_runner.py`（mpv），播放完写 `play_result.json`，
   删 spec 后重新进入 UI。Qt 进程退出时不占内存，mpv 可以独占屏幕/硬解资源；
   不会出现 Qt 控件和视频窗口互相抢 framebuffer / SDL 的问题。
2. **数据层用纯标准库**：`tvbox_core/` 只靠 `urllib`、`http.server`、`threading` 等。
   UI 里启动一个只监听 `127.0.0.1` 的 JSON API（18765 起找空闲端口），
   所有慢请求在 HTTP 工作线程或 UI 的 `_start_async` 线程里跑，主线程只画界面。
3. **硬解交给 FFmpeg + mpv**：`player/kodilib` 里是带 RKMPP 的 FFmpeg 4.4
   （`h264_rkmpp`、`hevc_rkmpp` 等），`player/mpvlib` 补 SDL/libass 等依赖；
   启动 mpv 时设好 `LD_LIBRARY_PATH` 并用 `--hwdec=rkmpp-copy --vo=sdl`。
4. **本地 MediaProxy 补 TLS 和 HLS**：Kodi 的 FFmpeg 没有 TLS，也不方便给每个源带
   Referer/UA；所以 mpv 只读本机 HTTP 代理。代理用 Python urllib 拉远端 HTTPS，
   把 HLS 清单里的 URI/Key/Init 全部改写成本机 `/p?u=...` 地址。
5. **广告牌式 OSD 用 ASS 矢量**：mpv 的 `osd-overlay(ass-events)` 支持二维图形；
   播放器控制卡、旋转点等待卡、进度条、频道选择抽屉、频道 banner 都是
   `player_runner.py` 里 `_ass_*` 函数现场拼出来的 ASS，不依赖字体 UI 控件。
6. **轻量是有意的**：原 QtWebEngine 网页版 runtime 约 470MB；现在裁到约 96MB
   （只留 QtCore/QtGui/QtWidgets 的 ELF NEEDED 闭包、linuxfb/offscreen 插件、
   Python 标准库和实际用到的扩展）。不引入 Electron/Node/QuickJS/Java。

更详细的模块边界：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。
硬件解码的调用链、启动参数和验证日志：[docs/HARDWARE_DECODE.md](docs/HARDWARE_DECODE.md)。

## 硬解调用速览

```text
launch.sh
  → pyqt-launch.sh tvbox.py              # UI；用户点播放
  → data/run/play.spec.json             # API 写好 spec，UI 退出
  → player_runner.py
      LD_LIBRARY_PATH = player/kodilib : player/mpvlib : /usr/lib : /lib
      player/mpv --no-config --fullscreen --hwdec=rkmpp-copy --vo=sdl \
        --cache=yes --demuxer-readahead-secs=30 --network-timeout=20 \
        --input-ipc-server=/tmp/tvb-mpv-<pid>.sock --playlist=...
      # 实际日志：Using hardware decoding (rkmpp-copy)
  → data/run/play_result.json → 回 tvbox.py
```

- 硬解是 **FFmpeg 的 RKMPP 解码器** 通过 mpv 调用，不是自己写 RKMPP API。
- `rkmpp-copy` 会把解码帧复制到通用内存，再由 SDL 输出；不是 DRM prime 零拷贝。
- 没有自动软件解码回退；参数固定是 `rkmpp-copy`。
- 回调、探测属性（`hwdec-current`、`video-codec`）和常见坑都写在
  [docs/HARDWARE_DECODE.md](docs/HARDWARE_DECODE.md)。

## 仓库结构

```text
src/app/TVBox/
  tvbox.py                原生入口（QtCore/QtGui/QtWidgets）
  tvbox_native.py         单窗口 QWidget/QPainter UI、路由、焦点、键盘
  player_runner.py        独立 mpv 进程、IPC、ASS OSD、MediaProxy 接入
  ime.py                  中文软键盘 + miyoo-inputd 事件桥
  launch.sh               停 MainUI → UI ↔ player 循环 → 恢复 MainUI
  pyqt-launch.sh          精简 runtime 环境（PYTHONHOME、linuxfb、fontconfig）
  assets/version.json     版本/玩家/解码信息
  assets/sources_seed.json  空模板（这里没有真实源）
  tvbox_core/             纯标准库：config_parser、maccms、importer、engine、
                          store、live、mediaproxy、server、txt_subs
tests/                    离线测试：test_core.py + test_batch_probe.py
docs/                     架构、硬解、使用、调研、更新记录
```

**未放进 Git**：`runtime/`（96MB PyQt5）、`player/`（mpv + FFmpeg + 插件库）、
`fonts/`、`bin/miyoo-inputd` 和生成的数据。这些都在 GitHub Release 的 zip 里；
源码仓库只放可读、可审阅的 Python/shell 代码、测试和文档。

## 测试

```sh
python tests/test_core.py
python tests/test_batch_probe.py
```

20 个离线测试全部通过；不会发任何真实网络请求，也不依赖源数据。

## 已知限制

- 只实现了 MacCMS type 0/1；Spider（type 3/Java/JS/Python）、加密订阅未实现。
- 直播的 `lives` 支持普通 http(s) 的 M3U/TXT；type3/内嵌 SDK 源不会显示。
- 「批量测速直播源」测的是**直播源入口**（能否拉取并解析出频道），不是逐台测视频流。
- EPG JSON/XMLTV 解析与 `/api/live/epg` 已有；v2.4.0 的 UI 尚未做节目单浏览器。
- 直播频道是否稳定取决于源站：会受地域、CDN、时效影响；换台会做短超时与坏主机跳过，
  出错时留在原台并提示。
- 不提供、不存储、不转存任何影视内容；本程序只解析用户自行提供的公开接口。

## 许可与致谢

本仓库原创代码以 MIT License 发布，见 [LICENSE](LICENSE)；
第三方库和运行时的许可仍归各自作者，见 [docs/CREDITS.md](docs/CREDITS.md)。
参考与调研：
- [PandaTv 调研](docs/PANDATV_RESEARCH.md)
- [v2.4.0 更新记录](CHANGELOG.md)
