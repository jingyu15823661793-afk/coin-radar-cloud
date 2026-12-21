#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
持续上涨线回测：用线上真实 K 线（GeckoTerminal/DexScreener）算假信号率。
假信号定义：触发后 1h 内 max(high,close)/触发价 - 1 < 5%。
数据：复用 bt_prepush_gt_cache.json 已抓的真实 K 线，并对 AM2oB 单独线上补抓。
"""
import os
import sys
import json
import time
import urllib.request
from datetime import datetime, timezone, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import steady_rise_lane as sr

CACHE = os.path.join(BASE, "bt_prepush_gt_cache.json")
OUT = os.path.join(BASE, "bt_steady_rise_result.json")
UA = {"User-Agent": "Mozilla/5.0 (compatible; SteadyRiseBT/1.0)", "Accept": "application/json"}
JST = timezone(timedelta(hours=9))
AM2OB = "AM2oBvvAkFhpLEbxH8vzmGZrxTVkqugHat9KEanUpump"
POOL_AM2OB = "DVxnz3AK2ihL9KGoARHZzmefqPjYNvfaY38YU4Ug2ckX"


def get(url, timeout=45):
    return json.load(urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout))


def fetch_gt(pool):
    d = get(f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/minute"
            "?aggregate=5&limit=1000")
    arr = (d.get("data") or {}).get("attributes", {}).get("ohlcv_list") or []
    rows = []
    for r in arr:
        try:
            c = float(r[4] or 0)
            if c <= 0:
                continue
            rows.append([int(r[0]), float(r[1] or c), max(float(r[2] or c), c),
                         float(r[3] or c), c, float(r[5] or 0)])
        except Exception:
            continue
    return sorted(rows, key=lambda x: x[0])


def peak_after(ohlcv, ts, horizon=3600):
    peak = 0.0
    pt = None
    for r in ohlcv:
        if ts < r[0] <= ts + horizon:
            p = max(r[2], r[4])
            if p > peak:
                peak, pt = p, r[0]
    return peak, pt


def replay(ohlcv, base_px=None):
    """逐桶回放：每个时点用截至该点的 K 线判定，返回所有首次触发点。"""
    sigs = []
    last_ts = None
    for i in range(sr.MIN_BARS, len(ohlcv) + 1):
        ok, det = sr.check_steady_rise(ohlcv[:i], base_px)
        if not ok:
            continue
        ts = det.get("ts_sec")
        if not ts or ts == last_ts:
            continue
        sigs.append({"ts": ts, "detail": det})
        last_ts = ts
    return sigs


def main():
    cache = json.load(open(CACHE, encoding="utf-8"))
    cands = cache.get("candidates", [])
    pools = cache.get("pools", {})
    oh = cache.get("ohlcv", {})

    tests = []
    for c in cands:
        m = c["mint"]
        p = pools.get(m)
        rows = oh.get(p) or []
        if len(rows) >= sr.MIN_BARS:
            tests.append({"mint": m, "day": c.get("_day"), "rows": rows, "base_px": None, "label": "sample"})

    # AM2oB 线上补抓（真实）
    try:
        am_rows = fetch_gt(POOL_AM2OB)
        tests.append({"mint": AM2OB, "day": "2026-12-22", "rows": am_rows,
                      "base_px": 28429.0 / 1e9, "label": "AM2oB(目标样本)"})
        print(f"[AM2oB] 线上补抓 {len(am_rows)} 根真实K线")
    except Exception as e:
        print(f"[AM2oB] 补抓失败 {type(e).__name__}")

    rows_out = []
    for t in tests:
        ohlcv = t["rows"]
        sigs = replay(ohlcv, t["base_px"])
        if not sigs:
            continue
        for s in sigs:
            ts = s["ts"]
            px = s["detail"]["price"]
            peak, pts = peak_after(ohlcv, ts, 3600)
            gain = (peak / px - 1) if peak else None
            rows_out.append({
                "mint": t["mint"], "day": t["day"], "label": t["label"],
                "signal_jst": datetime.fromtimestamp(ts, JST).strftime("%Y-%m-%d %H:%M"),
                "trigger_price": px, "peak_1h": peak,
                "gain_1h_pct": round(gain * 100, 2) if gain is not None else None,
                "fake": bool(gain is not None and gain < sr.FAKE_GAIN_PCT),
                "detail": s["detail"], "bars": len(ohlcv),
            })

    total = len(rows_out)
    fake = sum(1 for r in rows_out if r["fake"])
    real = [r["gain_1h_pct"] for r in rows_out if r["gain_1h_pct"] is not None]
    summary = {
        "rule": "steady_rise_v0_backtest_only",
        "candidates_with_bars": len(tests),
        "signals": total,
        "fake_signals": fake,
        "fake_rate": round(fake / total, 4) if total else None,
        "median_gain_1h_pct": round(sorted(real)[len(real)//2], 2) if real else None,
        "definition": "假信号=触发后1h内最高价/触发价-1 < 5%",
        "note": "线上真实K线回放；样本量受K线可得性限制，仅作方向判断，未上线。",
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump({"summary": summary, "rows": rows_out}, f, ensure_ascii=False, indent=2)

    print("\n=== 持续上涨线回测（假信号率）===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("\n触发明细：")
    for r in rows_out[:30]:
        print(f"{r['signal_jst']:<16} {r['mint'][:12]:<12} "
              f"价 {r['trigger_price']:.3g} → 1h峰 {r['peak_1h']:.3g} "
              f"= {r['gain_1h_pct']}% {'假' if r['fake'] else '真'} | "
              f"涨{r['detail']['rise_x']}x/{r['detail']['up_bars']}根 | {r['label']}")
    print(f"\n结果：{OUT}")


if __name__ == "__main__":
    main()
