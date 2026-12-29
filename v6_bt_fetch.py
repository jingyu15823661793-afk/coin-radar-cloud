# -*- coding: utf-8 -*-
"""v6 退出纪律回测 · 数据抓取（云端跑，带 pumpdata key 无每日上限）。

背景：pumpdata 的 /candles 只保留最近约 14 天的 recorder hour files，而当前 box 的最老
小时是 2026-12-27 17:00 UTC（之前数据被 recorder 重置清掉了）。所以能做「逐分钟回测」
的样本 = 12-27 17:00 UTC 之后毕业的币。

做法：
 1) 拉 12-27/12-28/12-29 的毕业名单 + 最近一小时 /graduations/since 补齐，筛「慢毕业」
    （same_second=false 且 graduated_after_s>=300），窗口 = 12-27 17:00 UTC ~ now。
 2) 每个币取 1m K 线一次，按 v6 生产口径算「毕业后第5分钟市值」= 收盘价(SOL)×sol_usd×1e9。
    (bar 覆盖 grad+300 取 close；没有就用 grad+300 之前最近一根有价的 bar)
 3) 入场市值 >= threshold 的币，补齐 [entry, entry+24h] 的 1 分钟 K 线（每段 480 分钟）。
产出（out/）：
  v6_bt_candidates.jsonl   全部慢毕业币的入场市值
  v6_bt_paths.jsonl.gz     达标币的分钟路径 bars=[[ts_s,o,h,l,c],...]（SOL 计价，比值与USD一致）
"""
import os
import sys
import json
import time
import gzip
import argparse
import datetime
import urllib.request
import urllib.error
from collections import Counter

URL = "https://pumpdata.fun"
KEYS = []
for _v in ((os.environ.get("PTKEY_POOL") or "") + "," + (os.environ.get("PTKEY") or "")).split(","):
    _k = _v.strip()
    if _k and _k not in KEYS:
        KEYS.append(_k)
KI = 0
UA = "Mozilla/5.0 (compatible; coin-radar-backtest/1.0)"

START_TS = int(datetime.datetime(2026, 12, 27, 17, 0, tzinfo=datetime.timezone.utc).timestamp())
GRAD_PLUS_S = 300
HORIZON_S = 86400


def log(*a):
    print(*a, flush=True)


_LAST = [0.0]
MIN_GAP = 0.85  # 实测 >1.3 次/秒就 429；这里留足余量，所有请求串行 + 全局最小间隔


def _pace():
    gap = time.time() - _LAST[0]
    if gap < MIN_GAP:
        time.sleep(MIN_GAP - gap)
    _LAST[0] = time.time()


def http_json(url, tries=6):
    """全局限速 + key 池轮换。
    429 且 retryAfter 很大(>120s) => 这把 key 被当无 key 限流（失效），丢掉换下一把。
    429 且 retryAfter 很小 => 等一下原样重试；中等(>15s)且有多把 key => 换一把立刻试。"""
    global KI
    last = None
    for i in range(tries):
        _pace()
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        if KEYS:
            req.add_header("x-api-key", KEYS[KI % len(KEYS)])
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                return json.loads(r.read().decode("utf-8", "ignore"))
        except urllib.error.HTTPError as e:
            last = e
            ra = 0.0
            try:
                ra = float(e.headers.get("Retry-After") or 0)
            except Exception:
                pass
            try:
                body = json.loads(e.read().decode("utf-8", "ignore"))
                if not ra and body.get("retryAfterMs"):
                    ra = float(body["retryAfterMs"]) / 1000.0
                if not ra and body.get("free_tier", {}).get("resets_in_s"):
                    ra = float(body["free_tier"]["resets_in_s"])
            except Exception:
                pass
            if e.code == 429 and ra > 120:
                if KEYS:
                    log("[keydead] key#%d 429 retryAfter=%.0fs -> drop (%d left)" % (KI % len(KEYS), ra, len(KEYS) - 1))
                    KEYS.pop(KI % len(KEYS))
                    KI = 0
                    if not KEYS:
                        log("[stop] no usable key left (keyless quota exhausted)")
                        return None
                    continue
                log("[stop] 429 retryAfter=%.0fs (keyless capped)" % ra)
                return None
            if e.code in (429, 503):
                if ra > 15 and len(KEYS) > 1:
                    KI = (KI + 1) % len(KEYS)
                    continue
                wait = min(max(ra or 2.0, 1.0), 20.0)
                log("[retry] %s %s wait %.1fs (%d/%d)" % (url.split("?")[0][-40:], e.code, wait, i + 1, tries))
                time.sleep(wait + 0.3)
                continue
            if e.code in (400, 404, 401, 403):
                return None
            time.sleep(1.5 + i)
        except Exception as ex:
            last = ex
            time.sleep(1.0 + i)
    log("[fail]", url[:130], str(last)[:120])
    return None


