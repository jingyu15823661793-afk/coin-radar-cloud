# -*- coding: utf-8 -*-
"""
刷量/钓鱼钱包信号采集器（只采集·不推送·不改任何雷达规则）
============================================================
目的：攒真实样本，回答"钓鱼钱包/捆绑交易者多的币，后续还能不能出好币"。

每5分钟一轮：
  阶段A 采集新币：pumpdata launches/since.json 增量 → 开局特征
        + DexScreener 批量查流动性/24h成交额（一次30个，省接口）
  阶段B 延迟验证：1小时前采过的币，回查现价 → 算1h真实收益
  阶段C 补标记：核验页补 sold_together（慢10分钟，每轮限5个防限流）

全部写 wash_samples.jsonl，一行一个币，随时可离线统计。
抗限流：批量查、单端点失败熔断、边采边存（中途被杀不丢数据）、游标只在拉取成功才推进。
"""
import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "wash_state.json")
SAMPLES_FILE = os.path.join(BASE_DIR, "wash_samples.jsonl")
MAX_SAMPLES = 20000
PER_ROUND_NEW = 40
VERIFY_PER_ROUND = 20
UA = "Mozilla/5.0 (compatible; WashCollector/1.0)"
LAUNCHES_URL = "https://pumpdata.fun/launches/since.json"
DEX_URL = "https://api.dexscreener.com/latest/dex/tokens"


def log(msg):
    ts = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        log(f"[状态] 读取失败 {os.path.basename(path)}: {e}")
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def fnum(v, d=0.0):
    try:
        return d if v is None else float(v)
    except (TypeError, ValueError):
        return d


_get_fail = {}


def get(url, timeout=20):
    endpoint = url.split("?")[0]
    if _get_fail.get(endpoint, 0) >= 3:
        raise RuntimeError(f"circuit_open:{endpoint}")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8", "ignore"))
        _get_fail[endpoint] = 0
        return d
    except Exception as e:
        _get_fail[endpoint] = _get_fail.get(endpoint, 0) + 1
        raise


