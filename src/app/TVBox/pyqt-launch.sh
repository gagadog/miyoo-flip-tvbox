#!/bin/sh
# TVBox 影视 — 轻量原生 QtWidgets 运行时启动脚本（不再需要 QtWebEngine）
# 优先用 App 自带的精简 runtime；没有时退回 QtBrowser 的 runtime。
DIR=$(cd "$(dirname "$0")" && pwd)
RT="$DIR/runtime"
if [ ! -x "$RT/pyqt5/bin/python3" ]; then
    RT="/mnt/sdcard/App/QtBrowser/runtime"
fi
PY="$RT/pyqt5"

export HOME="$DIR/home"
mkdir -p "$HOME"

export LD_LIBRARY_PATH="$PY/lib:/usr/lib"
export PYTHONHOME="$PY/python"
export PYTHONPATH="$PY/python/lib/python3.9/site-packages:$PY/python/lib/python3.9"
export PYTHONDONTWRITEBYTECODE=1

export QT_PLUGIN_PATH="$PY/lib/qt5/plugins"
export QT_QPA_PLATFORM_PLUGIN_PATH="$PY/lib/qt5/plugins/platforms"
: "${QT_QPA_PLATFORM:=linuxfb:fb=/dev/fb0}"
export QT_QPA_PLATFORM

export XDG_RUNTIME_DIR=/tmp/xdg-tvbox
mkdir -p "$XDG_RUNTIME_DIR"
chmod 700 "$XDG_RUNTIME_DIR"

# Qt Widgets 的字体直接从 App 的 fonts/ 目录取（QtWebEngine 的字体目录已随裁剪去掉）
FCF="$DIR/fonts/fonts.conf"
mkdir -p "$DIR/fonts"
cat > "$FCF" <<EOF
<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "fonts.dtd">
<fontconfig>
  <dir>$DIR/fonts</dir>
  <cachedir>/tmp/fc-cache-tvbox</cachedir>
  <match target="pattern">
    <test qual="any" name="family"><string>sans-serif</string></test>
    <edit name="family" mode="assign" binding="strong"><string>WenQuanYi Micro Hei</string></edit>
  </match>
</fontconfig>
EOF
export FONTCONFIG_FILE="$FCF"
mkdir -p /tmp/fc-cache-tvbox

SCRIPT="${1:-$DIR/tvbox.py}"
exec "$PY/bin/python3" "$SCRIPT" "$@"
