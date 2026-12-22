# -*- coding: utf-8 -*-
"""
新币雷达 V2.3 · 观察确认版（云端·反刷量+链上核验+买盘持续确认）
================================================================

V2.3 变更（2026-12-20 三次教训 · 用户定调「先保能涨」）：
  V2.1/V2.2 是「建池即推」——看到新池有买盘就推，结果首日推5币4归零。
  根因：打金工作室建池瞬间脉冲刷买盘，推给用户时已经死了/撤池了。
  V2.3 改为「先观察、确认了才推」：新池先进观察池，隔一轮（约5分钟）
  回查实时数据，只有【买盘还在持续 + 池子没被撤 + 价格站稳 + 未到出货】
  才推。宁可晚5分钟、宁可一天推不满5条，也要推出去的大概率还能涨。
  —— 这是用户明确取舍：「先保能涨」，不是「先保最早」。

V2.2 保留：链上安全核验（BSC GoPlus / Solana Rugcheck），
  命中 LP 未锁/貔貅/黑名单/可增发/高税/高度控盘 → 拦截；查不到也拦截。
V2.1 保留：反刷量硬过滤（靓号地址/同名多池/卖单门槛/流动性FDV/卖压）。

和旧版（追涨热度榜）的根本区别：
  旧版：DexScreener 热度榜 —— 涨起来才上榜，推给你时已涨完。
  本版：GeckoTerminal 新池流 —— 建池几十秒抓到，先观察，确认买盘
        真实持续、池子健康后才推，让你赶在启动早期自己判断、自己埋伏。

边界（始终不变）：
  - 只读公开行情，不碰钱包、不读私钥、不签名、不下单、不自动交易。
  - 推送只是通知用户本人（Server酱），用户自己去欧易 App 判断和买入。
  - 不伪造报价、不谎称「已上欧易」。
  - 链上早期币无法预测涨跌，任何推送都不是买入建议，一律标注风险。

模式：normal（默认，真实推送）/ --dry（只扫描不推送）/ --test（测推送通道）
仅用 Python 标准库。
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# =====================================================================
# 配置区
# =====================================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SEEN_FILE = os.path.join(BASE_DIR, "seen.json")       # 已成功推送的币（chain:address）
CLOCK_FILE = os.path.join(BASE_DIR, "clock.json")     # 每日额度 + 健康状态
WATCH_FILE = os.path.join(BASE_DIR, "watchlist.json") # V2.3 观察池（跨轮持久化）

# 数据源：GeckoTerminal 新池流 + 单池详情回查（免费、无需 key、云端已实测）
GT_BASE = "https://api.geckoterminal.com/api/v2"
NEW_POOLS_URL = GT_BASE + "/networks/{net}/new_pools?include=base_token"
POOL_URL = GT_BASE + "/networks/{net}/pools/{pool_addr}"   # V2.3 回查单池实时数据
NETWORKS = ("solana", "bsc")
CHAIN_LABEL = {"solana": "Solana", "bsc": "BSC"}

# ===== 入观察池门槛（宽松：先纳入观察，观察后还会再确认，不急着推）=====
MAX_POOL_AGE_MIN = 12                 # 建池 ≤12 分钟才纳入观察（越早越好但留观察时间）
CLOCK_SKEW_MIN = 3
OBSERVE_MIN_BUYERS = 4                # 入池最低苗头：5m 独立买家 ≥4
OBSERVE_MIN_BUYS = 6                  # 5m 买入 ≥6 笔
OBSERVE_MIN_VOL = 800                 # 5m 成交额 ≥$800
WATCH_MAX_SIZE = 40                   # 观察池上限（防 API 限流 / 无限膨胀）

# ===== 确认门槛（V2.3 核心：满足这些才推，先保能涨）=====
MIN_SNAPSHOTS = 2                     # 至少观察 2 轮（间隔约5分钟）才可能确认
CONFIRM_MIN_AGE_MIN = 4               # 确认时建池至少 4 分钟（避免秒级脉冲）
CONFIRM_MAX_AGE_MIN = 28              # 确认时建池不超过 28 分钟（太 late 不追）
CONFIRM_MIN_BUYERS = 8                # 确认时 5m 独立买家 ≥8（还有真实买盘）
CONFIRM_MIN_BUYS = 10                 # 确认时 5m 买入 ≥10 笔
CONFIRM_MIN_VOL = 1500                # 确认时 5m 成交额 ≥$1500
CONFIRM_MIN_LIQ = 8000                # 确认时池流动性 ≥$8000（池子还在、没撤）
MIN_BUY_PERSIST_RATIO = 0.35          # 买盘持续性：本轮买入 ≥ 首轮 *0.35（脉冲后归零会被拦）
MAX_DROP_FROM_FIRST = 0.15            # 价格相对首观价跌幅 >15% → 判崩盘，不推
MAX_RISE_FROM_FIRST = 3.0             # 相对首观价涨 >300% → 已暴涨，不追
CONFIRM_MAX_CHANGE_H1 = 150           # 1h 涨幅 ≤150%，超过视为已暴涨，不追
CONFIRM_MIN_CHANGE_H1 = 2.0           # 1h 涨幅至少 +2%（确认真在启动，不是死水）
MAX_SELL_RATIO_M5 = 0.60              # 5m 卖单占比 >60% → 出货盘，不推

# ===== 反刷量硬过滤（V2.1 保留）=====
BLOCK_VANITY_ADDR = True
VANITY_MIN_REPEAT = 3
BLOCK_DUP_SYMBOL = True
MIN_SELLS_M5_HARD = 2
MIN_LIQ_USD_HARD = 8000
MIN_FDV_USD = 20000

# ===== 链上安全核验（V2.2 保留）=====
ONCHAIN_CHECK = True
ONCHAIN_FAIL_CLOSED = True
GOPLUS_EVM = "https://api.gopluslabs.io/api/v1/token_security/{chain_id}?contract_addresses={addr}"
RUGCHECK_SOL = "https://api.rugcheck.xyz/v1/tokens/{addr}/report"
EVM_CHAIN_ID = {"bsc": 56, "eth": 1, "polygon": 137, "base": 8453}
MAX_BUY_TAX = 0.10
MAX_SELL_TAX = 0.12
MAX_OWNER_PERCENT = 10.0
MAX_TOP_HOLDER_PCT = 60.0

# 推送额度
DAILY_PUSH_LIMIT = 99999   # 2026-12-23 用户要求全部放开每日额度（原先 5）
MAX_PUSH_PER_RUN = 50      # 每轮可推条数（原先 2）
CONSECUTIVE_FAIL_ALERT = 6

HTTP_TIMEOUT = 15
HTTP_RETRIES = 2
UA = "Mozilla/5.0 (compatible; CoinRadarV3/1.0)"


# =====================================================================
# 基础设施
# =====================================================================
def beijing_now():
    return datetime.now(timezone(timedelta(hours=8)))


def utc_now():
    return datetime.now(timezone.utc)


def log(msg):
    print(f"[{beijing_now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        log(f"[状态] 读取 {os.path.basename(path)} 失败：{e}")
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return True
    except Exception as e:
        log(f"[状态] 写入 {os.path.basename(path)} 失败：{e}")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False


def http_get_json(url, timeout=HTTP_TIMEOUT, retries=HTTP_RETRIES):
    last = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            last = e
            if i < retries:
                time.sleep(1.5 * (i + 1))
    raise last


def send_serverchan(title, desp, log_fn):
    key = (os.environ.get("SERVERCHAN_SENDKEY") or "").strip()
    if not key:
        log_fn("[推送] 未配置 SERVERCHAN_SENDKEY")
        return False, "no_sendkey"
    try:
        data = urllib.parse.urlencode({"title": title, "desp": desp}).encode("utf-8")
        req = urllib.request.Request(
            f"https://sctapi.ftqq.com/{key}.send", data=data,
            headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        ok, code, msg = parse_serverchan_response(raw)
        if not ok:
            log_fn(f"[推送] 服务端返回失败：code={code} msg={msg}")
        return ok, msg
    except Exception as e:
        log_fn(f"[推送] 异常：{e}")
        return False, f"exception:{e}"


def parse_serverchan_response(raw):
    try:
        code = raw.get("code")
        msg = raw.get("message") or ""
        if code == 0:
            return True, code, msg
        return False, code, msg
    except Exception as e:
        return False, None, f"parse:{e}"


# =====================================================================
# 工具
# =====================================================================
def fnum(v, default=0.0):
    try:
        if v is None:
            return default
        return float(v)
    except Exception:
        return default


def parse_created_at(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return None


def age_minutes(dt):
    if dt is None:
        return None
    return (utc_now() - dt).total_seconds() / 60.0


def fmt_price(v):
    v = fnum(v)
    if v <= 0:
        return "-"
    if v >= 1:
        return f"${v:,.4f}".rstrip("0").rstrip(".")
    if v >= 0.0001:
        return f"${v:.6f}".rstrip("0").rstrip(".")
    return f"${v:.10f}".rstrip("0").rstrip(".")


def fmt_money(v):
    v = fnum(v)
    if v >= 1_000_000:
        return f"${v/1_000_000:.2f}M"
    if v >= 1_000:
        return f"${v/1_000:.1f}K"
    return f"${v:,.0f}"


def token_addr_from_id(rid):
    """'solana_3Tuga...' → '3Tuga...'；'bsc_0xabc' → '0xabc'。"""
    if not rid or "_" not in rid:
        return rid or ""
    return rid.split("_", 1)[1]


def make_key(net, addr):
    return f"{net}:{str(addr).lower()}"


def is_vanity_address(addr):
    import re
    a = str(addr).lower().replace("0x", "")
    m = re.search(r"(.)\1{%d,}$" % (VANITY_MIN_REPEAT - 1), a)
    return bool(m)


# =====================================================================
# 解析池快照（新池流 / 单池详情接口共用同一套字段结构）
# =====================================================================
def parse_pool_attrs(attrs, net, token_addr, pool_addr, symbol="?", name="?", dex=""):
    """把 GeckoTerminal 的 pool attributes 解析成统一快照 dict。"""
    pc = attrs.get("price_change_percentage") or {}
    tx = attrs.get("transactions") or {}
    vol = attrs.get("volume_usd") or {}
    m5 = tx.get("m5") or {}
    h1 = tx.get("h1") or {}
    created = parse_created_at(attrs.get("pool_created_at"))
    snap = {
        "price": fnum(attrs.get("base_token_price_usd")),
        "fdv": fnum(attrs.get("fdv_usd")),
        "liq": fnum(attrs.get("reserve_in_usd")),
        "created_iso": attrs.get("pool_created_at") or "",
        "age_m": age_minutes(created),
        "chg_m5": fnum(pc.get("m5")),
        "chg_h1": fnum(pc.get("h1")),
        "vol_m5": fnum(vol.get("m5")),
        "vol_h1": fnum(vol.get("h1")),
        "buys_m5": int(m5.get("buys") or 0),
        "sells_m5": int(m5.get("sells") or 0),
        "buyers_m5": int(m5.get("buyers") or 0),
        "buys_h1": int(h1.get("buys") or 0),
        "sells_h1": int(h1.get("sells") or 0),
        "net": net,
        "chain": CHAIN_LABEL.get(net, net),
        "address": token_addr,
        "pool_addr": pool_addr,
        "symbol": symbol,
        "name": name,
        "dex": dex,
    }
    return snap


def fetch_pool_snapshot(net, pool_addr):
    """V2.3 回查单池实时数据。失败返回 None。"""
    url = POOL_URL.format(net=net, pool_addr=pool_addr)
    try:
        d = http_get_json(url, timeout=12, retries=1)
    except Exception as e:
        log(f"[回查] {net}:{pool_addr[:10]} 失败：{str(e)[:60]}")
        return None
    attrs = (d.get("data") or {}).get("attributes") or {}
    if not attrs:
        return None
    return parse_pool_attrs(attrs, net, "", pool_addr)


# =====================================================================
# 链上安全核验（V2.2 保留）
# =====================================================================
DEAD_ADDRS = ("0x000000000000000000000000000000000000dead",
              "0x0000000000000000000000000000000000000000")


def _lp_locked_evm(lp_holders):
    try:
        for h in lp_holders or []:
            pct = fnum(h.get("percent"))
            addr = str(h.get("address") or "").lower()
            if pct <= 0.01:
                continue
            if addr in DEAD_ADDRS:
                continue
            if str(h.get("is_locked")) == "1":
                continue
            return False, f"LP 主要持有者 {addr[:10]} 未锁仓（占比 {pct*100:.1f}%）"
        return True, "LP 已锁仓或主要在 dead 地址"
    except Exception:
        return False, "LP 锁仓数据解析失败"


def check_onchain_evm(c):
    chain_id = EVM_CHAIN_ID.get(c["net"])
    if not chain_id:
        return True, [], {"note": "该链无对应链上核验，跳过"}, False
    url = GOPLUS_EVM.format(chain_id=chain_id, addr=c["address"])
    try:
        raw = http_get_json(url, timeout=12, retries=1)
    except Exception as e:
        return False, [f"链上核验接口失败：{str(e)[:60]}"], {}, False
    if str(raw.get("code")) != "1":
        return False, [f"链上核验返回异常 code={raw.get('code')}"], {}, False
    result = raw.get("result") or {}
    info = result.get(c["address"].lower()) or {}
    if not info:
        return False, ["链上核验无该币数据（新币未被索引，宁缺毋滥）"], {}, False

    blocks = []
    if str(info.get("is_honeypot")) == "1":
        blocks.append("GoPlus 判定为貔貅盘（买入无法卖出）")
    if str(info.get("is_blacklisted")) == "1":
        blocks.append("GoPlus 标记为黑名单代币")
    if str(info.get("is_mintable")) == "1":
        blocks.append("合约可增发（庄家可无限印币砸盘）")
    if str(info.get("cannot_sell_all")) == "1":
        blocks.append("无法全部卖出（变相貔貅）")
    if str(info.get("slippage_modifiable")) == "1":
        blocks.append("滑点可随意修改（可设 100% 税收割）")
    buy_tax = fnum(info.get("buy_tax")) * (100 if fnum(info.get("buy_tax")) <= 1 else 1)
    sell_tax = fnum(info.get("sell_tax")) * (100 if fnum(info.get("sell_tax")) <= 1 else 1)
    if buy_tax > MAX_BUY_TAX * 100:
        blocks.append(f"买入税 {buy_tax:.1f}% 过高")
    if sell_tax > MAX_SELL_TAX * 100:
        blocks.append(f"卖出税 {sell_tax:.1f}% 过高（卖出困难）")
    owner_pct = fnum(info.get("owner_percent"))
    if owner_pct > MAX_OWNER_PERCENT:
        blocks.append(f"owner 持仓 {owner_pct:.1f}% 过高（可随时砸盘）")
    locked, lock_desc = _lp_locked_evm(info.get("lp_holders"))
    if not locked:
        blocks.append(lock_desc)

    summary = {
        "source": "GoPlus",
        "honeypot": info.get("is_honeypot"),
        "blacklist": info.get("is_blacklisted"),
        "mintable": info.get("is_mintable"),
        "buy_tax": f"{buy_tax:.1f}%",
        "sell_tax": f"{sell_tax:.1f}%",
        "owner_pct": f"{owner_pct:.1f}%",
        "lp_lock": lock_desc,
        "open_source": info.get("is_open_source"),
    }
    return (len(blocks) == 0), blocks, summary, True


def check_onchain_sol(c):
    url = RUGCHECK_SOL.format(addr=c["address"])
    try:
        raw = http_get_json(url, timeout=12, retries=1)
    except Exception as e:
        return False, [f"链上核验接口失败：{str(e)[:60]}"], {}, False
    if raw.get("error"):
        return False, [f"链上核验无数据：{str(raw.get('error'))[:50]}"], {}, False

    blocks = []
    token = raw.get("token") or {}
    if token.get("mintAuthority") is not None:
        blocks.append("铸币权限未放弃（可无限增发）")
    if token.get("freezeAuthority") is not None:
        blocks.append("冻结权限未放弃（可冻结你的持仓）")
    if raw.get("rugged") is True:
        blocks.append("Rugcheck 判定已跑路")
    tmeta = raw.get("tokenMeta") or {}
    if tmeta.get("mutable") is True:
        blocks.append("代币元数据可修改（可改名冒充）")
    top = raw.get("topHolders") or []
    known = raw.get("knownAccounts") or {}
    for h in top[:3]:
        pct = fnum(h.get("pct"))
        owner = str(h.get("owner") or "")
        acct_info = known.get(owner, {}) or {}
        acct_type = str(acct_info.get("type") or "")
        if acct_type in ("AMM", "LOCKER") or h.get("insider") is False and pct > 90:
            continue
        if pct > MAX_TOP_HOLDER_PCT:
            blocks.append(f"单一持有人 {pct:.0f}% 高度控盘")
            break
    score = fnum(raw.get("score_normalised"))
    if score >= 500:
        blocks.append(f"Rugcheck 风险分 {score:.0f}/1000 过高")

    summary = {
        "source": "Rugcheck",
        "rug_score": f"{score:.0f}/1000",
        "rugged": raw.get("rugged"),
        "mint_authority": token.get("mintAuthority"),
        "freeze_authority": token.get("freezeAuthority"),
        "top_holder_pct": f"{fnum(top[0].get('pct')) if top else 0:.0f}%",
        "risks": [r.get("name") for r in (raw.get("risks") or [])][:5],
    }
    return (len(blocks) == 0), blocks, summary, True


def check_onchain(c):
    if not ONCHAIN_CHECK:
        return True, [], {"note": "链上核验已关闭"}, False
    if c["net"] == "solana":
        return check_onchain_sol(c)
    return check_onchain_evm(c)


# =====================================================================
# 数据源：GeckoTerminal 新池流
# =====================================================================
def fetch_new_pools():
    """拉两条链的新池流，返回 (候选列表, 是否有任一源成功)。"""
    candidates = {}
    any_ok = False
    for net in NETWORKS:
        url = NEW_POOLS_URL.format(net=net)
        try:
            d = http_get_json(url)
            any_ok = True
        except Exception as e:
            log(f"[数据] {net} 新池流拉取失败：{e}")
            continue

        data = d.get("data") or [] if isinstance(d, dict) else []
        included = d.get("included") or [] if isinstance(d, dict) else []
        token_meta = {}
        for inc in included:
            if inc.get("type") == "token":
                attrs = inc.get("attributes") or {}
                token_meta[inc.get("id")] = {
                    "symbol": attrs.get("symbol") or "?",
                    "name": attrs.get("name") or attrs.get("symbol") or "?",
                }
        log(f"[数据] {net} 新池 {len(data)} 条，token 元数据 {len(token_meta)} 条")

        for rec in data:
            attrs = rec.get("attributes") or {}
            rel = rec.get("relationships") or {}
            base = ((rel.get("base_token") or {}).get("data") or {})
            token_id = base.get("id") or ""
            token_addr = token_addr_from_id(token_id)
            pool_addr = token_addr_from_id(rec.get("id") or "")    # V2.3 回查用
            if not token_addr or not pool_addr:
                continue
            key = make_key(net, token_addr)
            if key in candidates:
                continue

            meta = token_meta.get(token_id, {})
            dex = (((rel.get("dex") or {}).get("data") or {}).get("id") or "")
            c = parse_pool_attrs(attrs, net, token_addr, pool_addr,
                                 meta.get("symbol") or "?", meta.get("name") or "?", dex)
            c["key"] = key
            candidates[key] = c
    result = sorted(candidates.values(), key=lambda c: (c.get("age_m") if c.get("age_m") is not None else 9999))
    log(f"[数据] 汇总候选 {len(result)} 个（按建池时间升序）")
    return result, any_ok


# =====================================================================
# V2.3 观察池 + 确认逻辑
# =====================================================================
def load_watch():
    d = load_json(WATCH_FILE, {})
    return d if isinstance(d, dict) else {}


def save_watch(watch):
    return save_json(WATCH_FILE, watch)


def passed_entry_filters(c, dup_set):
    """入观察池前的硬过滤（结构性垃圾特征，早挡掉省 API）。"""
    if BLOCK_VANITY_ADDR and is_vanity_address(c["address"]):
        return False, f"靓号地址 {c['address'][-6:]}"
    if c["liq"] < MIN_LIQ_USD_HARD:
        return False, f"流动性 {fmt_money(c['liq'])}<{fmt_money(MIN_LIQ_USD_HARD)}"
    if c["fdv"] > 0 and c["fdv"] < MIN_FDV_USD:
        return False, f"FDV {fmt_money(c['fdv'])}<{fmt_money(MIN_FDV_USD)}"
    if c["sells_m5"] < MIN_SELLS_M5_HARD:
        return False, f"5m 卖单仅 {c['sells_m5']} 笔（疑似貔貅）"
    if BLOCK_DUP_SYMBOL and str(c.get("symbol") or "?").strip() in dup_set:
        return False, "同名多池复制盘"
    # 入池最低买盘苗头（宽松，观察后再确认）
    if c["buyers_m5"] < OBSERVE_MIN_BUYERS:
        return False, f"5m 买家 {c['buyers_m5']}<{OBSERVE_MIN_BUYERS}"
    if c["buys_m5"] < OBSERVE_MIN_BUYS:
        return False, f"5m 买入 {c['buys_m5']}<{OBSERVE_MIN_BUYS}"
    if c["vol_m5"] < OBSERVE_MIN_VOL:
        return False, f"5m 成交额 {fmt_money(c['vol_m5'])}<{fmt_money(OBSERVE_MIN_VOL)}"
    return True, ""


def make_watch_entry(c):
    """首次发现 → 建立观察条目。"""
    return {
        "key": c["key"],
        "net": c["net"],
        "chain": c["chain"],
        "address": c["address"],
        "pool_addr": c["pool_addr"],
        "symbol": c["symbol"],
        "name": c["name"],
        "dex": c["dex"],
        "created_iso": c.get("created_iso", ""),
        "first_seen_ts": time.time(),
        "first_price": c["price"],
        "first_buys": c["buys_m5"],
        "first_buyers": c["buyers_m5"],
        "first_liq": c["liq"],
        "snapshots": 1,
        "last_snap": c,
    }


def confirm_watch(entry, snap):
    """
    V2.3 核心确认：判断这个币是否「买盘持续 + 池子健康 + 价格站稳 + 未出货」。
    返回 (是否确认, 原因列表, 风险列表, 风险等级, 确认描述)。
    """
    reasons = []
    risks = []
    first_price = fnum(entry.get("first_price"))
    first_buys = int(entry.get("first_buys") or 0)
    first_liq = fnum(entry.get("first_liq"))
    snaps = int(entry.get("snapshots") or 1)

    # 1) 观察轮数
    if snaps < MIN_SNAPSHOTS:
        return False, [f"仅观察 {snaps} 轮，需 ≥{MIN_SNAPSHOTS} 轮"], [], "UNKNOWN", ""

    # 2) 建池时长窗口（够早，但已过秒级脉冲）
    age = snap.get("age_m")
    if age is None:
        return False, ["无建池时间"], [], "UNKNOWN", ""
    if age < CONFIRM_MIN_AGE_MIN:
        return False, [f"建池仅 {age:.1f} 分钟，未满观察期"], [], "UNKNOWN", ""
    if age > CONFIRM_MAX_AGE_MIN:
        return False, [f"建池 {age:.1f} 分钟，太晚不追"], [], "UNKNOWN", ""

    # 3) 池子还活着（关键：撤池盘在这里被拦）
    if snap["liq"] < CONFIRM_MIN_LIQ:
        return False, [f"流动性 {fmt_money(snap['liq'])}<{fmt_money(CONFIRM_MIN_LIQ)}（疑似撤池/死盘）"], [], "HIGH", ""
    if first_liq > 0 and snap["liq"] < first_liq * 0.5:
        return False, [f"流动性从 {fmt_money(first_liq)} 骤降到 {fmt_money(snap['liq'])}（撤池）"], [], "HIGH", ""

    # 4) 价格站稳（崩盘/暴涨都不推）
    price = snap["price"]
    if price <= 0:
        return False, ["价格归零"], [], "HIGH", ""
    if first_price > 0:
        drop = (first_price - price) / first_price
        rise = (price - first_price) / first_price
        if drop > MAX_DROP_FROM_FIRST:
            return False, [f"较首观价跌 {drop*100:.0f}%（已崩盘）"], [], "HIGH", ""
        if rise > MAX_RISE_FROM_FIRST:
            return False, [f"较首观价涨 {rise*100:.0f}%（已暴涨，不追）"], [], "HIGH", ""

    # 5) 买盘持续性（V2.3 核心：脉冲后归零的垃圾盘在这里被拦）
    if snap["buyers_m5"] < CONFIRM_MIN_BUYERS:
        return False, [f"5m 买家 {snap['buyers_m5']}<{CONFIRM_MIN_BUYERS}（买盘已断）"], [], "UNKNOWN", ""
    if snap["buys_m5"] < CONFIRM_MIN_BUYS:
        return False, [f"5m 买入 {snap['buys_m5']} 笔<{CONFIRM_MIN_BUYS}"], [], "UNKNOWN", ""
    if snap["vol_m5"] < CONFIRM_MIN_VOL:
        return False, [f"5m 成交额 {fmt_money(snap['vol_m5'])}<{fmt_money(CONFIRM_MIN_VOL)}"], [], "UNKNOWN", ""
    if first_buys > 0 and snap["buys_m5"] < first_buys * MIN_BUY_PERSIST_RATIO:
        return False, [f"买入从 {first_buys} 笔降到 {snap['buys_m5']} 笔（买盘断崖，脉冲盘）"], [], "UNKNOWN", ""

    # 6) 涨幅适中（已启动但没到顶）
    if snap["chg_h1"] > CONFIRM_MAX_CHANGE_H1:
        return False, [f"1h 已涨 {snap['chg_h1']:.0f}%（不追高）"], [], "HIGH", ""
    if snap["chg_h1"] < CONFIRM_MIN_CHANGE_H1:
        return False, [f"1h 涨幅 {snap['chg_h1']:.1f}%<{CONFIRM_MIN_CHANGE_H1}%（还没启动）"], [], "UNKNOWN", ""

    # 7) 出货盘
    total_tx = snap["buys_m5"] + snap["sells_m5"]
    if total_tx > 0:
        sell_ratio = snap["sells_m5"] / total_tx
        if sell_ratio > MAX_SELL_RATIO_M5:
            return False, [f"5m 卖单占比 {sell_ratio*100:.0f}%（出货盘）"], [], "HIGH", ""

    # === 通过确认 ===
    reasons = [
        f"已观察 {snaps} 轮（约 {(snaps-1)*5} 分钟），买盘仍在持续",
        f"5m {snap['buyers_m5']} 个买家买入 {snap['buys_m5']} 笔（首观 {first_buys} 笔）",
        f"5m 成交额 {fmt_money(snap['vol_m5'])}，1h 涨幅 +{snap['chg_h1']:.1f}%（已启动未暴涨）",
        f"池流动性 {fmt_money(snap['liq'])}（首观 {fmt_money(first_liq)}，未撤池）",
        f"价格 {fmt_price(price)}（站稳）",
    ]
    level = "MEDIUM"
    if snap["sells_h1"] < 1:
        risks.append("1h 内几乎无卖单，疑似貔貅（务必小额试卖核验）")
        level = "HIGH"
    if snap["liq"] < CONFIRM_MIN_LIQ * 2:
        risks.append("流动性偏低，价格可能剧烈波动")
    risks.append("链上早期币无法 100% 识别貔貅/归零，务必在欧易 App 小额试买卖核验后再决定")
    desc = (f"观察 {snaps} 轮确认 | 建池 {age:.1f}m | 5m {snap['buyers_m5']}人/{snap['buys_m5']}笔 | "
            f"额 {fmt_money(snap['vol_m5'])} | 1h +{snap['chg_h1']:.1f}% | 池 {fmt_money(snap['liq'])}")
    return True, reasons, risks, level, desc


def _format_onchain(oc):
    if not oc:
        return "- 未取得链上核验数据，请自行核验"
    src = oc.get("source", "?")
    if src == "GoPlus":
        return (f"- 数据源：GoPlus 链上安全\n"
                f"- 貔貅：{oc.get('honeypot')}　黑名单：{oc.get('blacklist')}　可增发：{oc.get('mintable')}\n"
                f"- 买入税：{oc.get('buy_tax')}　卖出税：{oc.get('sell_tax')}　owner持仓：{oc.get('owner_pct')}\n"
                f"- LP：{oc.get('lp_lock')}")
    if src == "Rugcheck":
        return (f"- 数据源：Rugcheck（已跑路：{oc.get('rugged')}）\n"
                f"- 风险分：{oc.get('rug_score')}　最大持有人：{oc.get('top_holder_pct')}\n"
                f"- 铸币权限：{oc.get('mint_authority')}　冻结权限：{oc.get('freeze_authority')}\n"
                f"- 风险项：{', '.join(oc.get('risks') or []) or '无'}")
    return f"- {oc.get('note', '链上核验已跳过')}"


def build_message(c, reasons, level, risks):
    title = f"✅ 观察确认 · {c['symbol']} · 建池{c['age_m']:.0f}分钟"
    risk_tag = {"HIGH": "⚠️ 高风险", "MEDIUM": "⚡ 中风险", "UNKNOWN": "❓ 未知风险"}.get(level, "❓ 风险未知")
    risk_lines = "\n".join(f"- {r}" for r in risks) or "- 无明显异常，但早期币仍需自行核验"
    reason_lines = "\n".join(f"- {r}" for r in reasons)
    desp = f"""> ## {risk_tag}｜已观察确认，但这不是买入建议
