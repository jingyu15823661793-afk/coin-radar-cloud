# -*- coding: utf-8 -*-
"""新币雷达 v5.2 每日汇总（影子验收用）

统计口径 = 可执行策略：15 分市值买入 -> 20/25/30 分钟离散点检查 -> +50% 止盈 / -20% 止损 / 30 分钟强退。
数据来源：v5_shadow.jsonl（confirm/exit 事件）、v5_shadow_follow.jsonl（影子跟踪）、
          v5_follow.jsonl（实盘跟踪）、v4_push_log.jsonl（实盘推送）、v4_radar_status.json（熔断状态）。
输出：v5_daily_report.json（覆盖写，每天一份），供人工/后续自动判断「影子期是否达标」。

用法: python v5_daily_report.py
"""
import os
import json
import time
import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
SHADOW_LOG = os.path.join(BASE, "v5_shadow.jsonl")
SHADOW_FOLLOW = os.path.join(BASE, "v5_shadow_follow.jsonl")
FOLLOW_LOG = os.path.join(BASE, "v5_follow.jsonl")
PUSH_LOG = os.path.join(BASE, "v4_push_log.jsonl")
STATUS_FILE = os.path.join(BASE, "v4_radar_status.json")
OUT_FILE = os.path.join(BASE, "v5_daily_report.json")
VERSION = "v5.2-20261229"
TZ = datetime.timezone(datetime.timedelta(hours=8))

EXIT_STOP, EXIT_TAKE, EXIT_DEADLINE_S = 0.8, 1.5, 1800
SMALL_AGES = (1200, 1500, 1800)


def today_cn():
    return datetime.datetime.now(TZ).strftime("%Y-%m-%d")


def day_start_epoch(day):
    d = datetime.datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=TZ)
    return int(d.timestamp())


def read_jsonl(path, since_epoch=None, limit=20000):
    out = []
    if not os.path.exists(path):
        return out
    try:
        with open(path, encoding="utf-8", errors="ignore") as fp:
            lines = fp.readlines()[-limit:]
        for ln in lines:
            try:
                r = json.loads(ln)
            except Exception:
                continue
            if since_epoch is not None and int(r.get("ts_epoch") or 0) < since_epoch:
                continue
            out.append(r)
    except Exception:
        pass
    return out


def calc_trade_outcome(rows):
    """按 20/25/30 离散点核对退出；返回 (reason, mult) 或 (None, None) 未到 30 分。"""
    rows = sorted(rows, key=lambda x: int(x.get("follow_age_s") or 0))
    last = None
    for r in rows:
        a = int(r.get("follow_age_s") or 0)
        if a not in SMALL_AGES:
            continue
        m = r.get("mult")
        if m is None:
            continue
        m = float(m)
        if m >= EXIT_TAKE:
            return "take", m
        if m <= EXIT_STOP:
            return "stop", m
        if a >= EXIT_DEADLINE_S:
            return "deadline", m
        last = m
    return None, None


