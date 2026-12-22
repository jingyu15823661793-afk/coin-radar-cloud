# -*- coding: utf-8 -*-
"""临时探测 2：新池字段/延迟/限流、DexScreener 批量报价。跑完即删。"""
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
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "ignore")[:300]
        except Exception:
            body = ""
        return e.code, body, time.time() - t, dict(e.headers or {})
    except Exception as e:
        return "ERR", str(e)[:150], time.time() - t, {}

now = time.time()
print("now_utc", datetime.datetime.now(datetime.timezone.utc).isoformat())

# 1) new_pools structure + created time fields
s, d, dt, h = get("https://api.geckoterminal.com/api/v2/networks/solana/new_pools?page=1")
print("new_pools status", s, round(dt, 2), "hdr_keys", [k for k in h.keys() if "ate" in k.lower() or "limit" in k.lower()])
if s == 200:
    x = d["data"][0]
    print("item_keys", list(x.keys()))
    print("attr_keys", list((x.get("attributes") or {}).keys()))
    a = x.get("attributes") or {}
    print("pool_created_at", a.get("pool_created_at"), "created_at", a.get("created_at"))
    for it in d["data"][:20]:
        at = it.get("attributes") or {}
        ca = at.get("pool_created_at") or at.get("created_at") or ""
        try:
            age = round(now - datetime.datetime.fromisoformat(ca.replace("Z", "+00:00")).timestamp())
        except Exception:
            age = None
        dex = (((it.get("relationships") or {}).get("dex") or {}).get("data") or {}).get("id")
        mint = (((it.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id", "").replace("solana_", "")
        print(" NP", age, dex, mint[:10], at.get("name"), "fdv", at.get("fdv_usd"), "liq", at.get("reserve_in_usd"))

# collect pages 1..5
pools = {}
for page in range(1, 6):
    s, d, dt, h = get(f"https://api.geckoterminal.com/api/v2/networks/solana/new_pools?page={page}")
    if s != 200:
        print("page fail", page, s, str(d)[:120])
        break
    for it in d.get("data") or []:
        at = it.get("attributes") or {}
        rel = it.get("relationships") or {}
        mint = ((rel.get("base_token") or {}).get("data") or {}).get("id", "").replace("solana_", "")
        dex = ((rel.get("dex") or {}).get("data") or {}).get("id", "")
        ca = at.get("pool_created_at") or at.get("created_at") or ""
        try:
            age = round(now - datetime.datetime.fromisoformat(ca.replace("Z", "+00:00")).timestamp())
        except Exception:
            age = None
        pools[it.get("id")] = {"mint": mint, "dex": dex, "age_s": age, "fdv": at.get("fdv_usd"),
                               "liq": at.get("reserve_in_usd"), "pool": it.get("id", "").replace("solana_", ""),
                               "sym": at.get("name"), "px": at.get("base_token_price_usd")}
print("pages_mints", len({v["mint"] for v in pools.values()}), "dex_counts", {k: sum(1 for v in pools.values() if v["dex"] == k) for k in set(v["dex"] for v in pools.values())})

# 2) rapid new_pools 30 calls
codes = {}
fails = []
for i in range(30):
    s2, d2, dt2, h2 = get("https://api.geckoterminal.com/api/v2/networks/solana/new_pools?page=1")
    codes[str(s2)] = codes.get(str(s2), 0) + 1
    if s2 != 200 and len(fails) < 2:
        fails.append((s2, str(d2)[:200], {k: v for k, v in h2.items() if "rate" in k.lower() or "retry" in k.lower()}))
print("new_pools_rapid_30", codes, "fails", fails)

# 3) gecko ohlcv 429 body
pool = next((v["pool"] for v in pools.values() if v["dex"] in ("pump-fun", "pumpswap") and v["pool"]), None)
print("test_pool", pool)
if pool:
    for i in range(4):
        s3, d3, dt3, h3 = get(f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/minute?aggregate=1&limit=100&currency=usd")
        print(" ohlcv call", i, s3, round(dt3, 2), (str(d3)[:160] if s3 != 200 else "ok"),
              {k: v for k, v in h3.items() if "rate" in k.lower() or "retry" in k.lower()})

# 4) pumpdata launches last 15min vs gecko new pools coverage
try:
    since = int(now - 900)
    s4, d4, dt4, h4 = get(f"https://pumpdata.fun/launches/since.json?check=1&since={since}")
    if s4 == 200:
        cols = d4.get("columns") or []
        rows = d4.get("launches") or []
        print("pumpdata_15min", "count", d4.get("count"), "rows", len(rows), "cols", cols[:12], "more", d4.get("more"))
        gm = {v["mint"]: v for v in pools.values()}
        ci = cols.index("created") if "created" in cols else None
        mi = cols.index("mint") if "mint" in cols else 0
        hit = 0; ages = []; missing_age=[]
        for r in rows:
            if not isinstance(r, list):
                continue
            m = r[mi]
            cr = None
            if ci is not None:
                try:
                    v = r[ci]
                    cr = (now - datetime.datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()) if isinstance(v, str) else (now - float(v if float(v) < 1e12 else float(v) / 1000))
                except Exception:
                    cr = None
            if m in gm:
                hit += 1
                if cr is not None: ages.append(round(cr))
            else:
                if cr is not None: missing_age.append(round(cr))
        print("pumpdata_15min_in_gecko_newpools", hit, "/", len(rows), "hit_created_age_s_med", statistics.median(ages) if ages else None,
              "missing_created_age_s_med", statistics.median(missing_age) if missing_age else None,
              "missing_count", len(missing_age))
    else:
        print("pumpdata fail", s4, str(d4)[:150])
except Exception as e:
    print("pumpdata err", e)

# 5) dexscreener batch tokens quotes (30 mints)
mints = [v["mint"] for v in pools.values() if v["mint"]][:30]
if mints:
    t0 = time.time()
    s5, d5, dt5, h5 = get("https://api.dexscreener.com/latest/dex/tokens/" + ",".join(mints))
    if s5 == 200 and isinstance(d5, dict):
        ps = d5.get("pairs") or []
        print("dex_batch", s5, round(dt5, 2), "pairs", len(ps), "sample",
              [((p.get("baseToken") or {}).get("symbol"), p.get("priceUsd"), (p.get("priceChange") or {}).get("m5"),
                (p.get("volume") or {}).get("m5"), (p.get("liquidity") or {}).get("usd"), p.get("pairCreatedAt")) for p in ps[:3]])
    else:
        print("dex_batch", s5, round(dt5, 2), str(d5)[:200])
    # rapid 10 batches
    codes = {}
    t0 = time.time()
    for i in range(10):
        s6, d6, dt6, h6 = get("https://api.dexscreener.com/latest/dex/tokens/" + ",".join(mints))
        codes[str(s6)] = codes.get(str(s6), 0) + 1
    print("dex_batch_rapid_10", codes, round(time.time() - t0, 2))