> 系统做了两件事：① 建池早期发现；② 观察约5分钟，确认买盘持续、池子健康、价格站稳后才推给你。
> **能不能买、会不会涨，请你自己在欧易 App 判断。绝不追高，绝不 all in。**

### 一、为什么现在推给你（观察确认信号）
{reason_lines}

### 二、币的基本信息
- **币名**：{c['name']}（{c['symbol']}）
- **链**：{c['chain']}　**DEX**：{c['dex'] or '未知'}
- **合约地址**：
  `{c['address']}`
- **建池**：约 {c['age_m']:.1f} 分钟前

### 三、当前数据（GeckoTerminal 回查）
- **价格**：{fmt_price(c['price'])}
- **5m 涨跌**：+{c['chg_m5']:.2f}%　**1h 涨跌**：+{c['chg_h1']:.2f}%
- **5m 成交额**：{fmt_money(c['vol_m5'])}　**1h**：{fmt_money(c['vol_h1'])}
- **流动性**：{fmt_money(c['liq'])}　**FDV**：{fmt_money(c['fdv'])}

### 三·五、链上安全核验（已通过，但非绝对安全）
{_format_onchain(c.get('onchain'))}

### 四、风险提醒（必读）
{risk_lines}

### 五、你现在可以做什么
1. 复制上面的合约地址，到**欧易 App → 行情 → 链上/DEX → 兑换**里搜索。
2. 先**小额试买再试卖**，确认能买能卖（排除貔貅），再决定是否埋伏。
3. 这个币**未必已上欧易主站**，请以 App 实际搜索结果为准；本系统不谎称「已上欧易」。

