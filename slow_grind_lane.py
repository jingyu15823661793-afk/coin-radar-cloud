#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
慢磨毕业线（slow-grind lane）—— 独立新线，不改动老四条线与点火线的任何规则/状态/额度。

目的：抓 BROK 这一类“链上慢磨、毕业后才爆发”的币。
  BROK 实测：创建 12-12 15:55 → 毕业 12-14 04:30（磨了 36.6 小时）；mcap5 仅 $2,007、
  前10秒买家 10 人、bundle 15.1%、最大买家 2.0%；毕业后后来做到 $64万。
  老线为什么漏：
    - 早期线：观察池只留 20 分钟；且 DEV 6965 发/51 毕 会被 hard_filter 当“DEV惯犯”拦掉；
    - 点火线：观察池只留 45 分钟，只扫刚 launch 的；
    - 持续上涨线：池子只留 12 小时；放量线同样被 hard_filter 拦；
    → 慢磨币在毕业这一刻，系统没有任何一条线在看它。

v2（2026-12-23，用 30 天毕业币全样本 N=22,217 重新校准；基线 ≥2x 26.1% / ≥10x 6.93% / ≥100x 0.46%）：
  硬门槛：非秒毕业 + 毕业耗时 >= 5 分钟 + 3 <= 前10秒买家 < 100
          + bundle < 50% + 最大买家 < 50%（缺数据放行）+ DEV 历史发币 < 300 次
    回测：n=4,560（152/天）→ ≥2x 46.4% / ≥10x 19.3%（879个）/ ≥100x 0.88%（40个）
  打分（额度内排序）：买家 10~29 / bundle 10~50% / top 3~30% / 毕业 5分钟~10小时 / DEV 首次发币 加分
    回测：按分取前 150 个（5条/天）≥2x 86.0% / ≥10x 56.7%（样本内拟合，线上会打折）
v1（原版）判据（12-11~12-20 校准）：
  1. 毕业耗时 graduated_after_s >= 4 小时（14400s）
  2. 前10秒买家数 buyers_first_10s >= 10
  3. bundle 占比 < 0.60
  4. 最大买家占比 < 0.30（缺数据时不拦）
  5. 非“同秒毕业”
  以上 5 条在 10 天内命中 197 个毕业币，其中 63 个后来仍在欧易可搜（32.0%），
  全量基线 4.48% → 提升 7.1 倍；BROK、COWORKER、WEIGHTS、JEWDOLPH、pixel 等都在其中。
  注意：这是“存活/仍在可搜”口径，不是收益承诺；且 survivor 口径有幸存者偏差。

独立资源：
  - 状态：slow_grind_state.json / slow_grind_eval.json / slow_grind_seen.json / slow_grind_count.json
  - 日志：slow_grind_push_log.jsonl（独立，不占全局 30 条额度）
  - 日上限：DAILY_CAP（默认 5 条），同币只推一次（毕业只发生一次）

