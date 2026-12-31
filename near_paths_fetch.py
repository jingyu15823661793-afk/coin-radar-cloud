# -*- coding: utf-8 -*-
"""规则N（近线档）K 线回补：给 v6_near.jsonl 里所有 near 币抓入场起 24 小时的 5 分钟 K 线，
落盘到 data_warehouse/near_paths_5m_s{slice}.jsonl（每行一个币），用于校准「实时盯、能推再推」的触发条件。
云端 workflow 用（带 PTKEY/PTKEY_POOL），按 slice 分片并行，幂等（已抓过的 mint 跳过）。"""
import argparse
import datetime
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

URL = "https://pumpdata.fun"
HORIZON = 24 * 3600
_LOCK = threading.Lock()
_LAST = [0.0]
MIN_GAP = 0.85


def keys_from_env():
    out = []
    for v in ((os.environ.get("PTKEY_POOL") or "") + "," + (os.environ.get("PTKEY") or "") + "," + (os.environ.get("PDK") or "")).split(","):
        k = v.strip()
        if k and k not in out:
            out.append(k)
    return out


KEYS = keys_from_env()
BAD = set()


def pick_key():
    ok = [k for k in KEYS if k not in BAD]
    if not ok:
        return None
    with _LOCK:
        return ok[int(time.time() * 1000) % len(ok)]


def pace():
    with _LOCK:
        gap = time.time() - _LAST[0]
        if gap < MIN_GAP:
            time.sleep(MIN_GAP - gap)
        _LAST[0] = time.time()


def jget(url):
    for i in range(5):
        pace()
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        k = pick_key()
        if k:
            req.add_header("x-api-key", k)
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                d = json.loads(r.read().decode("utf-8", "ignore"))
            if isinstance(d, dict) and "candles" in d:
                return d
            code = (d or {}).get("code") if isinstance(d, dict) else None
            if code == "rate_limited":
                if k:
                    BAD.add(k)
                time.sleep(3 + 2 * i)
                continue
            time.sleep(1 + i)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                if k:
                    BAD.add(k)
                time.sleep(3 + 2 * i)
                continue
            if e.code in (400, 401, 402, 403, 404):
                return None
            time.sleep(1 + i)
        except Exception:
            time.sleep(1 + i)
    return None


def fetch_coin(mint, entry):
    out = {}
    sol = None
    cur = int(entry)
    end_all = int(entry) + HORIZON
    while cur < end_all:
        end = min(cur + 480 * 60, end_all)
        d = jget("%s/candles/%s.json?res=5m&from=%d&to=%d" % (URL, mint, cur, end))
        if not d:
            break
        if d.get("sol_usd"):
            try:
                sol = float(d["sol_usd"])
            except Exception:
                pass
        cs = d.get("candles") or []
        for c in cs:
            if c and len(c) >= 5 and c[4] is not None:
                out[int(c[0]) // 1000] = c
        if cs:
            nxt = int(cs[-1][0]) // 1000 + 300
            cur = max(nxt, cur + 300)
        else:
            cur = end
    return [out[k] for k in sorted(out)], sol


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--slice", type=int, default=0)
    ap.add_argument("--nslices", type=int, default=1)
    ap.add_argument("--out", default="")
    ap.add_argument("--near", default="v6_near.jsonl")
    args = ap.parse_args()
    out_path = args.out or ("out/near_paths_s%d.jsonl" % args.slice)
    done = set()
    if os.path.exists(out_path):
        with open(out_path, encoding="utf-8") as f:
            for line in f:
                try:
                    done.add(json.loads(line)["mint"])
                except Exception:
                    pass
    recs = []
    seen = set()
    with open(args.near, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            if r.get("type") != "near":
                continue
            m = r.get("mint")
            if not m or m in seen:
                continue
            seen.add(m)
            recs.append(r)
    mine = [r for i, r in enumerate(recs) if i % args.nslices == args.slice and r["mint"] not in done]
    print("slice %d/%d: near=%d mine=%d keys=%d" % (args.slice, args.nslices, len(recs), len(mine), len(KEYS)), flush=True)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    for j, r in enumerate(mine):
        mint = r["mint"]
        entry = int(r.get("graduated_at") or 0) + 300
        bars, sol = fetch_coin(mint, entry)
        rec = {
            "mint": mint, "symbol": r.get("symbol") or "", "entry_ts": entry,
            "mcap_g5": r.get("mcap_g5"), "grad_after_s": r.get("grad_after_s"),
            "bundle": r.get("bundle"), "buyers10s": r.get("buyers10s"),
            "sol": sol, "candles": bars, "got_ts": int(time.time()),
        }
        with open(out_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if (j + 1) % 5 == 0 or j + 1 == len(mine):
            print("slice %d: %d/%d last %s bars=%d alive_keys=%d" % (
                args.slice, j + 1, len(mine), rec["symbol"], len(bars), len([k for k in KEYS if k not in BAD])), flush=True)


if __name__ == "__main__":
    main()
