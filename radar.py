# -*- coding: utf-8 -*-
"""
新币雷达 - GitHub Actions 云端版
================================
每 5 分钟由 GitHub Actions 在海外服务器触发一次，直连 DEXScreener / GeckoTerminal，
发现"最近 N 小时内刚建池"的新币后，通过 Server酱推送到微信。

- 无第三方依赖，仅用 Python 标准库
- 已推送记录存到 seen.json（由 workflow 自动 commit 回仓库，跨运行去重）
- SendKey 从环境变量 SERVERCHAN_SENDKEY 读取（GitHub Secrets，绝不写进代码）
- 命令行参数：
    python radar.py           正常扫描并推送
    python radar.py --test    只发一条测试推送，验证密钥是否配好
    python radar.py --dry     只扫描不推送（看日志确认拉到数据）
"""

import json
import os
import sys
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, timezone, timedelta

# ---------------- 常量 ----------------
SEEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen.json")
CLOCK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "clock.json")

URL_PROFILES = "https://api.dexscreener.com/token-profiles/latest/v1"
URL_BOOSTS = "https://api.dexscreener.com/token-boosts/latest/v1"
URL_GOPLUS_EVM = "https://api.gopluslabs.io/api/v1/token_security/{chain_id}?contract_addresses={addr}"
URL_GOPLUS_SOL = "https://api.gopluslabs.io/api/v1/solana/token_security?contract_addresses={addr}"

# 欧易 Web3 网页自己在用的内部行情/风险接口（抓包确认，公开可读、无需 API Key）。
# v5 公开 quote 接口要 API Key（一直 401），这个才是欧易 App/网页"搜索合约地址"时真正请求的接口。
# 用它拿到的价格、涨跌、买卖税、貔貅标记，就是你在欧易里看到的那一套数据。
URL_OKX_TOKEN_CHECK = "https://web3.okx.com/priapi/v1/dx/trade/single/toastTokenCheck"
OKX_CHAIN_ID = {
    "eth": "1", "ethereum": "1",
    "bsc": "56", "bnb": "56",
    "base": "8453",
    "solana": "501",
    "arbitrum": "42161",
    "polygon": "137", "polygon_pos": "137",
    "x-layer": "196",
}
OKX_NATIVE = {
    "1": "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
    "56": "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
    "137": "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
    "196": "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
    "42161": "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
    "8453": "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
    "501": "So11111111111111111111111111111111111111112",
}

# GoPlus 链的 chainId 映射（EVM 链）
GOPLUS_CHAIN_ID = {
    "eth": "1", "ethereum": "1",
    "bsc": "56",
    "base": "8453",
    "arbitrum": "42161",
    "polygon": "137", "polygon_pos": "137",
    "x-layer": "196",
}

# 只扫欧易 DEX 支持的链：从源头保证推的币能在欧易看到/交易。
# robinhood、arc 等新链欧易尚未接入，直接从扫描列表移除。
SCAN_CHAINS = {"solana", "eth", "bsc", "base", "arbitrum", "polygon", "x-layer"}

# GeckoTerminal 网络（OKX 截图里的类别都覆盖）
GECKO_NETWORKS = {
    "solana": "solana",
    "ethereum": "eth",
    "bsc": "bsc",
    "base": "base",
    "arbitrum": "arbitrum",
    "polygon": "polygon_pos",
    "x-layer": "x-layer",
    # arc / robinhood 已移除：欧易 DEX 未接入，推了也买不了
}

CHAIN_LABELS = {
    "eth": "Ethereum", "ethereum": "Ethereum", "bsc": "BNB Chain",
    "base": "Base", "solana": "Solana", "arbitrum": "Arbitrum",
    "polygon": "Polygon", "polygon_pos": "Polygon",
    "x-layer": "X Layer", "arc": "Arc", "robinhood": "Robinhood",
    "tradfi": "TradFi", "boost": "Boost",
}

UA = "Mozilla/5.0 (compatible; CoinRadarCloud/1.0; +GitHub Actions)"

# 扫描配置（云端固定；要改时间窗/链，改这里即可）
# 只推"刚上线"的币：时间窗收紧到 30 分钟，一天真正符合的没几个，
# 5 条免费额度基本够用，不必为了省钱牺牲"第一时间"。
MAX_AGE_HOURS = 0.5        # 只推最近 30 分钟内建池的真·新币（刚上线）
MIN_LIQUIDITY = 5000       # 最低流动性 $5000，挡掉土狗盘/貔貅盘；设 0 关闭
MAX_PUSH_PER_RUN = 5       # 单次运行最多推 5 条
DAILY_PUSH_LIMIT = 5       # Server酱免费版每天 5 条上限，0=不限
CHAINS = []                # 空 = 全部链

