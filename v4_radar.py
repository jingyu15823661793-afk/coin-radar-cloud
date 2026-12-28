# -*- coding: utf-8 -*-
"""v4.7 推送入口已停用（2026-12-29 用户拍板：改用新系统 v5，按新系统运行）。

本文件保留为薄入口：radar.yml 每 5 分钟调 `python v4_radar.py --live/--dry`，
现在统一转调 v5_radar.py（出生5分记价 -> 10分主判合格即推 -> 15分轻复核；10分市值 1000~5000U）。
旧 v4.7 代码在 git 历史里（本文件 2026-12-29 之前的版本），对应 rules_v4.py 仍保留不改，随时可回滚。
"""
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)
import v5_radar  # noqa: E402

if __name__ == "__main__":
    v5_radar.main()
