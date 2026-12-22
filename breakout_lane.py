#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
放量突破线（第二次信号）：监控近期上市币，一旦出现「沉默后放量启动」再推一次。
用户诉求：上市时早期线已推过一次；真正下手的是放量那一刻，需要再推一次。

判据（2026-12-21 用 A18Vnt 真实分钟线回放验证）：
  当前 5min 成交量 >= $3000 且 >= 过去 1h 基线(中位数) 的 5 倍，且价格上破近 1h 高点 → 触发。
  回放：A18Vnt 13:35 前成交极稀(地量)，17:40 稳定触发，触发价 4.25e-4 → 峰值 5.8x；
  单用「过去N根均值倍数」会被稀疏K线扭曲，在 10:55 假触发($42量)，故必须加绝对量门槛+时间窗口。

数据源：pumpdata since 增量游标纳入新币 → 批量报价筛市值区间 → DexScreener 批量粗筛放量
        → GeckoTerminal 5min OHLCV 精确确认 → 双源流动性校验 → 推送。

模式：--dry 只扫描打印（默认）；--live 真实推送（需 SERVERCHAN_SENDKEY）。
限流保护：GeckoTerminal/DexScreener 失败或 429 跳过该币，不中断；每轮最多精确确认 5 个。
"""
import os
import sys
import json
import time
import urllib.request
import urllib.parse
import statistics
from datetime import datetime, timezone, timedelta

from early_lane import (
    log, get, load_json, save_json, fnum, now_ts, today_str,
    parse_launches, batch_quotes, hard_filter, append_push_log,
    LAUNCHES_URL, UA, PUSH_LOG_FILE,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "breakout_state.json")     # since 游标
WATCH_FILE = os.path.join(BASE_DIR, "breakout_watch.json")     # {mint:{symbol,first_ts,first_mcap}}
SEEN_FILE = os.path.join(BASE_DIR, "breakout_seen.json")       # {mint: last_push_ts} 冷却
COUNT_FILE = os.path.join(BASE_DIR, "breakout_count.json")     # 独立每日额度

RULES_VERSION = "breakout_v2_prepush_gate_nocap"
LANE = "breakout"

# 推送前涨幅闸门（2026-12-22 加）：避免推在山顶。
# 真实回测 6 条信号：推送前涨 1.5x→推后 6.6x；涨 25.8x→推后仅 1.16x。
# 基准价=入池时市值/10亿（pump.fun 标准供应量）；超过 5x 视为第二/三波，不追。
MAX_PREPUSH_X = 5.0

# 监控池：保留上市后数小时（A18Vnt 上市 9h 才放量）
WINDOW_HOURS = 12
MAX_WATCH = 250
MAX_MCAP_USD = 500000         # 已暴涨到 50万+ 不再追（A18Vnt 现在 233万，早年区间才抓）
MIN_MCAP_USD = 2000           # 太粉尘跳过

# 放量判据（回放验证值）
BUCKET_SEC = 300              # 5min 桶
MIN_BREAKOUT_VOL = 3000       # 当前 5min 绝对成交量下限（剔除 $42 那种稀疏假信号）
VOL_RATIO = 5.0               # >= 过去 1h 基线中位数的 5 倍
BASELINE_BUCKETS = 12         # 过去 1h = 12 个 5min 桶
BREAKOUT_LOOKBACK = 3         # 检查最近 3 个桶（覆盖刚启动）
PRICE_BREAKOUT = True         # 要求价格上破近 1h 高点（防放量出货假启动）
# 趋势确认（2026-12-21 增强，宽松档避免误杀深V）：近 30min 价格不处于明显下跌。
# 用当前触发价不低于近 6 桶(30min)最低收盘的 TREND_FLOOR_RATIO 倍判定；
# 设 0.85 意为"跌破近30min低点15%以上才算下跌"，A18Vnt 无量横盘期不会被误杀。
TREND_CONFIRM = True
TREND_LOOKBACK_BUCKETS = 6    # 近 30min = 6 个 5min 桶
TREND_FLOOR_RATIO = 0.85      # 触发价 < 近30min最低收盘×0.85 → 判下跌，跳过

# 推送与去重：重复信号=资金反复确认，可信度更高；但要防同一波放量刷屏
MAX_PUSH_PER_MINT_PER_DAY = 3  # 同一币一天最多推 3 次（用户规则）
MIN_GAP_MIN = 30              # 同币两次信号最小间隔 30 分钟（防同一波拆成多次）
MAX_TOTAL_PER_DAY = 99999      # 2026-12-23 用户要求全部放开每日额度（原先 8）
DAILY_PUSH_LIMIT = MAX_TOTAL_PER_DAY
MAX_PUSH_PER_RUN = 50          # 每轮可推条数（原先 1）
MAX_EXACT_CHECK = 5           # 每轮最多拉 5 个 GeckoTerminal 精查（限流保护）
GT_SLEEP = 0.6                # GeckoTerminal 每次调用间隔

GT_OHLCV = ("https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/minute"
            "?aggregate=5&limit=60")


def get_pool(mint):
    """DexScreener 查主池地址（复用已验证接口）。失败返回 None。"""
    try:
        d = get("https://api.dexscreener.com/tokens/v1/solana/" + mint, timeout=20)
        arr = d if isinstance(d, list) else []
        if not arr:
            return None
        arr.sort(key=lambda x: fnum((x.get("liquidity") or {}).get("usd"), 0), reverse=True)
        return arr[0].get("pairAddress")
    except Exception as e:
        log(f"[池] {mint[:10]} 查池失败：{type(e).__name__}")
        return None


def gt_ohlcv(pool):
    """GeckoTerminal 5min OHLCV → [[ts_sec,o,h,l,c,vol_usd],...]。失败返回 []。"""
    try:
        d = get(GT_OHLCV.format(pool=pool), timeout=25)
        return (d.get("data") or {}).get("attributes", {}).get("ohlcv_list") or []
    except Exception as e:
        log(f"[K线] {pool[:10]} 拉取失败：{type(e).__name__}")
        return []


def check_breakout(ohlcv):
    """
    双条件放量判据。返回 (是否触发, 细节dict)。
    按时间分桶（5min），空桶量=0；基线用过去1h中位数（抗稀疏）。
    """
    rows = sorted(ohlcv, key=lambda x: x[0])
    if len(rows) < BASELINE_BUCKETS + 2:
        return False, {"reason": "bars_few"}
    t0 = rows[0][0]
    nb = (rows[-1][0] - t0) // BUCKET_SEC + 1
    if nb < BASELINE_BUCKETS + 2 or nb > 200:
        return False, {"reason": "window_bad"}
    vol = [0.0] * nb
    close = [None] * nb
    high = [0.0] * nb
    for r in rows:
        b = (r[0] - t0) // BUCKET_SEC
        if 0 <= b < nb:
            vol[b] += fnum(r[5], 0)
            if fnum(r[4], 0) > 0:
                close[b] = fnum(r[4], 0)
            high[b] = max(high[b], fnum(r[2], 0))
    # 价格前向填充
    last = None
    for b in range(nb):
        if close[b] is not None:
            last = close[b]
        elif last is not None:
            close[b] = last
    # 检查最近 N 个桶
    for b in range(nb - BREAKOUT_LOOKBACK, nb):
        if b < BASELINE_BUCKETS or close[b] is None:
            continue
        base = statistics.median([vol[b - k] for k in range(1, BASELINE_BUCKETS + 1)])
        if base <= 0:
            base = 1.0
        ratio = vol[b] / base
        if vol[b] < MIN_BREAKOUT_VOL or ratio < VOL_RATIO:
            continue
        if PRICE_BREAKOUT:
            prior_high = max([high[b - k] for k in range(1, BASELINE_BUCKETS + 1)] or [0])
            if prior_high > 0 and close[b] < prior_high:
                continue  # 放量但没上破近1h高点 → 疑似出货，跳过
        # 趋势确认：近30min价格不处于明显下跌（宽松，避免误杀深V启动）
        trend_ok = True
        trend_floor = 0.0
        if TREND_CONFIRM:
            window = [close[k] for k in range(max(0, b - TREND_LOOKBACK_BUCKETS), b + 1)
                      if close[k] is not None]
            if window:
                trend_floor = min(window) * TREND_FLOOR_RATIO
                if close[b] < trend_floor:
                    trend_ok = False
                    continue  # 放量但价格仍在近30min低位深跌 → 疑似下跌反弹砸盘
        # 量能比：当前量 / 触发前5min量（审计字段，便于对照回测）
        prev_vol = vol[b - 1] if b - 1 >= 0 else 0.0
        vol_liq_ratio = round(ratio, 2)  # 量能比=相对1h基线倍数，ratio 已算
        return True, {
            "bucket_idx": b, "vol_usd": round(vol[b], 2), "base_usd": round(base, 2),
            "ratio": round(ratio, 1), "price": close[b],
            "ts_sec": t0 + b * BUCKET_SEC,
            # === 审计字段（2026-12-21 增强）===
            "broke_1h_high": bool(PRICE_BREAKOUT and prior_high > 0 and close[b] >= prior_high),
            "prior_high_usd": round(prior_high, 8) if PRICE_BREAKOUT else None,
            "prev_bucket_vol_usd": round(prev_vol, 2),
            "vol_liq_ratio": vol_liq_ratio,
            "trend_ok": trend_ok,
            "trend_floor_usd": round(trend_floor, 8),
        }
    return False, {"reason": "no_spike", "last_vol": round(vol[-1], 2)}


def is_cooling(seen, mint, now):
    """同币当天推够 MAX_PUSH_PER_MINT_PER_DAY 次、或距上次不足 MIN_GAP_MIN 分钟 → 跳过。
    seen[mint] = {"day": "YYYY-MM-DD", "count": n, "last": ts}；跨天计数清零。"""
    rec = seen.get(mint)
    if not rec:
        return False
    if isinstance(rec, (int, float)):  # 兼容旧格式
        return (now - fnum(rec, 0)) < MIN_GAP_MIN * 60
    if rec.get("day") != today_str():
        return False
    if int(fnum(rec.get("count"), 0)) >= MAX_PUSH_PER_MINT_PER_DAY:
        return True
    return (now - fnum(rec.get("last"), 0)) < MIN_GAP_MIN * 60


def main():
    live = "--live" in sys.argv
    log(f"=== 放量突破线启动（{'实时推送' if live else '试运行'}）规则={RULES_VERSION} ===")

    state = load_json(STATE_FILE, {})
    watch = load_json(WATCH_FILE, {})
    seen = load_json(SEEN_FILE, {})
    cnt = load_json(COUNT_FILE, {})
    today = today_str()
    sent_today = int(fnum(cnt.get(today), 0))
    now = now_ts()

    # 1. 增量拉新币入监控池
    since = state.get("since")
    url = LAUNCHES_URL + ("?check=1&since=" + str(since) if since else "?check=1")
    try:
        data = get(url, timeout=25)
        recs = parse_launches(data)
        new_since = data.get("next") or data.get("since") or since
    except Exception as e:
        log(f"[拉取] since 新币失败：{type(e).__name__} {e}")
        recs, new_since = [], since

    added = 0
    blocked = {}
    for rec in recs:
        mint = rec.get("mint")
        if not mint or mint in watch:
            continue
        ok, why = hard_filter(rec)
        if not ok:
            blocked[why] = blocked.get(why, 0) + 1
            continue
        mc = fnum(rec.get("market_cap_usd_now"), 0)
        if mc and (mc < MIN_MCAP_USD or mc > MAX_MCAP_USD):
            continue
        watch[mint] = {
            "symbol": rec.get("symbol"), "first_ts": now, "first_mcap": mc,
            "deployer_launches": rec.get("deployer_launches_before"),
            "bundle_share": rec.get("bundle_supply_share"),
        }
        added += 1
    if blocked:
        # 只按原因类别统计条数，不打印每个DEV的具体发币数（避免刷屏）
        cats = {}
        for why, n in blocked.items():
            key = why.split("(")[0]
            cats[key] = cats.get(key, 0) + n
        log(f"[入池] 反刷量拦截 {sum(blocked.values())} 个：{cats}")
    log(f"[入池] 本轮新增 {added} 个，监控池 {len(watch)} 个")

    # 2. 清理：超窗口 / 已暴涨 / 归零
    alive = list(watch.keys())
    quotes = batch_quotes(alive) if alive else {}
    removed = 0
    for mint in alive:
        age_h = (now - fnum(watch[mint].get("first_ts"), now)) / 3600
        mc = quotes.get(mint)
        if age_h > WINDOW_HOURS or (mc is not None and mc > MAX_MCAP_USD):
            watch.pop(mint, None)
            removed += 1
    log(f"[清理] 移除超时/暴涨 {removed} 个，剩 {len(watch)} 个")

    # 3. 批量粗筛：DexScreener vol1 明显高于 vol6/6 → 近期放量
    rough = []
    mints = list(watch.keys())
    for i in range(0, len(mints), 30):
        chunk = mints[i:i + 30]
        try:
            d = get("https://api.dexscreener.com/tokens/v1/solana/" + ",".join(chunk), timeout=25)
            arr = d if isinstance(d, list) else []
            by_mint = {}
            for x in arr:
                base = (x.get("baseToken") or {}).get("address")
                if not base:
                    continue
                v = x.get("volume") or {}
                h1, h6 = fnum(v.get("h1"), 0), fnum(v.get("h6"), 0)
                # 近1h量 >= $3000 且 >= 过去6h均量的2倍 → 粗筛放量
                if h1 >= MIN_BREAKOUT_VOL and h1 >= (h6 / 6) * 2:
                    by_mint[base] = h1
            for m in chunk:
                if m in by_mint:
                    rough.append((by_mint[m], m))
        except Exception as e:
            log(f"[粗筛] DexScreener 批次失败：{type(e).__name__}")
    rough.sort(reverse=True)
    rough = rough[:MAX_EXACT_CHECK]
    log(f"[粗筛] 近期放量候选 {len(rough)} 个：{[m[:8] for _, m in rough]}")

    # 4. 精确确认 + 推送（增强：全局日上限）
    from radar import within_global_cap
    if not within_global_cap(log):
        log("[完成] 全局日上限已到，放量线本轮不推送")
        save_json(WATCH_FILE, watch)
        return
    pushed = 0
    for v1, mint in rough:
        if sent_today + pushed >= DAILY_PUSH_LIMIT or pushed >= MAX_PUSH_PER_RUN:
            break
        if is_cooling(seen, mint, now):
            log(f"[限次] {mint[:10]} 当日已推≥{MAX_PUSH_PER_MINT_PER_DAY}次或间隔<{MIN_GAP_MIN}分钟，跳过")
            continue
        info = watch[mint]
        pool = get_pool(mint)
        if not pool:
            continue
        ohlcv = gt_ohlcv(pool)
        time.sleep(GT_SLEEP)
        fired, detail = check_breakout(ohlcv)
        if not fired:
            log(f"[精查] {info.get('symbol') or mint[:8]} 未触发（{detail.get('reason')}）")
            continue
        # 双源流动性校验（复用主线）
        try:
            from trend_radar import tradability_check
            block, why, tr = tradability_check({"mint": mint})
        except Exception as e:
            log(f"[校验] tradability_check 失败：{e}")
            block, why, tr = False, "check_error", {}
        if block:
            log(f"[校验] {info.get('symbol') or mint[:8]} 被拦：{why}")
            continue
        dex = tr.get("dex") or {}
        gecko = tr.get("gecko") or {}
        px = detail["price"]
        # 推送前涨幅闸门：相对入池市值换算的单价，>5x 视为第二/三波，跳过
        first_mc = fnum(info.get("first_mcap"), 0)
        base_px = first_mc / 1e9 if first_mc > 0 else None
        prepush_x = (px / base_px) if base_px and base_px > 0 else None
        if prepush_x is not None and prepush_x > MAX_PREPUSH_X:
            log(f"[闸门] {info.get('symbol') or mint[:10]} 推送前已涨 {prepush_x:.1f}x > {MAX_PREPUSH_X}x，跳过（追高空间不足）")
            continue
        if prepush_x is None:
            log(f"[闸门] {info.get('symbol') or mint[:10]} 入池市值缺失，无法算推送前涨幅，fail-open放行并标注")
        prepush_note = (f"推送前已涨 **{prepush_x:.1f}x**（相对入池价），属早期启动。"
                        if prepush_x is not None else
                        "⚠️ 推送前涨幅基线缺失，无法校验是否追高，谨慎。")
        ts_u9 = (datetime.fromtimestamp(detail["ts_sec"], timezone.utc) + timedelta(hours=9)).strftime("%m-%d %H:%M")
        title = f"放量突破·二次信号 · {info.get('symbol') or '?'}"
        old_rec = seen.get(mint)
        sig_count = (int(fnum(old_rec.get("count"), 0)) if isinstance(old_rec, dict)
                     and old_rec.get("day") == today else 0) + 1
        # 已建池 / 待索引：DexScreener 有流动性数据视为已建池，否则待索引（不可兑）
        pool_state = "已建池" if (dex and fnum(dex.get("liq_usd")) > 0) else "待索引"
        verify_note = ("✅ 已建池（链上有流动性）" if pool_state == "已建池"
                       else "⚠️ 待索引（链上池未确认，可能暂时无法成交，务必先去 App 搜 CA 核验）")
        trend_note = ("近30min价格未明显下跌" if detail.get("trend_ok")
                      else "近30min仍在下跌（趋势确认未过，谨慎）")
        desp = (
            f"**{info.get('symbol') or '?'}** · Solana · 放量突破\n\n"
            f"CA（欧易App链上兑换搜索）：\n`{mint}`\n\n"
            f"触发时刻 **{ts_u9}**（你时区）：5分钟成交 **${detail['vol_usd']:,.0f}**，"
            f"是近1小时均量的 **{detail['ratio']:.0f}倍**，价格 **{px:.3g}**"
            + (" 上破近1小时高点" if detail.get("broke_1h_high") else "") + "。\n"
            f"趋势确认：{trend_note}；量能比 {detail.get('vol_liq_ratio', detail['ratio'])}倍。\n"
            f"{prepush_note}\n\n"
            f"**当日第 {sig_count}/{MAX_PUSH_PER_MINT_PER_DAY} 次信号**：同一币反复放量=资金反复进场，可信度更高；一天最多推3次。\n\n"
            f"可兑状态：**{verify_note}**\n"
            f"池子深度：DexScreener 流动性 ${fnum(dex.get('liq_usd')):,.0f} / 24h量 ${fnum(dex.get('vol24_usd')):,.0f}"
            + (f"；GeckoTerminal 储备 ${fnum(gecko.get('reserve_usd')):,.0f}" if gecko else "") + "\n"
            + ("> ⚠️ **可兑未完全确认**（仅单一链上源覆盖，请自己搜 CA 核验能否成交）\n" if (not dex or not gecko) else "") + "\n"
            f"这是上市后的放量启动信号（早期线可能已推过一次）。"
            f"放量后也可能立刻砸盘，请自己在欧易 App 搜 CA 核验，小额试、自担风险。\n"
            f"👉 [点此打开欧易App·DEX兑换]({__import__('radar').okx_app_link(mint)})\n"
            f"[核验页](https://pumpdata.fun/check/{mint})"
        )
        if live:
            from radar import push_notify, audit_fields_for
            ok, channel, why_push = push_notify(title, desp, log, priority="A", lane=LANE)
        else:
            channel, why_push = "dry", "dry"
            ok = True
        if not ok:
            log(f"[推送] 失败：{why_push}")
            break
        run_id = os.environ.get("GITHUB_RUN_ID", f"local-{now}")
        rec = {
            "ts_utc": datetime.now(timezone.utc).isoformat(), "run_id": run_id,
            "lane": LANE, "mint": mint, "symbol_snapshot": info.get("symbol"),
            "chain": "solana", "rules_version": RULES_VERSION,
            "signal": "volume_breakout", "signal_ts_u9": ts_u9,
            "signal_count_today": sig_count,
            "breakout_5m_vol_usd": detail["vol_usd"], "baseline_1h_usd": detail["base_usd"],
            "vol_ratio": detail["ratio"], "trigger_price_usd": px,
            # === 推送前涨幅闸门（2026-12-22）===
            "prepush_x": round(prepush_x, 2) if prepush_x is not None else None,
            "prepush_baseline_usd": round(base_px, 12) if base_px else None,
            "prepush_gate": "pass" if prepush_x is not None else "fail_open_no_baseline",
            # === 审计字段（2026-12-21 增强）===
            "broke_1h_high": detail.get("broke_1h_high"),
            "prior_high_usd": detail.get("prior_high_usd"),
            "vol_liq_ratio": detail.get("vol_liq_ratio"),
            "trend_ok": detail.get("trend_ok"),
            "liquidity_usd_snap": dex.get("liq_usd"), "vol24_usd_snap": dex.get("vol24_usd"),
            "gecko_reserve_usd_snap": gecko.get("reserve_usd"),
            "pool_state": pool_state,
            "verify_sources": {"dex": dex or None, "gecko": gecko or None, "unverified": bool(tr.get("unverified"))},
            "first_mcap_usd": info.get("first_mcap"),
            "serverchan_pushed": bool(live and channel.startswith("serverchan")),
            "push_channel": channel,
        }
        if live:
            from radar import audit_fields_for
            audit_fields_for(rec)
            append_push_log(rec)
        seen[mint] = {"day": today, "count": sig_count, "last": now}
        pushed += 1
        log(f"[推送] 放量突破 {info.get('symbol') or mint[:8]}（{detail['ratio']:.0f}倍量，价 {px:.3g}，当日第{sig_count}次）")

    if pushed:
        cnt = {"date": today, today: sent_today + pushed}
        save_json(COUNT_FILE, cnt)
        save_json(SEEN_FILE, {k: v for k, v in seen.items() if now - fnum(v.get("last") if isinstance(v, dict) else v, 0) < 7 * 86400})
    if new_since != since:
        state["since"] = new_since
        save_json(STATE_FILE, state)
    save_json(WATCH_FILE, watch)
    log(f"[完成] 放量突破线本轮推 {pushed} 条，监控池 {len(watch)}")


if __name__ == "__main__":
    main()
