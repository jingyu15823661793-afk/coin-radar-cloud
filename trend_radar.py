# -*- coding: utf-8 -*-
"""
新币雷达 · 净流入趋势信号模块（只读 · 不交易）
=================================================
替代此前臆造过滤的 pump_radar。本模块只用「数据源官方回测过」的信号。

信号源（pumpdata.fun /trending.json，免费免 key）：
  GET https://pumpdata.fun/trending.json?window=6h&lane=new&limit=20
  按净流入（买减卖）排名的新币，且已内置反刷量规则：
    市值≥$20k、10+笔交易、前10秒买家<30%供应、dust<30%、
    PumpSwap池≥1%供应、无单区块抛售30%+、无千SOL秒级买空。

官方回测（49 个小时快照 × top10，backtest 字段原文）：
  new_6h 榜：1小时后仍在上市市值之上 28.8%、6h内翻倍 21%、
             24h内毕业 22.2%；随机新币基线仅 4.3% / 0.6%。
  → 相比随机新币，站住市值 6.7 倍、毕业 37 倍提升。

设计原则（用户定调）：
  - 只信号+推送，绝不碰钱包/私钥/下单
  - 少而精：每天最多 2 条，同一币只推一次，宁可几天不出
  - 不自己臆造过滤（历史教训：自建过滤方向反了，把高赔率币筛掉）
  - 纯 Python 标准库

模式：--dry（默认，只打印）/ --live（真实推送，需 SERVERCHAN_SENDKEY）
"""
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SEEN_FILE = os.path.join(BASE_DIR, "trend_seen.json")
COUNT_FILE = os.path.join(BASE_DIR, "trend_count.json")

TRENDING_URL = "https://pumpdata.fun/trending.json"
UA = "Mozilla/5.0 (compatible; CoinRadarTrend/1.0)"

WINDOW = "6h"
LANE = "new"
LIMIT = 20
DAILY_LIMIT = 2           # 每天最多推 2 条（用户：不要每天有，只要好的）
MAX_MCAP_USD = 1_000_000  # 超过 100 万市值不追（已涨太多）
MIN_AGE_MIN = 0           # new 榜本身就是新币，不再额外卡年龄
MAX_AGE_MIN = 360         # 超过 6 小时不算"新"


def log(msg):
    ts = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        log(f"[状态] 读取失败：{e}")
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception as e:
        log(f"[状态] 写入失败：{e}")


def today_str():
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")


def fmt_money(v):
    try:
        v = float(v or 0)
    except (TypeError, ValueError):
        return "-"
    if v >= 1_000_000:
        return f"${v/1_000_000:.2f}M"
    if v >= 1_000:
        return f"${v/1_000:.1f}K"
    return f"${v:,.0f}"


def fmt_coin(c):
    return (f"[{c.get('symbol') or '?'}] {c.get('name') or ''} | "
            f"市值 {fmt_money(c.get('market_cap_usd_now'))} | "
            f"净流入 {c.get('net_sol', 0):.1f} SOL | "
            f"买入 {c.get('buy_sol', 0):.1f} SOL / {c.get('trades', 0)} 笔 / "
            f"{c.get('buyers_in_window', 0)} 买家 | "
            f"年龄 {c.get('age_min', 0):.0f} 分钟 | "
            f"早期集中 {c.get('early_concentration_share', 0):.0%} | "
            f"dust {c.get('dust_share', 0):.0%} | "
            f"https://pump.fun/coin/{c.get('mint')}")