模式：--dry 只扫描打印（默认）；--live 真实推送（需 SERVERCHAN_SENDKEY）
"""
import os
import sys
import json
import time
import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

from early_lane import log, get, load_json, save_json, fnum, now_ts
from radar import push_notify, okx_app_link

STATE_FILE = os.path.join(BASE_DIR, "slow_grind_state.json")
EVAL_FILE = os.path.join(BASE_DIR, "slow_grind_eval.json")
SEEN_FILE = os.path.join(BASE_DIR, "slow_grind_seen.json")
COUNT_FILE = os.path.join(BASE_DIR, "slow_grind_count.json")
LOOKUP_FILE = os.path.join(BASE_DIR, "slow_grind_lookup.json")
PUSH_LOG = os.path.join(BASE_DIR, "slow_grind_push_log.jsonl")
DRY_LOG = os.path.join(BASE_DIR, "slow_grind_dry.jsonl")
GRAD_URL = "https://pumpdata.fun/graduations/{day}.json"
COIN_URL = "https://pumpdata.fun/coin?q={mint}"
DEX_URL = "https://api.dexscreener.com/tokens/v1/solana/"

# ---- 判据参数（slow_grind_v2，2026-12-23 用 30 天毕业币全样本 N=22,217 重标）----
# 全样本基线：≥2x 26.1% / ≥10x 6.93% / ≥100x 0.46%
# v2 硬门槛回测：n=4,560（152/天）→ ≥2x 46.4% / ≥10x 19.3%（879个） / ≥100x 0.88%（40个）
GRAD_S_MIN = 300          # 毕业耗时 >= 5 分钟（1~5 分钟档 ≥10x 仅 1.1%，挡掉）
BUYERS_MIN = 3            # 前10秒买家 >= 3（0~2 档 ≥10x 4.2%，低于基线）
BUYERS_MAX = 100          # 前10秒买家 < 100（≥100 档 ≥10x 5.4% / ≥100x 0 个）
BUNDLE_MAX = 0.50         # bundle < 50%（≥50% 档 ≥10x 3.8% / ≥100x 0.11%）
TOP_MAX = 0.50            # 最大买家 < 50%（≥50% 档 ≥10x 2.2%；缺数据时不拦）
DEV_MAX = 300             # DEV 历史发币 < 300 次（≥300 档 ≥10x 3.8% / ≥100x 0.13%）
MCAP_MIN = 10000.0        # 毕业时市值下限（欧易基本可搜可兑）
MCAP_MAX = 400000.0       # 毕业时市值上限（太贵不追）
MAX_LOOKUP_PER_RUN = 60   # live 每轮最多查 60 个币详情（候选约 152/天，先按粗排取前排，避免 /coin 调用暴涨）
LOOKUP_RETRY_SEC = 6 * 3600   # /coin 没索引到的币，6 小时后再试（防每轮重复打接口）

# ---- 额度 ----
DAILY_CAP = 99999         # 2026-12-23 用户要求全部放开每日额度（原先 5）
MAX_PER_RUN = 50          # 每轮可推条数（原先 2）
EVAL_KEEP_DAYS = 5        # 已评估缓存保留天数

RULES_VERSION = "slow_grind_v2_grad5m_buyers3_99_bundle50_top50_dev300_nocap_dex"


def bj_str(ts):
    return datetime.datetime.fromtimestamp(int(ts), datetime.timezone(datetime.timedelta(hours=8))).strftime("%m-%d %H:%M")


def today_bj():
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d")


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


def append_jsonl(path, rec):
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        log(f"[日志] 写入失败：{e}")


def recent_global_pushed(now):
    """读其它线留痕，24h 内推过的 mint 跳过（避免同币多条线重复推）。"""
    out = set()
    for fn in ("push_log.jsonl", "ignition_push_log.jsonl"):
        p = os.path.join(BASE_DIR, fn)
        if not os.path.exists(p):
            continue
        try:
            with open(p, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    m = r.get("mint")
                    ts = fnum(r.get("ts_epoch"), 0)
                    if m and ts and now - ts < 86400:
                        out.add(m)
        except Exception:
            pass
    return out


def fetch_day(day, cache):
    """一天一次毕业归档；失败返回 []。"""
    if day in cache:
        return cache[day]
    try:
        d = get(GRAD_URL.format(day=day), timeout=30)
        cols = d.get("columns") or []
        rows = [dict(zip(cols, x)) for x in (d.get("graduations") or []) if isinstance(x, list)]
        cache[day] = rows
    except Exception as e:
        log(f"[毕业归档] {day} 拉取失败：{type(e).__name__} {str(e)[:60]}")
        cache[day] = []
    return cache[day]


def passes_filter(r):
    """v2 判据（30 天毕业币全样本校准）。缺关键字段按不通过处理。"""
    if r.get("same_second"):
        return False
    gs = fnum(r.get("graduated_after_s"), -1)
    buy = fnum(r.get("buyers_first_10s"), -1)
    bun = r.get("bundle_supply_share")
    top = r.get("top_buyer_share")
    dev = fnum(r.get("deployer_launches_before"), 0)
    if gs < GRAD_S_MIN or buy < BUYERS_MIN or buy >= BUYERS_MAX:
        return False
    if bun is None or fnum(bun, 1.0) >= BUNDLE_MAX:
        return False
    if top is not None and fnum(top, 0.0) >= TOP_MAX:
        return False
    if dev >= DEV_MAX:
        return False
    return True


def score_candidate(c):
    """排序分（只决定本线额度内谁先推，不参与是否入池的硬判定）。
    2026-12-23 按 30 天毕业币 ≥10x 分布重标：前10秒买家 10~29 / bundle 10~50% /
    top 3~30% / 毕业 5 分钟~10 小时 / DEV 首次发币 优先。"""
    s = 0.0
    bun = c["bundle"]
    top = c["top"]
    buy = c["buyers"]
    gs = c["grad_s"]
    dev = c.get("dev") or 0
    if 10 <= buy < 30:
        s += 3.0
    elif 30 <= buy < 100:
        s += 1.0
    if 0.10 <= bun < 0.50:
        s += 1.5
    elif 0.05 <= bun < 0.10:
        s += 0.5
    if top is not None and 0.03 <= top < 0.30:
        s += 1.5
    elif top is not None and top < 0.03:
        s += 0.2
    if 300 <= gs < 3600:      # 5~60 分钟
        s += 2.5
    elif 3600 <= gs < 36000:  # 1~10 小时
        s += 2.5
    elif gs >= 36000:
        s += 0.5
    if dev == 0:
        s += 1.5
    elif dev < 100:
        s += 0.3
    mc = c.get("mcap") or 0
    if 0 < mc <= 80000:
        s += 1.0
    m5 = c.get("mcap5") or 0
    if m5 > 0 and mc > 0 and mc / m5 <= 8:
        s += 1.0
    return round(s, 2)


def fetch_dex(mints):
    """DexScreener 批量报价（30 个/批），拿 symbol + 当前市值。
    新毕业币 /coin 有 1~2 天索引延迟（刚毕业查不到），但 Dex 有 PumpSwap 池当天就能查到，
    所以慢磨线改用 Dex 做市值/符号主来源，避免额度放开后还推不出去。"""
    out = {}
    for i in range(0, len(mints), 30):
        chunk = mints[i:i + 30]
        try:
            arr = get(DEX_URL + ",".join(chunk), timeout=20)
        except Exception as e:
            log(f"[Dex] 批量失败 {type(e).__name__} {str(e)[:60]}")
            continue
        if isinstance(arr, dict):
            arr = arr.get("pairs") or []
        for p in arr or []:
            base = (p.get("baseToken") or {}).get("address")
            if base not in chunk:
                continue
            liq = fnum((p.get("liquidity") or {}).get("usd"), 0)
            old = out.get(base)
            if old is not None and old["liq"] >= liq:
                continue
            out[base] = {
                "symbol": (p.get("baseToken") or {}).get("symbol"),
                "mcap": fnum(p.get("marketCap") or p.get("fdv"), 0),
                "liq": liq,
            }
    return out


def fetch_coin(mint):
    """单币详情：symbol/name/mcap5/peak_day1/market_cap_usd_now。失败返回 None。"""
    try:
        d = get(COIN_URL.format(mint=mint), timeout=15)
        coins = d.get("coins") or []
        return coins[0] if coins else None
    except Exception as e:
        log(f"[详情] {mint[:8]} 拉取失败：{type(e).__name__}")
        return None


def main():
    live = "--live" in sys.argv
    mode = "live" if live else "dry"
    log(f"=== 慢磨毕业线启动（{mode}）判据=毕业≥{GRAD_S_MIN//60}min / {BUYERS_MIN}≤买家<{BUYERS_MAX} / "
        f"bundle<{BUNDLE_MAX} / top<{TOP_MAX} / DEV<{DEV_MAX}次 rules={RULES_VERSION} ===")

    state = load_json(STATE_FILE, {})
    evaluated = load_json(EVAL_FILE, {})   # {mint: graduated_at}
    seen = load_json(SEEN_FILE, {})        # {mint: push_ts}
    cnt = load_json(COUNT_FILE, {})
    lookup = load_json(LOOKUP_FILE, {})    # {mint: 上次查详情时间}（/coin 对新毕业币有 1~2 天索引延迟）
    now = now_ts()
    today = today_bj()
    sent_today = int(cnt.get(today, 0)) if cnt.get("date") == today else 0
    quota = max(0, DAILY_CAP - sent_today)
    log(f"[额度] 今日已推 {sent_today}/{DAILY_CAP}，本轮可推 {quota}")

    # 1) 读 UTC 今天/昨天 的毕业归档（覆盖北京时间跨天边界）
    utc_now = datetime.datetime.now(datetime.timezone.utc)
    days = [(utc_now - datetime.timedelta(days=k)).strftime("%Y-%m-%d") for k in (0, 1)]
    day_cache = {}
    rows = []
    for d in days:
        rr = fetch_day(d, day_cache)
        log(f"[归档] {d} 毕业 {len(rr)} 条")
        rows.extend(rr)

    # 2) 过滤（未评估过、v2 判据）
    fresh = []
    for r in rows:
        m = r.get("mint")
        if not m or m in evaluated:
            continue
        if not passes_filter(r):
            evaluated[m] = fnum(r.get("graduated_at"), 0)
            continue
        fresh.append({
            "mint": m,
            "symbol": None,
            "grad_ts": fnum(r.get("graduated_at"), 0),
            "created_ts": fnum(r.get("created"), 0),
            "grad_s": fnum(r.get("graduated_after_s"), 0),
            "buyers": fnum(r.get("buyers_first_10s"), 0),
            "bundle": fnum(r.get("bundle_supply_share"), 1.0),
            "top": (None if r.get("top_buyer_share") is None else fnum(r.get("top_buyer_share"), None)),
            "dev": fnum(r.get("deployer_launches_before"), 0),
        })
    log(f"[初筛] 新毕业且过 v2 判据：{len(fresh)} 个")

    pushed = 0
    if fresh:
        # 3) 查详情 / 报价 / 市值门槛
        # 候选约 152/天，先按粗排分（grad/buyers/bundle/top/dev）排序，每轮只查前 N 个详情，
        # 没查到的下轮继续（不标记已评估），避免 /coin 调用量暴涨被限流。
        fresh.sort(key=lambda c: -score_candidate(c))
        max_lookup = 20 if not live else MAX_LOOKUP_PER_RUN
        batch = []
        for c in fresh[:max_lookup]:
            lt = fnum(lookup.get(c["mint"]), 0)
            if lt and now - lt < LOOKUP_RETRY_SEC:
                continue   # 6 小时内查过还是没报价，先跳过
            batch.append(c)
        dex = fetch_dex([c["mint"] for c in batch])
        cands = []
        for c in batch:
            dx = dex.get(c["mint"])
            if not dx or not dx.get("mcap"):
                # Dex 没有该币的池子/报价（多半毕业后没成交）：记一次，6h 后再看（极端情况可走 /coin 兜底）
                coin = None
                if not dx:
                    coin = fetch_coin(c["mint"])
                    if coin is None:
                        lookup[c["mint"]] = now
                        continue
                    mc = fnum(coin.get("market_cap_usd_now"), 0)
                    if mc <= 0:
                        lookup[c["mint"]] = now
                        continue
                    sym = coin.get("symbol") or coin.get("name")
                    m5 = fnum(coin.get("market_cap_usd_at_5m"), 0) or None
                    peak1 = fnum(coin.get("peak_day1_usd"), 0) or None
                else:
                    lookup[c["mint"]] = now
                    continue
            else:
                mc = dx["mcap"]
                sym = dx.get("symbol")
                m5 = None
                peak1 = None
            if mc < MCAP_MIN or mc > MCAP_MAX:
                evaluated[c["mint"]] = c["grad_ts"]
                continue
            c["symbol"] = sym or (c["mint"][:4] + "…")
            c["mcap"] = mc
            c["mcap5"] = m5
            c["peak1"] = peak1
            c["score"] = score_candidate(c)
            cands.append(c)
        log(f"[市值] 毕业市值在 ${MCAP_MIN:,.0f}~${MCAP_MAX:,.0f}：{len(cands)} 个（Dex报价 {len(dex)}/{len(batch)}）")

        # 4) 去重 + 排序 + 推送
        pushed_mints = recent_global_pushed(now)
        cands = [c for c in cands if c["mint"] not in seen and c["mint"] not in pushed_mints]
        cands.sort(key=lambda x: (-x["score"], -x["grad_s"]))
        for c in cands[:10]:
            top_txt = "缺失" if c["top"] is None else f"{c['top']:.2f}"
            log(f"  [候选] {c['symbol']} 分{c['score']} 毕业{c['grad_s']/3600:.1f}h 买家{c['buyers']:.0f} "
                f"bundle{c['bundle']:.2f} top{top_txt} dev{c.get('dev', 0):.0f} 市值{fmt_money(c['mcap'])} "
                f"mcap5={fmt_money(c['mcap5'])}")

        for c in cands:
            if pushed >= MAX_PER_RUN or (live and sent_today + pushed >= DAILY_CAP):
                break
            m = c["mint"]
            sym = c["symbol"]
            mc = c["mcap"]
            m5 = c["mcap5"]
            pre_x = (mc / m5) if (m5 and m5 > 0) else None
            top_txt = "缺失" if c["top"] is None else f"{c['top']:.1%}"
            pre_txt = (f"，毕业时相对5分钟价 **{pre_x:.1f}x**" if pre_x else "")
            grad_txt = (f"{c['grad_s']/3600:.1f} 小时（慢磨型）" if c["grad_s"] >= 3600
                        else f"{c['grad_s']/60:.0f} 分钟（快速毕业档）")
            title = f"慢磨毕业 · {sym}"
            desp = (
                f"**{sym}** · Solana · 慢磨毕业线（独立新线）\n\n"
                f"CA（欧易App链上兑换搜索）：\n`{m}`\n\n"
                f"刚毕业 **{bj_str(c['grad_ts'])}**（北京时间）\n"
                f"- 毕业耗时：**{grad_txt}**\n"
                f"- 前10秒买家：**{c['buyers']:.0f} 人**；bundle：**{c['bundle']:.1%}**；最大买家：**{top_txt}**\n"
                f"- DEV 历史发币：**{c.get('dev', 0):.0f} 次**\n"
                f"- 毕业时市值：**{fmt_money(mc)}**（出生5分钟市值 {fmt_money(m5) if m5 else '-' }"
                + pre_txt + "）\n"
                f"- 排序分：{c['score']}\n\n"
                f"风险提示：这是“链上磨过一阵才毕业、毕业后可能启动”的慢热信号（30天毕业币全样本 ≥10x 约 6.9%，"
                f"本线口径约 19%），不是必涨；请先在欧易App核验能搜到、能成交，小额试，自担风险；买卖由你决定。\n\n"
                f"👉 [点此打开欧易App·DEX兑换]({okx_app_link(m)})\n"
                f"[链上核验页](https://pumpdata.fun/check/{m})"
            )
            rec = {
                "ts_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "ts_epoch": now, "lane": "slow_grind", "mint": m, "symbol": sym,
                "push_time_bj": bj_str(now), "graduated_at_bj": bj_str(c["grad_ts"]),
                "grad_hours": round(c["grad_s"] / 3600, 2),
                "buyers10s": c["buyers"], "bundle_share": c["bundle"], "top_buyer_share": c["top"],
                "dev_launches": c.get("dev", 0),
                "mcap_usd": mc, "mcap5_usd": m5, "prepush_x": (round(pre_x, 2) if pre_x else None),
                "score": c["score"], "mode": mode, "rules_version": RULES_VERSION,
            }
            if not live:
                log(f"[触发·dry] {sym} 毕业{c['grad_s']/3600:.1f}h 市值{fmt_money(mc)} 分{c['score']}")
                append_jsonl(DRY_LOG, rec)
                pushed += 1
                continue
            ok, channel, why = push_notify(title, desp, log, priority=None, lane="slow_grind")
            if not ok:
                log(f"[推送] 失败：{why}")
                break
            rec["push_channel"] = channel
            append_jsonl(PUSH_LOG, rec)
            seen[m] = now
            evaluated[m] = c["grad_ts"]
            pushed += 1
            log(f"[推送] {sym} 毕业{c['grad_s']/3600:.1f}h 市值{fmt_money(mc)} 分{c['score']} → 已推")

    # 5) 状态落盘（只 live 写；dry 只读）
    if live:
        cutoff = now - EVAL_KEEP_DAYS * 86400
        evaluated = {m: ts for m, ts in evaluated.items() if fnum(ts, 0) >= cutoff}
        save_json(EVAL_FILE, evaluated)
        save_json(SEEN_FILE, seen)
        lookup = {m: ts for m, ts in lookup.items() if now - fnum(ts, 0) < 3 * 86400}
        save_json(LOOKUP_FILE, lookup)
        if pushed:
            save_json(COUNT_FILE, {"date": today, today: sent_today + pushed})
        state["last_run"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        state["last_today"] = today
        save_json(STATE_FILE, state)
    log(f"[完成] 过审候选 {len(fresh)} 个，推送 {pushed} 条（{mode}）")


if __name__ == "__main__":
    main()