def candles(mint, frm, to):
    t0 = time.time()
    d = http_json("%s/candles/%s.json?res=1m&from=%d&to=%d" % (URL, mint, int(frm), int(to)))
    dt = time.time() - t0
    cs = (d or {}).get("candles") or []
    if dt > 3.0:
        log("[slow] %.1fs win=%dmin bars=%d" % (dt, (int(to) - int(frm)) // 60, len(cs)))
    if not d:
        return [], None, False
    return cs, d.get("sol_usd"), bool(d.get("more"))


def collect_events(now):
    """返回 {mint: {mint, sym, name, created, grad_ts, grad_after_s, same_second}}，只含慢毕业且在窗口内。"""
    days = []
    d0 = datetime.datetime(2026, 12, 27, tzinfo=datetime.timezone.utc)
    while True:
        days.append(d0.strftime("%Y-%m-%d"))
        d0 += datetime.timedelta(days=1)
        if d0.timestamp() > now:
            break
    rows = []
    for day in days:
        d = http_json("%s/graduations/%s.json" % (URL, day))
        if not d:
            continue
        cols = d.get("columns") or []
        gs = d.get("graduations") or []
        for x in gs:
            if isinstance(x, dict):
                rows.append(x)
            elif cols:
                rows.append(dict(zip(cols, x)))
        log("[graduations] %s rows=%d" % (day, len(gs)))
    # 最近一小时 since 补齐（当天文件按小时填充，可能缺最后一小时）
    d = http_json("%s/graduations/since.json?since=%d" % (URL, now - 3600))
    gs = (d or {}).get("graduations") or []
    for x in gs:
        if isinstance(x, dict):
            rows.append({"mint": x.get("mint"), "created": x.get("created"),
                         "graduated_at": x.get("ts"), "graduated_after_s": x.get("graduated_after_s"),
                         "same_second": x.get("same_second"), "symbol": x.get("symbol"),
                         "name": x.get("name")})
    log("[since] tail rows=%d" % len(gs))
    ev = {}
    for g in rows:
        m = g.get("mint")
        if not m:
            continue
        ga = g.get("graduated_at") or g.get("ts") or 0
        try:
            ga = int(ga)
        except Exception:
            continue
        if ga < START_TS or ga > now:
            continue
        if g.get("same_second"):
            continue
        gas = g.get("graduated_after_s")
        if gas is None or int(gas) < 300:
            continue
        if ga + GRAD_PLUS_S > now:
            continue
        ev[m] = {"mint": m, "sym": g.get("symbol") or "", "name": g.get("name") or "",
                 "created": int(g.get("created") or 0), "grad_ts": ga, "grad_after_s": int(gas)}
    return ev


def pick_entry(bars, target, sol):
    """与 v6 measure_mcap 同口径：取覆盖 target 的 bar 的 close；没有就取 target 之前最近一根。"""
    def _sec(x):
        x = int(x)
        return x // 1000 if x > 10 ** 11 else x

    pick = None
    for b in bars:
        s = _sec(b[0])
        if s <= target < s + 60 and b[4]:
            pick = b
            break
    if pick is None:
        prev = [b for b in bars if _sec(b[0]) <= target and b[4]]
        if prev:
            pick = prev[-1]
    if pick and sol:
        try:
            return float(pick[4]) * float(sol) * 1e9, pick
        except Exception:
            return None, None
    return None, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--threshold", type=float, default=5000.0)
    ap.add_argument("--limit", default="")
    ap.add_argument("--out-dir", default="out")
    ap.add_argument("--max-minutes", type=float, default=150.0)
    ap.add_argument("--stale-days", type=float, default=0.0)
    args = ap.parse_args()

    t_start = time.time()
    now = int(time.time())
    if args.stale_days and args.stale_days > 0:
        now = int(now - args.stale_days * 86400)  # 调试：把 now 往前挪
    os.makedirs(args.out_dir, exist_ok=True)
    log("[cfg] keys=%d threshold=%.0f limit=%s now=%s start=%s" % (
        len(KEYS), args.threshold, args.limit or "-",
        time.strftime("%m-%d %H:%M", time.gmtime(now)), time.strftime("%m-%d %H:%M", time.gmtime(START_TS))))

    ev = collect_events(now)
    log("[events] slow in window = %d" % len(ev))
    items = sorted(ev.values(), key=lambda x: x["grad_ts"])
    if args.limit:
        items = items[: int(args.limit)]

    cand_path = os.path.join(args.out_dir, "v6_bt_candidates.jsonl")
    path_path = os.path.join(args.out_dir, "v6_bt_paths.jsonl.gz")
    cand_f = open(cand_path, "w", encoding="utf-8")
    path_f = gzip.open(path_path, "wt", encoding="utf-8")

    n_done = 0
    n_path = 0
    hist = Counter()
    for it in items:
        if time.time() - t_start > args.max_minutes * 60:
            log("[stop] max-minutes reached at %d/%d" % (n_done, len(items)))
            break
        mint = it["mint"]
        grad_ts = it["grad_ts"]
        target = grad_ts + GRAD_PLUS_S
        end = min(target + HORIZON_S, now)
        bars_map = {}

        def add(cs):
            for c in cs:
                if c and len(c) >= 5 and c[4] is not None:
                    bars_map[int(c[0]) // 1000] = [int(c[0]) // 1000, c[1], c[2], c[3], c[4]]

        cs, sol, _ = candles(mint, target - 120, min(target + 360, now))
        add(cs)
        mcap_entry, entry_bar = (None, None)
        if bars_map:
            bl = [bars_map[k] for k in sorted(bars_map)]
            mcap_entry, entry_bar = pick_entry(bl, target, sol)
        rec = {"mint": mint, "sym": it["sym"], "name": it["name"], "created": it["created"],
               "grad_ts": grad_ts, "grad_after_s": it["grad_after_s"], "entry_ts": target,
               "mcap_entry": round(mcap_entry, 1) if mcap_entry else None,
               "sol_usd": sol, "n_bars": 0, "last_ts": None}
        if mcap_entry:
            b = min(int(mcap_entry // 1000) * 1000, 10 ** 9)
            hist[b] += 1
        if mcap_entry and mcap_entry >= args.threshold:
            # 补齐到 entry+24h
            last = max(bars_map) if bars_map else target - 60
            cur = max(last + 60, target)
            while cur < end:
                to = min(cur + 480 * 60, end)
                cs2, sol2, _ = candles(mint, cur, to)
                if cs2:
                    add(cs2)
                    new_last = max(int(c[0]) // 1000 for c in cs2 if c and c[4] is not None) if any(
                        c and c[4] is not None for c in cs2) else cur
                    cur = max(new_last + 60, cur + 60)
                    if sol is None and sol2:
                        sol = sol2
                else:
                    cur = to
            bl = [bars_map[k] for k in sorted(bars_map) if k >= target - 60]
            rec["n_bars"] = len(bl)
            rec["last_ts"] = bl[-1][0] if bl else None
            path_f.write(json.dumps({"mint": mint, "sym": it["sym"], "created": it["created"],
                                     "grad_ts": grad_ts, "grad_after_s": it["grad_after_s"],
                                     "entry_ts": target, "entry_ts_bar": (int(entry_bar[0]) // 1000 if int(entry_bar[0]) > 10 ** 11 else int(entry_bar[0])) if entry_bar else None,
                                     "entry_price": entry_bar[4] if entry_bar else None,
                                     "mcap_entry": round(mcap_entry, 1), "sol_usd": sol,
                                     "horizon_end": end, "bars": bl}, ensure_ascii=False) + "\n")
            n_path += 1
        cand_f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        n_done += 1
        if n_done % 25 == 0:
            cand_f.flush()
            path_f.flush()
            log("[prog] %d/%d path=%d elapsed=%.1fmin" % (n_done, len(items), n_path, (time.time() - t_start) / 60))

    cand_f.close()
    path_f.close()
    summary = {"done": n_done, "total": len(items), "n_path": n_path,
               "threshold": args.threshold, "mcap_hist_1k": {str(k): v for k, v in sorted(hist.items())},
               "elapsed_min": round((time.time() - t_start) / 60, 1),
               "now": now}
    with open(os.path.join(args.out_dir, "v6_bt_summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    log("[done]", json.dumps(summary, ensure_ascii=False)[:1200])


if __name__ == "__main__":
    main()
