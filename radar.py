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

# GeckoTerminal 网络（OKX 截图里的类别都覆盖）
GECKO_NETWORKS = {
    "solana": "solana",
    "ethereum": "eth",
    "bsc": "bsc",
    "base": "base",
    "arbitrum": "arbitrum",
    "polygon": "polygon_pos",
    "x-layer": "x-layer",
    "arc": "arc",
    "robinhood": "robinhood",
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


def http_get_json(url, timeout=20, retries=4):
    """GitHub 海外服务器直连，无需代理。带重试扛偶发抖动。"""
    last_err = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.build_opener().open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            last_err = e
            if i < retries - 1:
                import time
                time.sleep(1.5 * (i + 1))
    raise last_err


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
    title = f"🆕 新币 {sym} · {chain_label(t.get('chain',''))}" + (f" · {age}上线" if age else "")
    lines = [
        f"### 🆕 链上新币：{name} ({sym})",
        f"**链**：{chain_label(t.get('chain',''))}",
        f"**建池时间**：{t.get('created_at') or '未知'}" + (f"（{age}）" if age else ""),
        f"**价格**：{fmt_price(t.get('price_usd')) if t.get('price_usd') not in (None, '') else '未知'}",
        f"**流动性**：{fmt_money(t.get('liquidity') or 0)}",
    ]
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
    chain = t.get("chain", "")
    if chain in OKX_CHAINS:
        # 欧易支持这条链：给欧易搜索买入步骤，并附直买链接兜底
        lines.append(
            "\n---\n**📲 在欧易买入（照着做）**："
            "\n1. 复制上面那串合约地址"
            "\n2. 打开欧易 App → 行情 → 链上 → 兑换，点顶部搜索框粘贴合约地址"
            "\n3. 点进该币 → 选对链 → 填几 U → 点兑换、钱包确认"
            "\n[👉 打开欧易 DEX 兑换页](https://web3.okx.com/dex-swap)"
            "\n> 若刚建池还搜不到（聚合器有延迟），用下方直买链接，一样连欧易钱包。"
        )
    else:
        # 欧易还没接入这条链：明确说明，直接给 DEXScreener 直买入口
        lines.append(
            f"\n---\n> ⚠️ **这条币在「{chain_label(chain)}」链上，欧易 DEX 暂未接入，"
            "在欧易里搜不到是正常的，不是币有问题。**"
            "\n> 想第一时间买，就用下面的链上直买链接（可连欧易 Web3 钱包）："
        )
    if t.get("url"):
        lines.append(f"\n[🛒 **点这里直接买 / 查看交易对**]({t['url']})")
    lines.append(
        "\n---\n> ⚠️ **买前 60 秒自查（防貔貅 / 防归零）**："
        "\n> ① 能否卖出：把合约地址贴到查币工具，卖出被拦 = 貔貅，直接放弃"
        "\n> ② 流动性锁定：没锁 = 项目方可随时抽池跑路、价格归零"
        "\n> ③ 持币集中度：前 10 名占比太高 = 庄家控盘，随时砸盘"
        "\n> ④ 终极验证：先买几 U 马上试卖一次，卖得掉才说明不是貔貅"
        "\n> ❗只投全亏也不心疼的钱，涨得再猛也别加量"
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
def main():
    args = sys.argv[1:]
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

    if "--dry" in args:
        log("[试运行] 不推送。前 10 个新币：")
        for t in new[:10]:
            log(f"  {t.get('symbol') or t.get('name')} | {chain_label(t['chain'])} | "
                f"建池 {t.get('created_at')} | 价格 {fmt_price(t.get('price_usd')) if t.get('price_usd') else '未知'} | "
                f"流动性 {fmt_money(t.get('liquidity'))}")
        return

    # 每日额度控制
    sent_today, today = check_daily_limit()
    remain = max(0, DAILY_PUSH_LIMIT - sent_today) if DAILY_PUSH_LIMIT > 0 else 999
    quota = min(MAX_PUSH_PER_RUN, remain)
    log(f"[额度] 今日已推 {sent_today}/{DAILY_PUSH_LIMIT if DAILY_PUSH_LIMIT else '∞'}，本轮可推 {quota} 条")

    # 补全价格：新池接口有时不给价格，只查即将推送的几条，避免多调接口
    if quota > 0:
        for t in new[:quota]:
            if t.get("price_usd") in (None, "", 0):
                enrich_pair_info(t)

    pushed = 0
    failed = []
    for t in new[:quota]:
        title, desp = build_message(t)
        if send_serverchan(title, desp, log):
            pushed += 1
            seen.add(t["key"])
        else:
            failed.append(t)   # 推送失败的留下，下一轮重试，避免漏推
    # 因额度用尽而没轮到的：如果还够新就留给下一轮/明天，否则标记掉避免反复出现
    for t in new[quota:]:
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