def main():
    args = sys.argv[1:]
    live = "--live" in args
    mode = "live" if live else "dry"
    log(f"=== 净流入趋势信号启动（{mode}）===")

    params = {"window": WINDOW, "lane": LANE, "limit": LIMIT}
    url = TRENDING_URL + "?" + urllib.parse.urlencode(params)
    try:
        d = get(url)
    except Exception as e:
        log(f"[错误] 拉取失败：{type(e).__name__} {e}")
        return

    rule = d.get("rule") or ""
    backtest = d.get("backtest") or {}
    log(f"[信号] 官方回测：{json.dumps(backtest.get('new_6h', {}), ensure_ascii=False)}")

    coins = d.get("new") or []
    log(f"[数据] new 榜 {len(coins)} 个候选")

    seen = set(load_json(SEEN_FILE, []))
    cnt = load_json(COUNT_FILE, {})
    today = today_str()
    sent_today = int(cnt.get(today, 0)) if cnt.get("date") == today else 0
    quota = max(0, DAILY_LIMIT - sent_today)
    log(f"[额度] 今日已推 {sent_today}/{DAILY_LIMIT}，本轮可推 {quota}")

    passed = []
    for c in coins:
        mint = c.get("mint")
        if not mint or mint in seen:
            continue
        mcap = float(c.get("market_cap_usd_now") or 0)
        age = float(c.get("age_min") or 0)
        if mcap <= 0 or mcap > MAX_MCAP_USD:
            continue
        if age > MAX_AGE_MIN:
            continue
        passed.append(c)

    log(f"[初筛] 通过 {len(passed)} / {len(coins)}（市值≤{fmt_money(MAX_MCAP_USD)}、年龄≤{MAX_AGE_MIN}分钟、未推过）")

    # 二次确认：查官方 check 的 rules_say，skip 的直接拦掉
    # （实测 ROBO 因 sold_together 被 skip；这是官方提供的风险判断，免费免key）
    confirmed = []
    for c in passed:
        mint = c["mint"]
        try:
            ck = get(f"https://pumpdata.fun/check/{mint}.json", timeout=15)
        except Exception as e:
            log(f"[确认] {c.get('symbol')} check 拉取失败（{type(e).__name__}），宁缺毋滥跳过")
            continue
        rules = str(ck.get("rules_say") or "")
        flags = [f.get("flag") for f in (ck.get("flags") or [])]
        if "skip" in rules.lower():
            log(f"[确认] 拦 {c.get('symbol')}：官方 check 判 skip（{flags}）")
            continue
        sim = ck.get("similar") or {}
        summary = str(sim.get("summary") or "")
        c["_check_rules"] = rules
        c["_check_flags"] = flags
        c["_check_summary"] = summary
        confirmed.append(c)
    passed = confirmed
    log(f"[过滤] 二次确认后通过 {len(passed)} 个（官方 check 未判 skip）")

    if mode == "dry":
        for c in passed[:10]:
            log("  ✅ " + fmt_coin(c))
        if not passed:
            log("  （本轮无新信号，正常——宁缺毋滥）")
        return

    # live：推送
    from radar import send_serverchan
    pushed = 0
    for c in passed[:quota]:
        title = f"净流入信号 · {c.get('symbol') or '?'}"
        bt = backtest.get("new_6h", {})
        desp = (
            f"### 为什么推给你\n"
            f"- 这是 pumpdata 官方回测过的信号：净流入榜新币\n"
            f"- 官方回测：1小时后仍在上市市值之上 {bt.get('at_or_above_listed_cap_1h_later_pct', '?')}%、"
            f"6h内翻倍 {bt.get('doubled_within_6h_pct', '?')}%、"
            f"24h内毕业 {bt.get('graduated_within_24h_pct', '?')}%\n"
            f"- 随机新币基线仅 {bt.get('baseline_new_under_1h', {}).get('at_or_above_listed_cap_1h_later_pct', '4.3')}%\n\n"
            f"### 币的情况\n{fmt_coin(c)}\n\n"
            f"### 风险提醒（必读）\n"
            f"- 回测是统计规律，**不代表这个币一定涨**；多数币仍会跌\n"
            f"- 峰值通常在数小时内出现，但也可能立刻归零\n"
            f"- 请在欧易 App 小额试买卖核验，绝不追高、绝不 all in\n"
            f"- 这不是买入建议，盈亏自负\n\n"
            f"[查看该币核验页](https://pumpdata.fun/check/{c.get('mint')})"
        )
        ok, why = send_serverchan(title, desp, log)
        if ok:
            pushed += 1
            seen.add(c["mint"])
            log(f"[推送] 已推 {c.get('symbol')}")
        else:
            log(f"[推送] 失败：{why}")
            break

    if pushed:
        cnt = {"date": today, today: sent_today + pushed}
        save_json(COUNT_FILE, cnt)
        save_json(SEEN_FILE, sorted(seen)[-2000:])
        log(f"[额度] 今日累计 {sent_today + pushed}/{DAILY_LIMIT}")
    log(f"[完成] 本轮推送 {pushed} 条")


if __name__ == "__main__":
    main()