# 欧易 Web3 DEX 兑换实际支持的链：这些链才提示去欧易搜索买入。
# Robinhood / Arc 等新链欧易尚未接入，搜不到，改为直接给 DEXScreener 直买链接。
OKX_CHAINS = {"solana", "eth", "ethereum", "bsc", "base", "arbitrum", "polygon", "polygon_pos", "x-layer"}

BJ_TZ = timezone(timedelta(hours=8))


# ---------------- 工具 ----------------
def beijing_now():
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def log(msg):
    print(f"[{beijing_now()}] {msg}", flush=True)


def parse_created(v):
    if not v:
        return ""
    try:
        if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()):
            ts = float(v)
            if ts > 1e11:
                ts /= 1000
            dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(BJ_TZ)
        else:
            s = str(v).strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt = dt.astimezone(BJ_TZ)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def hours_since(created_str):
    if not created_str:
        return None
    try:
        dt = datetime.strptime(created_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ_TZ)
        return (datetime.now(BJ_TZ) - dt).total_seconds() / 3600.0
    except Exception:
        return None


def http_get_json(url, timeout=20, retries=4, headers=None):
    """GitHub 海外服务器直连，无需代理。带重试扛偶发抖动。
    本地若设置了 HTTPS_PROXY 环境变量，urllib 会自动走代理。"""
    last_err = None
    base_headers = {"User-Agent": UA, "Accept": "application/json"}
    if headers:
        base_headers.update(headers)
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=base_headers)
            with urllib.request.build_opener().open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            last_err = e
            if i < retries - 1:
                import time
                time.sleep(1.5 * (i + 1))
    raise last_err


def okx_token_check(token):
    """用欧易自己的接口核验：这个币在欧易 DEX 到底搜不搜得到，并取回欧易官方数据。
    注意接口对不认识的合约会 fallback 成原生币（如 SOL/BNB），
    必须核对回显的 tokenContractAddress，否则会把原生币当成新币误推。
    """
    chain = (token.get("chain") or "").lower()
    addr = token.get("address") or ""
    cid = OKX_CHAIN_ID.get(chain)
    native = OKX_NATIVE.get(cid or "", "")
    res = {"ok": False, "reason": "", "chain_id": cid}
    if not cid or not addr or not native:
        res["reason"] = "欧易未接入该链"
        return res
    params = urllib.parse.urlencode({
        "fromTokenAddress": native,
        "toTokenAddress": addr,
        "chainId": cid,
    })
    url = f"{URL_OKX_TOKEN_CHECK}?{params}"
    try:
        d = http_get_json(url, timeout=20, retries=2, headers={
            "Referer": "https://web3.okx.com/",
            "Origin": "https://web3.okx.com",
        })
    except Exception as e:
        res["reason"] = f"欧意接口请求失败: {str(e)[:60]}"
        return res
    if d.get("code") != 0:
        res["reason"] = f"欧意返回异常: {d.get('msg') or d.get('code')}"
        return res
    data = d.get("data") or {}
    if str(data.get("errorCode") or "0") != "0":
        res["reason"] = f"欧意查询失败: {data.get('errorCode')}"
        return res
    t = data.get("toTokenInfo") or {}
    got_addr = (t.get("tokenContractAddress") or "").lower()
    if got_addr != addr.lower():
        # 接口把不认识的地址回退成了原生币，说明欧易没收录这个合约
        res["reason"] = "欧意未收录该合约（搜不到）"
        return res
    tags = []
    for group in (t.get("tagList") or []):
        if isinstance(group, list):
            tags.extend(group)
        elif group:
            tags.append(group)
    res.update({
        "ok": True,
        "symbol": t.get("tokenSymbol") or "",
        "name": t.get("tokenName") or "",
        "price": t.get("price") or "",
        "change": t.get("change") or "",
        "buy_tax": t.get("buyTaxes") or "0",
        "sell_tax": t.get("sellTaxes") or "0",
        "honeypot": t.get("isHoneypot"),
        "safemoon": t.get("isSafeMoonToken"),
        "custom": t.get("isCustomToken"),
        "liquidity": t.get("liquidity") or "",
        "market_cap": t.get("marketCap") or "",
        "risk_level": t.get("riskLevel") or "",
        "tags": tags,
    })
    return res