def summarize_outcomes(outcomes):
    """outcomes: list of (reason, mult) 或 (None, None)。"""
    done = [m for reason, m in outcomes if m is not None]
    res = {
        "decided": len(done),
        "pending": len(outcomes) - len(done),
        "avg_mult": None, "median_mult": None,
        "win_rate": None, "take_rate": None, "stop_rate": None,
        "take": 0, "stop": 0, "deadline": 0,
    }
    if not done:
        return res
    done_sorted = sorted(done)
    n = len(done_sorted)
    med = done_sorted[n // 2] if n % 2 else (done_sorted[n // 2 - 1] + done_sorted[n // 2]) / 2
    res.update({
        "avg_mult": round(sum(done) / n, 4),
        "median_mult": round(med, 4),
        "win_rate": round(sum(1 for x in done if x > 1.0) / n, 4),
        "take_rate": round(sum(1 for r, m in outcomes if r == "take") / n, 4),
        "stop_rate": round(sum(1 for r, m in outcomes if r == "stop") / n, 4),
        "take": sum(1 for r, m in outcomes if r == "take"),
        "stop": sum(1 for r, m in outcomes if r == "stop"),
        "deadline": sum(1 for r, m in outcomes if r == "deadline"),
    })
    return res


def main():
    day = today_cn()
    t0 = day_start_epoch(day)
    now = time.time()

    shadow_rows = read_jsonl(SHADOW_LOG, since_epoch=t0)
    shadow_follow = read_jsonl(SHADOW_FOLLOW, since_epoch=t0)
    live_follow = read_jsonl(FOLLOW_LOG, since_epoch=t0)
    pushes = read_jsonl(PUSH_LOG, since_epoch=t0)

    shadow_conf = [r for r in shadow_rows if r.get("kind") == "confirm" and r.get("confirm")]
    shadow_conf_live = [r for r in shadow_conf if r.get("src") == "live"]
    shadow_conf_pass = [r for r in shadow_conf if r.get("src") == "shadow"]

    # 影子：每个确认通过币的 20/25/30 分钟跟踪
    by_mint = {}
    for r in shadow_follow:
        if r.get("src") != "shadow":
            continue
        by_mint.setdefault(r["mint"], []).append(r)
    outcomes = []
    for mint in {r["mint"] for r in shadow_conf_pass}:
        reason, mult = calc_trade_outcome(by_mint.get(mint, []))
        outcomes.append((reason, mult))
    shadow_stat = summarize_outcomes(outcomes)
    shadow_stat["confirm_pass"] = len(shadow_conf_pass)
    shadow_stat["confirm_pass_per_hour"] = round(len(shadow_conf_pass) / max(1.0, (now - t0) / 3600.0), 2)

    # 实盘（只看 v5.2 自己推的，v5.1 的旧记录不算）
    live_push = [r for r in pushes if r.get("kind") == "push" and r.get("lane") == "v5"
                 and str(r.get("rules_version") or "").startswith("v5.2")]
    live_1h = {}
    if not live_push:
        live_follow = []   # v5.2 还没真推过，v5_follow 里同版本的残留跟踪不算实盘成绩
    for r in live_follow:
        if r.get("follow_age_s") != 3600 or r.get("mcap") is None:
            continue
        if not str(r.get("rules_version") or "").startswith("v5.2"):
            continue
        base = r.get("mcap15") or r.get("mcap10")
        if base:
            live_1h[r["mint"]] = r["mcap"] / base
    live_stat = {"pushed": len(live_push), "follow_1h": len(live_1h)}
    if live_1h:
        vals = sorted(live_1h.values())
        n = len(vals)
        med = vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2
        live_stat.update({
            "m1h_median": round(med, 3),
            "m1h_break_rate": round(sum(1 for x in vals if x <= EXIT_STOP) / n, 3),
        })

    breaker = {}
    try:
        st = json.load(open(STATUS_FILE, encoding="utf-8"))
        breaker = {"mode": st.get("mode"), "paused": st.get("paused"), "breaker": st.get("breaker")}
    except Exception:
        pass

    report = {
        "date": day,
        "generated_at": datetime.datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "version": VERSION,
        "strategy": "15分买/20-30分离散点检查/+50%止盈/-20%止损/30分强退（5分钟粒度，未计滑点）",
        "shadow": shadow_stat,
        "live": live_stat,
        "breaker": breaker,
    }
    tmp = OUT_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(report, fp, ensure_ascii=False, indent=1)
    os.replace(tmp, OUT_FILE)
    print("[日报] %s 影子确认通过 %d 个（%.1f/小时），已出结果 %d 个（均 %.2fx 中位 %.2fx 胜率 %s 止盈 %s 止损 %s）| 实盘推 %d 条"
          % (day, shadow_stat["confirm_pass"], shadow_stat["confirm_pass_per_hour"],
             shadow_stat["decided"],
             shadow_stat["avg_mult"] or 0, shadow_stat["median_mult"] or 0,
             "%s%%" % round((shadow_stat["win_rate"] or 0) * 100) if shadow_stat["win_rate"] is not None else "-",
             "%s%%" % round((shadow_stat["take_rate"] or 0) * 100) if shadow_stat["take_rate"] is not None else "-",
             "%s%%" % round((shadow_stat["stop_rate"] or 0) * 100) if shadow_stat["stop_rate"] is not None else "-",
             live_stat["pushed"]), flush=True)


if __name__ == "__main__":
    main()
