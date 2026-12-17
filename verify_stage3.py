#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
第三阶段 · 云端确认层接口只读验证（与 radar.py 完全独立）

目的：在 GitHub Actions 云端环境实测以下三个欧易接口的真实响应：
  1) /priapi/v1/dx/market/v2/search?keyword=<CA>
  2) /priapi/v1/dx/trade/multi/allTokens?chainId=
  3) /priapi/v1/dx/market/pool/list?chainId=&tokenContractAddress=
（另附 /priapi/v1/dx/public/swap/chain/list 作为链ID匹配依据，以及发现层两个源用于寻找自然新鲜候选）

严格安全边界（本脚本自我约束，已逐条实现）：
  - 不 import radar.py，不调用其任何函数 -> 不可能触发正式推送/额度/去重/风控流程
  - 不读写 seen.json / clock.json / heartbeat.json / okx_seen.json
  - 不调用 send_serverchan，不引用任何 Secret
  - 不连接钱包、不申请/使用 API Key、不构造 OK-ACCESS 签名、不执行交易
  - 不放宽正式新鲜度限制（沿用正式常量 MAX_SIGNAL_AGE_MINUTES=30 /
    MAX_CREATE_AGE_MINUTES=120 / CLOCK_SKEW_MINUTES=1.5），且不改变正式候选筛选逻辑
  - 唯一写文件：verify_report.json（证据产物，由 workflow 上传为 artifact，不提交仓库）

结论边界（必须遵守）：
  - HTTP 200 不等于成功，必须检查业务返回码 code 与实际数据结构
  - 有币种详情不等于可实际成交
  - 存在池子/可路由池不等于实时买卖报价成功
  - 本脚本不调用任何报价接口，quote_verified 恒为 False
