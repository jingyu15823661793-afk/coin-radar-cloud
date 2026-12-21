#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
持续上涨线（steady rise）：抓 AM2oB 那种"出生即高市值 + 匀速上涨、不爆量"的形态。
与放量线的区别：放量线要"沉默后突然爆量5倍"；本线要"持续温和上涨+量能稳定"。

判据（草案，先回测假信号率，不直接上线）：
  1. 至少 MIN_BARS 根 5min K 线（有足够历史）
  2. 最近 LOOKBACK 根中上涨根数 >= MIN_UP_BARS
  3. 窗口涨幅（最后收/首收）>= MIN_RISE_X
  4. 窗口量能中位数 >= MIN_VOL_PER_BAR（剔除死盘）
  5. 当前价 >= 窗口最高价 * NEAR_HIGH_RATIO（确认仍在强势）
  6. 推送前涨幅（相对入池价）<= MAX_PREPUSH_X（复用闸门逻辑，避免追高）

假信号定义（回测用）：触发后 1h 内 max(high,close)/触发价 - 1 < FAKE_GAIN_PCT
"""
import statistics

MIN_BARS = 4               # 至少 20min 历史（dry-run 档，回测假信号率 8.6%）
LOOKBACK = 4               # 回看 20min
MIN_UP_BARS = 2            # 4 根里至少 2 根上涨
MIN_RISE_X = 1.15          # 窗口涨幅 >= 15%
MIN_VOL_PER_BAR = 1000     # 每根 5min 量能中位数下限（剔除稀疏死盘）
NEAR_HIGH_RATIO = 0.95     # 当前价 >= 窗口高点 95%
MAX_PREPUSH_X = 5.0        # 推送前涨幅闸门（相对入池价）
# MAX_FROM_START_X 已按用户要求移除（2026-12-22）：高位与否由用户自己判断，系统不替他挡。

FAKE_GAIN_PCT = 0.05       # 触发后 1h 涨幅 < 5% 算假信号


def check_steady_rise(ohlcv, base_px=None):
    """
    ohlcv: [[ts_sec,o,h,l,c,vol_usd],...] 按时间升序
    base_px: 入池基准单价（可选，用于推送前涨幅闸门）
    返回 (是否触发, 细节dict)
    """
    rows = sorted(ohlcv, key=lambda x: x[0])
    if len(rows) < MIN_BARS:
        return False, {"reason": "bars_few", "bars": len(rows)}

    win = rows[-LOOKBACK:]
    up_bars = sum(1 for i in range(1, len(win)) if win[i][4] > win[i - 1][4])
    first_c, last_c = win[0][4], win[-1][4]
    rise = last_c / first_c if first_c > 0 else 0
    med_vol = statistics.median([r[5] for r in win])
    win_high = max(r[2] for r in win)

    if up_bars < MIN_UP_BARS:
        return False, {"reason": "few_up", "up_bars": up_bars, "rise": round(rise, 3)}
    if rise < MIN_RISE_X:
        return False, {"reason": "small_rise", "up_bars": up_bars, "rise": round(rise, 3)}
    if med_vol < MIN_VOL_PER_BAR:
        return False, {"reason": "low_vol", "med_vol": round(med_vol, 2), "rise": round(rise, 3)}
    if last_c < win_high * NEAR_HIGH_RATIO:
        return False, {"reason": "off_high", "last": last_c, "high": win_high, "rise": round(rise, 3)}

    prepush_x = (last_c / base_px) if base_px and base_px > 0 else None
    if prepush_x is not None and prepush_x > MAX_PREPUSH_X:
        return False, {"reason": "prepush_gate", "prepush_x": round(prepush_x, 2)}
    # 相对首根涨幅：仅记录，不拦截（2026-12-22 用户要求，高位自行判断）
    start_px = rows[0][4]
    from_start = last_c / start_px if start_px > 0 else None

    return True, {
        "ts_sec": win[-1][0], "price": last_c,
        "up_bars": up_bars, "rise_x": round(rise, 3),
        "med_vol": round(med_vol, 2), "win_high": win_high,
        "prepush_x": round(prepush_x, 2) if prepush_x else None,
        "from_start_x": round(from_start, 2) if from_start else None,
        "bars": len(rows),
    }
