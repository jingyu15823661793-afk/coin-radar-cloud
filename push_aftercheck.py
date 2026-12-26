"""推后复核提醒：只复查已推币，不改 v4.2 任何筛选规则、不减少正常推送。

两种模式：
- 常规（radar.yml 每5分钟）：检查最近 2~40 分钟推送过的币；
- --fast（push_fastcheck.yml 每1分钟）：推后 1/2/3/5 分钟各查一次，一塌就尽早发提醒。
判定一致：塌成薄池（<10 SOL 且定不出正式市值）或市值跌破推送价的 35%，
立刻补发一条「已塌别买」提醒（每个币只发一次）。
用户 2026-12-26 拍板 A：两模式各写各的状态文件（常规 push_aftercheck_state.json、
快查 push_fastcheck_state.json），只读对方状态去重，避免两个定时任务同时回写同一文件撞车。
每次复查结果落盘 data_warehouse/push_aftercheck*.jsonl，供攒样本判断要不要加硬门槛。
"""
import datetime
import json
import os
import sys
import time
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
from radar import push_notify  # 复用统一微信通道（主 Server酱 / 备 PushPlus）

PUSH_LOG = os.environ.get("AFTERCHECK_LOG") or os.path.join(BASE, "v4_push_log.jsonl")
STATE = os.path.join(BASE, "push_aftercheck_state.json")
SAMPLES = os.path.join(BASE, "data_warehouse", "push_aftercheck.jsonl")
FAST_STATE = os.path.join(BASE, "push_fastcheck_state.json")
FAST_SAMPLES = os.path.join(BASE, "data_warehouse", "push_fastcheck.jsonl")
FAST_POINTS = (60, 120, 180, 300)  # 推后 1/2/3/5 分钟各查一次
FAST_MIN_AGE_S = 45
FAST_MAX_AGE_S = 360
CST = datetime.timezone(datetime.timedelta(hours=8))
MIN_AGE_S = 120       # 常规：推后至少2分钟才复核（避免刚推就误报）
MAX_AGE_S = 40 * 60   # 常规：推后超过40分钟不再复核
CRASH_RATIO = 0.35    # 跌破推送价35%（跌超65%）视为暴跌
KEY = (os.environ.get("PTKEY") or "").strip()
DRY = "--dry" in sys.argv


