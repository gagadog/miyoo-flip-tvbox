# 如何调用 RK3566 的硬件解码

本文只讲本项目实际走通的链路和参数，不把 RKMPP 说成自己重写的解码器。

## 结论

Miyoo Flip（RK3566）上，本程序把视频解码交给 **Kodi 19.4 自带的 FFmpeg 4.4 RKMPP**
解码器，控制与渲染由 **mpv 0.34** 完成。我们只用命令行与 JSON IPC，没有直接调用
RKMPP 的 C API。

- 复用库：`src/app/TVBox/player/kodilib/`
  - `libavcodec.so.58` 等 8 个 Kodi FFmpeg 4.4 库；
  - 库里有 `h264_rkmpp`、`hevc_rkmpp`、`mpeg2_rkmpp`、`mpeg4_rkmpp`、`vp8_rkmpp`、
    `vp9_rkmpp` 等解码器（FFmpeg 配置里 `--enable-rkmpp --enable-libdrm`）。
- 补充库：`src/app/TVBox/player/mpvlib/`（libass、luajit、SDL helpers 等 mpv 依赖）。
- 可执行文件：`src/app/TVBox/player/mpv`（aarch64）。
- 实际硬解参数：`--hwdec=rkmpp-copy`。
- 实际视频输出：`--vo=sdl --fullscreen`。

## 启动参数（`player_runner.py`）

`Player.run()` 先写一个本地 `playlist.m3u`（每个集/频道都换成 MediaProxy 的
`http://127.0.0.1:<port>/p?u=...`），然后以原始 `subprocess.Popen` 启动：

```text
player/mpv
  --no-config --fullscreen
  --hwdec=rkmpp-copy
  --vo=sdl
  --msg-level=all=info --terminal=no --input-terminal=no
  --input-default-bindings=no --osc=no --load-scripts=no --ytdl=no
  --cache=yes --demuxer-readahead-secs=30 --cache-pause-wait=0.5
  --network-timeout=20                # VOD；直播用 5 秒
  --osd-level=1 --osd-duration=2500 --osd-align-x=center --osd-align-y=center
  --osd-font=WenQuanYi Micro Hei --sub-font=WenQuanYi Micro Hei
  --sub-auto=no
  --input-ipc-server=/tmp/tvb-mpv-<pid>.sock
  --log-file=data/run/mpv.log
  --playlist=data/run/playlist.m3u --playlist-start=<当前集下标>
  [--start=<续播秒数，>3 才加>] [--geometry=640x480 或 fb virtual_size]
```

环境变量（**不继承 Qt 的 runtime 路径**）：

```sh
LD_LIBRARY_PATH=<TVBox>/player/kodilib:<TVBox>/player/mpvlib:/usr/lib:/lib:/usr/local/lib
HOME=<TVBox>/data/playerhome
# 删掉 QT_QPA_PLATFORM / PYTHONHOME / SDL_VIDEODRIVER，避免 Qt 的 linuxfb 影响 SDL
```

顺序原因：`kodilib` 必须在前，mpv 和 FFmpeg 才能找到 RKMPP 的 `h264_rkmpp`/`hevc_rkmpp`
解码器；`mpvlib` 补 libass/luajit/SDL 等依赖；最后才是系统库。网络、HLS、HTTPS 都在
本机 MediaProxy 做，Kodi FFmpeg 不需要自带 TLS。

## 为什么是 `rkmpp-copy` 而不是 `rkmpp`

`--hwdec=rkmpp-copy` 是 mpv 的「RKMPP 解码 + 把帧复制到普通内存」模式。之后 SDL 的
视频输出把帧画到屏幕；不是 DRM prime 零拷贝。我们用 `--vo=sdl`（在全屏 KMS/DRM 上
输出）而不是让 Qt 来渲染，所以复制模式最稳。RKMPP 解码器本身由 FFmpeg 4.4 选择与
管理。

- 没有软件解码自动回退：参数固定是 `rkmpp-copy`，不支持就显示失败。
- 不修改运行时窗口系统；`--no-config` 避免用户的全局 mpv 配置干扰。
- 不含录像、下载、DRM 绕过。所有媒体都是用户自己提供的公开接口。

