# -*- coding: utf-8 -*-
"""临时探测：在 GitHub runner 上实测新币数据源延迟/覆盖/限流。跑完即删。"""
import json, time, urllib.request, datetime, statistics

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")

def get(url, timeout=20):
    t = time.time()
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            return r.status, json.loads(body.decode("utf-8", "ignore")), time.time() - t, dict(r.headers)
    except Exception as e:
        return "ERR", str(e)[:150], time.time() - t, {}

now = time.time()
print("now_utc", datetime.datetime.now(datetime.timezone.utc).isoformat())

# 1) GeckoTerminal new_pools 3 pages
allp = []
for page in range(1, 4):
    s, d, dt, h = get(f"https://api.geckoterminal.com/api/v2/networks/solana/new_pools?page={page}")
    print("gecko_new_pools page", page, s, round(dt, 2), "remain",
          h.get("X-RateLimit-Remaining") or h.get("x-ratelimit-remaining"),
          "limit", h.get("X-RateLimit-Limit") or h.get("x-ratelimit-limit"), "reset",
          h.get("X-RateLimit-Reset") or h.get("x-ratelimit-reset"))
    if isinstance(d, dict):
        for x in d.get("data") or []:
            a = x.get("attributes") or {}
            ca = (a.get("created_at") or "")
            try:
                age = now - datetime.datetime.fromisoformat(ca.replace("Z", "+00:00")).timestamp()
            except Exception:
                age = None
            rel = x.get("relationships") or {}
            base = ((rel.get("base_token") or {}).get("data") or {}).get("id", "").replace("solana_", "")
            dex = ((rel.get("dex") or {}).get("data") or {}).get("id", "")
            allp.append({"age_s": round(age) if age is not None else None, "sym": a.get("name"),
                         "mint": base, "dex": dex, "fdv": a.get("fdv_usd"),
                         "liq": a.get("reserve_in_usd"), "px": a.get("base_token_price_usd"),
                         "pool": x.get("id", "").replace("solana_", "")})
print("gecko_pools_count", len(allp), "dex_set", sorted(set(p["dex"] for p in allp)))
ages = [p["age_s"] for p in allp if p["age_s"] is not None]
if ages:
    print("gecko_age_s min/median/max", min(ages), statistics.median(ages), max(ages))
for p in allp[:15]:
    print(" G", p)

# 2) pumpdata launches
for u in ["https://pumpdata.fun/launches/since.json?check=1",
          "https://pumpdata.fun/free/launches/since.json?check=1"]:
    s, d, dt, h = get(u)
    print("pumpdata", u.split("pumpdata.fun/")[1][:45], s, round(dt, 2),
          "count", d.get("count") if isinstance(d, dict) else None,
          "keys", (list(d.keys())[:6] if isinstance(d, dict) else str(d)[:100]))
    if isinstance(d, dict) and d.get("columns"):
        mints = [r[0] for r in (d.get("launches") or [])[:5] if isinstance(r, list)]
        print("  sample_mints", mints)

# 3) pump.fun frontend
for u in ["https://frontend-api-v3.pump.fun/coins/latest",
          "https://frontend-api.pump.fun/coins/latest",
          "https://pump.fun/api/coins/latest"]:
    s, d, dt, h = get(u)
    print("pumpfun", u.split("//")[1][:35], s, round(dt, 2),
          (str(d)[:160] if s != "ERR" else d))

# 4) dexscreener
for u in ["https://api.dexscreener.com/token-profiles/latest/v1",
          "https://api.dexscreener.com/latest/dex/search?q=pump",
          "https://api.dexscreener.com/latest/dex/search?q=pump.fun"]:
    s, d, dt, h = get(u)
    print("dex", u.split("//")[1][:45], s, round(dt, 2),
          (list(d.keys()) if isinstance(d, dict) else str(d)[:100]))
    if isinstance(d, dict) and d.get("pairs"):
        ps = d.get("pairs") or []
        print("  pairs", len(ps), "sample", [(p.get("baseToken", {}).get("symbol"), p.get("pairCreatedAt")) for p in ps[:5]])

# 5) gecko ohlcv 15 rapid calls (rate limit test) + freshness
pool = next((p["pool"] for p in allp if p["pool"]), None)
print("test_pool", pool)
if pool:
    codes = {}
    t0 = time.time()
    last_h = {}
    for i in range(15):
        s2, d2, dt2, h2 = get(f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/minute?aggregate=1&limit=100&currency=usd")
        codes[str(s2)] = codes.get(str(s2), 0) + 1
        last_h = h2
    print("gecko_ohlcv_15_rapid", codes, "elapsed", round(time.time() - t0, 2),
          "remain", last_h.get("X-RateLimit-Remaining") or last_h.get("x-ratelimit-remaining"))
    s3, d3, _, _ = get(f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/minute?aggregate=1&limit=5&currency=usd")
    if s3 == 200:
        lst = ((d3.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
        now2 = time.time()
        print("gecko_last_bars_age_s", [round(now2 - int(r[0])) for r in lst])
        print("gecko_last_bar", lst[:2])