[🔍 在 GeckoTerminal 查看该池](https://www.geckoterminal.com/{c['net']}/pools/{c['pool_addr']})
"""
    return title, desp


# =====================================================================
# 状态 / 额度 / 健康
# =====================================================================
def read_state():
    return load_json(CLOCK_FILE, {})


def write_field(field, value):
    c = read_state()
    c[field] = value
    return save_json(CLOCK_FILE, c)


def load_seen():
    d = load_json(SEEN_FILE, {})
    if isinstance(d, dict):
        keys = d.get("keys", [])
    elif isinstance(d, list):
        keys = d
    else:
        keys = []
    return set(str(x).lower() for x in keys if isinstance(x, str))


def save_seen(keys):
    return save_json(SEEN_FILE, {"keys": sorted(keys)})


def load_health():
    h = read_state().get("health", {})
    try:
        h["consecutive_fail"] = int(h.get("consecutive_fail", 0))
    except Exception:
        h["consecutive_fail"] = 0
    return h


def mark_run_failure(h, reason, mode):
    h["consecutive_fail"] += 1
    h["last_fail"] = beijing_now().strftime("%Y-%m-%d %H:%M:%S")
    h["last_reason"] = str(reason)[:200]
    write_field("health", h)
    if h["consecutive_fail"] >= CONSECUTIVE_FAIL_ALERT and not h.get("alerted") and mode == "normal":
        try:
            ok, _ = send_serverchan(
                "🚨 新币雷达异常",
                f"连续 {h['consecutive_fail']} 次运行失败。\n\n- 时间：{h['last_fail']}\n- 原因：{h['last_reason']}",
                log)
            if ok:
                h["alerted"] = True
                h["last_alert"] = h["last_fail"]
                write_field("health", h)
        except Exception as e:
            log(f"[健康] 告警发送异常（已隔离）：{e}")


def mark_run_success(h):
    if h.get("consecutive_fail") or h.get("alerted"):
        log(f"[健康] 运行恢复，清除此前 {h.get('consecutive_fail', 0)} 次失败")
    write_field("health", {
        "consecutive_fail": 0, "alerted": False,
        "last_ok": beijing_now().strftime("%Y-%m-%d %H:%M:%S"), "last_reason": "",
    })


def check_daily_limit():
    c = read_state()
    today = beijing_now().strftime("%Y-%m-%d")
    if c.get("date") != today:
        return 0, today
    try:
        return int(c.get("sent", 0)), today
    except Exception:
        return 0, today


# =====================================================================
# 主流程
# =====================================================================
def main():
    args = sys.argv[1:]
    mode = "dry" if "--dry" in args else ("test" if "--test" in args else "normal")
    log(f"=== 新币雷达 V2.3 · 观察确认版启动（模式：{mode}）===")

    if mode == "test":
        ok, _ = send_serverchan("新币雷达V2·测试 ✅", "收到这条，说明微信推送通道正常。", log)
        log("测试完成：" + ("成功" if ok else "失败，请检查 SERVERCHAN_SENDKEY"))
        return

    h = load_health()
    try:
        candidates, any_ok = fetch_new_pools()
        if not any_ok:
            mark_run_failure(h, "两条链新池流均拉取失败", mode)
            log("[完成] 数据源全部失败")
            return

        seen = load_seen()
        watch = load_watch()
        sent_today, today = check_daily_limit()
        remain = max(0, DAILY_PUSH_LIMIT - sent_today)
        quota = min(MAX_PUSH_PER_RUN, remain)
        log(f"[额度] 今日已推 {sent_today}/{DAILY_PUSH_LIMIT}，本轮可推 {quota}")

        # 同名多池检测
        dup_symbols = {}
        if BLOCK_DUP_SYMBOL:
            for c in candidates:
                sym = str(c.get("symbol") or "?").strip()
                dup_symbols[sym] = dup_symbols.get(sym, 0) + 1
        dup_set = {s for s, n in dup_symbols.items() if n >= 2 and s != "?"}
        if dup_set:
            log(f"[反刷量] 同名多池 {len(dup_set)} 组：{', '.join(list(dup_set)[:8])}")

        # ---- 步骤1：新候选进入观察池（先不推）----
        added = 0
        for c in candidates:
            key = c["key"]
            if key in seen or key in watch:
                continue
            ok, reason = passed_entry_filters(c, dup_set)
            if not ok:
                continue
            if len(watch) >= WATCH_MAX_SIZE:
                break
            watch[key] = make_watch_entry(c)
            added += 1
        log(f"[观察] 新纳入 {added} 个，观察池现有 {len(watch)} 个")

        # ---- 步骤2：回查观察池里的旧条目，追加快照 ----
        confirmed = []
        to_drop = []
        for key, entry in list(watch.items()):
            snap = fetch_pool_snapshot(entry["net"], entry["pool_addr"])
            if snap is None:
                # 回查失败不立即丢弃（可能接口抖动），累计到超时再清
                entry.setdefault("misses", 0)
                entry["misses"] += 1
                if entry["misses"] >= 3:
                    to_drop.append(key)
                continue
            entry["misses"] = 0
            # 继承入池时的元数据（回查接口不返回名称/符号）
            snap["address"] = entry["address"]
            snap["symbol"] = entry["symbol"]
            snap["name"] = entry["name"]
            snap["dex"] = entry["dex"]
            snap["key"] = key
            entry["snapshots"] = int(entry.get("snapshots", 1)) + 1
            entry["last_snap"] = snap

            fired, reasons, risks, level, desc = confirm_watch(entry, snap)
            if fired:
                snap.update({"reasons": reasons, "level": level, "risks": risks, "confirm_desc": desc})
                confirmed.append((key, snap))
            else:
                if mode == "dry":
                    log(f"[观察] {entry['symbol']} 未确认：{'；'.join(reasons[:1])}")
                # 明确死盘/超时 → 清出观察池
                age = snap.get("age_m")
                if (snap["liq"] < 1000 or snap["price"] <= 0 or
                        (age is not None and age > CONFIRM_MAX_AGE_MIN + 10) or
                        entry["snapshots"] >= 12):
                    to_drop.append(key)

        for key in to_drop:
            watch.pop(key, None)
        if to_drop:
            log(f"[观察] 清理 {len(to_drop)} 个（死盘/超时）")

        # confirmed 按建池时间升序（越早越优先）
        confirmed.sort(key=lambda x: (x[1].get("age_m") if x[1].get("age_m") is not None else 9999))
        log(f"[确认] 通过确认 {len(confirmed)} 个 → 准备链上核验")

        # ---- 步骤3：链上核验 → 推送 ----
        pushed = 0
        onchain_blocked = 0
        to_push = []
        for key, snap in confirmed:
            if key in seen:
                continue
            safe, blocks, oc_summary, got_data = check_onchain(snap)
            if not safe:
                onchain_blocked += 1
                log(f"[链上] 拦截 {snap['symbol']}（{snap['chain']}）：{'；'.join(blocks[:3])}")
                to_drop.append(key)
                continue
            snap["onchain"] = oc_summary
            to_push.append((key, snap))

        for key in to_drop:
            watch.pop(key, None)

        if mode == "dry":
            log("[试运行] 待推送：")
            for key, snap in to_push[:10]:
                oc = snap.get("onchain") or {}
                log(f"  {snap['symbol']} | {snap['chain']} | {snap.get('confirm_desc','')} | "
                    f"风险{snap['level']} | 链上[{oc.get('source','?')}:{oc.get('lp_lock') or oc.get('rug_score') or oc.get('note','')}] | "
                    f"{snap['address'][:12]}…")
        else:
            for key, snap in to_push[:quota]:
                title, desp = build_message(snap, snap["reasons"], snap["level"], snap["risks"])
                ok, why = send_serverchan(title, desp, log)
                if ok:
                    pushed += 1
                    seen.add(key)
                    watch.pop(key, None)
                    log(f"[推送] 已推 {snap['symbol']}（{snap['chain']}）")
                else:
                    log(f"[推送] {snap['symbol']} 未成功（{why}），本条保留在观察池，下轮重试")
                    break
            if pushed:
                save_seen(seen)
                write_field("sent", sent_today + pushed)
                write_field("date", today)

        save_watch(watch)
        mark_run_success(h)
        log(f"[完成] 本轮推送 {pushed} 条；观察池 {len(watch)} 个；链上拦截 {onchain_blocked}；累计已记 {len(seen)} 个币")
    except Exception as e:
        mark_run_failure(h, f"主流程未预期异常：{e}", mode)
        log(f"[隔离] 主流程异常已安全停止：{e}")


# =====================================================================
# 增强层（2026-12-21）：三条线共用的可靠性工具
#   - 主备双通道推送（Server酱主 / PushPlus 备，解析业务码）
#   - 优先级标签 S/A/B + 通道标记
#   - 全局每日推送软上限（跨三条线，读 push_log.jsonl 当日计数）
#   - 每日心跳自检（含各线推送数 / 接口失败 / 快照降级）
#   - push_log 审计回填字段预留
# 说明：本层不改旧 V2.3 主流程，只新增函数供 trend/early/breakout 三条线 import。
# =====================================================================
import hashlib

METRICS_FILE = os.path.join(BASE_DIR, "radar_metrics.json")
PUSH_LOG_FILE = os.path.join(BASE_DIR, "push_log.jsonl")

# 主备通道：主 Server酱（已实现），备 PushPlus（本层新增）
PUSHPLUS_TOKEN = (os.environ.get("PUSHPLUS_TOKEN") or "").strip()
PRIMARY_FAIL_THRESHOLD = 2      # 主通道连续失败 N 次后切备（跨轮持久）
GLOBAL_DAILY_CAP = 0            # 全局每日推送软上限；2026-12-23 用户要求全部放开（0=不启用）
PRIORITY_TAG = {
    "S": "S级·极早期",          # 早期线
    "A": "A级·放量二次",        # 放量线
    "B": "B级·趋势净流入",      # 主线
}


def okx_app_link(mint):
    """欧易 App universal link：点开跳 App 的 DEX 兑换页。
    官方格式 web3.okx.com/download?deeplink=<编码后的 okx://wallet/dapp/url?dappUrl=...>。
    OKX DEX 无公开 CA 预填参数，故推送里 CA 单独一行方便复制粘贴搜索。"""
    dapp = "https://web3.okx.com/dex-swap"
    inner = "okx://wallet/dapp/url?dappUrl=" + urllib.parse.quote(dapp, safe="")
    return "https://web3.okx.com/download?deeplink=" + urllib.parse.quote(inner, safe="")

# push_log 审计回填字段（预留，后续回查任务填写；不写则不占位）
AUDIT_FIELDS = ("push_after_30m_high_pct", "push_after_2h_result")


def load_metrics():
    d = load_json(METRICS_FILE, {})
    return d if isinstance(d, dict) else {}


def save_metrics(m):
    return save_json(METRICS_FILE, m)


def bump_metric(field, n=1):
    """线程/进程内单次累加并落盘（每日按日期自动清零）。"""
    m = load_metrics()
    today = beijing_now().strftime("%Y-%m-%d")
    if m.get("date") != today:
        m = {"date": today}
    m[field] = int(m.get(field, 0)) + n
    save_metrics(m)
    return m[field]


def send_pushplus(title, desp, log_fn):
    """PushPlus 备通道。未配置 token 时安全跳过（返回 False + 明确原因）。"""
    token = (os.environ.get("PUSHPLUS_TOKEN") or "").strip()
    if not token:
        return False, "no_pushplus_token"
    try:
        payload = json.dumps({
            "token": token,
            "title": title,
            "content": desp.replace("\n", "<br>"),
            "template": "html",
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://www.pushplus.plus/send", data=payload,
            headers={"User-Agent": UA, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        code = raw.get("code")
        ok = int(code) == 200 if code is not None else False
        return ok, (raw.get("msg") or f"code={code}")
    except Exception as e:
        return False, f"exception:{e}"


def _rec_date_beijing(rec):
    """把 push_log 记录的时间戳转成北京时间日期（YYYY-MM-DD）。
    push_log 的 ts_utc 是 UTC 日期字符串，直接与北京时间日期比较会错 8 小时。
    优先用 ts_epoch（绝对时间戳），回退解析 ts_utc。"""
    import datetime as _dt
    ep = rec.get("ts_epoch")
    if ep is not None:
        try:
            return _dt.datetime.fromtimestamp(float(ep), _dt.timezone(_dt.timedelta(hours=8))).strftime("%Y-%m-%d")
        except Exception:
            pass
    ts = rec.get("ts_utc") or ""
    if ts:
        try:
            d = _dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=_dt.timezone.utc)
            return d.astimezone(_dt.timezone(_dt.timedelta(hours=8))).strftime("%Y-%m-%d")
        except Exception:
            return ts[:10]
    return ""


def global_push_count_today(log_fn=None):
    """读 push_log.jsonl，统计当日（北京时间）三条线累计成功推送数。"""
    today = beijing_now().strftime("%Y-%m-%d")
    n = 0
    try:
        if os.path.exists(PUSH_LOG_FILE):
            with open(PUSH_LOG_FILE, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if _rec_date_beijing(rec) == today:
                        n += 1
    except Exception as e:
        if log_fn:
            log_fn(f"[全局额度] 读取 push_log 失败：{e}")
    return n


def within_global_cap(log_fn=None):
    """是否仍在全局每日软上限内。GLOBAL_DAILY_CAP<=0 视为不启用。"""
    if not GLOBAL_DAILY_CAP or GLOBAL_DAILY_CAP <= 0:
        return True
    used = global_push_count_today(log_fn)
    if used >= GLOBAL_DAILY_CAP:
        if log_fn:
            log_fn(f"[全局额度] 当日三线累计 {used}≥{GLOBAL_DAILY_CAP}，本轮跳过推送")
        return False
    return True


def push_notify(title, desp, log_fn, priority=None, lane="unknown", dry=False):
    """
    三条线统一推送入口：主 Server酱 → 连续失败切 PushPlus 备。
    返回 (ok, channel, reason)。title 会加【优先级标签】与通道标记。
    dry=True 时不真实推送，返回 (True, "dry", "dry")，供试运行验证文案。
    """
    if priority and priority in PRIORITY_TAG:
        title = f"【{PRIORITY_TAG[priority]}】{title}"
    if dry:
        return True, "dry", "dry"

    m = load_metrics()
    fail_streak = int(m.get("primary_fail_streak", 0))

    ok, why = send_serverchan(title, desp, log_fn)
    if ok:
        if fail_streak:
            m["primary_fail_streak"] = 0
            save_metrics(m)
        return True, "serverchan", why

    # 主通道失败：累加连续失败并统计
    fail_streak += 1
    m["primary_fail_streak"] = fail_streak
    save_metrics(m)
    bump_metric("push_fail")

    if fail_streak >= PRIMARY_FAIL_THRESHOLD and PUSHPLUS_TOKEN:
        ok2, why2 = send_pushplus(f"[备通道]{title}", desp, log_fn)
        if ok2:
            bump_metric("fallback_push")
            log_fn(f"[推送] 主通道连续失败 {fail_streak} 次，已切 PushPlus 备通道")
            return True, "pushplus(fallback)", why2
        log_fn(f"[推送] 备通道也失败：{why2}")
        return False, "failed", f"primary:{why}|fallback:{why2}"

    if not PUSHPLUS_TOKEN:
        log_fn("[推送] 未配置 PUSHPLUS_TOKEN（备通道未启用），主通道失败不切备")
    return False, "failed", why


def audit_fields_for(rec):
    """给 push_log 记录补审计回填字段空位（供后续回查任务填写）。"""
    for fld in AUDIT_FIELDS:
        rec.setdefault(fld, None)
    return rec


def daily_heartbeat(log_fn=None, dry=False):
    """
    每日一次心跳自检：当日各线推送数 / 接口失败次数 / 快照降级次数。
    用 radar_metrics.json 的 last_heartbeat_date 防同日重复发送。
    """
    today = beijing_now().strftime("%Y-%m-%d")
    m = load_metrics()
    if m.get("last_heartbeat_date") == today:
        if log_fn:
            log_fn("[心跳] 今日已发过，跳过")
        return False, "already_sent"

    # 各线当日推送数（从 push_log 按 lane 聚合）
    by_lane = {}
    try:
        if os.path.exists(PUSH_LOG_FILE):
            with open(PUSH_LOG_FILE, encoding="utf-8") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if _rec_date_beijing(rec) != today:
                        continue
                    lane = rec.get("lane") or ("main" if not rec.get("lane") else "unknown")
                    by_lane[lane] = by_lane.get(lane, 0) + 1
    except Exception:
        pass

    body = (
        f"新币雷达存活自检 · {today}\n\n"
        f"当日各线推送：主线 {by_lane.get('main', 0)} / 早期 {by_lane.get('early_curve', 0)} / 放量 {by_lane.get('breakout', 0)}\n"
        f"当日三线合计：{sum(by_lane.values())}\n"
        f"接口失败次数：{int(m.get('api_fail', 0))}\n"
        f"快照降级次数：{int(m.get('snapshot_degraded', 0))}\n"
        f"备通道启用：{'是' if PUSHPLUS_TOKEN else '否'}\n"
        f"（收到这条说明云端定时任务是活的。）"
    )
    if dry:
        if log_fn:
            log_fn("[心跳 dry] " + body.replace("\n", " | "))
        return True, "dry"
    ok, ch, why = push_notify("新币雷达·每日心跳", body, log_fn or log, priority=None, lane="heartbeat")
    if ok:
        m["last_heartbeat_date"] = today
        save_metrics(m)
    return ok, ch


if __name__ == "__main__":
    main()
