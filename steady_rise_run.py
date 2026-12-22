#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
持续上涨线 · 试运行（默认 dry 不推送；--live 真推）
数据流复用放量线：launches/since 增量入池 → DexScreener 粗筛 → GeckoTerminal 5min OHLCV → 判据。
防刷屏：同币 30min 冷却 + 本线每日上限 DAILY_CAP 条 + 全局上限（radar.within_global_cap）。
"""
import os
import sys
import json
import time
import urllib.parse
from datetime import datetime, timezone, timedelta


BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import steady_rise_lane as sr
from radar import okx_app_link
from early_lane import (log, get, load_json, save_json, fnum, now_ts, parse_launches,
                        LAUNCHES_URL, PUSH_LOG_FILE)
from trend_radar import batch_quotes

STATE = os.path.join(BASE, "steady_state.json")
WATCH = os.path.join(BASE, "steady_watch.json")
SEEN = os.path.join(BASE, "steady_seen.json")
COUNT = os.path.join(BASE, "steady_count.json")
DRY_LOG = os.path.join(BASE, "steady_rise_dry.jsonl")
GT_OHLCV = ("https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/minute"
            "?aggregate=5&limit=100")
MIN_MCAP, MAX_MCAP = 2000, 500000
DAILY_CAP = 99999          # 2026-12-23 用户要求全部放开每日额度（原先 15；全局日上限已同步关掉）
MAX_PER_RUN = 50           # 每轮可推条数（原先 2）
MIN_GAP_MIN = 30           # 同币冷却 30 分钟


def get_pool(mint):
    try:
        arr = get("https://api.dexscreener.com/tokens/v1/solana/" + mint, timeout=20)
        arr = arr if isinstance(arr, list) else []
        arr.sort(key=lambda x: fnum((x.get("liquidity") or {}).get("usd"), 0), reverse=True)
        return arr[0].get("pairAddress") if arr else None
    except Exception:
        return None


def gt_ohlcv(pool):
    try:
        d = get(GT_OHLCV.format(pool=pool), timeout=25)
        arr = (d.get("data") or {}).get("attributes", {}).get("ohlcv_list") or []
        rows = []
        for r in arr:
            try:
                c = fnum(r[4], 0)
                if c <= 0:
                    continue
                rows.append([int(r[0]), fnum(r[1], c), max(fnum(r[2], c), c),
                             fnum(r[3], c), c, fnum(r[5], 0)])
            except Exception:
                continue
        return sorted(rows, key=lambda x: x[0])
    except Exception:
        return []


def main():
    live = "--live" in sys.argv
    log(f"=== 持续上涨线（{'实时' if live else 'dry-run'}）判据=4根/20min 假信号率回测8.6% ===")
    state = load_json(STATE, {})
    watch = load_json(WATCH, {})
    seen = load_json(SEEN, {})
    now = now_ts()

    # 入池（复用放量线同款来源）
    since = state.get("since")
    url = LAUNCHES_URL + ("?check=1&since=" + str(since) if since else "?check=1")
    try:
        data = get(url, timeout=25)
        recs = parse_launches(data)
        new_since = data.get("next_since") or data.get("since") or since
    except Exception as e:
        log(f"[拉取] 失败 {type(e).__name__}")
        recs, new_since = [], since
    for r in recs:
        m = r.get("mint")
        if not m or m in watch or m in seen:
            continue
        mc = fnum(r.get("market_cap_usd_now"), 0)
        if mc and (mc < MIN_MCAP or mc > MAX_MCAP):
            continue
        watch[m] = {"symbol": r.get("symbol"), "first_ts": now, "first_mcap": mc}
    log(f"[入池] 新增 {sum(1 for r in recs if r.get('mint') in watch)} 个，池内 {len(watch)}")

    # 清理超时
    alive = list(watch.keys())
    for m in alive:
        if (now - fnum(watch[m].get("first_ts"), now)) / 3600 > 12:
            watch.pop(m, None)
    log(f"[清理] 剩 {len(watch)}")

    # 精查（限流：最多查 40 个）
    checked = 0
    hits = []
    for m, info in list(watch.items()):
        if checked >= 40:
            break
        pool = get_pool(m)
        if not pool:
            continue
        bars = gt_ohlcv(pool)
        checked += 1
        time.sleep(0.35)
        if len(bars) < sr.MIN_BARS:
            continue
        base_px = (fnum(info.get("first_mcap"), 0) / 1e9) if fnum(info.get("first_mcap"), 0) > 0 else None
        ok, det = sr.check_steady_rise(bars, base_px)
        if not ok:
            continue
        if m in seen and now - fnum(seen[m], 0) < 30 * 60:
            continue
        hits.append((m, info, det, pool))

    cnt = load_json(COUNT, {})
    today = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d")
    sent_today = int(fnum(cnt.get(today), 0)) if cnt.get("date") == today else 0
    log(f"[额度] 今日已推 {sent_today}/{DAILY_CAP}")

    pushed = 0
    for m, info, det, pool in hits:
        if sent_today + pushed >= DAILY_CAP or pushed >= MAX_PER_RUN:
            break
        # 北京时间（UTC+8）显示，用户习惯
        ts_bj = (datetime.fromtimestamp(det["ts_sec"], timezone.utc) + timedelta(hours=8)).strftime("%m-%d %H:%M")
        line = {
            "ts_utc": datetime.now(timezone.utc).isoformat(), "lane": "steady_rise",
            "mint": m, "symbol": info.get("symbol"), "pool": pool,
            "signal_bj": ts_bj, "price_usd": det["price"],
            "up_bars": det["up_bars"], "rise_x": det["rise_x"],
            "med_vol": det["med_vol"], "prepush_x": det.get("prepush_x"),
            "from_start_x": det.get("from_start_x"),
            "mode": "dry" if not live else "live",
        }
        if live:
            from radar import push_notify, within_global_cap, audit_fields_for, append_push_log
            if not within_global_cap(log):
                log("[额度] 全局日上限已到，本轮不推")
                break
            title = f"持续上涨启动 · {info.get('symbol') or '?'}"
            desp = (
                f"**{info.get('symbol') or '?'}** · Solana · 持续上涨线（新线试运行）\n\n"
                f"CA（欧易App链上兑换搜索）：\n`{m}`\n\n"
                f"触发时刻 **{ts_bj}**（北京时间）：最近 20min 上涨 **{det['rise_x']:.2f}x**，"
                f"4 根里 {det['up_bars']} 根上涨，5min 量能中位 **${det['med_vol']:,.0f}**，"
                f"价格 **{det['price']:.3g}**，仍在窗口高点附近。\n"
                f"推送前涨幅（相对入池价）：{det.get('prepush_x')}x；"
                f"相对首根：{det.get('from_start_x')}x（高位与否请自己判断）。\n\n"
                f"👉 [点此打开欧易App·DEX兑换]({okx_app_link(m)})\n"
                f"（打开后在兑换页下方币种搜索框**粘贴上面 CA**，选 Solana 网络核验后交易）\n\n"
                f"说明：这是新线信号（回测假信号率约 13.5%），请自己核验能否成交，小额试、自担风险。\n"
                f"[链上核验页](https://pumpdata.fun/check/{m})"
            )
            ok, channel, why = push_notify(title, desp, log, priority="A", lane="steady_rise")
            if not ok:
                log(f"[推送] 失败：{why}")
                break
            rec = dict(line)
            rec.update({"rules_version": "steady_rise_v0_4bar", "chain": "solana",
                        "signal": "steady_rise", "push_channel": channel,
                        "serverchan_pushed": bool(channel.startswith("serverchan"))})
            audit_fields_for(rec)
            append_push_log(rec)
            pushed += 1
        with open(DRY_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
        seen[m] = now
        log(f"[{'推送' if live else '触发'}] {info.get('symbol') or m[:8]} {ts_bj}(北京) 价 {det['price']:.3g} "
            f"涨{det['rise_x']}x/{det['up_bars']}根 量${det['med_vol']:,.0f} "
            f"推前{det.get('prepush_x')}x → {DRY_LOG}")

    if pushed:
        save_json(COUNT, {"date": today, today: sent_today + pushed})
    if new_since != since:
        state["since"] = new_since
        save_json(STATE, state)
    save_json(WATCH, watch)
    save_json(SEEN, seen)
    log(f"[完成] 精查 {checked} 个，触发 {len(hits)} 条，实推 {pushed} 条（{'live' if live else 'dry 不推送'}）")


if __name__ == "__main__":
    main()
