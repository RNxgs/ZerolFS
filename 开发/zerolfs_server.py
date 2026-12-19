#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 初柊
"""ZerolFS 3.x 后端入口（FastAPI + Uvicorn）。业务核心复用 开发\\zerolfs.py。"""
import sys
from pathlib import Path

_DEV = str(Path(__file__).resolve().parent)
if _DEV not in sys.path:
    sys.path.insert(0, _DEV)

from zfs.server import main  # noqa: E402

if __name__ == "__main__":
    main()
