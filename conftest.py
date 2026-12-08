"""pytest 引导：保证以 `python -I` 运行时也能导入 app 包。"""
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
