#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
冷门票线（cold ticket lane）—— 专抓 ≥100x 的“冷门慢磨”型币，独立新线，不动老线。

为什么单独一条线（2026-12-23，30 天毕业币全样本 N=22,217 校准）：
  全样本基线：≥2x 26.1% / ≥10x 6.93% / ≥100x 0.46%（103 个）
  ≥100x 币的中位数画像与 ≥10x 刚好相反：
    毕业耗时 3.9 小时（10x 型 44 分钟）、bundle 1.4%（10x 型 28%）、
    最大买家 1.2%（8.3%）、前10秒买家 3 个（12 个）、DEV 历史发币 21 次（首次）、
    5 分钟市值约 $1,987（$3,470）。
  所以主力线（慢磨线）要求 bundle 10~50% / 买家 10~29，抓不到这类；
  必须单独一条“冷门票线”，独立计数、独立额度。

判据（回测 30 天 n=121，约 4 个/天）：
  1. 非“同秒毕业”
  2. 毕业耗时 1 小时 <= grad_after_s < 10 小时
  3. 冷门（满足任一）：bundle < 1% / 最大买家 < 1% / 前10秒买家 < 3 人
  4. DEV 历史发币 100~299 次（老手）
  回测：≥2x 33.1% / ≥10x 24.8% / ≥100x 11.57%（14 个，是全样本基线 0.46% 的 25 倍）
  ⚠ n 很小（121 个 / 103 个 100x 全样本），概率波动大，只能当方向不能当保证。

