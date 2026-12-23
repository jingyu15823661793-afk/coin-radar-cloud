# -*- coding: utf-8 -*-
import json, time, urllib.request

WANT = {'GDaJ4dN8TrhhnoqjA4D2Yb6dGz9aCbo9TfsJJHcspump': {'grad': 5.69, 'buy': 1, 'bun': 0.005949, 'top': None, 'dev': 137}, 'm7vVcKoA22qp7HQdxh4xyL3jCsLddZB2kX7acgxpump': {'grad': 5.72, 'buy': 1, 'bun': 0.005769, 'top': None, 'dev': 143}, 'DwdqtUsK8owQRQ4QJDToGKnzkDwS4FygubTRwiLVpump': {'grad': 5.53, 'buy': 1, 'bun': 0.000128, 'top': None, 'dev': 146}, '2CRShqHsp5jmKtweAiekDFzpLGH96fnyEjEPjR8Fpump': {'grad': 5.55, 'buy': 1, 'bun': 0.000128, 'top': None, 'dev': 146}, 'BpEH15EDJMQw22PbR6F7rru5TXVuXvrcpRxCDUMTpump': {'grad': 5.6, 'buy': 1, 'bun': 0.000128, 'top': None, 'dev': 149}, 'FPAHM6MoLeuFZ8DcpQvrmHdwNBW4T9VWX8WNXFoCpump': {'grad': 5.63, 'buy': 1, 'bun': 0.000128, 'top': None, 'dev': 152}, 'E7qjmno9meaPLFDeAodGq1EMwSYfKHR6kHfQAuCapump': {'grad': 5.66, 'buy': 1, 'bun': 0.000128, 'top': None, 'dev': 152}, '6GPND4rddan4x5tJDPmP8KBc9Qj9cqUfCU4xhwqHpump': {'grad': 5.68, 'buy': 1, 'bun': 0.000128, 'top': None, 'dev': 156}, '44oZBHA9YLvZygMsGosYUGhjNVR2AxyYQSKbZ9Cspump': {'grad': 5.22, 'buy': 1, 'bun': 0.00024, 'top': None, 'dev': 157}, 'FbwD78E5mgtw6LuMDkhCN5o8FHomcJtyF7DQRnjWpump': {'grad': 5.24, 'buy': 1, 'bun': 0.00024, 'top': None, 'dev': 157}, '8L2xytMBfkW9imVftybTrAi2HnHLiWUkoWCwS5cTpump': {'grad': 5.25, 'buy': 1, 'bun': 0.00024, 'top': None, 'dev': 157}, '32Pf9R7siF2aZF7PXXMsnVTFhyMxuZgTrxF5fmYypump': {'grad': 5.27, 'buy': 1, 'bun': 0.00024, 'top': None, 'dev': 157}, '3fHp9voN7EvJm4x8GjrSLHf8qhDKAYy8usTH1Rf2pump': {'grad': 5.35, 'buy': 1, 'bun': 0.00024, 'top': None, 'dev': 165}, 'AsV2pPQtHRf2sZERubcwPPoxEPpT68MErV87wSVBpump': {'grad': 9.18, 'buy': 3, 'bun': 0.007889, 'top': None, 'dev': 227}}

def get(u, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
            return json.loads(urllib.request.urlopen(req, timeout=25).read())
        except Exception as e:
            if i == tries - 1:
                print("ERR", type(e).__name__, str(e)[:80])
                return None
            time.sleep(2)

def dex(mints):
    out = {}
    for i in range(0, len(mints), 30):
        arr = get("https://api.dexscreener.com/tokens/v1/solana/" + ",".join(mints[i:i+30]))
        if isinstance(arr, dict):
            arr = arr.get("pairs") or []
        for p in arr or []:
            b = (p.get("baseToken") or {}).get("address")
            if b in mints:
                liq = float((p.get("liquidity") or {}).get("usd") or 0)
                mcap = float(p.get("marketCap") or p.get("fdv") or 0)
                old = out.get(b)
                if old is None or liq > old["liq"]:
                    out[b] = {"sym": (p.get("baseToken") or {}).get("symbol"), "mcap": mcap, "liq": liq, "price": p.get("priceUsd")}
    return out

print("PAIR === A 冷却中的 DEV100~299 候选（14 个）当前 Dex 报价 ===")
dx = dex(list(WANT))
print("PAIR A 报价覆盖", len(dx), "/", len(WANT))
for m, w in WANT.items():
    d = dx.get(m)
    if d:
        print("PAIR HIT", m[:10], d["sym"], "mcap", round(d["mcap"]), "liq", round(d["liq"]), "grad%.1fh" % w["grad"], "buy", w["buy"], "bun", w["bun"])
    else:
        print("PAIR DEX无报价", m[:10], "grad%.1fh" % w["grad"], "buy", w["buy"], "bun", w["bun"], "top", w["top"])

print("PAIR === B 当前毕业 <1h 的冷门新币（下一批候选来源） ===")
for day in ["2026-12-23"]:
    d = get("https://pumpdata.fun/graduations/%s.json" % day)
    if not d:
        print("PAIR ERR grad", day); continue
    cols = d.get("columns") or []
    rows = [dict(zip(cols, x)) for x in (d.get("graduations") or []) if isinstance(x, list)]
    young = []
    for r in rows:
        gs = r.get("graduated_after_s")
        if r.get("same_second") or gs is None or not (0 <= gs < 3600):
            continue
        buy = r.get("buyers_first_10s"); bun = r.get("bundle_supply_share"); top = r.get("top_buyer_share")
        cold = ((bun is not None and bun < 0.01) or (top is not None and top < 0.01) or (buy is not None and buy < 3))
        if cold:
            young.append(r)
    print("PAIR B 毕业<1h 冷门", day, len(young), "/", len(rows))
    if young:
        yd = dex([r["mint"] for r in young])
        hm = [m for m in yd if yd[m]["mcap"] > 0]
        print("PAIR B 有Dex报价", len(yd), "有市值", len(hm))
        for m in hm[:20]:
            print("PAIR B 有市值", m[:10], yd[m]["sym"], "mcap", round(yd[m]["mcap"]), "liq", round(yd[m]["liq"]))
