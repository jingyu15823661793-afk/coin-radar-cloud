# -*- coding: utf-8 -*-
"""按天补采历史毕业币的关键全字段（用户 2026-12-24 要求补齐昨天起漏掉的存档）。

毕业榜自带 11 个字段（含 v4.2 规则用的 same_second / graduated_after_s /
bundle_supply_share / buyers_first_10s / deployer_launches_before / top_buyer_share），
只差 5 分市值与首日峰值，故每币只需 1 次 /coin 调用即可补齐关键数据。

Key 只从环境变量 PTKEY_POOL / PTKEY 读取，绝不打印或落盘。
用法: PTKEY_POOL=k1,k2 python data_warehouse/backfill_by_day.py 2026-12-23
"""
import os, sys, json, time, datetime, urllib.request, urllib.error, ssl

KEY_POOL = [k.strip() for k in os.environ.get("PTKEY_POOL", "").split(",") if k.strip()]
if not KEY_POOL and os.environ.get("PTKEY", "").strip():
    KEY_POOL = [os.environ["PTKEY"].strip()]
KEY_IDX = 0
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CTX = ssl.create_default_context()
SLEEP_S = 0.55


def headers():
    h = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    if KEY_POOL:
        h["x-api-key"] = KEY_POOL[KEY_IDX % len(KEY_POOL)]
    return h


def get(url, timeout=20):
    global KEY_IDX
    for attempt in range(2 if len(KEY_POOL) > 1 else 1):
        try:
            r = urllib.request.urlopen(urllib.request.Request(url, headers=headers()),
                                       timeout=timeout, context=CTX)
            time.sleep(SLEEP_S)
            return json.loads(r.read().decode("utf-8", "ignore"))
        except urllib.error.HTTPError as e:
            if e.code in (402, 429, 503) and len(KEY_POOL) > 1:
                KEY_IDX = (KEY_IDX + 1) % len(KEY_POOL)
                time.sleep(3.0)
                continue
            time.sleep(SLEEP_S)
            return {"_http": e.code}
        except Exception:
            time.sleep(SLEEP_S)
            return {"_err": 1}
    return None


def main():
    day = sys.argv[1] if len(sys.argv) > 1 else "2026-12-23"
    out = os.path.join(ROOT, "archive", day)
    os.makedirs(out, exist_ok=True)
    f_coins = os.path.join(out, "coins.jsonl")
    seen = set()
    if os.path.exists(f_coins):
        for line in open(f_coins, encoding="utf-8"):
            try:
                d = json.loads(line)
                seen.add((d.get("mint"), d.get("kind")))
            except Exception:
                pass
    d = get(f"https://pumpdata.fun/graduations/{day}.json")
    cols = d.get("columns") or []
    rows = [dict(zip(cols, a)) for a in (d.get("graduations") or []) if a]
    # 毕业榜原始整包也留一份，供以后按天找规律
    f_batch = os.path.join(out, "batch.jsonl")
    if ("graduations_full", day) not in seen:
        with open(f_batch, "a", encoding="utf-8") as fp:
            fp.write(json.dumps({"day": day, "kind": "graduations_full",
                                 "collected_at": int(time.time()), "payload": d},
                                ensure_ascii=False, separators=(",", ":")) + "\n")
        seen.add(("graduations_full", day))
    print(f"[补采 {day}] 毕业榜 {len(rows)} 币 | 已留 {len(seen)} 条 | 钥匙池 {len(KEY_POOL)}", flush=True)
    t0 = time.time()
    ok = miss = 0
    for i, r in enumerate(rows, 1):
        m = r.get("mint")
        if not m:
            continue
        if (m, "coin") in seen:
            continue
        with open(f_coins, "a", encoding="utf-8") as fp:
            fp.write(json.dumps({"day": day, "mint": m, "kind": "launch_list",
                                 "collected_at": int(time.time()), "payload": r},
                                ensure_ascii=False, separators=(",", ":")) + "\n")
        c = get(f"https://pumpdata.fun/coin?q={m}")
        if isinstance(c, dict) and "_http" not in c and "_err" not in c:
            with open(f_coins, "a", encoding="utf-8") as fp:
                fp.write(json.dumps({"day": day, "mint": m, "kind": "coin",
                                     "collected_at": int(time.time()), "payload": c},
                                    ensure_ascii=False, separators=(",", ":")) + "\n")
            ok += 1
        else:
            miss += 1
        if i % 100 == 0:
            print(f"  进度 {i}/{len(rows)} | 补到 {ok} | 缺 {miss} | {time.time()-t0:.0f}s", flush=True)
    print(f"[补采 {day}] 完成 补到 {ok} 缺 {miss} 耗时 {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