def okx_risk_label(info):
    """基于欧易官方字段做拦截判断。返回 (level, label, lines)
    level: danger=拦下不推 / warn=带警告 / safe=正常
    """
    danger, warn, lines = [], [], []
    if str(info.get("honeypot")) == "1":
        danger.append("欧意标记：貔貅盘（买后不能卖）")
    try:
        bt, st = float(info.get("buy_tax") or 0), float(info.get("sell_tax") or 0)
        if bt >= 10 or st >= 10:
            danger.append(f"欧意税费过高：买 {bt:g}% / 卖 {st:g}%")
        elif bt > 0 or st > 0:
            warn.append(f"欧意交易税：买 {bt:g}% / 卖 {st:g}%")
    except Exception:
        pass
    try:
        p = float(info.get("price") or 0)
        c = float(info.get("change") or 0)
        if p <= 0:
            danger.append("欧意显示价格已归零")
        elif c <= -90:
            danger.append(f"欧意显示已暴跌 {c:.1f}%（疑似归零盘）")
    except Exception:
        pass
    tags = info.get("tags") or []
    if "lowLiquidity" in tags:
        warn.append("欧意标记：流动性偏低")
    if "communityRecognized" in tags:
        lines.append("欧意社区已认可该币")
    if info.get("risk_level"):
        lines.append(f"欧意风险等级：{info['risk_level']}")
    if danger:
        return "danger", "🔴 欧意高危", danger + warn
    if warn:
        return "warn", "🟡 欧意有风险", warn + lines
    return "safe", "🟢 欧意数据正常", lines or ["欧意未标记异常"]


def check_token_security(token):
    """GoPlus 貔貅/风险体检。返回 (level, label, detail_lines)。
    level: 'safe' 安全 / 'warn' 有风险 / 'danger' 貔貅(拦下不推) / 'unknown' 未收录
    """
    chain = token.get("chain", "")
    addr = token.get("address", "")
    if not addr:
        return "unknown", "⚪ 未检测", ["无合约地址"]
    try:
        if chain == "solana":
            raw = http_get_json(URL_GOPLUS_SOL.format(addr=addr), timeout=20, retries=2)
            result = (raw.get("result") or {}) if isinstance(raw, dict) else {}
            info = result.get(addr) or {}
            if not info:
                return "unknown", "⚪ 未收录", ["GoPlus 暂无该币数据"]
            checks = []
            danger, warn = [], []
            # 冻结/增发/改余额/不可转账 = 项目方可作恶
            if (info.get("mintable") or {}).get("status") == "1":
                warn.append("可增发")
            if (info.get("freezable") or {}).get("status") == "1":
                danger.append("可冻结持仓")
            if (info.get("balance_mutable_authority") or {}).get("status") == "1":
                danger.append("可篡改余额")
            if str(info.get("non_transferable", "0")) == "1":
                danger.append("禁止转账")
            if (info.get("transfer_fee") or {}).get("status") == "1":
                warn.append("有转账税")
            if (info.get("metadata_mutable") or {}).get("status") == "1":
                warn.append("资料可改")
            checks.append(f"开源：{'是' if (info.get('is_open_source') if isinstance(info.get('is_open_source'),str) else '1') != '0' else '否'}")
        else:
            cid = GOPLUS_CHAIN_ID.get(chain)
            if not cid:
                return "unknown", "⚪ 未收录", ["该链暂无检测规则"]
            raw = http_get_json(URL_GOPLUS_EVM.format(chain_id=cid, addr=addr), timeout=20, retries=2)
            result = (raw.get("result") or {}) if isinstance(raw, dict) else {}
            info = result.get(addr.lower()) or result.get(addr) or {}
            if not info:
                return "unknown", "⚪ 未收录", ["GoPlus 暂无该币数据"]
            checks = []
            danger, warn = [], []
            honeypot = str(info.get("is_honeypot", "0"))
            cannot_sell = str(info.get("cannot_sell_all", "0"))
            if honeypot == "1":
                danger.append("貔貅盘(买后不能卖)")
            if cannot_sell == "1":
                danger.append("无法全部卖出")
            def pct(x):
                try:
                    return float(x)
                except Exception:
                    return 0.0
            buy_tax, sell_tax = pct(info.get("buy_tax")), pct(info.get("sell_tax"))
            if sell_tax >= 10 or buy_tax >= 10:
                danger.append(f"高额税(买{buy_tax:.0f}%/卖{sell_tax:.0f}%)")
            elif sell_tax > 0 or buy_tax > 0:
                warn.append(f"交易税(买{buy_tax:.0f}%/卖{sell_tax:.0f}%)")
            if str(info.get("is_blacklisted", "0")) == "1":
                warn.append("有黑名单")
            if str(info.get("is_mintable", "0")) == "1":
                warn.append("可增发")
            if str(info.get("transfer_pausable", "0")) == "1":
                warn.append("可暂停交易")
            if str(info.get("hidden_owner", "0")) == "1":
                warn.append("隐藏庄家")
            creator_pct = pct(info.get("creator_percent")) * 100
            if creator_pct >= 50:
                danger.append(f"创建者持仓{creator_pct:.0f}%")
            elif creator_pct >= 20:
                warn.append(f"创建者持仓{creator_pct:.0f}%")
            owner_pct = pct(info.get("owner_percentage")) * 100
            if owner_pct >= 20:
                warn.append(f"项目方持仓{owner_pct:.0f}%")
            holders = int(pct(info.get("holder_count")))
            lps = info.get("lp_holders") or []
            lp_locked = any(str(x.get("is_locked", "0")) == "1" for x in lps)
            if lps and not lp_locked:
                warn.append("LP未锁定(可抽池)")
            checks.append(f"持币地址 {holders} 个")
        # 组装结论
        if danger:
            return "danger", "🔴 高危", danger + warn
        if warn:
            return "warn", "🟡 有风险", warn + checks
        return "safe", "🟢 未见明显风险", checks
    except Exception as e:
        return "unknown", "⚪ 检测失败", [str(e)[:60]]


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def fmt_money(v):
    try:
        v = float(v)
    except Exception:
        return "?"
    if v >= 1e9:
        return f"${v/1e9:.2f}B"
    if v >= 1e6:
        return f"${v/1e6:.2f}M"
    if v >= 1e3:
        return f"${v/1e3:.2f}K"
    return f"${v:.2f}"


