#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
首小时点火快线（ignition fast lane）v5 —— 突破 5 分钟轮询的常驻 30 秒级盯盘
==============================================================================
v5（2026-12-23 02:3x，30 天毕业币全样本校准加“入池硬排除”）：
  - DEV 历史发币 >= 300 次 → 不推（该档 ≥10x 仅 3.8%，全样本基线 6.93%）；
  - 前10秒买家 < 3 或 >= 100 → 不推（0~2 档 4.2%，>=100 档 5.4% 且 0 个 100x）；
  - bundle >= 50% → 不推（3.8%）；最大买家 top >= 50% → 不推（2.2%）。
  - 注意：pumpdata /launches/since.json 里新币的 buyers_first_10s / bundle_supply_share
    经常是 null，top_buyer_share 该接口不提供 → 这三项“有值才挡、缺值放行”，
    目前真正每次都生效的是 DEV>=300 这一条。阈值集中在本文件 FAST_* 常量。
v4（2026-12-23 00:3x 加入“1 秒 K 线复核”，用真实成交挡掉秒级插针/假急拉）：
  ① 推送前用 pumpdata /candles 1 秒 K 线复核最近 150 秒：
     - 近 60 秒链上真实成交额必须 ≥ $150（USD，真实成交，不是折算）；
     - 现价必须 ≥ 近 90 秒最高价 × 0.78（没从高点塌回去 → RICK 那种 17 秒 19 倍插针后
       跌回 36% 的直接被挡）；单币失败 3 分钟内不重复查，日限 200 次（免 key 300 次/天）。
     - 拿不到 1 秒 K 线（限流/超预算）时退回严格口径：只认 DexScreener 5 分钟真实成交额，
       不再用“20 秒内有成交”的折算量能放行。
  ② 拉新币间隔 70s → 30s（新币入池延迟从 ≤70s + 一个 tick 压到 ≤30s + 一个 tick）。
  ③ 日额度：快线独立按 12 条/天算（原与老线共用 8 条，30 秒级节奏 3 分钟就打光），
     并加 60 秒最小推送间隔防瞬间刷屏。
v3（2026-12-23 00:14 收紧，v2 中间版试用 8 分钟推 8 条半数回落后的修正）：
  ① 现价必须高于“最早看到价”≥1.05x（低于首发的一律不追，挡死猫跳）；
  ② 30 秒急拉：单 tick 涨幅≥1.30，且 60 秒（前 2 个 tick）涨幅≥1.35（挡单点针）；
  ③ 量能优先用 DexScreener 真实 5 分钟成交额；仅 DexScreener 未收录/刚建池 0 成交额时，
     才用 pumpdata “20 秒内有成交”折算，并在推送文案里如实标注；
  ④ 每个 tick 最多推 1 条（30 秒一轮，避免 1 分钟刷屏打光日额度 8 条）。
背景：GitHub Actions cron 最小间隔 5 分钟、老流程一轮全跑完还要 4 分钟，
      “出生后 1 分钟内急拉”的币（INSTAR 类）老节奏最快 5~9 分钟后才看到。
      本文件在同一个 GitHub Actions job 里常驻循环（每次 job 最多约 5.5 小时），
      每 30 秒一个 tick，抓急拉的延迟从“分钟级/5 分钟级”压到 ≤30 秒 + 推送即时；
      新币入池（pumpdata launches 增量）每 70 秒拉一次，延迟 ≤70 秒。

数据源（实测 2026-12-22 runner 上）：
  - 新币流：pumpdata.fun/launches/since.json?check=1&since=<unix>（免 key，约 0.3s）
  - 报价/K线：DexScreener 批量 /tokens/v1/solana/{mints}（30 个/批，300 req/min 限额，实测 10 连发全 200）
  - 不再用 GeckoTerminal OHLCV 做高频（实测 15 连发 2 成功 13 个 429，限流太死）

判据（与 ignition_lane v3 的 1 分钟急拉/3 根 1.5x 同口径，只是 30 秒采样自建 1m 伪 K 线）：
  - 每 30 秒对 watch 池批量取价 → 自建 tick 序列 → 合成 1 分钟伪 K 线（含当前未收盘 bar，
    不再等整根 K 线收盘，这就是“更早”）：
      o=该分钟首个 tick 价, h/l=该分钟内高低, c=最新 tick 价, vol≈DexScreener m5 成交额/5
  - 急拉快路径 check_burst：最近 6 根内单根阳线 收盘/昨收≥1.25、收在最高×0.90 上方、
    单根量能≥max($100, 2%×市值)、现价≥信号收盘×0.90、推送前涨幅≤5x、入池市值 $1k~$200k
  - 3 分钟路径 check_ignition：最近 3 根涨幅≥1.5x、≥2 根收涨、收在近 3 根最高×0.85、
    量能中位≥max($100, 2%×市值)、推送前≤5x
  - 起跑第一分钟（伪 K 线不足 2 根）允许相邻 30 秒 tick 直接判急拉（≥1.25x）

独立资源（与老点火线共用额度/去重，避免重复推送）：
  - 状态：ignition_fast_state.json(since) / ignition_fast_watch.json（压缩后 watch 池）
          ignition_fast_heartbeat.json（给 5 分钟雷达兜底判断“快线还活着”）
  - 共用：ignition_seen.json（24h 冷却）/ ignition_count.json（日上限 DAILY_CAP=8）
          ignition_push_log.jsonl（推送留痕，observe_lane 会自动纳入 24h 观察）
  - 不写老 push_log.jsonl、不占全局 30 条额度、不改其它五条线的任何规则/状态
  - 不提交 radar_metrics.json（与 5 分钟雷达并写会冲突，由 5 分钟雷达统一维护）

