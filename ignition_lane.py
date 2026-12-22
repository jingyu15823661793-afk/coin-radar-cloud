#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
首小时点火线（ignition lane）—— 独立新线，不改动老四条线的任何规则/状态/额度。

目的：比现有四条线更早抓到“出生后几分钟内就强势点火”的币（INSTAR 类比），
      以及低起步市值（约 $2k）快速启动的币（BROK 类比）。

v2（2026-12-22）：INSTAR 真实出生 1m K 线验证：02:44 创建、02:47 即触发，
      触发价 mcap $21.5k（prepush 4.0x），距峰值 $1.167M 还有 54x；
      旧版用 5min 线 + 仅认最近 2 桶，最快也要等 03:25 桶（$140k）才够条件。
      → 改为「1 分钟 K 线优先（3 分钟窗口）」，5 分钟线作兜底。

判据（1m 路径；5m 路径参数同旧版）：
  1. 至少有 LOOKBACK+1 根 K 线（1m 路径 ≥4 分钟历史；5m 路径 ≥20 分钟）
  2. 最近 3 根涨幅 >= MIN_RISE_X（1.5x；1m 路径=近期 3 分钟）
  3. 最近 3 根里至少 2 根收涨
  4. 当前收盘 >= 近 3 根最高价 * NEAR_HIGH_RATIO（0.85，仍在强势）
  5. 窗口量能中位数 >= max($100, 2% * 市值)（相对门槛，兼容微市值）
  6. 推送前涨幅（相对窗口最早一根收）<= MAX_PREPUSH_X（5x）
  7. 入池市值 $1,000 ~ $200,000
  8. 粗筛要求 DexScreener 流动性 >= $300、近 5min 有成交
  验证（70 币真实出生样本，45 币出生起有 1m 数据）：1m 规则 9 次触发，
      1h 内最高中位 1.49x、≥2x 33%；未触发组 1h 最高中位 1.01x、≥2x 9%。
      （样本小、含幸存者过采样，仅作方向验证，不承诺收益）

v3（2026-12-22 深夜，用户要求“再快一点、前期短线吃一口”）：
  ① 修 _norm_bars 的 5 分钟丢弃 bug：旧代码把 1m K 线也按 ts+300 丢“未收盘”，
     最近 1m 数据要等 5 分钟才可用 → 1m 快线实际被拖慢 4 分钟；现按周期 60s/300s 丢。
  ② 新增“1 分钟急拉”快路径（1 根阳线：收盘/昨收≥1.25x、收盘≥当根最高×0.90、
     当根量能≥max($100, 2%×市值)，现价仍≥信号收盘×0.90，推送前≤5x）。
     45 个出生样本里快路径 5 次触发：入场市值中位 $19.2k、prepush 中位 1.27x，
     触发后 15m 最高中位 1.55x（80%≥1.5x，0%<1.2x）、1h 最高中位 2.25x；
     同期旧 3 根路径入场 prepush 中位 2.94x、1h 中位 1.45x。（n=5，样本很小）
  ③ 推送价改用“最新收盘价”，推送前涨幅按现价重算；信号K线价另存，不再拿旧K线价冒充现价。
  ④ 监控池最大年龄 45→30 分钟（只做出生前期）。

独立资源：
  - 状态：ignition_state.json / ignition_watch.json / ignition_seen.json / ignition_count.json
  - 日志：ignition_push_log.jsonl（不写老 push_log.jsonl，不占全局 30 条额度）
  - 日上限：IGN_DAILY_CAP（默认 8 条），同币 24h 只推一次