def fmt_price(v):
    """价格格式化：小币价保留足够小数位，避免显示成 $0.00"""
    try:
        v = float(v)
    except Exception:
        return "?"
    if v <= 0:
        return "$0"
    if v >= 1000:
        return f"${v:,.2f}"
    if v >= 1:
        return "$" + f"{v:.4f}".rstrip("0").rstrip(".")
    if v >= 1e-10:
        return "$" + f"{v:.12f}".rstrip("0").rstrip(".")
    return f"${v:.12g}"


def chain_label(chain):
    c = (chain or "").lower()
    return CHAIN_LABELS.get(c, (chain or "").upper())


def age_text(created_str):
    """把建池时间换成'刚刚 / X分钟前 / X小时前'，一眼看出有多新"""
    h = hours_since(created_str)
    if h is None:
        return ""
    if h < 0:
        return "刚刚"
    mins = int(h * 60)
    if mins < 1:
        return "刚刚"
    if mins < 60:
        return f"{mins}分钟前"
    return f"{h:.1f}小时前"


# ---------------- 数据源 ----------------
def fetch_gecko_new_pools():
    """GeckoTerminal 实时新池：真正刚建池的币，最早。"""
    out = []
    chains_filter = set(c.lower() for c in CHAINS if c.strip())
    net_map = GECKO_NETWORKS
    if chains_filter:
        net_map = {k: v for k, v in GECKO_NETWORKS.items() if k in chains_filter}
    for chain, net in net_map.items():
        url = f"https://api.geckoterminal.com/api/v2/networks/{net}/new_pools?include=base_token"
        try:
            data = http_get_json(url)
            pools = data.get("data", []) if isinstance(data, dict) else []
            token_names = {}
            for inc in (data.get("included", []) if isinstance(data, dict) else []):
                if inc.get("type") == "token":
                    ia = inc.get("attributes") or {}
                    token_names[inc.get("id")] = (ia.get("name") or "", ia.get("symbol") or "")
            for p in pools:
                try:
                    attr = p.get("attributes") or {}
                    rel = p.get("relationships") or {}
                    base_id = (((rel.get("base_token") or {}).get("data") or {}).get("id")) or ""
                    addr = base_id.split("_", 1)[1] if "_" in base_id else base_id
                    if not addr:
                        continue
                    pname = attr.get("name", "")
                    symbol = pname.split("/")[0].strip() if pname else ""
                    real_name, real_symbol = token_names.get(base_id, ("", ""))
                    if real_symbol:
                        symbol = real_symbol
                    name = real_name or symbol
                    out.append({
                        "key": f"{chain}:{addr}",
                        "chain": chain, "address": addr,
                        "symbol": symbol, "name": name,
                        "created_at": parse_created(attr.get("pool_created_at", "")),
                        "liquidity": float(attr.get("reserve_in_usd") or 0),
                        "price_usd": attr.get("base_token_price_usd") or "",
                        "volume_h24": ((attr.get("volume_usd") or {}).get("h24")) or "0",
                        "price_change": ((attr.get("price_change_percentage") or {}).get("h24")) or "",
                        "fdv": attr.get("fdv_usd") or "",
                        "market_cap": attr.get("market_cap_usd") or "",
                        "buys": ((attr.get("transactions") or {}).get("h24") or {}).get("buys", ""),
                        "sells": ((attr.get("transactions") or {}).get("h24") or {}).get("sells", ""),
                        "dex": (((rel.get("dex") or {}).get("data") or {}).get("id")) or "",
                        "url": f"https://www.geckoterminal.com/{net}/pools/{attr.get('address','')}",
                        "platform": "GeckoTerminal", "source": "实时新池",
                    })
                except Exception:
                    continue
            log(f"[数据] {chain} 新池 {len(pools)} 条")
        except Exception as e:
            log(f"[数据] {chain} 拉取失败: {e}")
    return out