def get_now(mint):
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    if KEY:
        headers["x-api-key"] = KEY
    req = urllib.request.Request("https://pumpdata.fun/now/%s.json" % mint, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def load_json(path, default):
    try:
        return json.load(open(path, encoding="utf-8"))
    except Exception:
        return default


def save_json(path, obj):
    tmp = path + ".tmp"
    json.dump(obj, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def main():
    if not os.path.exists(PUSH_LOG):
        print("[aftercheck] 无推送记录，跳过")
        return
    rows = []
    for line in open(PUSH_LOG, encoding="utf-8"):
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get("mode") == "live" and d.get("push_ok") and (d.get("price") or 0) > 0:
            rows.append(d)
    state = load_json(STATE, {})
    fast_state = load_json(FAST_STATE, {})  # 只读快查状态去重，不写快查文件
    now = int(time.time())
    # 清理24小时前的状态，避免文件无限增长
    state = {k: v for k, v in state.items() if now - int(v.get("ts_epoch") or 0) < 24 * 3600}
    checked = alerted = errs = 0
    os.makedirs(os.path.dirname(SAMPLES), exist_ok=True)
    fout = open(SAMPLES, "a", encoding="utf-8")
    try:
        for r in rows:
            mint = r.get("mint")
            ts = int(r.get("ts_epoch") or 0)
            age = now - ts
            if not mint or not (MIN_AGE_S <= age <= MAX_AGE_S):
                continue
            if state.get(mint, {}).get("alerted") or fast_state.get(mint, {}).get("alerted"):
                continue
            try:
                d = get_now(mint)
            except Exception as e:
                errs += 1
                print("[aftercheck] 查询失败 %s: %s" % (mint[:8], str(e)[:60]), flush=True)
                continue
            checked += 1
            push_p = float(r.get("price") or 0)
            mcap = d.get("market_cap_usd")
            thin = d.get("thin_market_cap_usd")
            thin_sol = d.get("thin_market_cap_sol")
            last_trade = d.get("last_trade")
            ratio = (float(mcap) / push_p) if mcap is not None else None
            # 塌池：官方定不出价、只剩<10 SOL薄池；或暴跌超过65%
            is_thin = (mcap is None and thin_sol is not None and float(thin_sol) < 10.0)
            is_crash = (ratio is not None and ratio < CRASH_RATIO)
            bad = is_thin or is_crash
            rec = {
                "checked_at": now,
                "mint": mint,
                "symbol": r.get("symbol"),
                "push_ts": ts,
                "push_price": push_p,
                "price_basis": r.get("price_basis"),
                "age_s": age,
                "now_mcap": mcap,
                "thin_mcap": thin,
                "thin_sol": thin_sol,
                "ratio": round(ratio, 3) if ratio is not None else None,
                "last_trade": last_trade,
                "bad": bad,
                "reason": "thin_pool" if is_thin else ("crash" if is_crash else ""),
            }
            fout.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fout.flush()
            state[mint] = {"ts_epoch": ts, "alerted": bool(bad), "checked_at": now, "reason": rec["reason"]}
            if bad:
                alerted += 1
                why = ("池子已塌成 %.2f SOL，官方给不出可成交价" % float(thin_sol)) if is_thin else (
                    "现价约 $%.0f，只剩推送价的 %.0f%%" % (float(mcap), (ratio or 0) * 100))
                send_alert(r, mint, ts, push_p, why, last_trade, "常规复查")
            else:
                print("[aftercheck] 正常 %s ratio=%s" % (mint[:8], rec["ratio"]), flush=True)
    finally:
        fout.close()
    save_json(STATE, state)
    print("[aftercheck] 复查 %d 币，发提醒 %d 条，失败 %d，样本累计 %d" % (
        checked, alerted, errs, sum(1 for _ in open(SAMPLES, encoding="utf-8"))), flush=True)


def send_alert(r, mint, ts, push_p, why, last_trade, tag):
    bj = datetime.datetime.fromtimestamp(ts, CST).strftime("%m-%d %H:%M:%S")
    desp = ("**⚠️ 这条推送的币已经塌了，别买**\n\n"
            "币：%s（`%s`）\n"
            "原推送时间：%s（北京），推送价 $%.0f（出生第5分自记真价）\n"
            "复核结果：%s\n"
            "最后一笔成交：%s\n\n"
            "按每币10U记 −10U；本条为事后风险提醒（%s），不改任何筛选规则。" % (
                r.get("symbol") or mint[:6], mint[:8], bj, push_p, why, last_trade or "无", tag))
    if DRY:
        print("[aftercheck][DRY] 会发提醒: %s %s" % (r.get("symbol"), why), flush=True)
    else:
        ok, ch, msg = push_notify("⚠️ 推后塌池提醒 · %s" % (r.get("symbol") or mint[:6]),
                                  desp, print, lane="aftercheck")
        print("[aftercheck] 提醒 %s -> ok=%s ch=%s (%s)" % (mint[:8], ok, ch, tag), flush=True)


def load_push_rows():
    rows = []
    if not os.path.exists(PUSH_LOG):
        return rows
    for line in open(PUSH_LOG, encoding="utf-8"):
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get("mode") == "live" and d.get("push_ok") and (d.get("price") or 0) > 0:
            rows.append(d)
    return rows


def fast_main():
    """推后 1/2/3/5 分钟各查一次，一塌立刻提醒；只读常规状态去重，只写自己的快查状态。
    一次调用补齐当前年龄之前所有未查时间点，保证每2分钟自驱或主轮5分钟兜底都不漏点。
    """
    rows = load_push_rows()
    fst = load_json(FAST_STATE, {})
    now = int(time.time())
    fst = {k: v for k, v in fst.items() if now - int(v.get("ts_epoch") or 0) < 24 * 3600}
    st = load_json(STATE, {})  # 只读常规状态去重，绝不写 push_aftercheck_state.json
    checked = alerted = errs = 0
    os.makedirs(os.path.dirname(FAST_SAMPLES), exist_ok=True)
    fout = open(FAST_SAMPLES, "a", encoding="utf-8")
    try:
        for r in rows:
            mint = r.get("mint")
            ts = int(r.get("ts_epoch") or 0)
            age = now - ts
            if not mint or not (FAST_MIN_AGE_S <= age <= FAST_MAX_AGE_S):
                continue
            if st.get(mint, {}).get("alerted") or fst.get(mint, {}).get("alerted"):
                continue
            item = fst.setdefault(mint, {"ts_epoch": ts, "done": [], "alerted": False})
            done = [int(x) for x in (item.get("done") or [])]
            pending = [p for p in FAST_POINTS if p <= age and p not in done]
            for point in pending:
                try:
                    d = get_now(mint)
                except Exception as e:
                    errs += 1
                    print("[fastcheck] 查询失败 %s: %s" % (mint[:8], str(e)[:60]), flush=True)
                    break  # 遇限流/故障不连续追查后续点，下一轮再补
                checked += 1
                push_p = float(r.get("price") or 0)
                mcap = d.get("market_cap_usd")
                thin_sol = d.get("thin_market_cap_sol")
                last_trade = d.get("last_trade")
                ratio = (float(mcap) / push_p) if mcap is not None else None
                is_thin = (mcap is None and thin_sol is not None and float(thin_sol) < 10.0)
                is_crash = (ratio is not None and ratio < CRASH_RATIO)
                bad = is_thin or is_crash
                rec = {
                    "checked_at": now, "mint": mint, "symbol": r.get("symbol"),
                    "push_ts": ts, "push_price": push_p, "point_s": point, "age_s": age,
                    "now_mcap": mcap, "thin_sol": thin_sol,
                    "ratio": round(ratio, 3) if ratio is not None else None,
                    "last_trade": last_trade, "bad": bad,
                    "reason": "thin_pool" if is_thin else ("crash" if is_crash else ""),
                }
                if not DRY:
                    fout.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    fout.flush()
                    done.append(point)
                    item["done"] = sorted(done)
                    item["checked_at"] = now
                if bad:
                    if not DRY:
                        item["alerted"] = True
                        item["reason"] = rec["reason"]
                    alerted += 1
                    why = ("池子已塌成 %.2f SOL，官方给不出可成交价" % float(thin_sol)) if is_thin else (
                        "现价约 $%.0f，只剩推送价的 %.0f%%" % (float(mcap), (ratio or 0) * 100))
                    send_alert(r, mint, ts, push_p, why, last_trade, "推后%d分钟快查" % (point // 60))
                    break
                else:
                    print("[fastcheck] 正常 %s @%ds ratio=%s" % (mint[:8], point, rec["ratio"]), flush=True)
    finally:
        fout.close()
    save_json(FAST_STATE, fst)
    print("[fastcheck] 快查 %d 次，发提醒 %d 条，失败 %d，样本累计 %d" % (
        checked, alerted, errs, sum(1 for _ in open(FAST_SAMPLES, encoding="utf-8"))), flush=True)


if __name__ == "__main__":
    fast_main() if "--fast" in sys.argv else main()
