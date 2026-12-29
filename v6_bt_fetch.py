# -*- coding: utf-8 -*-
"""v6 退出纪律回测 · 数据抓取（云端跑，带 pumpdata key 池，多线程）。

背景：pumpdata /candles 只留最近约 14 天的 recorder hour files（当前 box 最老 2026-12-27 17:00 UTC），
所以能逐分钟回测的样本 = 12-27 17:00 UTC 之后毕业的币。

步骤：
 1) 拉 12-27/12-28/12-29 的毕业名单 + 最近一小时 /graduations/since 补齐；筛「慢毕业」
    （same_second=false 且 graduated_after_s>=300），窗口 = 12-27 17:00 UTC ~ now。
 2) 每个币取一次 1m K 线 [grad+300-120, grad+300+360]，按 v6 生产口径算「毕业后第 5 分钟市值」
    = 收盘价(SOL)×sol_usd×1e9（取覆盖 grad+300 的 bar 的收盘；没有就取之前最近一根有价的）。
 3) 入场市值 >= threshold 的币，补齐 [entry, entry+24h] 的 1m K 线（每段 480 分钟）。
产出（out/）：
  v6_bt_candidates.jsonl   全部慢毕业币的入场市值
  v6_bt_paths.jsonl.gz     达标币的分钟路径 bars=[[ts_s,o,h,l,c],...]（SOL 计价，比值与 USD 一致）
"""
import os
import sys
import json
import time
import gzip
import argparse
import threading
import datetime
import urllib.request
import urllib.error
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed

URL = "https://pumpdata.fun"
UA = "Mozilla/5.0 (compatible; coin-radar-backtest/1.0)"
START_TS = int(datetime.datetime(2026, 12, 27, 17, 0, tzinfo=datetime.timezone.utc).timestamp())
GRAD_PLUS_S = 300
HORIZON_S = 86400
MIN_GAP = 0.85  # 同一线程两次请求的最小间隔（实测 >1.3 次/秒会 429）

_LOCK = threading.Lock()


class KeyPool:
    def __init__(self, keys):
        self.keys = list(keys)
        self.bad = set()
        self.i = 0

    def get(self):
        with _LOCK:
            ok = [k for k in self.keys if k not in self.bad]
            if not ok:
                return None
            k = ok[self.i % len(ok)]
            self.i += 1
            return k

    def drop(self, k):
        with _LOCK:
            self.bad.add(k)

    def alive(self):
        with _LOCK:
            return sum(1 for k in self.keys if k not in self.bad)


_KEYS = []
for _v in ((os.environ.get("PTKEY_POOL") or "") + "," + (os.environ.get("PTKEY") or "") + "," + (os.environ.get("PDK") or "")).split(","):
    _k = _v.strip()
    if _k and _k not in _KEYS:
        _KEYS.append(_k)
POOL = KeyPool(_KEYS)
_TL = threading.local()


def log(*a):
    print(*a, flush=True)


def _pace():
    last = getattr(_TL, "last", 0.0)
    gap = time.time() - last
    if gap < MIN_GAP:
        time.sleep(MIN_GAP - gap)
    _TL.last = time.time()


def http_json(url, tries=10):
    """线程内限速 + key 池轮换。429 且 retryAfter>120s => 这把 key 失效丢掉；否则按 retryAfter 等。"""
    last = None
    for i in range(tries):
        _pace()
        k = POOL.get()
        if not k:
            log("[stop] no usable key left")
            return None
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        req.add_header("x-api-key", k)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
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
                body = {}
            if e.code == 429 and ra > 120:
                if POOL.alive() > 1:
                    log("[keydead] %s... 429 retryAfter=%.0fs -> drop key" % (k[:10], ra))
                    POOL.drop(k)
                    continue
                wait = min(ra, 120.0)
                log("[retry] last key 429 ra=%.0fs wait %.0fs (%d/%d)" % (ra, wait, i + 1, tries))
                time.sleep(wait + 0.5)
                continue
            if e.code in (429, 503):
                wait = min(max(ra or 3.0, 1.0), 65.0)
                log("[retry] %s %s ra=%.0fs wait %.1fs (%d/%d)" % (url.split("?")[0][-36:], e.code, ra, wait, i + 1, tries))
                time.sleep(wait + 0.3)
                continue
            if e.code in (400, 404, 401, 403):
                return None
            time.sleep(1.5 + i)
        except Exception as ex:
            last = ex
            time.sleep(1.0 + i)
    log("[fail]", url[:120], str(last)[:120])
    return None


