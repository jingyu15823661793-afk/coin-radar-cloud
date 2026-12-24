# -*- coding: utf-8 -*-
"""推送文案里的「历史同档参考」一行（只做展示，不参与任何推送判定）。

数据来源：v4.2 能推送且有完整结果的 4,070 个老币（新币雷达_推送加概率_数据分析与方案.md）。
倍数定义：推送那一刻的价格 -> 首日最高价（涨100% = 摸到2倍）。
分档只用推送那一刻已知信息；数字取「后半段」与「最近10天」中的保守值，避免夸大。
更新记录：2026-12-24 首次计算，之后可用云端新存档定期重算。
"""
import math

VERSION = "prob-20261224"
NOTE = "（按推送价算当天最高价；历史统计不是预测，不保证买得到卖得到）"

TIERS = {
    "cold": ("起步<5000U且毕业≥5分钟，1521个老币",
             "约85%摸到2倍、约83%摸到3倍、约65%摸到10倍、约3~4%摸到100倍"),
    "cheap": ("起步5000~1万U，1016个老币",
              "约97%摸到2倍、约89%摸到3倍、约19%摸到10倍、不到1%摸到100倍"),
    "mid": ("起步1万~1.5万U，698个老币",
            "约87%摸到2倍、约49%摸到3倍、约5~6%摸到10倍、不到1%摸到100倍"),
    "high": ("起步1.5万~2.2万U，723个老币",
             "约74%摸到2倍、约41~43%摸到3倍、约4%摸到10倍、不到1%摸到100倍"),
    "gray": ("灰区老币112个，表现忽高忽低", "不报百分比"),
}


def f(v):
    try:
        if v is None or v == "":
            return None
        x = float(v)
        return x if math.isfinite(x) else None
    except Exception:
        return None


def tier_key(mcap5, grad_s, gray=False):
    """与 5 档统计完全一致的归类；灰区或数据不全返回 gray / None。"""
    m = f(mcap5)
    g = f(grad_s)
    if gray or (m is not None and m > 22000):
        return "gray"
    if m is None:
        return None
    if m < 5000:
        return "cold" if (g is not None and 300 <= g <= 86400) else "gray"
    if m < 10000:
        return "cheap"
    if m < 15000:
        return "mid"
    return "high"


def reference_line(mcap5, grad_s, gray=False):
    """返回可拼进推送的一行历史同档参考文案。"""
    k = tier_key(mcap5, grad_s, gray)
    if k is None:
        return ""
    desc, nums = TIERS[k]
    return f"历史同档参考（{desc}）：{nums}{NOTE}"


if __name__ == "__main__":
    for label, m, g, gray in [
        ("冷启动", 3200, 18000, False),
        ("便宜档", 8200, 900, False),
        ("中段", 12000, 2400, False),
        ("偏贵档", 19000, 3600, False),
        ("灰区", 19000, 250, True),
        ("无市值", None, 3600, False),
    ]:
        print(label, "->", tier_key(m, g, gray), "|", reference_line(m, g, gray))
