# -*- coding: utf-8 -*-
"""云端只读存档器（GitHub Actions 用，用户 2026-12-24 已同意加云端存储）。

红线：
  - 只读 pumpdata 免费接口，不推送、不交易、不登录 OKX、不碰付费字段
  - 不读写线上任何推送脚本/状态文件，只往 archive/YYYY-MM-DD/ 追加原始 JSON
  - Key 只从环境变量 PTKEY 读取，绝不写入任何文件/日志

输出（按北京时间日期分目录，追加式、幂等去重）：
  archive/YYYY-MM-DD/coins.jsonl      每币每个接口的原始 JSON（含采集时点）
  archive/YYYY-MM-DD/batch.jsonl      批次级原始 JSON（毕业榜/screener/trending/events 等）
  archive/YYYY-MM-DD/push_logs.jsonl  当日各线推送日志快照（只读复制，不改原文件）
  archive/YYYY-MM-DD/run_meta.json    本轮运行统计

用法: PTKEY=... python data_warehouse/cloud_archive.py [币数上限,默认400]
"""
import os, sys, json, time, datetime, urllib.request, urllib.error, ssl, threading

KEY = os.environ.get("PTKEY", "").strip()
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CST = datetime.timezone(datetime.timedelta(hours=8))
DAY = datetime.datetime.now(CST).strftime("%Y-%m-%d")
OUT = os.path.join(ROOT, "archive", DAY)
os.makedirs(OUT, exist_ok=True)
CTX = ssl.create_default_context()
H = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
if KEY:
    H["x-api-key"] = KEY

STOP = threading.Event()
STAT = {"calls": 0, "coins": 0, "records": 0, "batches": 0, "http_err": 0, "net_err": 0, "http_codes": {}}