def candles(mint, frm, to):
    """返回 (bars, sol_usd)；请求失败（限速用尽等）返回 (None, None)，与「真的没数据」([], None) 区分。"""
    d = http_json("%s/candles/%s.json?res=1m&from=%d&to=%d" % (URL, mint, int(frm), int(to)))
    if d is None:
        return None, None
    return (d.get("candles") or []), d.get("sol_usd")


def collect_events(now):
    """{mint: {...}}：窗口内、慢毕业（非秒毕业、graduated_after_s>=300、且 grad+300<=now）的币。"""
    days = []
    d0 = datetime.datetime(2026, 12, 27, tzinfo=datetime.timezone.utc)
    while d0.timestamp() <= now:
        days.append(d0.strftime("%Y-%m-%d"))
        d0 += datetime.timedelta(days=1)
    rows = []
    for day in days:
        d = http_json("%s/graduations/%s.json" % (URL, day))
        if not d:
            continue
        cols = d.get("columns") or []
        gs = d.get("graduations") or []
        for x in gs:
            rows.append(x if isinstance(x, dict) else dict(zip(cols, x)))
        log("[graduations] %s rows=%d" % (day, len(gs)))
    d = http_json("%s/graduations/since.json?since=%d" % (URL, now - 3600))
    gs = (d or {}).get("graduations") or []
    for x in gs:
        if isinstance(x, dict):
            rows.append({"mint": x.get("mint"), "created": x.get("created"), "graduated_at": x.get("ts"),
                         "graduated_after_s": x.get("graduated_after_s"), "same_second": x.get("same_second"),
                         "symbol": x.get("symbol"), "name": x.get("name")})
    log("[since] tail rows=%d" % len(gs))
    ev = {}
    for g in rows:
        m = g.get("mint")
        if not m:
            continue
        try:
            ga = int(g.get("graduated_at") or g.get("ts") or 0)
        except Exception:
            continue
        if ga < START_TS or ga > now or ga + GRAD_PLUS_S > now:
            continue
        if g.get("same_second"):
            continue
        gas = g.get("graduated_after_s")
        if gas is None or int(gas) < 300:
            continue
        ev[m] = {"mint": m, "sym": g.get("symbol") or "", "name": g.get("name") or "",
                 "created": int(g.get("created") or 0), "grad_ts": ga, "grad_after_s": int(gas)}
    return ev


def _sec(x):
    x = int(x)
    return x // 1000 if x > 10 ** 11 else x


def pick_entry(bars, target, sol):
    """与 v6 measure_mcap 同口径：覆盖 target 的 bar 的 close；否则 target 之前最近一根有价的。"""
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


