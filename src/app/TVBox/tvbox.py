#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TVBox 影视 for Miyoo Flip — 轻量原版 QtWidgets 入口。

旧的 QtWebEngine/网页界面已归档到 src/legacy_web/，旧体验包仍保留为
TVBox 尝鲜版-MiyooFlip-v1.0.0-with-subs.zip（不要删）。
本入口只加载 tvbox_native（QtCore/QtGui/QtWidgets），不导入 QtWebEngine。
"""
from tvbox_native import main

if __name__ == "__main__":
    main()
