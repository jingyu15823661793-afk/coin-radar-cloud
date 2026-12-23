# -*- coding: utf-8 -*-
import json, urllib.request, time
MINTS = ['GDaJ4dN8TrhhnoqjA4D2Yb6dGz9aCbo9TfsJJHcspump', 'm7vVcKoA22qp7HQdxh4xyL3jCsLddZB2kX7acgxpump', 'DwdqtUsK8owQRQ4QJDToGKnzkDwS4FygubTRwiLVpump', '2CRShqHsp5jmKtweAiekDFzpLGH96fnyEjEPjR8Fpump', 'BpEH15EDJMQw22PbR6F7rru5TXVuXvrcpRxCDUMTpump', 'FPAHM6MoLeuFZ8DcpQvrmHdwNBW4T9VWX8WNXFoCpump', 'E7qjmno9meaPLFDeAodGq1EMwSYfKHR6kHfQAuCapump', '6GPND4rddan4x5tJDPmP8KBc9Qj9cqUfCU4xhwqHpump', '44oZBHA9YLvZygMsGosYUGhjNVR2AxyYQSKbZ9Cspump', 'FbwD78E5mgtw6LuMDkhCN5o8FHomcJtyF7DQRnjWpump', '8L2xytMBfkW9imVftybTrAi2HnHLiWUkoWCwS5cTpump', '32Pf9R7siF2aZF7PXXMsnVTFhyMxuZgTrxF5fmYypump', '3fHp9voN7EvJm4x8GjrSLHf8qhDKAYy8usTH1Rf2pump', 'AsV2pPQtHRf2sZERubcwPPoxEPpT68MErV87wSVBpump']
def get(u, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
            return json.loads(urllib.request.urlopen(req, timeout=30).read())
        except Exception as e:
            if i == tries - 1:
                print("ERR", type(e).__name__, str(e)[:80]); return None
            time.sleep(2)
for i in range(0, len(MINTS), 30):
    ch = MINTS[i:i+30]
    arr = get("https://api.dexscreener.com/tokens/v1/solana/" + ",".join(ch))
    if isinstance(arr, dict): arr = arr.get("pairs") or []
    print("=== batch", i, "pairs", len(arr or []))
    for p in (arr or []):
        bt = p.get("baseToken") or {}
        print("PAIR", bt.get("address","")[:10], "sym", bt.get("symbol"), "dex", p.get("dexId"), "mcap", p.get("marketCap"), "fdv", p.get("fdv"), "liq", (p.get("liquidity") or {}).get("usd"), "priceUsd", p.get("priceUsd"), "quote", (p.get("quoteToken") or {}).get("symbol"))