## 怎么确认硬解在跑

1. mpv 日志（`App/TVBox/data/run/mpv.log`）：
   ```text
   [ ...][i][vd] Using hardware decoding (rkmpp-copy).
   ```
2. `player_runner.py` 用 mpv JSON IPC 查询 `hwdec-current`、`video-codec`、
   `audio-codec`，结果写进 `data/run/play_result.json` 的 `hwdec`，
   并检查 mpv 日志的 `Using hardware decoding (rkmpp` 填 `hwdec_from_log`。
3. 真机验证结果：`hwdec=rkmpp-copy`，`hwdec_from_log=rkmpp`，H.264/H.265 实际出画面。
   旧性能问题的修复点包括 `--demuxer-readahead-secs=30` 和 MediaProxy 的 VOD 分片预取。

## 本项目的媒体链路

```text
集/频道 URL (http/https)
  → MediaProxy（127.0.0.1，随机端口）
      用 urllib 拉源；HLS 清单里的 variant/segment/key/init 都改写成 /p?u=...
      VOD: 30s readahead + 64MB LRU 预取；直播: live_mode 不缓存、不预取
  → http://127.0.0.1:<port>/p?u=...
  → mpv --hwdec=rkmpp-copy --vo=sdl
      demux → FFmpeg h264_rkmpp/hevc_rkmpp → 帧拷贝到内存 → SDL 全屏 → 屏幕
  → mpv IPC（socket）←→ player_runner.py（查询状态 / 发命令 / ASS OSD）
```

## 播放器交互的调用链

- **A**：打开图形控制卡（进度条、播放/暂停、快退/快进、倍速）。
  控制卡是 `osd-overlay` 的 `ass-events` 矢量，不是 Qt 控件，也不是 show-text 文本。
- **B**：关闭面板；没有面板时退出播放器回 UI。`player_runner` 向 mpv 发 `quit`，
  并启用 quit watchdog（默认 0.8 秒后 terminate，再 0.6 秒 kill；强制退出 0.3 秒 grace），
  避免直播流收尾时 mpv 不回应导致设备卡在播放器。结果仍记 `exit=user|force`。
- **直播换台**：同一个 mpv 进程里 `playlist-play-index <n>`，不重新启动 provider；
  换台前做候选 host 的短暂 GET 预检，坏 host 缓存跳过；直播网络超时 5 秒。
- **截图**：`screenshot-to-file ... window`；某些源没有可用视频帧时截图可能失败。
- mpv 查询周期：正常约 0.6 秒；面板打开/缓冲/起始等待时约 0.25 秒。

## 已遇到的坑

- 旧 `demuxer-readahead-secs=1` + 2 秒 HLS 分片会周期性欠载；现在 30 秒 + 预取。
- FFmpeg 4.4 没有 TLS，HTTPS 必须先经 Python MediaProxy；MediaProxy 对中文路径的 URL
  也要 IDNA + percent-encode（否则 urllib 在 `ascii` 编码时直接报错）。
- 某些源返回的“集数 URL”是 HTML 播放页（`/play/`、`/share/`）而不是 m3u8，不能直接给
  mpv；`maccms.is_direct_media_url` 会标记直链，`/api/play` 在同集选可直放线路。
- mpv 的 HLS 有时报 `decode_slice_header error` 或清单窗口不推进：这是源/媒体本身的问题。
  live 页面做源级测速和快速回退，但不能保证每个频道任何时刻都能播放。
- `--vo=sdl` 下不要把 Qt 窗口同时叠在 mpv 上；UI 先退出，播放器独占显示，回来时再由
  launch.sh 重启 UI。

## 许可证

这些第三方二进制在 GitHub Release 的 zip 内由各自许可证约束，不在源码 Git 仓库中：
FFmpeg/Kodi 库、mpv、PyQt5、Qt5、WenQuanYi Micro Hei 字体及其他 mpv 依赖。
项目自有 Python/shell 代码为 MIT（见 LICENSE），详见 `docs/CREDITS.md`。
