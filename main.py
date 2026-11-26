#!/usr/bin/env python3
"""冷柜 ColdLocker —— 把正本原样冻进移动硬盘。

程序入口。直接运行会进入交互菜单：
    python main.py

也可以当命令行工具用：
    python main.py analyze
    python main.py sync -y
    python main.py update
详见 README.md 或 python main.py --help。
"""

from __future__ import annotations

import sys
from pathlib import Path

# 单文件运行（python main.py）时把脚本目录放进搜索路径；
# PyInstaller 打包后不需要，__file__ 指向的是临时解包目录。
if not getattr(sys, "frozen", False):
    _HERE = Path(__file__).resolve().parent
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))

from rtool.app import main  # noqa: E402  (必须在 sys.path 调整之后导入)

if __name__ == "__main__":
    sys.exit(main())
