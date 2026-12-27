# -*- coding: utf-8 -*-
"""出生后 5/10/15/20/30 分钟旁路采样器（离线，不发推送、不动线上 v4.6）
key 只从环境变量 PDK 读取，不落盘、不写日志、不进仓库。
每轮拉最近 40 分钟新出生币，对命中 5/10/15/20/30 分档位的币记一次 /now 全字段快照。
"""
import os, json, time, gzip, urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

K = os.environ.get("PDK")
if not K:
    raise SystemExit("missing PDK env")
OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
BASE = "https://pumpdata.fun"
OUT = os.environ.get("BYPASS_OUT", "E:/stage3cloud_push_v2/bypass_10_30.jsonl")
DEDUP_DIR = os.environ.get("BYPASS_DEDUP_DIR")
SLOTS = [5, 10, 15, 20, 25, 30]
TOL = 155  # 秒；配合每5分钟一轮，相邻档间隔300秒、窗口310秒，无缝不漏


def get(path):
    req = urllib.request.Request(BASE + path, headers={"x-api-key": K})
    with OP.open(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def main():
    now = time.time()
    since = int(now - 2400)
    launches, cols = [], None
    for _ in range(12):
        d = get("/launches/since.json?since=%d" % since)
        cols = d["columns"]
        launches.extend(d["launches"])
        if not d.get("more") or not d.get("next_since"):
            break
        since = int(d["next_since"])
    mi, ci = cols.index("mint"), cols.index("created")
    done = set()
    files = [OUT] if os.path.exists(OUT) else []
    if DEDUP_DIR and os.path.isdir(DEDUP_DIR):
        for root, _, names in os.walk(DEDUP_DIR):
            for nm in names:
                if nm.endswith(".jsonl") or nm.endswith(".jsonl.gz"):
                    files.append(os.path.join(root, nm))
    for p in files:
        op = gzip.open(p, "rt", encoding="utf-8") if p.endswith(".gz") else open(p, encoding="utf-8")
        with op:
            for ln in op:
                try:
                    o = json.loads(ln)
                    done.add((o["mint"], o["slot"]))
                except Exception:
                    pass
    todo = []
    for row in launches:
        mint, created = row[mi], row[ci]
        age = now - float(created)
        for s in SLOTS:
            if (mint, s) not in done and abs(age - s * 60) <= TOL:
                todo.append((mint, s, created, age, dict(zip(cols, row))))

    def fetch(task):
        mint, s, created, age, launch = task
        n = get("/now/" + mint + ".json")
        ck_info = None
        # /check 免费 key 限每小时120次，只对10分时已起势(进度>=30%)的重点币调用
        if s == 10 and float(n.get("curve_progress") or 0) >= 30:
            try:
                ck = get("/check/" + mint + ".json")
                lk = ck.get("launch") or {}
                ck_info = {
                    "bundle": lk.get("bundle_at_creation"),
                    "insider": lk.get("insider_supply_share"),
                    "grad_s": lk.get("graduated_after_s"),
                    "deployer": lk.get("deployer"),
                    "same_name_before": lk.get("same_name_before"),
                    "matches": lk.get("matches"),
                    "flags": ck.get("flags"),
                    "dead": ck.get("dead"),
                }
            except Exception:
                ck_info = None
        return {
            "mint": mint, "slot": s, "created": created,
            "check": ck_info,
            "age_s": round(age, 1), "ts": now,
            "price_usd": n.get("price_usd"),
            "mcap": n.get("market_cap_usd"),
            "progress": n.get("curve_progress"),
            "volume": n.get("volume"),
            "flow": n.get("flow"),
            "liq": n.get("liquidity_sol"),
            "holders": n.get("holders"),
            "impact": n.get("price_impact"),
            "change_pct": n.get("change_pct"),
            "high12": n.get("high_12h"),
            "last_trade": n.get("last_trade"),
            "venue": n.get("venue"),
            "launch": launch,
        }

    new, err = 0, 0
    parent = os.path.dirname(OUT)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with ThreadPoolExecutor(max_workers=10) as pool:
        futs = {pool.submit(fetch, t): t for t in todo}
        with open(OUT, "a", encoding="utf-8") as f:
            for fut in as_completed(futs):
                t = futs[fut]
                try:
                    f.write(json.dumps(fut.result(), ensure_ascii=False) + "\n")
                    f.flush()
                    done.add((t[0], t[1]))
                    new += 1
                except Exception as e:
                    err += 1
                    print("ERR", t[0], t[1], str(e)[:80])
    print("launches=%d todo=%d new_records=%d errors=%d total_done=%d" % (
        len(launches), len(todo), new, err, len(done)))


if __name__ == "__main__":
    main()