def fetch_dex_profiles():
    """DEXScreener 新收录 + 热度币，补币名和建池时间。"""
    out = []
    chains_filter = set(c.lower() for c in CHAINS if c.strip())
    for url, source in ((URL_PROFILES, "新收录"), (URL_BOOSTS, "热度上升")):
        try:
            batch = http_get_json(url)
            if not isinstance(batch, list):
                continue
            n = 0
            for t in batch:
                try:
                    chain = (t.get("chainId") or "").lower()
                    addr = t.get("tokenAddress") or ""
                    if not chain or not addr:
                        continue
                    if chains_filter and chain not in chains_filter:
                        continue
                    out.append({
                        "key": f"{chain}:{addr}", "chain": chain, "address": addr,
                        "description": (t.get("description") or "").strip(),
                        "links": t.get("links") or [],
                        "source": source, "created_at": "",
                        "url": f"https://dexscreener.com/{chain}/{addr}",
                        "platform": "DEXScreener",
                    })
                    n += 1
                except Exception:
                    continue
            log(f"[数据] {source} {n} 条")
        except Exception as e:
            log(f"[数据] {source} 拉取失败: {e}")
    return out


def enrich_pair_info(token):
    """查交易对补建池时间/币名/流动性，用于时间筛选和展示。"""
    url = f"https://api.dexscreener.com/latest/dex/tokens/{urllib.parse.quote(token['address'])}"
    try:
        data = http_get_json(url, timeout=15, retries=3)
        pairs = data.get("pairs") or []
        if not pairs:
            return token
        pair = max(pairs, key=lambda p: (p.get("liquidity") or {}).get("usd") or 0)
        liq = ((pair.get("liquidity") or {}).get("usd")) or 0
        if liq > 0:
            token["liquidity"] = liq
        token["symbol"] = (pair.get("baseToken") or {}).get("symbol", "") or token.get("symbol", "")
        token["name"] = (pair.get("baseToken") or {}).get("name", "") or token.get("name", "")
        pc = pair.get("pairCreatedAt", "")
        if pc:
            token["created_at"] = parse_created(pc)
        token["price_usd"] = pair.get("priceUsd", "")
        token["price_change"] = (pair.get("priceChange") or {}).get("h24", "")
        token["market_cap"] = pair.get("marketCap", "") or pair.get("fdv", "")
        h24 = ((pair.get("txns") or {}).get("h24") or {})
        token["buys"] = h24.get("buys", "")
        token["sells"] = h24.get("sells", "")
        return token
    except Exception as e:
        log(f"[详情] {token['key']} 查询失败: {e}")
        return token


# ---------------- 筛选 ----------------
def filter_by_age(tokens):
    kept, old_n, notime_n = [], 0, 0
    for t in tokens:
        c = t.get("created_at")
        h = hours_since(c) if c else None
        if h is None:
            notime_n += 1
            continue
        if h < -0.083 or h > MAX_AGE_HOURS:
            old_n += 1
            continue
        kept.append(t)
    log(f"[筛选] 最近 {MAX_AGE_HOURS}h 建池：保留 {len(kept)}，滤掉老币 {old_n} + 无时间 {notime_n}")
    return kept


