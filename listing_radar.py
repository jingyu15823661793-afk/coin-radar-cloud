# -*- coding: utf-8 -*-
"""
新币雷达 · 收录即推模块（只读 · 不交易）
==========================================
用户第6项需求：欧易"刚收录/刚能搜到"那一刻推给他，他立刻买进去吃后面更多倍。

现实约束（诚实说明）：
  - 欧易官方扫链接口在本环境实测 502 打不通，拿不到"欧易刚收录了某币"的真实事件。
  - 所以用 pumpdata 的"毕业榜(graduations)"作为可执行代理：币建池上 PumpSwap、
    开始有真实报价的那一刻 ≈ 欧易链上开始能按合约地址搜到的时刻。
  - 这是代理，不是欧易官方收录事件。最终以用户在 App 按地址搜索为准。

与 trend_radar（净流入榜）并存，两套独立状态、独立额度，互不干扰。
用户可在 workflow 里决定启用哪个（或都启用）。

过滤（宁缺毋滥，反工作室盘）：
  - 毕业时间在本轮窗口内（新毕业）
  - 非 same_second（排除创建即毕业的流水线盘）
  - bundle_supply_share < 0.30、top_buyer_share < 0.30（排除高集中度）
  - buyers_first_10s >= 3（排除无人接盘的锁仓盘）
  - 可兑校验：price.json 有报价且市值≥1万（≈欧易能搜到能成交）
  - 官方 check 判 skip 的拦掉
  - 独立冷却 + 每日额度

模式：--dry（默认）/ --live
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SEEN_FILE = os.path.join(BASE_DIR, "listing_seen.json")
COUNT_FILE = os.path.join(BASE_DIR, "listing_count.json")
WATCH_FILE = os.path.join(BASE_DIR, "listing_watch.json")
EXITED_FILE = os.path.join(BASE_DIR, "listing_exited.json")

GRAD_URL = "https://pumpdata.fun/graduations/{day}.json"
PRICE_URL = "https://pumpdata.fun/price.json"
UA = "Mozilla/5.0 (compatible; CoinRadarListing/1.0)"

DAILY_LIMIT = 2
MIN_LIQUID_MCAP = 10_000
MAX_MCAP_USD = 1_000_000
MAX_BUNDLE = 0.30
MAX_TOP_BUYER = 0.30
MIN_BUYERS_10S = 3
GRAD_WINDOW_MIN = 30     # 只推最近30分钟内毕业的（≈刚收录）
RECOOL_HOURS = 12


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


def now_ts():
    return time.time()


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


def fetch_recent_graduations():
    """取最近 GRAD_WINDOW_MIN 分钟内毕业的币（跨 UTC 日期边界时取两天）。"""
    now = now_ts()
    days = [(datetime.fromtimestamp(now, timezone.utc) - timedelta(days=d)).strftime("%Y-%m-%d") for d in (0, 1)]
    out = {}
    for day in days:
        try:
            d = get(GRAD_URL.format(day=day))
        except Exception as e:
            log(f"[毕业榜] {day} 拉取失败：{type(e).__name__} {e}")
            continue
        cols = d.get("columns") or []
        for row in d.get("graduations") or []:
            r = dict(zip(cols, row))
            m = r.get("mint")
            g = r.get("graduated_at") or 0
            if not m or not g:
                continue
            if 0 <= now - float(g) <= GRAD_WINDOW_MIN * 60:
                out[m] = r
    return out


def batch_quotes(mints):
    out = {m: None for m in mints}
    for i in range(0, len(mints), 50):
        chunk = mints[i:i+50]
        try:
            p = get(PRICE_URL + "?" + urllib.parse.urlencode({"mints": ",".join(chunk)}))
            for x in (p.get("prices") or []):
                m = x.get("mint")
                if m in out:
                    mc = x.get("market_cap_usd")
                    out[m] = float(mc) if mc is not None else None
        except Exception as e:
            log(f"[可兑] 报价查询失败：{type(e).__name__} {e}")
        time.sleep(1)
    return out


def is_cooling(seen, mint, now):
    ts = seen.get(mint)
    if ts is None:
        return False
    try:
        return (now - float(ts)) < RECOOL_HOURS * 3600
    except (TypeError, ValueError):
        return False


def check_exit_alerts(dry):
    watch = load_json(WATCH_FILE, {})
    exited = set(load_json(EXITED_FILE, []))
    active = [m for m in watch if not watch[m].get("exited") and m not in exited]
    if not active:
        return
    quotes = batch_quotes(active)
    log(f"[离场] 检查 {len(active)} 个已推币报价")
    from radar import send_serverchan
    for m in active:
        mc = quotes.get(m)
        if mc is not None and mc >= MIN_LIQUID_MCAP:
            continue
        info = watch[m] or {}
        sym = info.get("symbol") or "?"
        base = info.get("base_cap") or 0
        desp = (
            f"### 离场警报（收录即推）\n"
            f"- **{sym}** 现在查不到报价/流动性枯竭，欧易链上大概率已卖不掉。\n"
            f"- 推送时基准市值：**{fmt_money(base)}**\n"
            f"- 请尽快核验；无法成交就当已出局，别补仓。\n\n"
            f"[核验页](https://pumpdata.fun/check/{m})"
        )
        if dry:
            log(f"  ⚠️ 离场（dry）：{sym}")
            continue
        ok, why = send_serverchan(f"⚠️ 离场提醒 · {sym}", desp, log)
        if ok:
            exited.add(m)
            watch[m]["exited"] = True
            log(f"  ⚠️ 离场已推：{sym}")
        else:
            log(f"  ⚠️ 离场推送失败：{why}")
    save_json(WATCH_FILE, watch)
    save_json(EXITED_FILE, sorted(exited)[-2000:])


def main():
    args = sys.argv[1:]
    live = "--live" in args
    mode = "live" if live else "dry"
    log(f"=== 收录即推（毕业榜代理）启动（{mode}）===")
    log("[说明] 欧易官方接口502，用毕业榜代理'刚能搜到'的时刻；非欧易官方收录事件")

    check_exit_alerts(dry=not live)

    grads = fetch_recent_graduations()
    log(f"[毕业榜] 最近{GRAD_WINDOW_MIN}分钟内毕业 {len(grads)} 个")

    seen_raw = load_json(SEEN_FILE, [])
    seen = seen_raw if isinstance(seen_raw, dict) else {m: 0 for m in seen_raw if isinstance(m, str)}
    # 跨模块去重：趋势模块已推过的币，收录模块不再推（避免同一币双推骚扰）
    trend_seen = load_json(os.path.join(BASE_DIR, "trend_seen.json"), [])
    trend_mints = set(trend_seen.keys()) if isinstance(trend_seen, dict) else set(trend_seen)
    cnt = load_json(COUNT_FILE, {})
    watch = load_json(WATCH_FILE, {})
    today = today_str()
    now = now_ts()
    sent_today = int(cnt.get(today, 0)) if cnt.get("date") == today else 0
    quota = max(0, DAILY_LIMIT - sent_today)
    log(f"[额度] 今日已推 {sent_today}/{DAILY_LIMIT}，本轮可推 {quota}")

    # 反工作室盘过滤
    passed = []
    for m, r in grads.items():
        if is_cooling(seen, m, now):
            continue
        if m in trend_mints:
            continue  # 趋势模块已推过，跳过
        if r.get("same_second"):
            continue
        bundle = float(r.get("bundle_supply_share") or 1)
        top = float(r.get("top_buyer_share") or 1)
        buyers = int(r.get("buyers_first_10s") or 0)
        if bundle >= MAX_BUNDLE or top >= MAX_TOP_BUYER or buyers < MIN_BUYERS_10S:
            continue
        passed.append(m)
    log(f"[反刷] 通过 {len(passed)}/{len(grads)}（非同一秒、bundle<30%、top<30%、10秒买家≥3）")

    # 可兑校验
    quotes = batch_quotes(passed) if passed else {}
    tradable = []
    for m in passed:
        mc = quotes.get(m)
        if mc is None or mc < MIN_LIQUID_MCAP or mc > MAX_MCAP_USD:
            continue
        tradable.append((m, mc))
    log(f"[可兑] 校验后通过 {len(tradable)} 个（有报价、市值{fmt_money(MIN_LIQUID_MCAP)}~{fmt_money(MAX_MCAP_USD)}）")

    # 官方 check 二次确认
    confirmed = []
    for m, mc in tradable:
        try:
            ck = get(f"https://pumpdata.fun/check/{m}.json", timeout=15)
        except Exception:
            continue
        if "skip" in str(ck.get("rules_say") or "").lower():
            continue
        confirmed.append((m, mc))
    log(f"[过滤] 二次确认后通过 {len(confirmed)} 个")

    if mode == "dry":
        for m, mc in confirmed[:10]:
            log(f"  ✅ {m[:16]}... | 推送基准市值 {fmt_money(mc)}")
        if not confirmed:
            log("  （本轮无新信号，正常——毕业即推本来就该极少）")
        return

    from radar import send_serverchan
    pushed = 0
    for m, mc in confirmed[:quota]:
        title = f"收录信号 · {m[:6]}…"
        desp = (
            f"### 📌 收益基准（看这里）\n"
            f"- 推送时市值：**{fmt_money(mc)}**（币刚建池、欧易链上开始能按地址搜到）\n"
            f"- 收益 = 现价市值 ÷ {fmt_money(mc)}：涨到{fmt_money(mc*2)}是2倍、"
            f"{fmt_money(mc*5)}是5倍、{fmt_money(mc*10)}是10倍\n"
            f"- ⚠️ 别看App涨幅（列表/详情口径不一致），只看本条基准\n\n"
            f"### 为什么推给你\n"
            f"- 刚毕业（建池上PumpSwap），≈ 欧易链上刚能搜到的时刻\n"
            f"- 已过滤：非同一秒毕业、集中度低、有真实买家、有报价、官方check未判skip\n\n"
            f"### 风险提醒\n"
            f"- 毕业≠会涨；这个阶段工作室盘最多，很多毕业即归零\n"
            f"- 请在欧易App按地址核验能搜到、能成交，小额试；绝不追高\n"
            f"- 这不是买入建议，盈亏自负\n\n"
            f"合约地址：`{m}`\n"
            f"[核验页](https://pumpdata.fun/check/{m})"
        )
        ok, why = send_serverchan(title, desp, log)
        if ok:
            pushed += 1
            seen[m] = now
            watch[m] = {"symbol": m[:6], "base_cap": mc, "pushed_at": now, "exited": False}
            log(f"[推送] 已推 {m[:16]}...（基准 {fmt_money(mc)}）")
        else:
            log(f"[推送] 失败：{why}")
            break

    if pushed:
        cnt = {"date": today, today: sent_today + pushed}
        save_json(COUNT_FILE, cnt)
        save_json(SEEN_FILE, seen)
        save_json(WATCH_FILE, watch)
        log(f"[额度] 今日累计 {sent_today + pushed}/{DAILY_LIMIT}")
    log(f"[完成] 本轮推送 {pushed} 条")


if __name__ == "__main__":
    main()