运行：
  python ignition_fast.py --dry --loop --max-min 3    # 只看不推不写状态
  python ignition_fast.py --live --loop --max-min 335 # 云端常驻（每 5 分钟 schedule 会自动接力）
"""
import argparse
import datetime
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

from early_lane import (log, load_json, save_json, fnum, now_ts,
                        parse_launches, LAUNCHES_URL)
from ignition_lane import (check_burst, check_ignition, fmt_money, bj_str, today_bj,
                           MIN_ENTRY_MCAP, MAX_ENTRY_MCAP, MIN_LIQ_USD,
                           PRESCREEN_M5_PCT, PRESCREEN_MIN_VOL_M5,
                           DAILY_CAP, COOLDOWN_HOURS, LOOKBACK, RECENT_BARS_1M,
                           BURST_MAX_AGE_SEC, BURST_RISE_X, BURST_NEAR_HIGH,
                           MIN_VOL_ABS, VOL_MCAP_RATIO, MAX_PREPUSH_X)
from radar import push_notify, okx_app_link

STATE_FILE = os.path.join(BASE_DIR, "ignition_fast_state.json")
WATCH_FILE = os.path.join(BASE_DIR, "ignition_fast_watch.json")
HEARTBEAT_FILE = os.path.join(BASE_DIR, "ignition_fast_heartbeat.json")
SEEN_FILE = os.path.join(BASE_DIR, "ignition_seen.json")
COUNT_FILE = os.path.join(BASE_DIR, "ignition_count.json")
PUSH_LOG = os.path.join(BASE_DIR, "ignition_push_log.jsonl")

TICK_SEC = 30                 # 每 30 秒一个 tick（对齐 30 秒网格）
LAUNCH_POLL_SEC = 30          # launches 增量轮询间隔（与 tick 对齐，新币入池延迟 ≤30s；单次只 1 个请求）
LAUNCH_POLL_MAX = 300         # 被 429/402 限流时降到 5 分钟
WATCH_MAX_AGE_MIN = 30        # 只在出生后 30 分钟内找（加速老点火线 v3 的 30 分钟）
MAX_WATCH = 1200
TICKS_KEEP_SEC = 45 * 60
MAX_PER_TICK = 1              # 每个 tick 最多推 1 条（30 秒一轮，避免 1 分钟内刷屏吃光日额度）
STATE_COMMIT_SEC = 180        # 每 3 分钟回写一次状态到 git
PREPUSH_MIN_X = 1.05          # 现价必须已高于“最早看到价”（低于首发=死猫跳，不追）
TICK_BURST_MIN_RISE = 1.30    # 30 秒 tick 急拉最低单 tick 涨幅（采样比 1m K 线细，门槛略提防噪）
TICK_SUSTAIN_X = 1.35         # 60 秒（2 个 tick）持续涨幅下限，滤单根尖刺
# v4 推送前 1 秒 K 线复核（用真实成交额 + 没塌回高点，挡秒级插针/死猫跳）
CANDLE_URL = "https://pumpdata.fun/candles/{}.json?res=1s&from={}&to={}&limit=120"
CONFIRM_LOOKBACK_SEC = 150    # 复核窗口：最近 150 秒 1 秒 K 线
CONFIRM_VOL60_USD = 150.0     # 近 60 秒链上真实成交额下限（USD）
CONFIRM_HOLD_RATIO = 0.78     # 现价 ≥ 近 90 秒最高价 × 0.78（没从高点塌回）
CONFIRM_MAX_AGE_SEC = 25      # 最近一笔成交距今 ≤25 秒（还有人真在交易）
CONFIRM_COOLDOWN_SEC = 180    # 同币复核没过 3 分钟内不重复查 K 线
CANDLE_DAILY_BUDGET = 200     # 1 秒 K 线复核每天最多调用次数（免 key 300 次/天/IP，留余量）
FAST_DAILY_CAP = 12           # 快线独立日额度（老点火线 DAILY_CAP=8 是 5 分钟节奏定的，不够 30 秒节奏用）
MIN_PUSH_GAP_SEC = 60         # 两次推送最小间隔（防一个 tick 接一个 tick 刷屏）
# v5 入池硬排除（2026-12-23，30 天毕业币全样本校准；字段缺失按放行处理）
FAST_DEV_MAX = 300            # DEV 历史发币 >= 300 次不推（≥10x 率 3.8%）
FAST_BUYERS_MIN = 3           # 前10秒买家 < 3 不推（0~2 档 ≥10x 率 4.2%）
FAST_BUYERS_MAX = 100         # 前10秒买家 >= 100 不推（5.4% 且 0 个 100x）
FAST_BUNDLE_MAX = 0.50        # bundle >= 50% 不推（≥10x 率 3.8%）
FAST_TOP_MAX = 0.50           # 最大买家 >= 50% 不推（≥10x 率 2.2%）
DEX_URL = "https://api.dexscreener.com/tokens/v1/solana/"
PUMPDATA_PRICE_URL = "https://pumpdata.fun/price.json?mints="
UA = "Mozilla/5.0 (compatible; CoinRadarIgnitionFast/1.0)"
RULES_VERSION = "ignition_fast_v5_gate_dev300"
COMMIT_FILES = ["ignition_fast_state.json", "ignition_fast_watch.json",
                "ignition_fast_heartbeat.json", "ignition_seen.json",
                "ignition_count.json", "ignition_push_log.jsonl"]


def save_json_compact(path, data):
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except Exception as e:
        log(f"[状态] 紧凑写入失败：{e}")


def fget(url, timeout=15, retries=1):
    """轻量 HTTP GET JSON（不带熔断：常驻 5 小时，单端点偶发失败不能永久熔断）。"""
    last = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "ignore"))
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500:
                raise
            last = e
        except Exception as e:
            last = e
        time.sleep(0.4 * (i + 1))
    raise last


def parse_ts(v):
    """created 字段可能是 ISO 字符串或 epoch 秒/毫秒。"""
    if v is None or v == "":
        return None
    try:
        s = str(v)
        if isinstance(v, (int, float)) or s.replace(".", "", 1).isdigit():
            x = float(v)
            if x > 1e12:
                x /= 1000.0
            return x
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def cooling(seen, mint, now):
    ts = seen.get(mint)
    if ts is None:
        return False
    try:
        return (now - float(ts)) < COOLDOWN_HOURS * 3600
    except (TypeError, ValueError):
        return False


def fetch_quotes_fast(mints, concurrency=5):
    """DexScreener 批量报价（30 地址/批，5 并发）。返回 {mint: 报价dict}，同 mint 取流动性最高池。"""
    out = {}
    lock = threading.Lock()
    chunks = [mints[i:i + 30] for i in range(0, len(mints), 30)]
    sem = threading.Semaphore(concurrency)

    def work(chunk):
        with sem:
            try:
                d = fget(DEX_URL + ",".join(chunk), timeout=15, retries=1)
            except Exception as e:
                log(f"[快线·报价] 批量失败 {type(e).__name__} {str(e)[:60]}")
                return
        arr = d if isinstance(d, list) else ((d or {}).get("pairs") or [])
        local = {}
        for p in arr:
            base = (p.get("baseToken") or {}).get("address")
            if base not in chunk:
                continue
            liq = fnum((p.get("liquidity") or {}).get("usd"), 0)
            old = local.get(base)
            if old and old["liq"] >= liq:
                continue
            pc = p.get("priceChange") or {}
            vol = p.get("volume") or {}
            local[base] = {
                "priceUsd": fnum(p.get("priceUsd"), 0),
                "m5_chg": fnum(pc.get("m5"), 0), "h1_chg": fnum(pc.get("h1"), 0),
                "m5_vol": fnum(vol.get("m5"), 0), "h1_vol": fnum(vol.get("h1"), 0),
                "liq": liq, "fdv": fnum(p.get("fdv"), 0),
                "pair": p.get("pairAddress"),
                "symbol": (p.get("baseToken") or {}).get("symbol"),
            }
        with lock:
            out.update(local)

    ths = [threading.Thread(target=work, args=(c,), daemon=True) for c in chunks]
    for t in ths:
        t.start()
    for t in ths:
        t.join(timeout=25)
    return out


def fetch_pumpdata_prices(mints, concurrency=4):
    """pumpdata /price.json 实时报价（50 地址/批，链上最新成交价，刚出生几秒的新币也有）。
    返回 ({mint: {price, mcap, last_trade_ts, venue, source}}, 最后错误码或 None)。
    price 为 None 表示池子太薄暂无可信价；此时用 last_trade 判断是否活跃。"""
    out = {}
    lock = threading.Lock()
    chunks = [mints[i:i + 50] for i in range(0, len(mints), 50)]
    sem = threading.Semaphore(concurrency)
    err_code = [None]

    def work(chunk):
        with sem:
            try:
                d = fget(PUMPDATA_PRICE_URL + ",".join(chunk), timeout=15, retries=1)
            except urllib.error.HTTPError as e:
                err_code[0] = e.code
                log(f"[快线·实时价] pumpdata 限流 HTTP {e.code}")
                return
            except Exception as e:
                log(f"[快线·实时价] 批量失败 {type(e).__name__} {str(e)[:60]}")
                return
        local = {}
        for x in (d or {}).get("prices") or []:
            m = x.get("mint")
            if m not in chunk:
                continue
            local[m] = {
                "price": fnum(x.get("price_usd"), 0) or None,
                "mcap": fnum(x.get("market_cap_usd"), 0) or None,
                "last_trade_ts": parse_ts(x.get("last_trade")) or 0,
                "venue": x.get("venue"), "source": x.get("source"),
            }
        with lock:
            out.update(local)

    ths = [threading.Thread(target=work, args=(c,), daemon=True) for c in chunks]
    for t in ths:
        t.start()
    for t in ths:
        t.join(timeout=25)
    return out, err_code[0]


def build_bars(ticks):
    """tick [ts, price, m5vol] → 1 分钟伪 K 线 [bucket_ts, o, h, l, c, est_1m_vol]（含当前未完成 bar）。"""
    buckets = {}
    for ts, px, m5v in ticks:
        b = int(ts // 60 * 60)
        row = buckets.get(b)
        if row is None:
            buckets[b] = [b, px, px, px, px, fnum(m5v, 0) / 5.0]
        else:
            if px > row[2]:
                row[2] = px
            if px < row[3]:
                row[3] = px
            row[4] = px
            row[5] = fnum(m5v, 0) / 5.0
    return [buckets[k] for k in sorted(buckets)]


def confirm_1s(mint, now, ctx):
    """v4 推送前复核：拉 pumpdata 1 秒 K 线（免费 300 次/天/IP），确认“真的在涨、真有人买”。
    返回 (dict 或 None, err)；dict={"ok":bool,"vol60":USD,"hold":ratio,"age_s":秒,...}。
    拿不到数据（限流/超预算/窗口内没成交）返回 (None, err)，由调用方走严格兜底。"""
    cache = ctx.setdefault("cf_cache", {})
    hit = cache.get(mint)
    if hit and now - hit[0] < CONFIRM_COOLDOWN_SEC:
        return hit[1], hit[2]
    st = ctx["state"]
    day = today_bj()
    b = st.setdefault("candle_budget", {})
    if b.get("date") != day:
        b.clear()
        b["date"] = day
        b["n"] = 0
    if int(b.get("n", 0)) >= CANDLE_DAILY_BUDGET:
        cache[mint] = (now, None, "budget")
        return None, "budget"
    b["n"] = int(b.get("n", 0)) + 1
    url = CANDLE_URL.format(mint, int(now - CONFIRM_LOOKBACK_SEC), int(now) + 3)
    try:
        d = fget(url, timeout=12, retries=1)
    except urllib.error.HTTPError as e:
        cache[mint] = (now, None, e.code)
        return None, e.code
    except Exception as e:
        cache[mint] = (now, None, type(e).__name__)
        return None, type(e).__name__
    rows = d.get("candles") or []
    sec = []
    for r in rows:
        try:
            ts = float(r[0])
            if ts > 1e11:
                ts /= 1000.0
            c = float(r[4]) if r[4] is not None else 0.0
            hi = float(r[2]) if r[2] is not None else c
            vol = float(r[6]) if len(r) > 6 and r[6] is not None else 0.0
        except Exception:
            continue
        if c <= 0 or ts > now + 1:
            continue
        sec.append((ts, c, hi if hi > 0 else c, vol))
    if not sec:
        cache[mint] = (now, None, "empty")
        return None, "empty"
    last_ts, last_px, _, _ = sec[-1]
    vol60 = sum(x[3] for x in sec if x[0] >= now - 60)
    win90 = [x for x in sec if x[0] >= now - 90]
    hi90 = max(x[2] for x in win90) if win90 else last_px
    px_start = sec[0][1]
    hold = last_px / hi90 if hi90 > 0 else 0.0
    res = {"vol60": round(vol60, 1), "hold": round(hold, 3), "last_px": last_px,
           "hi90": hi90, "age_s": round(max(0.0, now - last_ts), 1), "n": len(sec)}
    res["ok"] = bool(vol60 >= CONFIRM_VOL60_USD and hold >= CONFIRM_HOLD_RATIO
                     and last_px >= px_start * 0.95 and res["age_s"] <= CONFIRM_MAX_AGE_SEC)
    cache[mint] = (now, res, None)
    return res, None


def detect(ticks, first_px):
    """用 30 秒 tick 合成的 1m 伪 K 线跑老点火线 v3 的急拉/3 根判据。
    tick 的 vol 字段：DexScreener 已知 m5 成交额则直接用；未知时用 pumpdata last_trade 新鲜度折算。
    返回 det dict（price_usd=最新 tick 价，signal_price_usd=信号价，res=burst_tick/3bar_tick）或 None。"""
    if len(ticks) < 2 or first_px <= 0:
        return None
    last_px = ticks[-1][1]
    if last_px <= 0:
        return None
    entry_mcap = last_px * 1e9
    if entry_mcap < MIN_ENTRY_MCAP or entry_mcap > MAX_ENTRY_MCAP:
        return None
    prepush = last_px / first_px
    if prepush > MAX_PREPUSH_X or prepush < PREPUSH_MIN_X:
        return None
    det = None
    res = None
    bars = build_bars(ticks)
    if len(bars) >= 2:
        det = check_burst(bars)
        if det:
            res = "burst_tick"
        elif len(bars) >= LOOKBACK + 1:
            det = check_ignition(bars, lookback=LOOKBACK, recent_bars=RECENT_BARS_1M)
            if det:
                res = "3bar_tick"
    if not det:
        # 出生第一分钟（伪 K 线还不满 2 根）：相邻 30 秒 tick 直接判急拉
        p_prev = ticks[-2][1]
        if p_prev > 0 and last_px / p_prev >= BURST_RISE_X:
            win = ticks[-6:]
            hh = max(t[1] for t in win)
            v = fnum(ticks[-1][2], 0) / 5.0
            if last_px >= hh * BURST_NEAR_HIGH and \
                    v >= max(MIN_VOL_ABS, VOL_MCAP_RATIO * entry_mcap):
                det = {"ts_sec": ticks[-1][0], "price_usd": last_px, "signal_price_usd": p_prev,
                       "prepush_x": round(prepush, 2), "rise_x": round(last_px / p_prev, 2),
                       "up_bars": 1, "med_vol_usd": round(v, 2),
                       "near_high": round(last_px / hh, 3) if hh else None,
                       "base_px": first_px, "bars": len(bars), "kind": "burst"}
                res = "burst_tick"
    if not det:
        return None
    # 30 秒 tick 急拉额外确认：单 tick 涨幅≥1.30，且 60 秒（前 2 个 tick）涨幅≥1.35，滤掉单点针/死猫跳
    if res == "burst_tick":
        if fnum(det.get("rise_x"), 0) < TICK_BURST_MIN_RISE:
            return None
        if len(ticks) >= 3 and fnum(ticks[-3][1], 0) > 0:
            if last_px / ticks[-3][1] < TICK_SUSTAIN_X:
                return None
    sig_ts = det.get("ts_sec") or ticks[-1][0]
    max_age = BURST_MAX_AGE_SEC if res == "burst_tick" else 12 * 60
    if ticks[-1][0] - sig_ts > max_age:
        return None
    sig_px = det.get("signal_price_usd") or det.get("price_usd") or last_px
    if last_px < sig_px * 0.85:          # 已从信号价回吐 >15%，不追
        return None
    det["signal_price_usd"] = sig_px
    det["price_usd"] = last_px
    det["prepush_x"] = round(prepush, 2)
    det["base_px"] = first_px
    det["res"] = res
    return det


def fast_gate_ok(info):
    """v5 入池硬排除（30 天毕业币校准）。字段缺失按放行处理。
    DEV>=300 不推；前10秒买家 <3 或 >=100 不推；bundle>=50% 不推；top>=50% 不推。"""
    dl = info.get("dev_launches")
    if dl is not None and fnum(dl, 0) >= FAST_DEV_MAX:
        return False
    b10 = info.get("buyers10s")
    if b10 is not None and (fnum(b10, 0) < FAST_BUYERS_MIN or fnum(b10, 0) >= FAST_BUYERS_MAX):
        return False
    bun = info.get("bundle")
    if bun is not None and fnum(bun, 0) >= FAST_BUNDLE_MAX:
        return False
    top = info.get("top")
    if top is not None and fnum(top, 0) >= FAST_TOP_MAX:
        return False
    return True


def pull_launches(ctx, now):
    """pumpdata launches 增量入池。返回 (入池数, 错误状态码或 None)。"""
    state = ctx["state"]
    since = state.get("since")
    url = LAUNCHES_URL + "?check=1" + ("&since=" + str(since) if since else "")
    try:
        data = fget(url, timeout=15, retries=1)
    except urllib.error.HTTPError as e:
        log(f"[快线·入池] HTTP {e.code}")
        return 0, e.code
    except Exception as e:
        log(f"[快线·入池] 失败 {type(e).__name__} {str(e)[:80]}")
        return 0, None
    recs = parse_launches(data)
    new_since = data.get("next_since") or data.get("since") or since
    added = gated = 0
    seen, watch = ctx["seen"], ctx["watch"]
    for r in recs:
        m = r.get("mint")
        if not m or m in watch or m in seen or cooling(seen, m, now):
            continue
        mc = fnum(r.get("market_cap_usd_now"), 0)
        if mc < MIN_ENTRY_MCAP or mc > MAX_ENTRY_MCAP:
            continue
        ct = parse_ts(r.get("created")) or now
        if now - ct > WATCH_MAX_AGE_MIN * 60:     # 重启回补时跳过已过观察期的老币
            continue
        devlh = r.get("deployer_launches_before")
        b10 = r.get("buyers_first_10s")
        bun = r.get("bundle_supply_share")
        topb = r.get("top_buyer_share")
        info = {"symbol": r.get("symbol"), "first_ts": ct, "first_px": None,
                "first_mcap": mc, "miss": 0, "lowliq": 0,
                "dev_launches": (int(fnum(devlh, 0)) if devlh is not None else None),
                "buyers10s": b10, "bundle": bun, "top": topb}
        if not fast_gate_ok(info):
            gated += 1
            continue
        watch[m] = info
        added += 1
    if gated:
        log(f"[快线·入池] 硬排除挡掉 {gated} 个（DEV>=300 或 买家<3/>=100 或 bundle/top>=50%）")
    if new_since:
        state["since"] = new_since
    state["last_run_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    return added, None


def _git(args, timeout=90):
    try:
        return subprocess.run(["git"] + args, cwd=BASE_DIR, capture_output=True,
                              text=True, timeout=timeout)
    except Exception as e:
        log(f"[快线·git] {' '.join(args)} 异常：{e}")
        return None


def write_state(ctx):
    save_json(STATE_FILE, ctx["state"])
    save_json_compact(WATCH_FILE, ctx["watch"])
    save_json(SEEN_FILE, ctx["seen"])
    save_json(COUNT_FILE, ctx["cnt"])
    save_json(HEARTBEAT_FILE, {
        "last_ts": int(time.time()),
        "last_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "round": ctx["round"], "rules_version": RULES_VERSION,
    })
    try:
        tmp = PUSH_LOG + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(ctx["push_log_text"])
        os.replace(tmp, PUSH_LOG)
    except Exception as e:
        log(f"[快线·日志] 推送日志写入失败：{e}")


def commit_push(ctx, msg):
    """只提交快线自己的状态文件；radar_metrics.json 交给 5 分钟雷达。失败重试 + 冲突用内存态重放。"""
    if not ctx.get("live"):
        return False
    write_state(ctx)
    _git(["checkout", "--", "radar_metrics.json"])
    files = [f for f in COMMIT_FILES if os.path.exists(os.path.join(BASE_DIR, f))]
    _git(["add", "--"] + files)
    dif = _git(["diff", "--cached", "--quiet"])
    if dif is not None and dif.returncode == 0:
        return True
    _git(["commit", "-m", msg])
    for _ in range(3):
        _git(["fetch", "origin", "main", "-q"], timeout=90)
        rb = _git(["rebase", "origin/main", "-q"])
        if rb is not None and rb.returncode != 0:
            _git(["rebase", "--abort"])
            # 冲突（通常是别的 workflow 也动了同一状态文件）：以远程为准重置后用内存态重写再提交
            _git(["reset", "--hard", "origin/main"])
            write_state(ctx)
            _git(["add", "--"] + files)
            _git(["commit", "-m", msg])
            continue
        pu = _git(["push", "origin", "HEAD:main"], timeout=90)
        if pu is not None and pu.returncode == 0:
            return True
        time.sleep(2)
    log("[快线·git] 状态回写失败，下一轮再试")
    return False


def round_once(ctx, t0):
    live = ctx["live"]
    now = now_ts()
    ctx["round"] += 1
    added = 0
    if t0 - ctx["last_launch_pull"] >= ctx["launch_interval"]:
        ctx["last_launch_pull"] = t0
        added, err = pull_launches(ctx, now)
        if err in (402, 429):
            ctx["launch_interval"] = min(LAUNCH_POLL_MAX, int(ctx["launch_interval"] * 2))
            log(f"[快线·入池] pumpdata 限流 {err}，入池间隔降到 {ctx['launch_interval']}s")
        elif err is None and ctx["launch_interval"] > LAUNCH_POLL_SEC:
            ctx["launch_interval"] = LAUNCH_POLL_SEC

    watch = ctx["watch"]
    for m in list(watch.keys()):
        if now - fnum(watch[m].get("first_ts"), now) > WATCH_MAX_AGE_MIN * 60:
            watch.pop(m, None)
            ctx["ticks"].pop(m, None)
    while len(watch) > MAX_WATCH:
        m = next(iter(watch))
        watch.pop(m, None)
        ctx["ticks"].pop(m, None)

    mints = list(watch.keys())
    if not mints:
        log(f"[快线·tick{ctx['round']}] watch=0 入池+{added}")
        return
    # 1) DexScreener：流动性 / m5 成交额 / 5分钟涨幅（新币常还没收录）
    quotes = fetch_quotes_fast(mints)
    # 2) pumpdata price.json：链上最新成交价（出生几秒也有，覆盖 DexScreener 收录空窗）
    if t0 - ctx["last_price_pull"] >= ctx["price_interval"]:
        ctx["last_price_pull"] = t0
        prices, perr = fetch_pumpdata_prices(mints)
        if perr in (402, 429):
            ctx["price_interval"] = min(120, ctx["price_interval"] + 30)
            log(f"[快线·实时价] pumpdata 限流 {perr}，报价间隔放到 {ctx['price_interval']}s")
        elif perr is None and ctx["price_interval"] > TICK_SEC:
            ctx["price_interval"] = max(TICK_SEC, ctx["price_interval"] - 30)
    else:
        prices = ctx.get("last_prices") or {}
    if prices:
        ctx["last_prices"] = prices

    today = today_bj()
    sent_today = int(ctx["cnt"].get(today, 0)) if ctx["cnt"].get("date") == today else 0
    pushed = checked = cands = 0
    n_px = n_fresh = 0
    conf_ok = conf_block = gate_block = 0
    for m in list(watch.keys()):
        info = watch[m]
        q = quotes.get(m)
        pp = prices.get(m) or {}
        # 新币前几分钟 DexScreener 流动性常显示 <$300 甚至还没收录（INSTAR 类出生 1 分钟拉盘时曲线真实储备才几十刀），
        # 不能拿它当硬闸门：DexScreener 数据只在“流动性>=MIN_LIQ_USD”时采用，否则以 pumpdata 链上实时成交为准。
        use_dex = bool(q and q.get("liq", 0) >= MIN_LIQ_USD)
        px = fnum(pp.get("price"), 0)
        if px <= 0:
            px = fnum((q or {}).get("priceUsd"), 0)
        if px <= 0:
            info["miss"] = int(info.get("miss", 0)) + 1
            continue
        info["miss"] = 0
        if not info.get("first_px"):
            info["first_px"] = px
            info["first_seen_ts"] = now
            if not info.get("first_mcap"):
                info["first_mcap"] = pp.get("mcap") or (q or {}).get("fdv") or (px * 1e9)
            if not info.get("first_ts"):
                info["first_ts"] = now
        # tick 量能：DexScreener m5 成交额已知就用它；未知则按 pumpdata 最近成交是否新鲜折算
        # （20 秒内这笔币确实成交过=有真实买盘；完全没成交的 tick 量能记 0，量能闸门自然拦掉）
        lt = fnum(pp.get("last_trade_ts"), 0)
        fresh = bool(lt and (now - lt) <= 20)
        m5v = fnum((q or {}).get("m5_vol"), 0)
        if q and m5v >= PRESCREEN_MIN_VOL_M5:
            # DexScreener 有真实成交额就用它（不管 liq 是否≥300；新币曲线早期 liq 常偏薄但成交额是真的）
            tick_vol = m5v
        elif (q is None or m5v <= 0) and fresh:
            # DexScreener 未收录/刚建池没成交额 → 用 pumpdata 20 秒内有成交折算（文案会如实标注）
            tick_vol = 10.0 * max(MIN_VOL_ABS, VOL_MCAP_RATIO * px * 1e9)
        else:
            tick_vol = 0.0
        arr = ctx["ticks"].setdefault(m, [])
        if not arr or arr[-1][0] < now:
            arr.append([now, px, tick_vol])
        if arr and arr[0][0] < now - TICKS_KEEP_SEC:
            keep = max(1, TICKS_KEEP_SEC // TICK_SEC)
            del arr[:max(0, len(arr) - keep)]
        tick_chg = (px / arr[-2][1]) if len(arr) >= 2 and arr[-2][1] > 0 else 0
        m5_chg = fnum((q or {}).get("m5_chg"), 0) if use_dex else 0
        h1_chg = fnum((q or {}).get("h1_chg"), 0) if use_dex else 0
        fast = ((m5_chg >= PRESCREEN_M5_PCT)
                or (h1_chg >= 25 and m5v >= 100)
                or tick_chg >= 1.08)
        if not fast:
            continue
        if not fast_gate_ok(info):
            gate_block += 1
            continue
        if cooling(ctx["seen"], m, now):
            continue
        n_px += 1
        if fresh:
            n_fresh += 1
        cands += 1
        det = detect(arr, info["first_px"])
        if not det:
            continue
        checked += 1
        if sent_today + pushed >= FAST_DAILY_CAP:
            continue
        if now - fnum(ctx["state"].get("last_push_ts"), 0) < MIN_PUSH_GAP_SEC:
            continue
        if pushed >= MAX_PER_TICK:
            break
        # v4 推送前复核（1 秒 K 线真实成交）：挡秒级插针/假急拉；拿不到数据就退回“只认 Dex 真实成交额”
        conf, cerr = confirm_1s(m, now, ctx)
        if conf is None:
            if q and m5v >= PRESCREEN_MIN_VOL_M5:
                conf = {"ok": True, "vol60": None, "hold": None, "src": "dex_m5"}
            else:
                conf_block += 1
                log(f"[快线·复核] {m} 无1秒K线( err={cerr} )且Dex无真实成交额 → 不推")
                continue
        if not conf.get("ok"):
            conf_block += 1
            log(f"[快线·复核] {m} 未过：近60秒成交=${conf.get('vol60')} 高点保持={conf.get('hold')} → 不推")
            continue
        conf_ok += 1
        res = det.get("res") or "burst_tick"
        is_burst = res == "burst_tick"
        sym = info.get("symbol") or (q or {}).get("symbol") or "?"
        base_px = info["first_px"]
        first_bj = bj_str(fnum(info.get("first_seen_ts") or info.get("first_ts"), now))
        trig_bj = bj_str(det["ts_sec"])
        sig_px = det.get("signal_price_usd") or det["price_usd"]
        win_txt = "30–60秒" if is_burst else "最近3分钟"
        rise_line = (f"- 急拉：**{det['rise_x']:.2f}x**（{win_txt}，现价≈区间高点×{det['near_high']:.2f}）\n"
                     if is_burst else
                     f"- 最近3分钟涨幅：**{det['rise_x']:.2f}x**（{det['up_bars']}/3 分钟收涨）\n")
        if not live:
            log(f"[快线·dry] {sym} [{res}] 价 ${det['price_usd']:.4g} rise {det['rise_x']}x "
                f"prepush {det['prepush_x']}x mcap {fmt_money(det['price_usd'] * 1e9)}")
            pushed += 1
            continue
        liq = fnum((q or {}).get("liq"), 0) if use_dex else 0
        if use_dex:
            liq_txt = f"流动性：{fmt_money(liq)}"
        elif q:
            liq_txt = f"流动性：DexScreener 暂报 {fmt_money(q.get('liq'))}（新币曲线早期偏薄，以链上实时成交确认）"
        else:
            liq_txt = "流动性：DexScreener 未收录（pumpdata 链上刚有实时成交）"
        proxy_mode = not (q and m5v >= PRESCREEN_MIN_VOL_M5)
        if proxy_mode:
            vol_line = "- 量能：DexScreener 暂无成交额（新币刚建池），已用 1 秒 K 线复核真实成交\n"
        else:
            vol_line = f"- 量能：本分钟估算 **{fmt_money(det['med_vol_usd'])}**；5分钟成交：{fmt_money(m5v)}；"
        if conf.get("vol60") is not None:
            conf_line = (f"- 复核（1秒K线）：近60秒真实成交 **{fmt_money(conf['vol60'])}**，"
                         f"现价≈近90秒最高×{conf['hold']:.2f}（没塌回），最近成交 {conf['age_s']:.0f} 秒前\n")
        else:
            conf_line = "- 复核：DexScreener 5分钟真实成交额达标（1秒K线暂不可用）\n"
        title = f"点火快报 · {sym}"
        desp = (
            f"**{sym}** · Solana · 首小时点火快线（30秒级盯盘·{'1分钟急拉' if is_burst else '3分钟急拉'}）\n\n"
            f"CA（欧易App链上兑换搜索）：\n`{m}`\n\n"
            f"触发时间 **{trig_bj}**（北京时间）\n"
            + rise_line +
            f"- 相对最早看到价：**{det['prepush_x']:.2f}x**（基准 ${base_px:.4g}，首次看到 {first_bj}）\n"
            f"- 推送价（现价）：**${det['price_usd']:.4g}**\n"
            f"- 信号价：${sig_px:.4g}（现价相对信号 {det['price_usd']/sig_px:.2f}x）\n"
            + vol_line + conf_line + liq_txt + "\n" +
            f"- 入池市值：{fmt_money(info.get('first_mcap'))}\n\n"
            f"风险提示：这是“出生后几分钟内强势点火”的早期信号，越早假信号越多；"
            f"请先在欧易App核验能搜到、能成交，小额试，自担风险；买卖由你决定。\n\n"
            f"👉 [点此打开欧易App·DEX兑换]({okx_app_link(m)})\n"
            f"[链上核验页](https://pumpdata.fun/check/{m})"
        )
        ok, ch, why = push_notify(title, desp, log, priority=None, lane="ignition")
        if not ok:
            log(f"[快线·推送失败] {sym} {why}")
            continue
        rec = {
            "push_channel": ch,
            "ts_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "ts_epoch": now, "lane": "ignition", "fast": True, "mint": m, "symbol": sym,
            "push_time_bj": bj_str(now), "trigger_bucket_bj": trig_bj,
            "price_usd": det["price_usd"], "prepush_x": det["prepush_x"],
            "rise_x": det["rise_x"], "up_bars": det["up_bars"],
            "med_vol_usd": det["med_vol_usd"], "liquidity_usd": liq or None,
            "first_mcap_usd": info.get("first_mcap"), "mode": "live",
            "kline_res": res, "burst": is_burst, "vol_proxy": proxy_mode,
            "conf_vol60_usd": conf.get("vol60"), "conf_hold": conf.get("hold"),
            "conf_src": conf.get("src") or "candle_1s",
            "signal_price_usd": sig_px, "rules_version": RULES_VERSION,
        }
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        ctx["push_log_text"] += line
        try:
            with open(PUSH_LOG, "a", encoding="utf-8") as f:
                f.write(line)
        except Exception as e:
            log(f"[快线·日志] 写入失败：{e}")
        ctx["state"]["last_push_ts"] = now
        ctx["seen"][m] = now
        watch.pop(m, None)
        ctx["ticks"].pop(m, None)
        sent_today += 1
        ctx["cnt"] = {"date": today, today: sent_today}
        ctx["dirty_push"] = True
        pushed += 1
        log(f"[快线·推送] {sym} [{res}] 价 ${det['price_usd']:.4g} prepush {det['prepush_x']}x "
            f"rise {det['rise_x']}x mcap {fmt_money(det['price_usd'] * 1e9)} → 已发({ch})")
    took = time.time() - t0
    ctx["state"]["diag"] = {"tick": ctx["round"], "watch": len(mints), "added": added,
                            "dex_quotes": len(quotes), "pp_prices": len(prices),
                            "with_px": n_px, "fresh": n_fresh, "cands": cands,
                            "checked": checked, "conf_ok": conf_ok, "conf_block": conf_block,
                            "gate_block": gate_block,
                            "pushed": pushed, "took_s": round(took, 1),
                            "price_interval": ctx["price_interval"],
                            "launch_interval": ctx["launch_interval"]}
    log(f"[快线·tick{ctx['round']}] watch={len(mints)} dexscreener报价={len(quotes)} 实时价={len(prices)} "
        f"有价={n_px} 活跃={n_fresh} 入池+{added} 候选={cands} 触发={checked} "
        f"复核过={conf_ok} 复核挡={conf_block} 硬排除挡={gate_block} 推={pushed} "
        f"耗时={took:.1f}s")


def run(args):
    live = bool(args.live) and not args.dry
    ctx = {
        "live": live,
        "state": load_json(STATE_FILE, {}),
        "watch": load_json(WATCH_FILE, {}),
        "seen": load_json(SEEN_FILE, {}),
        "cnt": load_json(COUNT_FILE, {}),
        "ticks": {},
        "push_log_text": "",
        "round": 0,
        "last_launch_pull": 0.0,
        "launch_interval": LAUNCH_POLL_SEC,
        "last_price_pull": 0.0,
        "price_interval": TICK_SEC,
        "last_prices": {},
        "last_commit": time.time(),
        "dirty_push": False,
    }
    try:
        if os.path.exists(PUSH_LOG):
            with open(PUSH_LOG, "r", encoding="utf-8") as f:
                ctx["push_log_text"] = f.read()
    except Exception:
        pass
    start = time.time()
    deadline = start + float(args.max_min) * 60
    log(f"=== 点火快线启动（{'LIVE' if live else 'DRY'} 每{TICK_SEC}s一轮 "
        f"计划{args.max_min}分钟 判据=急拉1.25x/3根1.5x rules={RULES_VERSION}）===")
    while True:
        t0 = time.time()
        try:
            round_once(ctx, t0)
        except Exception as e:
            import traceback
            log(f"[快线·异常] {type(e).__name__}: {e}")
            traceback.print_exc()
            time.sleep(2)
        if live and (ctx.get("dirty_push") or time.time() - ctx["last_commit"] >= STATE_COMMIT_SEC):
            ctx["dirty_push"] = False
            commit_push(ctx, "chore: ignition fast state [skip ci]")
            ctx["last_commit"] = time.time()
        if args.once or time.time() >= deadline:
            break
        now = time.time()
        nxt = (int(now) // TICK_SEC + 1) * TICK_SEC
        sleep = nxt - now
        if sleep > 0 and time.time() + sleep < deadline:
            time.sleep(sleep)
    log("[快线] 到达运行时长/单轮结束，收尾保存状态")
    if live:
        commit_push(ctx, "chore: ignition fast state [skip ci]")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="真实推送并回写状态")
    ap.add_argument("--dry", action="store_true", help="只扫描打印，不推送不写盘")
    ap.add_argument("--loop", action="store_true", help="循环模式（默认即循环）")
    ap.add_argument("--once", action="store_true", help="只跑一轮就退出（测试用）")
    ap.add_argument("--max-min", type=float, default=335.0, help="本次 job 最多运行分钟数")
    args = ap.parse_args()
    run(args)


if __name__ == "__main__":
    main()