def get(url, timeout=25):
    if STOP.is_set():
        return None
    try:
        r = urllib.request.urlopen(urllib.request.Request(url, headers=H), timeout=timeout, context=CTX)
        STAT["calls"] += 1
        return json.loads(r.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        STAT["http_err"] += 1
        c = str(e.code)
        STAT["http_codes"][c] = STAT["http_codes"].get(c, 0) + 1
        if e.code in (402, 429, 503):
            STOP.set()
        return {"_http": e.code, "_body": e.read(150).decode("utf-8", "replace")}
    except Exception as e:
        STAT["net_err"] += 1
        return {"_err": f"{type(e).__name__}: {str(e)[:100]}"}


def load_keys(path, fields):
    seen = set()
    if not os.path.exists(path):
        return seen
    with open(path, encoding="utf-8") as fp:
        for line in fp:
            try:
                d = json.loads(line)
                seen.add(tuple(d.get(k) for k in fields))
            except Exception:
                pass
    return seen


def append_rec(path, seen, fields, rec):
    key = tuple(rec.get(k) for k in fields)
    if key in seen:
        return False
    seen.add(key)
    with open(path, "a", encoding="utf-8") as fp:
        fp.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    return True


def main():
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 400
    started = int(time.time())
    f_coins = os.path.join(OUT, "coins.jsonl")
    f_batch = os.path.join(OUT, "batch.jsonl")
    f_push = os.path.join(OUT, "push_logs.jsonl")
    # 按 (mint, kind) 去重：跨轮次断点续采，已采全的币直接跳过，不浪费额度
    seen_coins = load_keys(f_coins, ("mint", "kind"))
    seen_batch = load_keys(f_batch, ("kind", "collected_at"))
    seen_push = load_keys(f_push, ("lane", "raw"))
    print(f"[云端存档] {DAY} | PTKEY={'已配置' if KEY else '未配置(只采公开接口)'} | 上限 {limit} 币", flush=True)

    # 1) 批次级：当天+昨天毕业榜、大盘/榜单/事件/巨鲸单
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    yest_utc = (now_utc - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    since = int(time.time()) - 86400
    batches = [
        ("graduations", "https://pumpdata.fun/graduations/" + now_utc.strftime("%Y-%m-%d") + ".json"),
        ("graduations_prev", "https://pumpdata.fun/graduations/" + yest_utc + ".json"),
        ("screener", "https://pumpdata.fun/screener.json?all=1"),
        ("trending_new", "https://pumpdata.fun/trending.json?window=6h&lane=new&limit=10"),
        ("trending_hot", "https://pumpdata.fun/trending.json?window=6h&lane=hot&limit=10"),
        ("events", "https://pumpdata.fun/events/since.json?since=" + str(int(time.time()) - 1800)),
        ("large_trades", "https://pumpdata.fun/trades/large.json?since=" + str(int(time.time()) - 1800) + "&min_usd=1000&limit=200"),
        ("baserate", "https://pumpdata.fun/public/baserate.json"),
        ("stats_live", "https://pumpdata.fun/stats/live.json"),
        ("graduations_today", "https://pumpdata.fun/graduations/" + DAY + ".json"),
        ("graduations_yesterday", "https://pumpdata.fun/graduations/" +
         (datetime.datetime.now(CST) - datetime.timedelta(days=1)).strftime("%Y-%m-%d") + ".json"),
    ]
    # 去重 URL（UTC 与北京时间的「今天/昨天」可能重合，避免浪费额度）
    uniq_batches, seen_urls = [], set()
    for kind, url in batches:
        if url in seen_urls:
            continue
        seen_urls.add(url)
        uniq_batches.append((kind, url))
    batches = uniq_batches
    for kind, url in batches:
        d = get(url)
        if isinstance(d, dict) and "_http" not in d and "_err" not in d:
            ts = int(time.time())
            if append_rec(f_batch, seen_batch, ("kind", "collected_at"),
                          {"day": DAY, "kind": kind, "collected_at": ts, "payload": d}):
                STAT["batches"] += 1
        time.sleep(0.15)

    # 2) 只读复制线上各线推送日志当天的行（绝不改动原文件）
    push_files = ["push_log.jsonl", "ignition_push_log.jsonl", "slow_grind_push_log.jsonl",
                  "cold_ticket_push_log.jsonl", "observe_samples.jsonl", "v4_push_log.jsonl"]
    for fn in push_files:
        p = os.path.join(ROOT, fn)
        if not os.path.exists(p):
            continue
        with open(p, encoding="utf-8", errors="ignore") as fp:
            for line in fp:
                if not line.strip():
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                ts_epoch = d.get("ts_epoch")
                if ts_epoch is not None:
                    try:
                        if int(ts_epoch) < int(time.time()) - 86400:
                            continue
                    except Exception:
                        pass
                append_rec(f_push, seen_push, ("lane", "raw"),
                           {"day": DAY, "lane": d.get("lane") or fn.replace("_push_log.jsonl", ""),
                            "raw": line.strip()})

    # 3) 近 24h 全部新币，逐币全字段原始 JSON 追加落盘
    d = get(f"https://pumpdata.fun/launches/since.json?since={since}&check=1")
    cols = (d.get("columns") or []) if isinstance(d, dict) else []
    launches = [dict(zip(cols, a)) for a in (d.get("launches") or []) if a] if isinstance(d, dict) else []
    print(f"[云端存档] 近24h列表 {len(launches)} 币", flush=True)
    # 只用稳定接口判断「已采全」，避免 similar/holders 等部分币返回 404 卡住队列
    CORE = ("launch_list", "coin", "launch", "check", "candles")
    todo, skipped = [], 0
    for r in launches:
        m = r.get("mint")
        if not m:
            continue
        if all((m, k) in seen_coins for k in CORE):
            skipped += 1
            continue
        todo.append(r)
        if len(todo) >= limit:
            break
    print(f"[云端存档] 近24h列表 {len(launches)} 币 | 已采全 {skipped} | 本轮待采 {len(todo)}", flush=True)
    t0 = time.time()
    for i, r in enumerate(todo, 1):
        if STOP.is_set():
            break
        m = r["mint"]
        cr = r.get("creator")
        # coin 放第一位：含 market_cap_usd_at_5m / peak_day1_usd / dead_day1，
        # 即使中途撞限流，最关键的推送价与24h结局也先落盘。
        tasks = [
            ("coin", f"https://pumpdata.fun/coin?q={m}", True),
            ("launch", f"https://pumpdata.fun/launch/{m}", True),
            ("check", f"https://pumpdata.fun/check/{m}.json", True),
            ("now", f"https://pumpdata.fun/now/{m}.json", True),
            ("similar", f"https://pumpdata.fun/similar/{m}?limit=10", True),
            ("candles", f"https://pumpdata.fun/candles/{m}.json?res=1m&from={(r.get('created') or int(time.time()))-120}", True),
            ("holders", f"https://pumpdata.fun/holders/{m}.json", True),
        ]
        # launch_list 只从已取得的列表里取该币行，不重复请求列表接口
        ts0 = int(time.time())
        if append_rec(f_coins, seen_coins, ("mint", "kind"),
                      {"day": DAY, "mint": m, "kind": "launch_list", "collected_at": ts0, "payload": r}):
            STAT["records"] += 1
        for kind, url, need_sleep in tasks:
            if STOP.is_set():
                break
            payload = get(url)
            if isinstance(payload, dict) and "_http" not in payload and "_err" not in payload:
                ts = int(time.time())
                if append_rec(f_coins, seen_coins, ("mint", "kind"),
                              {"day": DAY, "mint": m, "kind": kind, "collected_at": ts, "payload": payload}):
                    STAT["records"] += 1
            if need_sleep:
                time.sleep(0.35)
        # 钱包分级（可选，额外一次调用）
        if not STOP.is_set() and cr:
            w = get(f"https://pumpdata.fun/wallets?addresses={cr}&mint={m}")
            if isinstance(w, dict) and "_http" not in w and "_err" not in w:
                if append_rec(f_coins, seen_coins, ("mint", "kind"),
                              {"day": DAY, "mint": m, "kind": "wallets", "collected_at": int(time.time()), "payload": w}):
                    STAT["records"] += 1
        STAT["coins"] += 1
        if i % 20 == 0 or STOP.is_set():
            print(f"  进度 {i}/{len(todo)} | 原始记录 {STAT['records']} | 调用 {STAT['calls']} | {time.time()-t0:.0f}s", flush=True)

    meta = {"day": DAY, "started_at": started, "ended_at": int(time.time()),
            "ptkey": bool(KEY), "limit": limit, "launches_seen": len(launches),
            "skipped_full": skipped, "todo": len(todo),
            "stopped_reason": "限流/额度" if STOP.is_set() else "正常完成", **STAT}
    with open(os.path.join(OUT, "run_meta.json"), "w", encoding="utf-8") as fp:
        json.dump(meta, fp, ensure_ascii=False, indent=2)
    print("[云端存档] 完成", json.dumps(meta, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