def build_message(t):
    name = t.get("name") or t.get("symbol") or "未知"
    sym = t.get("symbol") or ""
    age = age_text(t.get("created_at", ""))
    sec_label = t.get("security_label", "⚪ 未检测")
    sec_level = t.get("security_level", "unknown")
    sec_emoji = {"safe": "🟢", "warn": "🟡", "danger": "🔴", "unknown": "⚪"}.get(sec_level, "⚪")
    okx = t.get("okx_info") or {}
    okx_ok = bool(okx.get("ok"))
    # 币名/代码以欧意官方返回为准，保证和你搜索框里看到的一致（之前手动核对配错过）
    if okx_ok:
        sym = okx.get("symbol") or sym
        name = okx.get("name") or name
    title = f"{sec_emoji}{'✅欧意可搜' if okx_ok else ''} {sym} · {chain_label(t.get('chain',''))}" + (f" · {age}上线" if age else "")
    lines = [
        f"### 🆕 链上新币：{name} ({sym})",
        f"> ## {sec_label} 安全体检",
    ]
    sec_detail = t.get("security_detail") or []
    if sec_detail:
        for d in sec_detail[:6]:
            lines.append(f"> - {d}")
    if sec_level == "unknown":
        lines.append("> ⚠️ 未收录检测库，**务必自己查貔貅后再买**")
    lines += [
        "",
        f"**链**：{chain_label(t.get('chain',''))}（已用欧易接口核实可搜到）",
        f"**建池时间**：{t.get('created_at') or '未知'}" + (f"（{age}）" if age else ""),
        f"**价格**：{fmt_price(okx.get('price') or t.get('price_usd')) if (okx.get('price') or t.get('price_usd')) not in (None, '', 0) else '未知'}"
        + ("（欧意实时）" if okx_ok and okx.get("price") else ""),
        f"**流动性**：{fmt_money(t.get('liquidity') or 0)}",
    ]
    if okx_ok:
        chg = ""
        if okx.get("change") not in (None, ""):
            try:
                chg = f"（{float(okx['change']):+.2f}%）"
            except Exception:
                pass
        lines += [
            "",
            "### ✅ 欧易官方数据（已核对合约，搜到的就是它）",
            f"**欧意显示名**：{okx.get('symbol') or '-'} · {okx.get('name') or '-'}",
            f"**欧意价格**：{fmt_price(okx.get('price'))}{chg}",
            f"**买入税 / 卖出税**：{okx.get('buy_tax', '?')}% / {okx.get('sell_tax', '?')}%",
            f"**欧意貔貅标记**：{'⚠️ 是，别买' if str(okx.get('honeypot')) == '1' else '否'}",
        ]
        if okx.get("tags"):
            lines.append(f"**欧意标签**：{', '.join(okx['tags'])}")
        if okx.get("risk_level"):
            lines.append(f"**欧意风险等级**：{okx['risk_level']}")
    if t.get("volume_h24") not in ("", None):
        try:
            lines.append(f"**24h 交易量**：{fmt_money(t['volume_h24'])}")
        except Exception:
            pass
    if t.get("fdv"):
        lines.append(f"**FDV**：{fmt_money(t['fdv'])}")
    if t.get("market_cap"):
        lines.append(f"**市值**：{fmt_money(t['market_cap'])}")
    if t.get("price_change") not in (None, ""):
        try:
            lines.append(f"**24h 涨跌**：{float(t['price_change']):+.2f}%")
        except Exception:
            pass
    if t.get("buys") not in (None, "") or t.get("sells") not in (None, ""):
        lines.append(f"**24h 买卖**：{t.get('buys','?')} 买 / {t.get('sells','?')} 卖")
    if t.get("description"):
        desc = t["description"].replace("\n", " ")[:180]
        lines.append(f"\n**简介**：{desc}")
    lines.append(f"\n**合约**：`{t['address']}`")
    lines.append(
        "\n---\n**📲 在欧易买入（照着做）**："
        "\n1. 复制上面那串合约地址"
        "\n2. 打开欧易 App → 行情 → 链上 → 兑换，点顶部搜索框粘贴合约地址"
        "\n3. 选对链 → 填几 U → 点兑换、钱包确认"
        "\n> 本条已用欧意官方接口核实该合约可搜到；若 App 短暂搜不到，等几秒刷新重试。"
        "\n[👉 打开欧易 DEX 兑换页](https://web3.okx.com/dex-swap)"
    )
    if t.get("url"):
        lines.append(f"\n[🛒 搜不到就点这里直买]({t['url']})")
    lines.append(
        "\n---\n**⏱ 买前 60 秒自查（躲开貔貅/归零盘）**："
        "\n1. 上面欧意貔貅标记必须是「否」，买卖税最好是 0%"
        "\n2. 欧意涨跌已跌 90% 以上的直接放弃（雷达已自动拦截这类）"
        "\n3. 先买 1–2U，立刻试着卖掉一次：卖得掉、到账正常再考虑加量"
        "\n4. 只投全亏也不心疼的钱，绝不追高、绝不一次 all in"
    )
    return title, "\n".join(lines)


def send_serverchan(title, desp, log_fn):
    """直连 Server酱（国内服务，GitHub 海外服务器可直连，不走代理）。"""
    key = (os.environ.get("SERVERCHAN_SENDKEY") or "").strip()
    if not key:
        log_fn("[推送] 未配置 SERVERCHAN_SENDKEY 环境变量")
        return False
    try:
        data = urllib.parse.urlencode({"title": title, "desp": desp}).encode("utf-8")
        req = urllib.request.Request(
            f"https://sctapi.ftqq.com/{key}.send", data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": UA})
        # 强制直连
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=20) as resp:
            result = resp.read().decode("utf-8")
        log_fn(f"[推送] Server酱返回: {result[:160]}")
        return True
    except Exception as e:
        log_fn(f"[推送] 失败: {e}")
        return False


def check_daily_limit():
    """读取当天已推送数量（Server酱免费版每天 5 条）"""
    c = load_json(CLOCK_FILE, {})
    today = datetime.now(BJ_TZ).strftime("%Y-%m-%d")
    if c.get("date") != today:
        return 0, today
    return int(c.get("sent", 0)), today


def bump_daily_limit(today, n):
    save_json(CLOCK_FILE, {"date": today, "sent": n})