def process(it, threshold, now):
    """单个币：测入场市值；达标则补齐 24h 的 1m 路径。返回 (cand_rec, path_rec|None)。"""
    mint = it["mint"]
    grad_ts = it["grad_ts"]
    target = grad_ts + GRAD_PLUS_S
    end = min(target + HORIZON_S, now)
    bars_map = {}

    def add(cs):
        for c in cs or []:
            if c and len(c) >= 5 and c[4] is not None:
                bars_map[_sec(c[0])] = [_sec(c[0]), c[1], c[2], c[3], c[4]]

    cs, sol = candles(mint, target - 120, min(target + 360, now))
    add(cs)
    mcap_entry, entry_bar = (None, None)
    if bars_map:
        bl = [bars_map[k] for k in sorted(bars_map)]
        mcap_entry, entry_bar = pick_entry(bl, target, sol)
    rec = {"mint": mint, "sym": it["sym"], "name": it["name"], "created": it["created"],
           "grad_ts": grad_ts, "grad_after_s": it["grad_after_s"], "entry_ts": target,
           "mcap_entry": round(mcap_entry, 1) if mcap_entry else None,
           "sol_usd": sol, "n_bars": 0, "last_ts": None,
           "entry_fetch_fail": cs is None}
    path_rec = None
    if mcap_entry and mcap_entry >= threshold:
        cur = max((max(bars_map) + 60) if bars_map else target, target)
        fails = 0
        while cur < end:
            to = min(cur + 480 * 60, end)
            cs2, sol2 = candles(mint, cur, to)
            if cs2 is None:  # 这一窗请求失败（限速/网络）：重试同一窗，最多 2 次，之后跳过避免死循环
                fails += 1
                if fails <= 2:
                    time.sleep(2.0)
                    continue
                fails = 0
                cur = to
                continue
            fails = 0
            if cs2:
                add(cs2)
                ts2 = sorted(_sec(c[0]) for c in cs2 if c and c[4] is not None)
                last2 = ts2[-1] if ts2 else None
                if sol is None and sol2:
                    sol = sol2
                # 只有取到"接近窗尾"的数据才按最后一根往后接；否则说明这段没数据了，直接跳到窗尾
                if last2 is not None and last2 >= to - 600:
                    cur = last2 + 60
                else:
                    cur = to
            else:
                cur = to
        bl = [bars_map[k] for k in sorted(bars_map) if k >= target - 60]
        rec["n_bars"] = len(bl)
        rec["last_ts"] = bl[-1][0] if bl else None
        path_rec = {"mint": mint, "sym": it["sym"], "created": it["created"], "grad_ts": grad_ts,
                    "grad_after_s": it["grad_after_s"], "entry_ts": target,
                    "entry_ts_bar": _sec(entry_bar[0]) if entry_bar else None,
                    "entry_price": entry_bar[4] if entry_bar else None,
                    "mcap_entry": round(mcap_entry, 1), "sol_usd": sol,
                    "horizon_end": end, "bars": bl}
    return rec, path_rec


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--threshold", type=float, default=5000.0)
    ap.add_argument("--limit", default="")
    ap.add_argument("--skip", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--out-dir", default="out")
    ap.add_argument("--max-minutes", type=float, default=170.0)
    args = ap.parse_args()

    t_start = time.time()
    now = int(time.time())
    os.makedirs(args.out_dir, exist_ok=True)
    log("[cfg] keys=%d threshold=%.0f limit=%s skip=%d workers=%d now=%s" % (
        len(_KEYS), args.threshold, args.limit or "-", args.skip, args.workers,
        time.strftime("%m-%d %H:%M", time.gmtime(now))))

    ev = collect_events(now)
    log("[events] slow in window = %d" % len(ev))
    items = sorted(ev.values(), key=lambda x: x["grad_ts"])
    if args.skip:
        items = items[args.skip:]
    if args.limit:
        items = items[: int(args.limit)]

    cand_f = open(os.path.join(args.out_dir, "v6_bt_candidates.jsonl"), "w", encoding="utf-8")
    path_f = gzip.open(os.path.join(args.out_dir, "v6_bt_paths.jsonl.gz"), "wt", encoding="utf-8")

    n_done = 0
    n_path = 0
    n_fail = 0
    hist = Counter()
    ex = ThreadPoolExecutor(max_workers=max(1, args.workers))
    futs = {ex.submit(process, it, args.threshold, now): it for it in items}
    stop_early = False
    for fut in as_completed(futs):
        it = futs[fut]
        try:
            rec, path_rec = fut.result()
        except Exception as e:
            n_fail += 1
            log("[err] %s %s" % (it["mint"][:10], str(e)[:120]))
            continue
        cand_f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        n_done += 1
        if rec.get("mcap_entry"):
            hist[min(int(rec["mcap_entry"] // 1000) * 1000, 10 ** 9)] += 1
        if path_rec:
            path_f.write(json.dumps(path_rec, ensure_ascii=False) + "\n")
            n_path += 1
        if n_done % 15 == 0:
            cand_f.flush()
            path_f.flush()
            log("[prog] %d/%d path=%d fail=%d elapsed=%.1fmin" % (n_done, len(items), n_path, n_fail,
                                                                (time.time() - t_start) / 60))
        if time.time() - t_start > args.max_minutes * 60:
            stop_early = True
            for f in futs:
                f.cancel()
            break
    ex.shutdown(wait=not stop_early, cancel_futures=True)
    cand_f.close()
    path_f.close()
    summary = {"done": n_done, "total": len(items), "n_path": n_path, "n_fail": n_fail,
               "threshold": args.threshold, "skip": args.skip,
               "mcap_hist_1k": {str(k): v for k, v in sorted(hist.items())},
               "elapsed_min": round((time.time() - t_start) / 60, 1), "now": now,
               "stopped_early": stop_early}
    with open(os.path.join(args.out_dir, "v6_bt_summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    log("[done]", json.dumps(summary, ensure_ascii=False)[:1400])


if __name__ == "__main__":
    main()