def load_samples():
    if not os.path.exists(SAMPLES_FILE):
        return []
    out = []
    with open(SAMPLES_FILE, "r", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                try:
                    out.append(json.loads(line))
                except Exception:
                    pass
    return out


def save_samples(samples):
    tmp = SAMPLES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for s in samples:
            f.write(json.dumps(s, ensure_ascii=False) + "\n")
    os.replace(tmp, SAMPLES_FILE)


def dex_batch(mints):
    """DexScreener 批量查，一次30个。返回 {mint: {liq,vol24,price,pools}}。"""
    result = {}
    for i in range(0, len(mints), 30):
        chunk = mints[i:i + 30]
        try:
            d = get(f"{DEX_URL}/" + ",".join(chunk), timeout=25)
            # 批量接口返回 {"pairs":[...]}，单地址返回裸 list —— 两种都兼容
            if isinstance(d, dict):
                arr = d.get("pairs") or []
            elif isinstance(d, list):
                arr = d
            else:
                arr = []
            for p in arr:
                if not isinstance(p, dict):
                    continue
                m = (p.get("baseToken") or {}).get("address")
                if m in chunk:
                    cur = result.get(m) or {"liq_usd": 0.0, "vol24_usd": 0.0, "price_usd": 0.0, "pools": 0}
                    cur["liq_usd"] += fnum((p.get("liquidity") or {}).get("usd"))
                    cur["vol24_usd"] += fnum((p.get("volume") or {}).get("h24"))
                    px = fnum(p.get("priceUsd"))
                    if px > cur["price_usd"]:
                        cur["price_usd"] = px
                    cur["pools"] += 1
                    result[m] = cur
        except Exception as e:
            log(f"[DEX] 批量查询失败（第{i//30+1}批）：{type(e).__name__}")
        time.sleep(0.3)
    return result


def parse_launches(d):
    cols_l = d.get("columns") or []
    cols_c = d.get("check_columns") or []
    launches = d.get("launches") or []
    checks = d.get("checks") or []
    out = []
    for i, row in enumerate(launches):
        if not isinstance(row, list):
            continue
        rec = dict(zip(cols_l, row))
        if i < len(checks) and isinstance(checks[i], list):
            rec.update(dict(zip(cols_c, checks[i])))
        out.append(rec)
    return out


def stage_a_backfill(samples):
    """历史补采：从当天 launches/{day}.json 取2~4小时前已建池的币。
    since.json 拉到的都是刚出生几秒、DEX还没建池的币，直接用会采0个。"""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        d = get(f"https://pumpdata.fun/launches/{today}.json", timeout=25)
    except Exception as e:
        log(f"[补采] 拉当天历史失败：{type(e).__name__}")
        return 0
    cols = d.get("columns") or []
    now = int(time.time())
    seen = {s["mint"] for s in samples}
    cands = []
    for row in (d.get("launches") or []):
        if not isinstance(row, list):
            continue
        rec = dict(zip(cols, row))
        m = rec.get("mint")
        c = int(fnum(rec.get("created")))
        if m and m not in seen and 7200 <= now - c <= 14400:  # 2~4小时前，池子已稳
            cands.append((m, rec))
            seen.add(m)
        if len(cands) >= PER_ROUND_NEW:
            break
    if not cands:
        return 0
    snaps = dex_batch([m for m, _ in cands])
    added = 0
    for mint, r in cands:
        snap = snaps.get(mint)
        if not snap or snap["price_usd"] <= 0:
            continue
        samples.append({
            "mint": mint, "symbol": r.get("symbol"),
            "created_ts": int(fnum(r.get("created"))), "collected_ts": int(time.time()),
            "source": r.get("source"),
            "bundle_share": fnum(r.get("bundle_supply_share")),
            "buyers_10s": r.get("buyers_first_10s"),
            "early_buy_share": fnum(r.get("early_buy_share")),
            "dev_bought_share": fnum(r.get("dev_bought_share")),
            "dev_sold_share_of_bought": fnum(r.get("dev_sold_share_of_bought")),
            "deployer_launches": int(fnum(r.get("deployer_launches_before"))),
            "deployer_graduations": int(fnum(r.get("deployer_graduations_before"))),
            "mcap_usd_at_collect": fnum(r.get("market_cap_usd_now")),
            "liq_usd_at_collect": snap["liq_usd"],
            "vol24_usd_at_collect": snap["vol24_usd"],
            "price_usd_at_collect": snap["price_usd"],
            "pools_at_collect": snap["pools"],
            "verified": False, "close_price_usd_1h": None, "gain_1h_x": None,
            "sold_together": None, "all_flags": None,
        })
        added += 1
    if added:
        save_samples(samples)
    log(f"[补采] 历史币新增 {added} 个样本（2~4小时前已建池）")
    return added


def stage_a_collect(state, samples):
    params = {"check": "1"}
    if state.get("since"):
        params["t"] = state["since"]
    try:
        d = get(LAUNCHES_URL + "?" + urllib.parse.urlencode(params), timeout=20)
    except Exception as e:
        log(f"[采集A] 拉新币流失败：{type(e).__name__} {e}")
        return 0

    recs = parse_launches(d)
    log(f"[采集A] 本批 {len(recs)} 个 launch")
    seen = {s["mint"] for s in samples}
    # 先筛出未采过的候选，再批量查DEX
    cands = []
    for r in recs:
        mint = r.get("mint")
        if mint and mint not in seen:
            cands.append((mint, r))
            seen.add(mint)  # 本批去重
        if len(cands) >= PER_ROUND_NEW:
            break
    if not cands:
        log("[采集A] 无新币可采")
    else:
        snaps = dex_batch([m for m, _ in cands])
        added = 0
        for mint, r in cands:
            snap = snaps.get(mint)
            if not snap or snap["price_usd"] <= 0:
                continue
            samples.append({
                "mint": mint,
                "symbol": r.get("symbol"),
                "created_ts": int(fnum(r.get("created"))),
                "collected_ts": int(time.time()),
                "source": r.get("source"),
                "bundle_share": fnum(r.get("bundle_supply_share")),
                "buyers_10s": r.get("buyers_first_10s"),
                "early_buy_share": fnum(r.get("early_buy_share")),
                "dev_bought_share": fnum(r.get("dev_bought_share")),
                "dev_sold_share_of_bought": fnum(r.get("dev_sold_share_of_bought")),
                "deployer_launches": int(fnum(r.get("deployer_launches_before"))),
                "deployer_graduations": int(fnum(r.get("deployer_graduations_before"))),
                "mcap_usd_at_collect": fnum(r.get("market_cap_usd_now")),
                "liq_usd_at_collect": snap["liq_usd"],
                "vol24_usd_at_collect": snap["vol24_usd"],
                "price_usd_at_collect": snap["price_usd"],
                "pools_at_collect": snap["pools"],
                "verified": False,
                "close_price_usd_1h": None,
                "gain_1h_x": None,
                "sold_together": None,
                "all_flags": None,
            })
            added += 1
        save_samples(samples)  # 边采边存
        log(f"[采集A] 新增 {added} 个样本（已落盘）")
    if d and d.get("next_since"):
        state["since"] = d["next_since"]
        state["last_collect"] = datetime.now(timezone.utc).isoformat()
    return sum(1 for _ in cands)


def stage_b_verify(samples):
    now = int(time.time())
    due = [s for s in samples if not s.get("verified")
           and s.get("price_usd_at_collect")
           and now - s["collected_ts"] >= 3600]
    due.sort(key=lambda s: s["collected_ts"])
    batch = due[:VERIFY_PER_ROUND]
    if not batch:
        return 0
    snaps = dex_batch([s["mint"] for s in batch])
    n = 0
    for s in batch:
        snap = snaps.get(s["mint"])
        if not snap or snap["price_usd"] <= 0:
            continue
        base = s["price_usd_at_collect"]
        s["close_price_usd_1h"] = snap["price_usd"]
        s["gain_1h_x"] = round(snap["price_usd"] / base, 3) if base > 0 else None
        s["verified"] = True
        n += 1
    if n:
        save_samples(samples)
        log(f"[采集B] 回查验证 {n} 个样本（1h 真实收益已写入）")
    return n


def stage_c_flags(samples):
    now = int(time.time())
    todo = [s for s in samples if s.get("sold_together") is None
            and now - s["collected_ts"] >= 900]
    todo.sort(key=lambda s: s["collected_ts"])
    n = 0
    for s in todo[:5]:
        try:
            d = get(f"https://pumpdata.fun/check/{s['mint']}.json", timeout=15)
            flags = [f.get("flag") for f in (d.get("flags") or [])]
            s["sold_together"] = "sold_together" in flags
            s["all_flags"] = flags
            n += 1
        except Exception:
            pass
    if n:
        save_samples(samples)
        log(f"[采集C] 补齐 sold_together 标记 {n} 个")
    return n


def main():
    log("=== 刷量信号采集器（只采集·不推送·不动规则）===")
    state = load_json(STATE_FILE, {})
    samples = load_samples()
    log(f"[状态] 已有样本 {len(samples)} 条")
    a = stage_a_collect(state, samples) + stage_a_backfill(samples)
    b = stage_b_verify(samples)
    c = stage_c_flags(samples)
    if len(samples) > MAX_SAMPLES:
        samples = samples[-MAX_SAMPLES:]
        save_samples(samples)
    save_json(STATE_FILE, state)
    verified = sum(1 for s in samples if s.get("verified"))
    flagged = sum(1 for s in samples if s.get("sold_together") is not None)
    log(f"[完成] 本轮 采{a}/验{b}/标{c}；累计 {len(samples)}（已验证{verified}，有标记{flagged}）")


if __name__ == "__main__":
    main()