# ---------------- 主流程 ----------------
def verify_okx_mode():
    """MODE=verify：用欧易官方 quote 接口实测最近推送的币能否在欧易交易。"""
    okx_chain = {
        "ethereum": "1", "eth": "1", "bsc": "56", "bnb": "56",
        "x-layer": "196", "solana": "501", "arbitrum": "42161",
        "base": "8453", "polygon": "137", "optimism": "10",
        "avalanche": "43114", "fantom": "250", "linea": "59144",
        "blast": "81457", "scroll": "534352", "sui": "784", "ton": "607",
    }
    stable = {
        "1": ("0xdAC17F958D2ee523a2206206994597C13D831ec7", 6),
        "56": ("0x55d398326f99059fF775485246999027B3197955", 18),
        "501": ("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", 6),
        "8453": ("0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", 6),
        "42161": ("0xaf88d065e77c8cC2239327C5EDb3A432268e5831", 6),
        "137": ("0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359", 6),
        "196": ("0x5a770D1e9BF2983AD47Ed5089A049C2Cd2b9C28d", 18),
    }
    seen = load_json(SEEN_FILE, [])
    tokens = seen[-8:]
    log(f"=== 欧易官方接口实测 最近 {len(tokens)} 个推送币 ===")
    results = []
    for item in tokens:
        parts = item.split(":", 1)
        chain = parts[0]
        addr = parts[1] if len(parts) > 1 else ""
        cid = okx_chain.get((chain or "").lower())
        row = {"chain": chain, "address": addr, "okx_chain_id": cid}
        try:
            d = http_get_json("https://api.dexscreener.com/latest/dex/tokens/" + addr, timeout=25)
            pairs = d.get("pairs") or []
            if pairs:
                p = max(pairs, key=lambda x: float((x.get("liquidity") or {}).get("usd") or 0))
                row["symbol"] = (p.get("baseToken") or {}).get("symbol")
                row["dex"] = p.get("dexId")
                row["price_usd"] = p.get("priceUsd")
                row["created_at"] = p.get("pairCreatedAt")
                row["change"] = p.get("priceChange")
                row["liq_usd"] = (p.get("liquidity") or {}).get("usd")
        except Exception as e:
            row["dexscreener_err"] = str(e)[:120]
        # 改用欧易网页自己在用的接口（v5 公开 quote 要 API Key，一直 401 不可用）
        info = okx_token_check({"chain": chain, "address": addr})
        row["okx_searchable"] = bool(info.get("ok"))
        row["okx_reason"] = info.get("reason") or ""
        if info.get("ok"):
            for k in ("symbol", "name", "price", "change", "buy_tax", "sell_tax",
                      "honeypot", "liquidity", "market_cap", "risk_level", "tags"):
                row["okx_" + k] = info.get(k)
            lvl, label, detail = okx_risk_label(info)
            row["okx_risk"] = label
            row["okx_risk_detail"] = detail
        results.append(row)
        log("VERIFY_ROW " + json.dumps(row, ensure_ascii=False))
    save_json("verify_result.json", results)
    log("=== VERIFY DONE ===")