模式：--dry（默认）只扫描打印，不推送、不写任何状态；--live 才推送（需 SERVERCHAN_SENDKEY）。
当前线上只接 --dry 试运行一周，看真实命中再决定是否开 --live。
"""
import os
import sys
import json
import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

from early_lane import log, get, load_json, save_json, fnum, now_ts

STATE_FILE = os.path.join(BASE_DIR, "cold_ticket_state.json")
EVAL_FILE = os.path.join(BASE_DIR, "cold_ticket_eval.json")
SEEN_FILE = os.path.join(BASE_DIR, "cold_ticket_seen.json")
COUNT_FILE = os.path.join(BASE_DIR, "cold_ticket_count.json")
PUSH_LOG = os.path.join(BASE_DIR, "cold_ticket_push_log.jsonl")
GRAD_URL = "https://pumpdata.fun/graduations/{day}.json"
COIN_URL = "https://pumpdata.fun/coin?q={mint}"
DEX_URL = "https://api.dexscreener.com/tokens/v1/solana/"

# ---- 判据参数（30 天毕业币全样本校准）----
GRAD_S_MIN = 3600          # 毕业耗时 >= 1 小时
GRAD_S_MAX = 36000         # 毕业耗时 < 10 小时
DEV_MIN = 100              # DEV 历史发币 >= 100 次
DEV_MAX = 300              # DEV 历史发币 < 300 次
COLD_BUNDLE_MAX = 0.01     # bundle < 1%
COLD_TOP_MAX = 0.01        # 最大买家 < 1%
COLD_BUYERS_MAX = 3        # 前10秒买家 < 3 人
MCAP_MIN = 3000.0          # 毕业时市值下限（待 dry 校准；$3k 以下太粉尘）
MCAP_MAX = 150000.0        # 毕业时市值上限（待 dry 校准；太高体量翻不动）
DRY_LOOKUP = 30            # dry 每轮最多查 30 个详情
LIVE_LOOKUP = 40           # live 每轮最多查 40 个详情

# ---- 额度（独立；仅 --live 生效）----
DAILY_CAP = 99999          # 2026-12-23 用户要求全部放开每日额度（原先 2）
MAX_PER_RUN = 50           # 每轮可推条数（原先 1）
EVAL_KEEP_DAYS = 5

RULES_VERSION = "cold_ticket_v1_grad1_10h_cold_dev100_299_nocap_dex"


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


def fetch_day(day, cache):
    if day in cache:
        return cache[day]
    try:
        d = get(GRAD_URL.format(day=day), timeout=30)
        cols = d.get("columns") or []
        cache[day] = [dict(zip(cols, x)) for x in (d.get("graduations") or []) if isinstance(x, list)]
    except Exception as e:
        log(f"[毕业归档] {day} 拉取失败：{type(e).__name__} {str(e)[:60]}")
        cache[day] = []
    return cache[day]


def passes_filter(r):
    """冷门票线判据。缺关键字段按不通过处理（bundle/top/buyers 至少一个满足才算冷门）。"""
    if r.get("same_second"):
        return False
    gs = fnum(r.get("graduated_after_s"), -1)
    dl = fnum(r.get("deployer_launches_before"), -1)
    if gs < GRAD_S_MIN or gs >= GRAD_S_MAX:
        return False
    if dl < DEV_MIN or dl >= DEV_MAX:
        return False
    buy = r.get("buyers_first_10s")
    bun = r.get("bundle_supply_share")
    top = r.get("top_buyer_share")
    cold = ((bun is not None and fnum(bun, 1.0) < COLD_BUNDLE_MAX)
            or (top is not None and fnum(top, 1.0) < COLD_TOP_MAX)
            or (buy is not None and fnum(buy, 999) < COLD_BUYERS_MAX))
    return cold


def fetch_dex(mints):
    """DexScreener 批量报价（30 个/批）：新毕业币 /coin 索引延迟 1~2 天，Dex 当天可查。"""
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
    log(f"=== 冷门票线启动（{mode}）判据=毕业{GRAD_S_MIN/3600:.0f}~{GRAD_S_MAX/3600:.0f}h / "
        f"冷门(bundle<1%|top<1%|买家<3) / DEV {DEV_MIN}~{DEV_MAX-1}次 rules={RULES_VERSION} ===")

    evaluated = load_json(EVAL_FILE, {}) if live else {}
    seen = load_json(SEEN_FILE, {}) if live else {}
    cnt = load_json(COUNT_FILE, {}) if live else {}
    now = now_ts()
    today = today_bj()
    sent_today = int(cnt.get(today, 0)) if cnt.get("date") == today else 0
    quota = max(0, DAILY_CAP - sent_today)
    if live:
        log(f"[额度] 今日已推 {sent_today}/{DAILY_CAP}，本轮可推 {quota}")

    utc_now = datetime.datetime.now(datetime.timezone.utc)
    days = [(utc_now - datetime.timedelta(days=k)).strftime("%Y-%m-%d") for k in (0, 1)]
    day_cache = {}
    rows = []
    for d in days:
        rr = fetch_day(d, day_cache)
        log(f"[归档] {d} 毕业 {len(rr)} 条")
        rows.extend(rr)

    fresh = []
    for r in rows:
        m = r.get("mint")
        if not m or m in evaluated:
            continue
        if not passes_filter(r):
            if live:
                evaluated[m] = fnum(r.get("graduated_at"), 0)
            continue
        fresh.append({
            "mint": m,
            "grad_ts": fnum(r.get("graduated_at"), 0),
            "grad_s": fnum(r.get("graduated_after_s"), 0),
            "buyers": (None if r.get("buyers_first_10s") is None else fnum(r.get("buyers_first_10s"), None)),
            "bundle": (None if r.get("bundle_supply_share") is None else fnum(r.get("bundle_supply_share"), None)),
            "top": (None if r.get("top_buyer_share") is None else fnum(r.get("top_buyer_share"), None)),
            "dev": fnum(r.get("deployer_launches_before"), 0),
        })
    log(f"[初筛] 新毕业且过冷门票判据：{len(fresh)} 个")
    if not fresh:
        log("[完成] 本轮无候选")
        return

    max_lookup = LIVE_LOOKUP if live else DRY_LOOKUP
    batch = fresh[:max_lookup]
    dex = fetch_dex([c["mint"] for c in batch])
    cands = []
    for c in batch:
        dx = dex.get(c["mint"])
        if dx and dx.get("mcap"):
            mc = dx["mcap"]
            c["symbol"] = dx.get("symbol") or (c["mint"][:4] + "…")
            c["mcap5"] = None
            c["peak1"] = None
        else:
            # Dex 没报价时用 /coin 兜底（少量候选，不会打爆）
            coin = fetch_coin(c["mint"])
            if coin is None:
                continue
            mc = fnum(coin.get("market_cap_usd_now"), 0)
            c["symbol"] = coin.get("symbol") or coin.get("name") or "?"
            c["mcap5"] = fnum(coin.get("market_cap_usd_at_5m"), 0) or None
            c["peak1"] = fnum(coin.get("peak_day1_usd"), 0) or None
        c["mcap"] = mc
        c["in_mcap"] = bool(mc > 0 and MCAP_MIN <= mc <= MCAP_MAX)
        cands.append(c)
    log(f"[详情] 候选 {len(batch)} 个，Dex报价 {len(dex)} 个，有市值 {sum(1 for c in cands if c['mcap'] > 0)} 个")

    for c in cands[:DRY_LOOKUP]:
        b = "缺失" if c["bundle"] is None else f"{c['bundle']:.2%}"
        t = "缺失" if c["top"] is None else f"{c['top']:.2%}"
        by = "缺失" if c["buyers"] is None else f"{c['buyers']:.0f}"
        m5 = fmt_money(c["mcap5"]) if c["mcap5"] else "-"
        log(f"  [冷门] {c['symbol']} 毕业{c['grad_s']/3600:.1f}h 买家{by} bundle{b} top{t} dev{c['dev']:.0f} "
            f"市值{fmt_money(c['mcap'])} mcap5={m5} {'(在市值区间)' if c['in_mcap'] else '(市值区间外)'}")

    if not live:
        log(f"[完成] dry 模式只看不推：初筛 {len(fresh)} 个，查详情 {len(cands)} 个，"
            f"其中市值在 ${MCAP_MIN:,.0f}~${MCAP_MAX:,.0f} 内 {sum(1 for c in cands if c['in_mcap'])} 个")
        return

    from radar import push_notify, okx_app_link
    pushed = 0
    for c in cands:
        if pushed >= MAX_PER_RUN or sent_today + pushed >= DAILY_CAP:
            break
        if not c["in_mcap"] or c["mint"] in seen:
            continue
        m = c["mint"]; sym = c["symbol"]; mc = c["mcap"]
        b = "缺失" if c["bundle"] is None else f"{c['bundle']:.2%}"
        t = "缺失" if c["top"] is None else f"{c['top']:.2%}"
        by = "缺失" if c["buyers"] is None else f"{c['buyers']:.0f} 人"
        title = f"冷门票 · {sym}"
        desp = (
            f"**{sym}** · Solana · 冷门票线（试运行·抓 100x 冷门慢磨型）\n\n"
            f"CA（欧易App链上兑换搜索）：\n`{m}`\n\n"
            f"刚毕业 **{bj_str(c['grad_ts'])}**（北京时间）\n"
            f"- 毕业耗时：**{c['grad_s']/3600:.1f} 小时**（1~10 小时慢磨）\n"
            f"- 前10秒买家：**{by}**；bundle：**{b}**；最大买家：**{t}**（开局冷门）\n"
            f"- DEV 历史发币：**{c['dev']:.0f} 次**（老手 100~299 次）\n"
            f"- 毕业时市值：**{fmt_money(mc)}**\n\n"
            f"风险提示：这是冷门慢磨型的历史统计画像（30 天样本 ≥100x 率 11.6%，全样本基线 0.46%），"
            f"样本仅百余个、波动极大，不是必涨；请先在欧易App核验能搜到、能成交，小额试，自担风险；买卖由你决定。\n\n"
            f"👉 [点此打开欧易App·DEX兑换]({okx_app_link(m)})\n"
            f"[链上核验页](https://pumpdata.fun/check/{m})"
        )
        ok, channel, why = push_notify(title, desp, log, priority=None, lane="cold_ticket")
        if not ok:
            log(f"[推送] 失败：{why}")
            break
        rec = {
            "ts_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "ts_epoch": now, "lane": "cold_ticket", "mint": m, "symbol": sym,
            "push_time_bj": bj_str(now), "graduated_at_bj": bj_str(c["grad_ts"]),
            "grad_hours": round(c["grad_s"] / 3600, 2),
            "buyers10s": c["buyers"], "bundle_share": c["bundle"], "top_buyer_share": c["top"],
            "dev_launches": c["dev"], "mcap_usd": mc, "mcap5_usd": c["mcap5"],
            "push_channel": channel, "mode": "live", "rules_version": RULES_VERSION,
        }
        append_jsonl(PUSH_LOG, rec)
        seen[m] = now
        evaluated[m] = c["grad_ts"]
        pushed += 1
        log(f"[推送] {sym} 毕业{c['grad_s']/3600:.1f}h 市值{fmt_money(mc)} → 已发({channel})")

    cutoff = now - EVAL_KEEP_DAYS * 86400
    evaluated = {m: ts for m, ts in evaluated.items() if fnum(ts, 0) >= cutoff}
    save_json(EVAL_FILE, evaluated)
    save_json(SEEN_FILE, seen)
    if pushed:
        save_json(COUNT_FILE, {"date": today, today: sent_today + pushed})
    log(f"[完成] 推送 {pushed} 条（live）")


if __name__ == "__main__":
    main()