"""
import os
import sys
import json
import time
import statistics
import datetime
import urllib.parse
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

from early_lane import (log, get, load_json, save_json, fnum, now_ts,
                        parse_launches, LAUNCHES_URL)
from radar import push_notify, okx_app_link

STATE_FILE = os.path.join(BASE_DIR, "ignition_state.json")
WATCH_FILE = os.path.join(BASE_DIR, "ignition_watch.json")
SEEN_FILE = os.path.join(BASE_DIR, "ignition_seen.json")
COUNT_FILE = os.path.join(BASE_DIR, "ignition_count.json")
PUSH_LOG = os.path.join(BASE_DIR, "ignition_push_log.jsonl")
DRY_LOG = os.path.join(BASE_DIR, "ignition_dry.jsonl")
DEX_TOKENS_URL = "https://api.dexscreener.com/tokens/v1/solana/"
GT_OHLCV_1M = ("https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/minute"
               "?aggregate=1&limit=100&currency=usd")
GT_OHLCV_5M = ("https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/minute"
               "?aggregate=5&limit=100&currency=usd")
GT_OHLCV = GT_OHLCV_5M      # 兼容旧引用

# ---- 判据参数（与真实样本回放校准一致；LOOKBACK 单位随 K 线周期变化）----
LOOKBACK = 3              # 3 根：1m 路径=3分钟窗口；5m 路径=15分钟窗口
MIN_RISE_X = 1.5          # 窗口涨幅 >= 1.5x
MIN_UP_BARS = 2           # 3 根里至少 2 根收涨
NEAR_HIGH_RATIO = 0.85    # 当前收盘 >= 近 3 根高点 * 0.85
MIN_VOL_ABS = 100.0       # 窗口量能绝对下限（USD）
VOL_MCAP_RATIO = 0.02     # 窗口量能中位 >= 2% * 市值
MAX_PREPUSH_X = 5.0       # 推送前涨幅闸门
RECENT_BARS_1M = 6        # 1m 路径只认最近 6 根（6 分钟，覆盖两轮 5 分钟轮询）
RECENT_BARS_5M = 2        # 5m 路径只认最近 2 根（10 分钟）
RECENT_BARS_ONLY = RECENT_BARS_5M

# ---- 1分钟急拉快路径（v3）----
BURST_RISE_X = 1.25          # 单根1m K线：收盘 / 上一根收盘
BURST_NEAR_HIGH = 0.90       # 收盘 >= 当根最高 * 0.90（收在最高附近）
BURST_SCAN_BARS = 6          # 只看最近 6 根 1m（覆盖一轮5分钟轮询）
BURST_HOLD_RATIO = 0.90      # 现价必须 >= 信号K线收盘 * 0.90（没回吐）
BURST_MAX_AGE_SEC = 8 * 60   # 最近一根1m K线必须是 8 分钟内的（防旧数据补推）

# ---- 池子与额度 ----
MIN_ENTRY_MCAP = 1000.0
MAX_ENTRY_MCAP = 200000.0
MIN_LIQ_USD = 300.0       # 粗筛流动性下限（DexScreener）
PRESCREEN_M5_PCT = 6.0    # 近 5min 涨幅 >= 6% 才进精查候选
PRESCREEN_MIN_VOL_M5 = 50.0
MAX_GECKO_CHECK = 15      # 每轮最多精查 15 个（GeckoTerminal 限流）
WATCH_MAX_AGE_MIN = 30    # 入池后最多留 30 分钟（v3: 45→30，只做出生前期）
MAX_WATCH = 1800
DAILY_CAP = 99999          # 2026-12-23 用户要求全部放开每日额度（原先 8）
MAX_PER_RUN = 50           # 每轮可推条数（原先 2）
COOLDOWN_HOURS = 24


def fmt_money(v):
    try:
        v = float(v or 0)
    except (TypeError, ValueError):
        return "-"
    if v >= 1e6:
        return f"${v/1e6:.2f}M"
    if v >= 1e3:
        return f"${v/1e3:.1f}K"
    return f"${v:,.0f}"


def bj_str(ts):
    return datetime.datetime.fromtimestamp(int(ts), datetime.timezone(datetime.timedelta(hours=8))).strftime("%m-%d %H:%M")


def today_bj():
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d")


def _norm_bars(raw, bar_sec=300):
    """Gecko OHLCV -> [[ts_sec,o,h,l,c,vol_usd],...] 升序，丢掉未收盘的当前桶。
    bar_sec：1m K 线传 60、5m 传 300（v3 修 bug：以前一律 300，1m 最近5分钟数据全被丢）。"""
    out = []
    now = time.time()
    for r in raw or []:
        try:
            ts = int(r[0])
            if ts > 10**12:
                ts //= 1000
            if ts + bar_sec > now:  # 当前未收盘的桶不要
                continue
            c = fnum(r[4], 0)
            if c <= 0:
                continue
            out.append([ts, fnum(r[1], c), max(fnum(r[2], c), c),
                        fnum(r[3], c), c, fnum(r[5], 0)])
        except Exception:
            continue
    return sorted(out, key=lambda x: x[0])


def check_ignition(bars, lookback=LOOKBACK, recent_bars=RECENT_BARS_ONLY):
    """返回触发详情 dict 或 None。只认最近 recent_bars 根。"""
    rows = sorted(bars, key=lambda x: x[0])
    if len(rows) < lookback + 1:
        return None
    base_px = rows[0][4]
    if base_px <= 0:
        return None
    start_b = max(lookback, len(rows) - recent_bars)
    for b in range(start_b, len(rows)):
        c = rows[b][4]
        prev_c = rows[b - lookback][4]
        if c <= 0 or prev_c <= 0:
            continue
        rise = c / prev_c
        if rise < MIN_RISE_X:
            continue
        ups = sum(1 for j in range(b - lookback + 1, b + 1) if rows[j][4] > rows[j - 1][4])
        if ups < MIN_UP_BARS:
            continue
        hh = max(rows[j][2] for j in range(b - lookback + 1, b + 1))
        if c < hh * NEAR_HIGH_RATIO:
            continue
        vmed = statistics.median([rows[j][5] for j in range(b - lookback, b + 1)])
        mcap_like = c * 1e9  # pump.fun 1B 供应；非 pump 只影响量能门槛，宁严不松
        if vmed < max(MIN_VOL_ABS, VOL_MCAP_RATIO * mcap_like):
            continue
        prepush = c / base_px
        if prepush > MAX_PREPUSH_X:
            continue
        return {
            "ts_sec": rows[b][0], "price_usd": c, "prepush_x": round(prepush, 2),
            "rise_x": round(rise, 2), "up_bars": ups, "med_vol_usd": round(vmed, 2),
            "near_high": round(c / hh, 3) if hh else None, "base_px": base_px,
            "bars": len(rows),
        }
    return None


def check_burst(bars):
    """1 分钟急拉快路径：最近 6 根 1m 里出现单根急拉，且现价还站在信号收盘上方。
    返回 dict（price_usd=推送时最新收盘价；signal_price_usd=信号K线收盘价）或 None。"""
    rows = sorted(bars, key=lambda x: x[0])
    if len(rows) < 2:
        return None
    base_px = rows[0][4]
    if base_px <= 0:
        return None
    last_px = rows[-1][4]
    if last_px <= 0:
        return None
    entry_mcap = last_px * 1e9
    if entry_mcap < MIN_ENTRY_MCAP or entry_mcap > MAX_ENTRY_MCAP:
        return None
    prepush = last_px / base_px
    if prepush > MAX_PREPUSH_X:
        return None
    start = max(1, len(rows) - BURST_SCAN_BARS)
    for b in range(len(rows) - 1, start - 1, -1):   # 从最新往旧找
        c = rows[b][4]
        prev_c = rows[b - 1][4]
        if c <= 0 or prev_c <= 0:
            continue
        rise = c / prev_c
        if rise < BURST_RISE_X:
            continue
        hh = rows[b][2]
        if hh <= 0 or c < hh * BURST_NEAR_HIGH:
            continue
        v = rows[b][5]
        if v < max(MIN_VOL_ABS, VOL_MCAP_RATIO * (c * 1e9)):
            continue
        if last_px < c * BURST_HOLD_RATIO:      # 已跌破信号收盘 10% 以上，不追
            continue
        return {
            "ts_sec": rows[b][0], "price_usd": last_px, "signal_price_usd": c,
            "prepush_x": round(prepush, 2), "rise_x": round(rise, 2),
            "up_bars": 1, "med_vol_usd": round(v, 2),
            "near_high": round(c / hh, 3) if hh else None,
            "base_px": base_px, "bars": len(rows), "kind": "burst",
        }
    return None


def _rebase_det(det, bars):
    """把旧 K 线信号的价格改成推送时最新收盘价，并按现价重算 prepush/闸门。
    现价跌破信号收盘 15% 或相对首根已涨超 MAX_PREPUSH_X → 判失效返回 None。"""
    if not det or not bars:
        return det
    last_px = bars[-1][4]
    base_px = det.get("base_px") or 0
    sig_px = det.get("price_usd") or 0
    if last_px <= 0 or base_px <= 0 or sig_px <= 0:
        return None
    if last_px < sig_px * 0.85:
        return None
    prepush = last_px / base_px
    if prepush > MAX_PREPUSH_X:
        return None
    det["signal_price_usd"] = sig_px
    det["price_usd"] = last_px
    det["prepush_x"] = round(prepush, 2)
    return det


def fetch_dex_quotes(mints):
    """批量取 DexScreener 行情，返回 {mint: {priceUsd, m5_chg, h1_chg, m5_vol, h1_vol, liq, fdv, pair}}"""
    out = {}
    for i in range(0, len(mints), 30):
        chunk = mints[i:i + 30]
        try:
            d = get(DEX_TOKENS_URL + ",".join(chunk), timeout=25)
            arr = d if isinstance(d, list) else (d.get("pairs") or [])
        except Exception as e:
            log(f"[粗筛] DexScreener 批量失败：{type(e).__name__} {str(e)[:60]}")
            time.sleep(0.5)
            continue
        for p in arr:
            base = (p.get("baseToken") or {}).get("address")
            if base not in chunk:
                continue
            liq = fnum((p.get("liquidity") or {}).get("usd"), 0)
            old = out.get(base)
            if old and old.get("liq", 0) >= liq:
                continue
            pc = p.get("priceChange") or {}
            vol = p.get("volume") or {}
            out[base] = {
                "priceUsd": fnum(p.get("priceUsd"), 0),
                "m5_chg": fnum(pc.get("m5"), 0), "h1_chg": fnum(pc.get("h1"), 0),
                "m5_vol": fnum(vol.get("m5"), 0), "h1_vol": fnum(vol.get("h1"), 0),
                "liq": liq, "fdv": fnum(p.get("fdv"), 0),
                "pair": p.get("pairAddress"), "symbol": (p.get("baseToken") or {}).get("symbol"),
            }
        time.sleep(0.25)
    return out


def fetch_gecko_bars(pool, agg=1):
    """agg=1 → 1m K 线；agg=5 → 5m K 线（兜底）。"""
    url = (GT_OHLCV_1M if agg == 1 else GT_OHLCV_5M).format(pool=pool)
    try:
        d = get(url, timeout=25)
        raw = (d.get("data") or {}).get("attributes", {}).get("ohlcv_list") or []
        return _norm_bars(raw, 60 if agg == 1 else 300)
    except Exception as e:
        log(f"[K线] {str(pool)[:10]} {agg}m 拉取失败：{type(e).__name__}")
        return []


def append_jsonl(path, rec):
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        log(f"[日志] 写入失败：{e}")


def is_cooling(seen, mint, now):
    ts = seen.get(mint)
    if ts is None:
        return False
    try:
        return (now - float(ts)) < COOLDOWN_HOURS * 3600
    except (TypeError, ValueError):
        return False


def main():
    live = "--live" in sys.argv
    mode = "live" if live else "dry"
    log(f"=== 首小时点火线启动（{mode}）判据=1m急拉(1根≥{BURST_RISE_X}x) + 1m 3根≥{MIN_RISE_X}x / 5m兜底 / prepush≤{MAX_PREPUSH_X}x ===")

    state = load_json(STATE_FILE, {})
    watch = load_json(WATCH_FILE, {})
    seen = load_json(SEEN_FILE, {})
    cnt = load_json(COUNT_FILE, {})
    now = now_ts()
    today = today_bj()
    sent_today = int(cnt.get(today, 0)) if cnt.get("date") == today else 0
    quota = max(0, DAILY_CAP - sent_today)

    # ---- 1. 增量入池 ----
    since = state.get("since")
    url = LAUNCHES_URL + "?check=1" + ("&since=" + str(since) if since else "")
    new_since = since
    try:
        data = get(url, timeout=25)
        recs = parse_launches(data)
        new_since = data.get("next_since") or data.get("since") or since
    except Exception as e:
        log(f"[入池] 拉取失败：{type(e).__name__} {str(e)[:60]}")
        recs = []
    added = 0
    for r in recs:
        mint = r.get("mint")
        if not mint or mint in watch or mint in seen:
            continue
        mc = fnum(r.get("market_cap_usd_now"), 0)
        if mc < MIN_ENTRY_MCAP or mc > MAX_ENTRY_MCAP:
            continue
        watch[mint] = {
            "symbol": r.get("symbol"), "first_ts": now, "first_mcap": mc,
            "deployer_launches": r.get("deployer_launches_before"),
            "bundle_share": r.get("bundle_supply_share"),
            "early_buy_share": r.get("early_buy_share"),
        }
        added += 1
    # 清理超龄 + 上限
    for m in list(watch.keys()):
        if (now - fnum(watch[m].get("first_ts"), now)) / 60 > WATCH_MAX_AGE_MIN:
            watch.pop(m, None)
    while len(watch) > MAX_WATCH:
        watch.pop(next(iter(watch)))
    log(f"[入池] 新入 {added} 个；监控池 {len(watch)} 个")

    if not watch:
        log("[完成] 池空，结束")
        if live and new_since and new_since != since:
            state["since"] = new_since
            save_json(STATE_FILE, state)
        return

    # ---- 2. DexScreener 批量粗筛 ----
    quotes = fetch_dex_quotes(list(watch.keys()))
    cands = []
    for m, info in watch.items():
        q = quotes.get(m)
        if not q:
            continue
        if q["liq"] < MIN_LIQ_USD:
            continue
        if not q["pair"]:
            continue
        if q["m5_vol"] < PRESCREEN_MIN_VOL_M5:
            continue
        fast = (q["m5_chg"] >= PRESCREEN_M5_PCT) or (q["h1_chg"] >= 25 and q["m5_vol"] >= 100)
        if not fast:
            continue
        if is_cooling(seen, m, now):
            continue
        cands.append((q["m5_chg"], m, info, q))
    cands.sort(key=lambda x: -x[0])
    log(f"[粗筛] 命中 {len(cands)} 个（5min涨幅≥{PRESCREEN_M5_PCT}%）；精查前 {min(len(cands), MAX_GECKO_CHECK)} 个")

    # ---- 3. Gecko 精查 + 推送 ----
    pushed = 0
    checked = 0
    for _chg, m, info, q in cands:
        if checked >= MAX_GECKO_CHECK:
            break
        if pushed >= MAX_PER_RUN or sent_today + pushed >= DAILY_CAP:
            break
        # 1m 急拉快路径（v3）优先；再 1m 3根规则；最后 5m 兜底
        det = None
        bars1 = fetch_gecko_bars(q["pair"], agg=1)
        bars5 = []
        checked += 1
        time.sleep(0.35)
        if len(bars1) >= 2:
            det = check_burst(bars1)
            if det:
                det["res"] = "burst"
                bar_age = now - bars1[-1][0]
        if not det and len(bars1) >= LOOKBACK + 1:
            det = check_ignition(bars1, lookback=LOOKBACK, recent_bars=RECENT_BARS_1M)
            if det:
                det["res"] = "1m"
                det = _rebase_det(det, bars1)
        if not det:
            bars5 = fetch_gecko_bars(q["pair"], agg=5)
            time.sleep(0.35)
            if len(bars5) >= LOOKBACK + 1:
                det = check_ignition(bars5, lookback=LOOKBACK, recent_bars=RECENT_BARS_5M)
                if det:
                    det["res"] = "5m"
                    det = _rebase_det(det, bars5)
        if not det:
            continue
        # 防止补推历史信号：1m 急拉看最新K线年龄；1m 3根看信号≤12分钟；5m ≤18分钟
        res_tag = det.get("res") or "1m"
        if res_tag == "burst":
            if now - bars1[-1][0] > BURST_MAX_AGE_SEC:
                continue
        elif res_tag == "1m":
            if now - det["ts_sec"] > 12 * 60:
                continue
        else:
            if now - det["ts_sec"] > 18 * 60:
                continue
        is_burst = res_tag == "burst"
        win_txt = "1分钟" if is_burst else ("最近3min" if res_tag == "1m" else "最近15min")
        vol_txt = "1min" if is_burst else ("3min" if res_tag == "1m" else "5min")
        sym = info.get("symbol") or q.get("symbol") or "?"
        base_px = det["base_px"]
        trig_ts_bj = bj_str(det["ts_sec"])
        first_ts_bj = bj_str(watch[m].get("first_ts") or now)
        sig_px = det.get("signal_price_usd")
        rise_line = (f"- 1分钟急拉：**{det['rise_x']:.2f}x**（单根阳线，收盘≈最高×{det['near_high']:.2f}）\n"
                     if is_burst else
                     f"- {win_txt}涨幅：**{det['rise_x']:.2f}x**（{det['up_bars']}/3 根收涨）\n")
        sig_line = (f"- 信号K线：{trig_ts_bj} 收 ${sig_px:.3g}（现价相对信号 {det['price_usd']/sig_px:.2f}x）\n"
                    if sig_px and abs(sig_px - det["price_usd"]) > 1e-12 else "")
        title = f"点火早报 · {sym}"
        desp = (
            f"**{sym}** · Solana · 首小时点火线（独立新线·{'1m急拉' if is_burst else res_tag+'K线'}）\n\n"
            f"CA（欧易App链上兑换搜索）：\n`{m}`\n\n"
            f"触发K线 **{trig_ts_bj}**（北京时间）\n"
            + rise_line +
            f"- 相对最早{res_tag}价：**{det['prepush_x']:.2f}x**（最早 {first_ts_bj}，基准价 ${base_px:.3g}）\n"
            f"- 推送价（现价）：**${det['price_usd']:.3g}**\n"
            + sig_line +
            f"- {vol_txt}量能：**{fmt_money(det['med_vol_usd'])}**；流动性：{fmt_money(q['liq'])}\n"
            f"- 入池市值：{fmt_money(info.get('first_mcap'))}\n\n"
            f"风险提示：这是“出生后几分钟内强势点火”的早期信号，越早假信号越多；"
            f"请先在欧易App核验能搜到、能成交，小额试，自担风险；买卖由你决定。\n\n"
            f"👉 [点此打开欧易App·DEX兑换]({okx_app_link(m)})\n"
            f"[链上核验页](https://pumpdata.fun/check/{m})"
        )
        rec = {
            "ts_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "ts_epoch": now, "lane": "ignition", "mint": m, "symbol": sym,
            "push_time_bj": bj_str(now), "trigger_bucket_bj": trig_ts_bj,
            "price_usd": det["price_usd"], "prepush_x": det["prepush_x"],
            "rise_x": det["rise_x"], "up_bars": det["up_bars"],
            "med_vol_usd": det["med_vol_usd"], "liquidity_usd": q["liq"],
            "first_mcap_usd": info.get("first_mcap"), "mode": mode,
            "kline_res": res_tag, "burst": is_burst,
            "signal_price_usd": det.get("signal_price_usd"),
            "rules_version": "ignition_v3_burst1m_plus_3bar",
        }
        if not live:
            log(f"[触发·dry] {sym} {trig_ts_bj} [{res_tag}] 价 ${det['price_usd']:.3g} rise {det['rise_x']}x prepush {det['prepush_x']}x")
            append_jsonl(DRY_LOG, rec)
            continue
        ok, channel, why = push_notify(title, desp, log, priority=None, lane="ignition")
        if not ok:
            log(f"[推送] 失败：{why}")
            break
        rec["push_channel"] = channel
        append_jsonl(PUSH_LOG, rec)
        seen[m] = now
        watch.pop(m, None)
        pushed += 1
        log(f"[推送] {sym} {trig_ts_bj} [{res_tag}] 价 ${det['price_usd']:.3g} prepush {det['prepush_x']}x rise {det['rise_x']}x → 已推")

    # ---- 4. 状态落盘 ----
    if live:
        if pushed:
            save_json(COUNT_FILE, {"date": today, today: sent_today + pushed})
        if new_since and new_since != since:
            state["since"] = new_since
            state["last_run"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        save_json(STATE_FILE, state)
        save_json(WATCH_FILE, watch)
        save_json(SEEN_FILE, seen)
    log(f"[完成] 精查 {checked} 个，推送 {pushed} 条（{mode}）")


if __name__ == "__main__":
    main()
