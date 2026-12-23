#!/bin/sh
# TVBox 影视 — 独立 SD 卡 App 启动器（Miyoo Flip 原版系统）
# 停 MainUI → 运行 PyQt5 UI（循环）→ 如有选集请求用 RKMPP 硬解播放 →
# 播完回到 UI → 最终恢复原版 MainUI。
trap '' HUP

DIR=$(cd "$(dirname "$0")" && pwd)
LOG="$DIR/tvbox.log"
log() { echo "[$(date +%H:%M:%S)] $*" >> "$LOG"; }

if [ -z "$TVBOX_DETACHED" ]; then
    export TVBOX_DETACHED=1
    exec setsid "$0" "$@"
fi

export PATH=/usr/local/sbin:/usr/local/bin:/sbin:/bin:/usr/sbin:/usr/bin
log "===== TVBox launch (cwd=$PWD) ====="
if pgrep -f "$DIR/tvbox.py" >/dev/null 2>&1; then
    log "已有实例，忽略"
    exit 0
fi

# 清理上次异常掉线留下的、没有结果文件的播放请求
if [ -f "$DIR/data/run/play.spec.json" ] && [ ! -f "$DIR/data/run/play_result.json" ]; then
    rm -f "$DIR/data/run/play.spec.json"
fi

# ---- 停原版 UI（与 QtBrowser 的成熟流程一致）-----------------------------
/etc/init.d/S60mainui stop >/dev/null 2>&1
i=0
while [ $i -lt 30 ]; do
    for p in $(pgrep -f runmiyoo 2>/dev/null); do kill -9 "$p" 2>/dev/null; done
    killall -9 MainUI >/dev/null 2>&1
    if ! pgrep -f runmiyoo >/dev/null 2>&1 && ! pgrep MainUI >/dev/null 2>&1; then
        break
    fi
    sleep 0.2
    i=$((i+1))
done
sleep 1
log "UI 已停"

for c in /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do
    echo performance > "$c" 2>/dev/null
done
touch /tmp/stay_awake

chmod +x "$DIR/bin/miyoo-inputd" "$DIR/player/tvplay" "$DIR/player/mpv" \
         "$DIR/launch.sh" "$DIR/pyqt-launch.sh" 2>/dev/null
[ -f "$DIR/runtime/pyqt5/bin/python3" ] && chmod +x "$DIR/runtime/pyqt5/bin/python3" 2>/dev/null
[ -f "$DIR/runtime/pyqt5/lib/qt5/libexec/QtWebEngineProcess" ] && chmod +x "$DIR/runtime/pyqt5/lib/qt5/libexec/QtWebEngineProcess" 2>/dev/null

# ---- 手柄桥（沿用 QtBrowser 的 miyoo-inputd，socket 协议不变）------------
killall miyoo-inputd >/dev/null 2>&1
"$DIR/bin/miyoo-inputd" >> "$LOG" 2>&1 &
INPUT_PID=$!

# ---- 找运行时：优先 App 自带的完整包；没有就用 QtBrowser 的运行时 --------
if [ -x "$DIR/runtime/pyqt5/bin/python3" ]; then
    RT="$DIR/runtime"
else
    RT="/mnt/sdcard/App/QtBrowser/runtime"
fi
PY="$RT/pyqt5"
PYBIN="$PY/bin/python3"
if [ ! -x "$PYBIN" ]; then
    log "没有可用的 PyQt5 运行时（$PYBIN）；请安装完整包或 QtBrowser"
    kill $INPUT_PID 2>/dev/null
    rm -f /tmp/stay_awake
    HOME=/root setsid /usr/miyoo/bin/runmiyoo.sh >/dev/null 2>&1 </dev/null &
    exit 1
fi

# ---- 主循环：UI → (播放器 → UI)* ------------------------------------------
while :; do
    T0=$(date +%s)
    "$DIR/pyqt-launch.sh" "$DIR/tvbox.py" >> "$LOG" 2>&1
    rc=$?
    # Test-only automation env must not leak into the player, the next UI
    # session, or the restored MainUI (it inherited once after a test run).
    unset TVBOX_AUTOMATION TVBOX_SHOT TVBOX_ALLOW_SHOT TVBOX_SHOT_AT TVBOX_DEBUG_UI TVBOX_UI_SCALE
    log "TVBox UI 退出 rc=$rc 运行 $(( $(date +%s) - T0 )) 秒"
    if [ -f "$DIR/data/run/play.spec.json" ]; then
        log "---- 启动硬解播放器 ----"
        # pyqt-launch.sh sets the PyQt runtime's PYTHONHOME/LD_LIBRARY_PATH (the
        # runtime Python is not on PATH); player_runner.py resets the child
        # player env to Kodi FFmpeg + mpvlib itself.
        "$DIR/pyqt-launch.sh" "$DIR/player_runner.py" >> "$DIR/player.log" 2>&1
        log "播放器返回 rc=$?，重新进入 TVBox UI"
        continue
    fi
    if [ "$rc" = "42" ]; then
        log "显示状态变化，重开 UI"
        continue
    fi
    break
done

log "恢复原版 UI"
kill $INPUT_PID 2>/dev/null
killall miyoo-inputd >/dev/null 2>&1
rm -f /tmp/stay_awake
for p in $(pgrep -f runmiyoo 2>/dev/null); do kill -9 "$p" 2>/dev/null; done
killall -9 MainUI >/dev/null 2>&1
sleep 1
env -u TVBOX_DETACHED -u QT_QPA_PLATFORM -u QT_PLUGIN_PATH -u QTWEBENGINE_CHROMIUM_FLAGS \
    -u QTWEBENGINEPROCESS_PATH -u QTWEBENGINE_RESOURCES_PATH -u QTWEBENGINE_LOCALES_PATH \
    -u PYTHONHOME -u PYTHONPATH -u XKB_CONFIG_ROOT -u LD_LIBRARY_PATH -u FONTCONFIG_FILE \
    -u TVBOX_AUTOMATION -u TVBOX_SHOT -u TVBOX_ALLOW_SHOT -u TVBOX_SHOT_AT -u TVBOX_DEBUG_UI -u TVBOX_UI_SCALE \
    HOME=/root setsid /usr/miyoo/bin/runmiyoo.sh >/dev/null 2>&1 </dev/null &
exit $rc
