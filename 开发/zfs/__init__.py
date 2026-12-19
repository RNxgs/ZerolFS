# -*- coding: utf-8 -*-
"""ZerolFS 3.x 后端包：FastAPI + Uvicorn 外壳，业务核心复用上一代核心模块。"""
import sys
from pathlib import Path

_DEV_DIR = str(Path(__file__).resolve().parent.parent)
if _DEV_DIR not in sys.path:
    sys.path.insert(0, _DEV_DIR)

__version__ = "3.0.0"