def main():
    args = sys.argv[1:]
    if (os.environ.get("MODE") or "").strip() == "verify" or "--okxcheck" in args:
        verify_okx_mode()
        return
    seen = set(load_json(SEEN_FILE, []))

    # 测试模式：只发一条，验证密钥
    if "--test" in args:
        log("=== 测试推送模式 ===")
        ok = send_serverchan("新币雷达·云端测试 ✅", "如果你在微信看到这条，说明云端推送配置成功。", log)
        log("测试完成：" + ("成功" if ok else "失败，请检查 SERVERCHAN_SENDKEY"))
        return

    log("=== 新币雷达云端扫描开始 ===")
    tokens = fetch_gecko_new_pools()
    for url, src in ((URL_PROFILES, "新收录"), (URL_BOOSTS, "热度")):
        try:
            b = http_get_json(url)
            log(f"[数据] {src} {len(b) if isinstance(b,list) else 0} 条")
        except Exception as e:
            log(f"[数据] {src} 拉取失败: {e}")
    log(f"[扫描] 共获取 {len(tokens)} 个候选新池")

    # 时间筛选：只要最近 MAX_AGE_HOURS 小时内建池的
    fresh = []
    old_n = notime_n = 0
    for t in tokens:
        h = hours_since(t.get("created_at", ""))
        if h is None:
            notime_n += 1
            continue
        if h < -0.1 or h > MAX_AGE_HOURS:
            old_n += 1
            continue
        fresh.append(t)
    log(f"[筛选] 最近 {MAX_AGE_HOURS}h 建池 {len(fresh)} 个（滤掉 {old_n} 老池 / {notime_n} 无时间）")

    # 去重
    new = [t for t in fresh if t["key"] not in seen]
    log(f"[去重] 未推送过的新币 {len(new)} 个")
    if not new:
        log("[完成] 本轮无新币")
        return

    # 流动性过滤
    if MIN_LIQUIDITY > 0:
        before = len(new)
        new = [t for t in new if (t.get("liquidity") or 0) >= MIN_LIQUIDITY]
        log(f"[过滤] 流动性≥${MIN_LIQUIDITY} 剩 {len(new)} 个（滤掉 {before-len(new)} 个）")

    # 排序：欧易支持的链优先（用户要在欧易买），其次按建池时间越新越靠前
    def sort_key(t):
        okx_first = 0 if t.get("chain") in OKX_CHAINS else 1
        age = hours_since(t.get("created_at", ""))
        return (okx_first, age if age is not None else 9999)
    new.sort(key=sort_key)
    if new:
        log(f"[排序] 欧易优先+最新：{', '.join((t.get('symbol') or t.get('name') or '?') + '[' + chain_label(t.get('chain','')) + ']' for t in new[:5])}")

    # 每日额度控制
    sent_today, today = check_daily_limit()
    remain = max(0, DAILY_PUSH_LIMIT - sent_today) if DAILY_PUSH_LIMIT > 0 else 999
    quota = min(MAX_PUSH_PER_RUN, remain)
    log(f"[额度] 今日已推 {sent_today}/{DAILY_PUSH_LIMIT if DAILY_PUSH_LIMIT else '∞'}，本轮可推 {quota} 条")

    # 第一步：欧易官方接口核实（核心要求：推的一定是欧易里搜得到、能交易的币）
    okx_pass, okx_blocked = [], 0
    check_limit = max(quota * 6, 30) if (quota > 0 or "--dry" in args) else 0
    for t in new[:check_limit]:
        info = okx_token_check(t)
        if not info.get("ok"):
            okx_blocked += 1
            seen.add(t["key"])   # 欧意查不到的，不重复查
            log(f"  [拦截·欧意查不到] {t.get('symbol')} ({chain_label(t.get('chain',''))}): {info.get('reason')}")
            continue
        lvl, label, detail = okx_risk_label(info)
        t["okx_info"] = info
        t["okx_level"], t["okx_label"], t["okx_detail"] = lvl, label, detail
        if lvl == "danger":
            okx_blocked += 1
            seen.add(t["key"])
            log(f"  [拦截·欧意高危] {t.get('symbol')}: {'; '.join(detail[:2])}")
            continue
        okx_pass.append(t)
    log(f"[欧意核实] 欧意可搜到且无高危 {len(okx_pass)} 个，拦下 {okx_blocked} 个")

    if "--dry" in args:
        log("[试运行] 不推送。欧意核实通过的币：")
        for t in okx_pass[:10]:
            info = t.get("okx_info") or {}
            log(f"  {info.get('symbol') or t.get('symbol')} | {chain_label(t['chain'])} | "
                f"建池 {t.get('created_at')} | 欧意价 {fmt_price(info.get('price'))} | "
                f"涨跌 {info.get('change')}% | 税 {info.get('buy_tax')}/{info.get('sell_tax')} | "
                f"流动性 {fmt_money(t.get('liquidity'))}")
        return

    # 第二步：GoPlus 链上体检，在欧意数据之上再叠一层貔貅/控盘检查
    checked, blocked = [], 0
    for t in okx_pass:
        lvl, label, detail = check_token_security(t)
        t["security_level"], t["security_label"], t["security_detail"] = lvl, label, detail
        if lvl == "danger":
            blocked += 1
            seen.add(t["key"])   # 高危的直接标记，不再重复检测
            log(f"  [拦截·链上高危] {t.get('symbol')}: {'; '.join(detail[:2])}")
            continue
        checked.append(t)
        if len(checked) >= quota:
            break
    log(f"[体检] 链上高危拦下 {blocked} 个，可推 {len(checked)} 个")

    # 补全价格：新池接口有时不给价格，只查即将推送的几条，避免多调接口
    for t in checked:
        if t.get("price_usd") in (None, "", 0):
            enrich_pair_info(t)

    pushed = 0
    failed = []
    for t in checked:
        title, desp = build_message(t)
        if send_serverchan(title, desp, log):
            pushed += 1
            seen.add(t["key"])
        else:
            failed.append(t)   # 推送失败的留下，下一轮重试，避免漏推
    # 未进入推送的：太老的标记掉避免反复出现；其余留给下一轮继续体检
    pushed_keys = {t["key"] for t in checked}
    for t in new:
        if t["key"] in pushed_keys:
            continue
        h = hours_since(t.get("created_at", ""))
        if h is None or h > MAX_AGE_HOURS:
            seen.add(t["key"])
    log(f"[推送] 成功 {pushed} 条，失败待重试 {len(failed)} 条")

    bump_daily_limit(today, sent_today + pushed)
    # seen 只保留最近 3000 条，防止文件无限增长
    seen_list = list(seen)[-3000:]
    save_json(SEEN_FILE, seen_list)
    log(f"[完成] 本轮推送 {pushed} 条，累计记录 {len(seen_list)} 个币")


if __name__ == "__main__":
    main()
