# 致谢与第三方许可

这个项目只在设备本地解析用户提供的公开 TVBox 配置。它不包含、也不分发任何影视内容、
订阅列表或片源地址。公开仓库的自有 Python/shell 代码用 MIT（见 [`LICENSE`](../LICENSE)）。

Release zip 还会带上以下第三方软件/运行时，它们不在源码 Git 仓库中，适用各自的许可证：

- **mpv 0.34** — GPLv2+；https://mpv.io/
- **FFmpeg 4.4 + RKMPP 解码器**（Kodi 19.4 的构建）— 按其 LGPL/GPL 配置；
  含 `h264_rkmpp`/`hevc_rkmpp` 等；https://ffmpeg.org/ ，https://kodi.tv/
- **SDL2 / libass / luajit / 其他 mpv 依赖** — 各自许可证；
  如 https://www.libsdl.org/ 、https://github.com/libass/libass
- **PyQt5 / Qt 5** — GPLv3 / 商业许可；https://riverbankcomputing.com/software/pyqt/
  ，https://www.qt.io/
- **Python 3.9** — PSF License；https://www.python.org/
- **文泉驿微米黑（WenQuanYi Micro Hei）** — GPLv2 with font embedding exception；
  http://wenq.org/
- **miyoo-inputd / Miyoo Flip stock firmware components** — 原设备固件自带的输入桥，
  本项目通过其 Unix socket 协议与其交互，不重新分发固件本身（发布 zip 带的是启动需要的
  设备侧小工具副本，按原厂条款使用）。
- **Miyoo Flips QtBrowser 中文键盘思路** — 同一作者的早期 Miyoo Flip QtBrowser 项目的
  自写键盘/输入法代码；`ime.py` 已针对原生 UI 改写。

## 调研与参考（非代码拷贝）

- **PandaTv** — https://github.com/7788dev/PandaTv （MIT）。参考其源线路优先级/回退思想、
  直播 M3U/TXT 解析格式、`↑↓` 换台与 A 频道抽屉的交互；没有复制其实现代码。
  详见 [PANDATV_RESEARCH.md](PANDATV_RESEARCH.md)。
- **TVBox / FongMi / CatVod 配置格式** — 只使用其公开的数据模型与兼容格式。
- **tv-tools** — 订阅解析的 8 位随机码 + `**` + Base64 编码格式参考其公开实现。

本仓库不包含上述项目下载的测试包、截图抓取或用户订阅。Release 的第三方二进制许可
以随包文件/相应上游许可证为准；若再分发请保留对应许可证与版权声明。
