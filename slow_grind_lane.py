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

判据（用 12-11~12-20 全量 8,485 个毕业币 + 424 个仍在欧易可搜的幸存币校准）：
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
PUSH_LOG = os.path.join(BASE_DIR, "slow_grind_push_log.jsonl")
DRY_LOG = os.path.join(BASE_DIR, "slow_grind_dry.jsonl")
GRAD_URL = "https://pumpdata.fun/graduations/{day}.json"
COIN_URL = "https://pumpdata.fun/coin?q={mint}"

# ---- 判据参数（10天全量毕业币校准）----
GRAD_S_MIN = 14400        # 毕业耗时 >= 4 小时
BUYERS_MIN = 10           # 前10秒买家 >= 10
BUNDLE_MAX = 0.60         # bundle < 60%
TOP_MAX = 0.30            # 最大买家 < 30%
MCAP_MIN = 10000.0        # 毕业时市值下限（欧易基本可搜可兑）
MCAP_MAX = 400000.0       # 毕业时市值上限（太贵不追）

# ---- 额度 ----
DAILY_CAP = 5             # 本线每日上限（独立）
MAX_PER_RUN = 2           # 每轮最多推 2 条
EVAL_KEEP_DAYS = 5        # 已评估缓存保留天数

RULES_VERSION = "slow_grind_v1_grad4h_buyers10_bundle60"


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
    """5 条慢磨判据。缺关键字段按不通过处理。"""
    if r.get("same_second"):
        return False
    gs = fnum(r.get("graduated_after_s"), -1)
    buy = fnum(r.get("buyers_first_10s"), -1)
    bun = r.get("bundle_supply_share")
    top = r.get("top_buyer_share")
    if gs < GRAD_S_MIN or buy < BUYERS_MIN:
        return False
    if bun is None or fnum(bun, 1.0) >= BUNDLE_MAX:
        return False
    if top is not None and fnum(top, 0.0) >= TOP_MAX:
        return False
    return True


def score_candidate(c):
    """排序分（启发式，只决定本线额度内谁先推，不参与是否入池的硬判定）。"""
    s = 0.0
    bun = c["bundle"]
    top = c["top"]
    buy = c["buyers"]
    gs = c["grad_s"]
    if 0.08 <= bun <= 0.35:
        s += 2.0
    elif bun < BUNDLE_MAX:
        s += 0.5
    if top is not None and 0.03 <= top <= 0.15:
        s += 2.0
    elif top is not None and top < TOP_MAX:
        s += 0.5
    if 10 <= buy <= 40:
        s += 1.5
    elif buy <= 60:
        s += 0.5
    if gs >= 21600:      # >= 6h
        s += 1.0
    if gs >= 86400:      # >= 24h
        s += 0.5
    mc = c.get("mcap") or 0
    if 0 < mc <= 80000:
        s += 1.0
    m5 = c.get("mcap5") or 0
    if m5 > 0 and mc > 0 and mc / m5 <= 8:
        s += 1.0
    return round(s, 2)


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
    log(f"=== 慢磨毕业线启动（{mode}）判据=毕业≥{GRAD_S_MIN//3600}h / 买家≥{BUYERS_MIN} / bundle<{BUNDLE_MAX} / top<{TOP_MAX} ===")

    state = load_json(STATE_FILE, {})
    evaluated = load_json(EVAL_FILE, {})   # {mint: graduated_at}
    seen = load_json(SEEN_FILE, {})        # {mint: push_ts}
    cnt = load_json(COUNT_FILE, {})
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

    # 2) 过滤（未评估过、5 条判据）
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
        })
    log(f"[初筛] 新毕业且过 5 条判据：{len(fresh)} 个")

    pushed = 0
    if fresh:
        # 3) 查详情 / 报价 / 市值门槛
        cands = []
        for i, c in enumerate(fresh):
            if not live and i >= 20:   # dry 模式最多看 20 个，避免打太猛
                break
            coin = fetch_coin(c["mint"])
            if coin is None:
                continue   # 下轮再查，不标记已评估
            mc = fnum(coin.get("market_cap_usd_now"), 0)
            if mc < MCAP_MIN or mc > MCAP_MAX:
                evaluated[c["mint"]] = c["grad_ts"]
                continue
            c["symbol"] = coin.get("symbol") or coin.get("name") or "?"
            c["mcap"] = mc
            c["mcap5"] = fnum(coin.get("market_cap_usd_at_5m"), 0) or None
            c["peak1"] = fnum(coin.get("peak_day1_usd"), 0) or None
            c["score"] = score_candidate(c)
            cands.append(c)
            if live:
                time.sleep(0.15)
        log(f"[市值] 毕业市值在 ${MCAP_MIN:,.0f}~${MCAP_MAX:,.0f}：{len(cands)} 个")

        # 4) 去重 + 排序 + 推送
        pushed_mints = recent_global_pushed(now)
        cands = [c for c in cands if c["mint"] not in seen and c["mint"] not in pushed_mints]
        cands.sort(key=lambda x: (-x["score"], -x["grad_s"]))
        for c in cands[:10]:
            top_txt = "缺失" if c["top"] is None else f"{c['top']:.2f}"
            log(f"  [候选] {c['symbol']} 分{c['score']} 毕业{c['grad_s']/3600:.1f}h 买家{c['buyers']:.0f} "
                f"bundle{c['bundle']:.2f} top{top_txt} 市值{fmt_money(c['mcap'])} mcap5={fmt_money(c['mcap5'])}")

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
            title = f"慢磨毕业 · {sym}"
            desp = (
                f"**{sym}** · Solana · 慢磨毕业线（独立新线）\n\n"
                f"CA（欧易App链上兑换搜索）：\n`{m}`\n\n"
                f"刚毕业 **{bj_str(c['grad_ts'])}**（北京时间）\n"
                f"- 毕业耗时：**{c['grad_s']/3600:.1f} 小时**（≥4h 慢磨型）\n"
                f"- 前10秒买家：**{c['buyers']:.0f} 人**；bundle：**{c['bundle']:.1%}**；最大买家：**{top_txt}**\n"
                f"- 毕业时市值：**{fmt_money(mc)}**（出生5分钟市值 {fmt_money(m5) if m5 else '-' }"
                + pre_txt + "）\n"
                f"- 排序分：{c['score']}\n\n"
                f"风险提示：这是“链上磨了很久才毕业、毕业后可能启动”的慢热信号（同类历史约 32% 仍在可搜，"
                f"基线 4.5%），不是必涨；请先在欧易App核验能搜到、能成交，小额试，自担风险；买卖由你决定。\n\n"
                f"👉 [点此打开欧易App·DEX兑换]({okx_app_link(m)})\n"
                f"[链上核验页](https://pumpdata.fun/check/{m})"
            )
            rec = {
                "ts_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "ts_epoch": now, "lane": "slow_grind", "mint": m, "symbol": sym,
                "push_time_bj": bj_str(now), "graduated_at_bj": bj_str(c["grad_ts"]),
                "grad_hours": round(c["grad_s"] / 3600, 2),
                "buyers10s": c["buyers"], "bundle_share": c["bundle"], "top_buyer_share": c["top"],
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
        if pushed:
            save_json(COUNT_FILE, {"date": today, today: sent_today + pushed})
        state["last_run"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        state["last_today"] = today
        save_json(STATE_FILE, state)
    log(f"[完成] 过审候选 {len(fresh)} 个，推送 {pushed} 条（{mode}）")


if __name__ == "__main__":
    main()