"""

import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://web3.okx.com"
GEMS_URL = BASE + "/priapi/v1/dx/market/v2/smartmoney/signal/gems-list?chainId="
HOT_URL = BASE + "/priapi/v1/dx/market/v2/ranking/hot-search"
SEARCH_URL = BASE + "/priapi/v1/dx/market/v2/search?keyword="
ALLTOKENS_URL = BASE + "/priapi/v1/dx/trade/multi/allTokens?chainId="
POOL_LIST_URL = BASE + "/priapi/v1/dx/market/pool/list"
SWAP_CHAIN_URL = BASE + "/priapi/v1/dx/public/swap/chain/list"
GEMS_CHAINS = ("501", "56", "1", "8453", "4663", "196")

# 与 radar.py 正式逻辑完全一致的常量（未放宽）
MAX_SIGNAL_AGE_MINUTES = 30
MAX_CREATE_AGE_MINUTES = 120
MIN_ROUTED_POOL_LIQ = 1500
CLOCK_SKEW_MINUTES = 1.5
HTTP_TIMEOUT = 20
HTTP_RETRIES = 1

BJ_TZ = datetime.timezone(datetime.timedelta(hours=8))

# 已知历史样本（前期调查用真实响应核实过），仅在无自然新鲜候选时用于「接口连通性测试」
HISTORICAL_SAMPLES = [
    {"label": "NOAH", "chain": "501", "ca": "5ncjxroYnJJ9DaXQA3gCNRCVDx6XgdioHb1BCXxrcMYt"},
    {"label": "BROK", "chain": "501", "ca": "AhEQuwVHmBufqe9kNpsPah7qUEdAx4kETLD4R4R9pump"},
    {"label": "善绵绵", "chain": "56", "ca": "0x5384d176485abf7bfa98c97092771c6db24e7777"},
    {"label": "CST(负例)", "chain": "56", "ca": "0x52d129d6cfdf877ad207f811992f83894b827777"},
]

EVIDENCE = {"meta": {}, "requests": [], "samples": [], "discovery": {}, "chain_list": {}}


def now_str():
    return datetime.datetime.now(BJ_TZ).isoformat(timespec="milliseconds")


def emit(tag, obj):
    print("[%s] %s" % (tag, json.dumps(obj, ensure_ascii=False)), flush=True)


def parse_firstpt(v):
    try:
        ts = int(v)
        if ts > 1e11:
            ts /= 1000
        return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).astimezone(BJ_TZ)
    except Exception:
        return None


def ca_equal(a, b):
    a, b = str(a or "").strip(), str(b or "").strip()
    if not a or not b:
        return False
    if a.lower().startswith("0x") and b.lower().startswith("0x"):
        return a.lower() == b.lower()
    return a == b


def chain_equal(a, b):
    return str(a).strip() == str(b).strip() if a not in (None, "") and b not in (None, "") else False


def truthy(v):
    if v is True:
        return True
    if isinstance(v, (int, float)) and v == 1:
        return True
    return str(v).strip().lower() in ("true", "1")


def rows_of(d):
    """按各接口真实结构取返回行数；保持对 HTTP 200 但业务码异常的严格区分。"""
    if not isinstance(d, dict):
        return None
    data = d.get("data")
    if isinstance(data, list):
        return len(data)
    if isinstance(data, dict):
        for k in ("gems", "list"):
            if isinstance(data.get(k), list):
                return len(data[k])
        return None
    return None


def http_get(tag, url, expect=None):
    """真实 GET，记录完整证据。失败重试 1 次（与正式 HTTP_RETRIES 一致）。"""
    ev = {
        "tag": tag, "url": url, "request_time": now_str(),
        "http_status": None, "biz_code": None, "rows": None,
        "elapsed_ms": None, "retries": 0, "error": None,
        "structure_ok": False, "success": False,
    }
    for attempt in range(HTTP_RETRIES + 1):
        t0 = time.time()
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0", "Accept": "application/json",
            })
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                ev["http_status"] = resp.status
                raw = resp.read().decode("utf-8", "replace")
            ev["elapsed_ms"] = round((time.time() - t0) * 1000, 1)
            ev["error"] = None
            d = json.loads(raw)
            ev["biz_code"] = str(d.get("code")) if isinstance(d, dict) else "N/A"
            ev["rows"] = rows_of(d)
            ev["structure_ok"] = isinstance(d, dict) and isinstance(d.get("data"), (list, dict))
            # 严格：HTTP 200 + code=0 + data 结构有效，三者同时满足才算成功
            ev["success"] = (ev["http_status"] == 200 and ev["biz_code"] == "0"
                             and ev["structure_ok"])
            EVIDENCE["requests"].append(dict(ev))
            emit("REQ", ev)
            return d if ev["success"] else None, ev
        except urllib.error.HTTPError as e:
            ev["http_status"] = e.code
            ev["elapsed_ms"] = round((time.time() - t0) * 1000, 1)
            ev["error"] = "HTTPError %s: %s" % (e.code, e.reason)
        except Exception as e:
            ev["elapsed_ms"] = round((time.time() - t0) * 1000, 1)
            ev["error"] = "%s: %s" % (type(e).__name__, str(e)[:200])
        if attempt < HTTP_RETRIES:
            ev["retries"] = 1
            emit("RETRY", {"tag": tag, "attempt": attempt + 2, "reason": ev["error"]})
    EVIDENCE["requests"].append(dict(ev))
    emit("REQ", ev)
    return None, ev


def discover_natural_fresh():
    """用真实云端发现层接口寻找自然出现的新鲜候选；判定规则与正式一致，未放宽。"""
    out = {"gems_chains": {}, "hot_rows": 0, "raw": 0, "dedup": 0,
           "fresh": 0, "stale": 0, "bad_time": 0, "future": 0, "candidates": []}
    by_key = {}
    now = datetime.datetime.now(BJ_TZ)

    for ch in GEMS_CHAINS:
        d, ev = http_get("gems-list/chain=" + ch, GEMS_URL + urllib.parse.quote(ch))
        gems = ((d or {}).get("data") or {}).get("gems") or [] if isinstance((d or {}).get("data"), dict) else []
        out["gems_chains"][ch] = {"rows": len(gems), "http_status": ev["http_status"],
                                  "biz_code": ev["biz_code"], "success": ev["success"]}
        for g in gems:
            if not isinstance(g, dict):
                continue
            ti = g.get("tokenInfo") or {}
            ca, chain = ti.get("tokenContractAddress"), str(ti.get("chainId") or "")
            if not ca or not chain:
                continue
            key = ("%s:%s" % (chain, ca)).lower()
            dt = parse_firstpt(g.get("firstSignalTime"))
            create_dt = parse_firstpt(ti.get("tokenCreateTime"))
            by_key.setdefault(key, {
                "ca": ca, "chain": chain, "label": ti.get("tokenSymbol") or "?",
                "source": "gems-list", "discovery_dt": dt, "create_dt": create_dt,
            })

    d, ev = http_get("hot-search", HOT_URL)
    rows = (d or {}).get("data") or []
    out["hot_rows"] = len(rows)
    for r in rows:
        if not isinstance(r, dict):
            continue
        ca, chain = r.get("tokenContractAddress"), str(r.get("chainId") or "")
        if not ca or not chain:
            continue
        key = ("%s:%s" % (chain, ca)).lower()
        if key not in by_key:
            by_key[key] = {
                "ca": ca, "chain": chain, "label": r.get("tokenSymbol") or "?",
                "source": "hot-search", "discovery_dt": parse_firstpt(r.get("tokenCreateTime")),
                "create_dt": parse_firstpt(r.get("tokenCreateTime")),
            }
    out["raw"] = len(by_key)
    out["dedup"] = len(by_key)

    for key, r in by_key.items():
        dt = r["discovery_dt"]
        if dt is None:
            out["bad_time"] += 1
            continue
        age = (now - dt).total_seconds() / 60.0
        if age < -CLOCK_SKEW_MINUTES:
            out["future"] += 1
            continue
        limit = MAX_SIGNAL_AGE_MINUTES if r["source"] == "gems-list" else MAX_CREATE_AGE_MINUTES
        if age > limit + CLOCK_SKEW_MINUTES:
            out["stale"] += 1
            continue
        if r["create_dt"] is not None:
            cage = (now - r["create_dt"]).total_seconds() / 60.0
            if cage > MAX_CREATE_AGE_MINUTES + CLOCK_SKEW_MINUTES:
                out["stale"] += 1
                continue
        r["age_min"] = round(age, 1)
        out["candidates"].append({
            "label": r["label"], "chain": r["chain"], "ca": r["ca"],
            "source": r["source"], "age_min": round(age, 1),
            "create_time": r["create_dt"].isoformat(timespec="seconds") if r["create_dt"] else None,
        })
    out["fresh"] = len(out["candidates"])
    EVIDENCE["discovery"] = out
    emit("DISCOVERY", out)
    return out["candidates"]


def fetch_chain_list():
    d, ev = http_get("swap/chain/list", SWAP_CHAIN_URL)
    rows = (d or {}).get("data") or []
    ids = {str(x.get("chainId")).strip() for x in rows
           if isinstance(x, dict) and x.get("chainId") not in (None, "")}
    EVIDENCE["chain_list"] = {"rows": len(rows), "ids_n": len(ids),
                              "success": ev["success"], "http_status": ev["http_status"],
                              "biz_code": ev["biz_code"]}
    emit("CHAIN_LIST", EVIDENCE["chain_list"])
    return ids


def verify_sample(s, chain_ids, sample_type):
    ca, chain = s["ca"], s["chain"]
    rec = {
        "label": s["label"], "chain": chain, "ca": ca, "sample_type": sample_type,
        "source": s.get("source"), "age_min": s.get("age_min"),
        "search": {}, "alltokens": {}, "pool": {}, "chain_in_swap_list": None,
        "swap_path_confirmed": False, "quote_verified": False, "fails": [],
    }
    rec["chain_in_swap_list"] = chain in chain_ids
    if not rec["chain_in_swap_list"]:
        rec["fails"].append("链ID不在欧易兑换链清单")

    # 1) search
    d, ev = http_get("search/" + s["label"], SEARCH_URL + urllib.parse.quote(str(ca)))
    rows = (d or {}).get("data") or []
    hits = [r for r in rows if isinstance(r, dict)
            and ca_equal(r.get("tokenContractAddress"), ca)
            and chain_equal(r.get("chainId"), chain)]
    rec["search"] = {
        "http_status": ev["http_status"], "biz_code": ev["biz_code"], "rows": len(rows),
        "found": bool(hits), "elapsed_ms": ev["elapsed_ms"], "retries": ev["retries"],
        "error": ev["error"], "success": ev["success"],
    }
    if hits:
        h = hits[0]
        rec["search"].update({
            "chainId": h.get("chainId"), "tokenSymbol": h.get("tokenSymbol"),
            "price": h.get("price"), "liquidity": h.get("liquidity"),
            "marketCap": h.get("marketCap"), "riskLevel": h.get("riskLevel"),
            "riskControlLevel": h.get("riskControlLevel"),
            "tokenSupportTradeModeVO": h.get("tokenSupportTradeModeVO"),
        })
    else:
        rec["fails"].append("search 未精确命中（含链ID匹配）")

    # 2) allTokens
    d, ev = http_get("allTokens/" + s["label"], ALLTOKENS_URL + urllib.parse.quote(chain))
    rows = (d or {}).get("data") or []
    hits = [r for r in rows if isinstance(r, dict)
            and ca_equal(r.get("tokenContractAddress"), ca)
            and chain_equal(r.get("chainId"), chain)]
    rec["alltokens"] = {
        "http_status": ev["http_status"], "biz_code": ev["biz_code"], "rows": len(rows),
        "found_in_swap_token_list": bool(hits), "elapsed_ms": ev["elapsed_ms"],
        "retries": ev["retries"], "error": ev["error"], "success": ev["success"],
    }
    if hits:
        h = hits[0]
        rec["alltokens"].update({
            "isHoneypot": h.get("isHoneypot"), "isAuth": h.get("isAuth"),
            "isCustomToken": h.get("isCustomToken"), "riskLevel": h.get("riskLevel"),
            "fromMarket": h.get("fromMarket"), "tokenCategory": h.get("tokenCategory"),
        })
        if truthy(h.get("isHoneypot")):
            rec["fails"].append("allTokens isHoneypot 为真")
    else:
        rec["fails"].append("allTokens 未命中兑换币种列表")

    # 3) pool/list
    url = POOL_LIST_URL + "?chainId=" + urllib.parse.quote(chain) + "&tokenContractAddress=" + urllib.parse.quote(str(ca))
    d, ev = http_get("pool-list/" + s["label"], url)
    dd = (d or {}).get("data") or {}
    pools = dd.get("list") or []
    support_tx = dd.get("supportTx")
    routed_true, effective, stamps, pool_detail = 0, [], [], []
    for p in pools:
        if not isinstance(p, dict):
            continue
        info = p.get("poolTokenInfoList") or []
        ca_in_pool = any(isinstance(x, dict) and ca_equal(x.get("tokenContractAddress"), ca)
                         for x in info)
        try:
            liq = float(p.get("liquidity") or 0)
        except Exception:
            liq = 0.0
        is_routed = truthy(p.get("routed"))
        if is_routed:
            routed_true += 1
        item = {"dexName": p.get("dexName"), "pairAddress": p.get("pairAddress"),
                "liquidity": liq, "routed": p.get("routed"), "ca_in_pool": ca_in_pool,
                "feeRate": p.get("feeRate"), "createTimestamp": p.get("createTimestamp")}
        pool_detail.append(item)
        if is_routed and liq >= MIN_ROUTED_POOL_LIQ and ca_in_pool:
            effective.append(item)
        try:
            ct = int(p.get("createTimestamp") or 0)
            if ct > 0:
                stamps.append(ct)
        except Exception:
            pass
    create_time = None
    if stamps:
        dt = parse_firstpt(min(stamps))
        create_time = dt.isoformat(timespec="seconds") if dt else None
    rec["pool"] = {
        "http_status": ev["http_status"], "biz_code": ev["biz_code"], "pool_count": len(pools),
        "supportTx": support_tx, "routed_true_count": routed_true,
        "effective_routed_pools": len(effective), "routed_pools_detail": pool_detail,
        "effective_detail": effective, "pool_create_time": create_time,
        "elapsed_ms": ev["elapsed_ms"], "retries": ev["retries"],
        "error": ev["error"], "success": ev["success"],
    }
    if not pools:
        rec["fails"].append("pool/list 池子为空数据")
    if not effective:
        rec["fails"].append("无有效可路由池（routed/流动性/池内合约未同时满足）")
    if not truthy(support_tx):
        rec["fails"].append("data.supportTx 非真")

    # 与正式确认层同口径的路径判定（不含报价）
    rec["swap_path_confirmed"] = (
        rec["search"]["found"] and rec["alltokens"]["found_in_swap_token_list"]
        and bool(effective) and truthy(support_tx) and rec["chain_in_swap_list"]
        and all(rec[k]["success"] for k in ("search", "alltokens", "pool"))
    )
    rec["quote_verified"] = False
    rec["conclusion_note"] = (
        "HTTP 200 不等于成功（已校验业务码与数据结构）；"
        "有币种详情不等于可实际成交；存在池子/可路由池不等于实时买卖报价成功；"
        "本脚本未调用任何报价接口，实时买卖报价未验证。"
    )
    EVIDENCE["samples"].append(rec)
    emit("SAMPLE", rec)
    return rec


def main():
    EVIDENCE["meta"] = {
        "start_time": now_str(), "purpose": "云端确认层三接口真实响应验证（只读）",
        "mode": "verify", "branch_only": "dev-stage3-main79",
        "imports_radar": False, "writes_official_state": False,
        "sends_notification": False, "executes_trade": False,
        "uses_api_key": False, "relaxes_freshness": False,
        "constants": {"MAX_SIGNAL_AGE_MINUTES": MAX_SIGNAL_AGE_MINUTES,
                      "MAX_CREATE_AGE_MINUTES": MAX_CREATE_AGE_MINUTES,
                      "MIN_ROUTED_POOL_LIQ": MIN_ROUTED_POOL_LIQ,
                      "CLOCK_SKEW_MINUTES": CLOCK_SKEW_MINUTES},
    }
    emit("META", EVIDENCE["meta"])

    fresh = discover_natural_fresh()
    chain_ids = fetch_chain_list()

    if fresh:
        samples = [dict(x, sample_type="natural_fresh") for x in fresh[:3]]
        emit("SAMPLE_SET", {"type": "natural_fresh", "count": len(samples),
                            "note": "自然出现的新鲜候选，按正式30分钟窗口判定，未放宽"})
    else:
        samples = [dict(x, sample_type="historical_sample") for x in HISTORICAL_SAMPLES]
        emit("SAMPLE_SET", {
            "type": "historical_sample", "count": len(samples),
            "note": "无自然新鲜候选，以下为已知历史合约的【接口连通性测试】，"
                    "明确标注为历史样本，不算新币完整流程成功",
        })

    for s in samples:
        verify_sample(s, chain_ids, s["sample_type"])

    EVIDENCE["meta"]["end_time"] = now_str()
    EVIDENCE["summary"] = {
        "natural_fresh_count": len(fresh),
        "sample_type": samples[0]["sample_type"] if samples else None,
        "samples_n": len(samples),
        "swap_path_confirmed_n": sum(1 for r in EVIDENCE["samples"] if r["swap_path_confirmed"]),
        "quote_verified_n": 0,
        "requests_n": len(EVIDENCE["requests"]),
        "http_errors": [r for r in EVIDENCE["requests"] if r["http_status"] != 200],
        "biz_errors": [r for r in EVIDENCE["requests"] if r["biz_code"] not in ("0",)],
        "retries": [r for r in EVIDENCE["requests"] if r["retries"]],
    }
    emit("REPORT", EVIDENCE["summary"])
    # 唯一写文件：证据产物，由 workflow 上传为 artifact，不提交仓库
    with open("verify_report.json", "w", encoding="utf-8") as f:
        json.dump(EVIDENCE, f, ensure_ascii=False, indent=1)
    print("[DONE] verify_report.json 已生成（仅 artifact，不写入任何正式状态文件）", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
