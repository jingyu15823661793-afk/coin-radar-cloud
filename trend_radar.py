# -*- coding: utf-8 -*-
"""
新币雷达 · 净流入趋势信号模块（只读 · 不交易）
=================================================
替代此前臆造过滤的 pump_radar。本模块只用「数据源官方回测过」的信号。

信号源（pumpdata.fun /trending.json，免费免 key）：
  GET https://pumpdata.fun/trending.json?window=6h&lane=new&limit=20
  按净流入（买减卖）排名的新币，且已内置反刷量规则：
    市值≥$20k、10+笔交易、前10秒买家<30%供应、dust<30%、
    PumpSwap池≥1%供应、无单区块抛售30%+、无千SOL秒级买空。

官方回测（49 个小时快照 × top10，backtest 字段原文）：
  new_6h 榜：1小时后仍在上市市值之上 28.8%、6h内翻倍 21%、
             24h内毕业 22.2%；随机新币基线仅 4.3% / 0.6%。
  → 相比随机新币，站住市值 6.7 倍、毕业 37 倍提升。

增强层（免费、实测全通，2026-12-21 加上）：
  - RugCheck 免费 API：https://api.rugcheck.xyz/v1/tokens/{mint}/report
    → 持有人分布 / top集中度 / 池子流动性 / mint-freeze权限 / 风险分 / 内幕网络
  - pumpdata 免费前缀：https://pumpdata.fun/free/launch/{mint}（免key 300次/天）
    → 内部人持仓占比 / curve进度 / 同名币数量 / 部署者地址
  - 交易活跃：trending 的 net_sol_1h 字段（最近1h净流入），拦掉"6h榜里已断流"的僵尸币
  - 这两层只拦"客观致命风险"（权限未撤销/死池/已断流），其余数据展示给用户自己判断，
    不拍脑袋设集中度/市值门槛（历史教训：自建过滤会误杀早期高赔率币）

设计原则（用户定调）：
  - 只信号+推送，绝不碰钱包/私钥/下单
  - 少而精：每天最多 2 条新币，同一币一天只推一次（24h冷却后才可能再推），宁可几天不出
  - 不自己臆造过滤（历史教训：自建过滤方向反了，把高赔率币筛掉）
  - 推送的币必须欧易链上搜得到：用 price.json 报价做可兑校验
  - 只推送、不跟踪下单；离场警报单独推、不占新币额度
  - 纯 Python 标准库

模式：--dry（默认，只打印）/ --live（真实推送，需 SERVERCHAN_SENDKEY）
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SEEN_FILE = os.path.join(BASE_DIR, "trend_seen.json")       # {mint: 最后推送时间戳}（24h冷却，一天只推一次）
COUNT_FILE = os.path.join(BASE_DIR, "trend_count.json")
WATCH_FILE = os.path.join(BASE_DIR, "trend_watch.json")     # {mint: {symbol, base_cap, pushed_at, exited}}
EXITED_FILE = os.path.join(BASE_DIR, "trend_exited.json")   # 已发过离场警报的 mint 列表
PUSH_LOG_FILE = os.path.join(BASE_DIR, "push_log.jsonl")    # append-only：仅在 Server酱真实推送成功后写一条
RULES_VERSION = "sell_rules_v1"

# 真实推送留痕用：当前 commit 与 run_id（GitHub Actions 注入；本地为空时写 unknown）
CODE_COMMIT = os.environ.get("GITHUB_SHA", "") or ""
RUN_ID = os.environ.get("GITHUB_RUN_ID", "") or ""

TRENDING_URL = "https://pumpdata.fun/trending.json"
PRICE_URL = "https://pumpdata.fun/price.json"
CANDLES_URL = "https://pumpdata.fun/candles"   # 二次承接/基准价：官方OHLCV（数组顺序见下，禁止搞反 high/low）
RUG_URL = "https://api.rugcheck.xyz/v1/tokens"       # 免费增强：持有人/流动性/权限/风险
FREE_LAUNCH_URL = "https://pumpdata.fun/free/launch"  # 免费增强：内部人持仓/curve/同名币
# 独立可兑数据源（2026-12-21 加）：不再用 pumpdata 自证"欧易能买"。
# DexScreener 免 key、300次/分；GeckoTerminal 免 key、10次/分。实测字段见 2026-12-21 记录。
DEXSCREENER_URL = "https://api.dexscreener.com/tokens/v1/solana"
GECKO_URL = "https://api.geckoterminal.com/api/v2/networks/solana/tokens"
UA = "Mozilla/5.0 (compatible; CoinRadarTrend/1.0)"

WINDOW = "6h"
LANE = "new"
LIMIT = 20
DAILY_LIMIT = 10          # 每天最多推 10 条新币（2026-12-22 用户要求放开额度；仍受全局30条软上限约束）
MAX_MCAP_USD = 1_000_000  # 超过 100 万市值不追（已涨太多）
MIN_AGE_MIN = 0           # new 榜本身就是新币，不再额外卡年龄
MAX_AGE_MIN = 360         # 超过 6 小时不算"新"

MIN_LIQUID_MCAP = 10_000  # 可兑校验：当前市值≥1万美元（回测验证此档欧易基本能按地址搜到并成交）
MIN_DEX_LIQUID_USD = 8_000   # 独立可兑：DexScreener 全部池合计流动性≥$8k，才认定"真能成交"
MIN_DEX_VOLUME_24H = 20_000  # 独立可兑：24h 成交额≥$2万，排除有池但无人交易的死池
MIN_GECKO_RESERVE_USD = 5_000 # 独立可兑：GeckoTerminal 储备≥$5k 交叉确认
DEX_FAIL_OPEN = True  # 双源都拉不到时放行（免费接口限流常见），但推送文案会标注"可兑未交叉确认"
RECOOL_HOURS = 24         # 同币冷却期：24h（一天）内只推一次，满 24h 后再次满足才当新信号重推

# 二次承接 / 防追高（入场过滤升级，面向 5-10U 小仓）
# 用 pumpdata candles 短周期K线确认"毕业后没有立刻破位、且买盘重新放量"。
# 数组顺序严格为 [ts_ms, open, high, low, close, vol_sol, vol_usd]——基准价=首根close，峰值=max(high,close)，禁止搞反 high/low。
ENTRY_RES = os.environ.get("ENTRY_RES", "1m")          # K线周期：1m/5m
ENTRY_BARS = int(os.environ.get("ENTRY_BARS", "6"))    # 取最近N根K线做承接确认（至少3根才有意义）
MAX_CHASE_PCT = float(os.environ.get("MAX_CHASE_PCT", "25"))  # 当前价相对基准首根close涨幅超过此值→判追高跳过，不占配额
ENTRY_FAIL_OPEN = True   # candles 拉不到/额度耗尽时放行（免key仅300次/天，429常见），文案标注"未做二次承接确认"
MIN_TREND_BARS = 3       # 有效K线少于此数则不判承接，按 fail-open 放行（数据太薄硬判会误杀）

# 增强层门槛（只拦客观致命风险，不设主观集中度/市值门槛以免误杀早期币）
REQUIRE_ACTIVE_1H = True   # 交易活跃：要求最近1h净流入>0，拦"6h榜里已断流"的僵尸币
MIN_POOL_LIQUID_USD = 5000 # 死池拦截：RugCheck 池子流动性<$5000 拦掉（极宽松，只挡没盘口的）
RUG_FAIL_OPEN = True       # RugCheck 拉不到时放行（免费API可能限流），只记录、不误杀

# 卖出纪律（只提醒、不交易；早期币冲高回落常见，纪律化止盈/保护利润为主）
# 参数取通用分批止盈/回撤框架，非任何回测的最优点，也不作胜率承诺。
TP_MILESTONES = (2, 3, 5, 10)   # 上涨里程碑：分批止盈提醒档位（本轮只推新跨过的最高一档，防刷屏）
DRAWDOWN_PCT = 0.30             # 冲高回落：从峰值回撤≥30%提醒保护利润
DRAWDOWN_MIN_MULT = 2.0         # 峰值须≥2倍才启用回落提醒（没涨过的不提醒，避免噪音）
TIME_STOP_HOURS = 24            # 时间止损：推后≥24h仍未达1.5倍，提醒热度衰减（仅提示，不当赚钱手段）
TIME_STOP_MAX_MULT = 1.5
MAX_ALERTS_PER_RUN = 3          # 单轮最多推3条卖出提醒，防刷屏+防耗尽Server酱每日额度


def log(msg):
    ts = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


# 网络容错（2026-12-21）：超时重试 + 单端点连续失败熔断 + 失败计数落盘。
# 保守原则：不返回陈旧快照价格（旧价会让用户按错误价位判断收益），失败即抛异常让上层跳过。
import time as _time
_NET_FAIL_STREAK = {}          # 单进程内按端点累计连续失败，达阈值后本轮不再重复打点
_NET_CIRCUIT_THRESHOLD = 3     # 同一端点连续失败 N 次后熔断本轮

def get(url, timeout=20):
    endpoint = url.split("?")[0]
    if _NET_FAIL_STREAK.get(endpoint, 0) >= _NET_CIRCUIT_THRESHOLD:
        raise RuntimeError(f"circuit_open:{endpoint}")
    last_err = None
    for attempt in range(3):   # 首次 + 2 次重试
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8", "ignore"))
            _NET_FAIL_STREAK[endpoint] = 0
            return data
        except Exception as e:
            last_err = e
            if attempt < 2:
                _time.sleep(0.6 * (attempt + 1))
    _NET_FAIL_STREAK[endpoint] = _NET_FAIL_STREAK.get(endpoint, 0) + 1
    try:
        from radar import bump_metric
        bump_metric("api_fail")
        bump_metric("snapshot_degraded")
    except Exception:
        pass
    log(f"[网络] 请求失败（已重试2次）：{endpoint} · {last_err}")
    raise last_err


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        log(f"[状态] 读取失败：{e}")
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception as e:
        log(f"[状态] 写入失败：{e}")


def today_str():
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")


def now_ts():
    return time.time()


def fmt_money(v):
    try:
        v = float(v or 0)
    except (TypeError, ValueError):
        return "-"
    if v >= 1_000_000:
        return f"${v/1_000_000:.2f}M"
    if v >= 1_000:
        return f"${v/1_000:.1f}K"
    return f"${v:,.0f}"


def fmt_coin(c):
    return (f"[{c.get('symbol') or '?'}] {c.get('name') or ''} | "
            f"市值 {fmt_money(c.get('market_cap_usd_now'))} | "
            f"净流入 {c.get('net_sol', 0):.1f} SOL | "
            f"买入 {c.get('buy_sol', 0):.1f} SOL / {c.get('trades', 0)} 笔 / "
            f"{c.get('buyers_in_window', 0)} 买家 | "
            f"年龄 {c.get('age_min', 0):.0f} 分钟 | "
            f"早期集中 {c.get('early_concentration_share', 0):.0%} | "
            f"dust {c.get('dust_share', 0):.0%} | "
            f"https://pump.fun/coin/{c.get('mint')}")


def fmt_enhanced(c):
    """增强层数据的紧凑展示（dry 日志 + 推送共用）。"""
    rug = c.get("_rug") or {}
    launch = c.get("_launch") or {}
    parts = []
    if rug.get("ready"):
        top = rug.get("top_holders") or []
        top1 = top[0]["pct"] if top else 0
        parts.append(f"持有人 {rug.get('total_holders')}")
        parts.append(f"top1 {top1:.1f}%/top5 {sum(h['pct'] for h in top):.1f}%")
        parts.append(f"池子流动性 {fmt_money(rug.get('liquidity_usd'))}")
        parts.append(f"RugCheck风险分 {rug.get('score')}/100")
        parts.append(f"权限 mint={rug.get('mint_auth') or '已撤'}/freeze={rug.get('freeze_auth') or '已撤'}")
        if rug.get("risks"):
            parts.append("风险:" + ";".join(f"{r.get('name')}({r.get('value')})" for r in rug["risks"][:3]))
        if rug.get("insider_nets"):
            parts.append(f"内幕网络 {rug['insider_nets']}个")
    if launch.get("ready"):
        if launch.get("insider_share") is not None:
            parts.append(f"内部人持仓 {float(launch['insider_share']):.1%}")
        if launch.get("curve_progress") is not None:
            parts.append(f"curve {float(launch['curve_progress']):.0%}")
        if launch.get("same_name_before") is not None:
            parts.append(f"同名币 {launch['same_name_before']}个")
        eb = launch.get("early_blocks") or {}
        if eb:
            b0 = eb.get("block_0") or {}
            b12 = eb.get("blocks_1_2") or {}
            parts.append(f"开局资金 部署者{b0.get('deployer_sol', 0):.2f}SOL/其他{b0.get('other_wallets', 0)}钱包"
                         f"·1-2块{b12.get('other_wallets', 0)}钱包")
        eh = launch.get("early_hold") or {}
        if eh.get("share_at_graduation") is not None:
            parts.append(f"早期买家留存 {float(eh['share_at_graduation']):.1%}({eh.get('wallets')}钱包)")
    bundle = c.get("_bundle") or {}
    if bundle.get("buyers_10s") is not None:
        parts.append(f"开局10秒 {bundle['buyers_10s']}钱包/{float(bundle.get('supply_share') or 0):.0%}")
    dep = c.get("_deployer") or {}
    if dep.get("now_launches") is not None:
        parts.append(f"部署者 {dep['now_launches']}发/{dep.get('now_graduations')}毕业")
    if c.get("_check_flag_says"):
        parts.append("标记:" + ";".join(c["_check_flag_says"][:2])[:120])
    return "增强: " + " | ".join(parts) if parts else "增强: 数据不可用（放行）"


def _desp_enhanced(c):
    """推送用的多行盘口体检 markdown。"""
    rug = c.get("_rug") or {}
    launch = c.get("_launch") or {}
    lines = []
    if rug.get("ready"):
        top = rug.get("top_holders") or []
        top1 = top[0]["pct"] if top else 0
        lines.append(f"- 持有人数：**{rug.get('total_holders')}** 个")
        lines.append(f"- 持仓集中度：top1 {top1:.1f}% / 前5 {sum(h['pct'] for h in top):.1f}%"
                     + ("  ⚠️ 偏高" if top1 > 40 else ""))
        lines.append(f"- 池子流动性：{fmt_money(rug.get('liquidity_usd'))}")
        lines.append(f"- RugCheck 风险分：**{rug.get('score')}/100**（越低越好）")
        auth = []
        if rug.get("mint_auth") not in (None, ""): auth.append("铸币权未撤")
        if rug.get("freeze_auth") not in (None, ""): auth.append("冻结权未撤")
        lines.append(f"- 权限：{'⚠️ ' + '/'.join(auth) if auth else '铸币/冻结权均已撤销 ✅'}")
        for r in (rug.get("risks") or [])[:3]:
            lines.append(f"- 风险项：{r.get('name')} {r.get('value')}")
        if rug.get("insider_nets"):
            lines.append(f"- 内幕关联网络：{rug['insider_nets']} 个地址")
    else:
        lines.append("- 链上体检数据本轮不可用（免费接口限流），已放行，请自行核验")
    if launch.get("ready"):
        if launch.get("insider_share") is not None:
            lines.append(f"- 内部人持仓占比：{float(launch['insider_share']):.1%}")
        if launch.get("same_name_before") is not None:
            lines.append(f"- 同名币历史：{launch['same_name_before']} 个（越多越像流水线）")
        # 早期资金结构：判断"真热闹 vs 部署者自己开钱包装的假热闹"
        eb = launch.get("early_blocks") or {}
        if eb:
            b0 = eb.get("block_0") or {}
            b12 = eb.get("blocks_1_2") or {}
            b310 = eb.get("blocks_3_10") or {}
            dep_sol = float(b0.get("deployer_sol") or 0)
            oth0_sol = float(b0.get("other_sol") or 0)
            lines.append(f"- 开局资金：部署者 {dep_sol:.2f} SOL / 其他 {b0.get('other_wallets', 0)} 钱包 {oth0_sol:.2f} SOL"
                         + ("  ⚠️ 开局部署者自己砸得多，警惕自买自卖" if dep_sol > oth0_sol and dep_sol > 0 else ""))
            n_wallets = (b0.get("other_wallets", 0) + b12.get("other_wallets", 0)
                         + b310.get("other_wallets", 0))
            lines.append(f"- 前10块独立钱包：约 {n_wallets} 个（越多越不像单人控盘）")
        eh = launch.get("early_hold") or {}
        if eh.get("share_at_graduation") is not None:
            share = float(eh["share_at_graduation"])
            lines.append(f"- 早期买家留存：{eh.get('wallets')} 个早期钱包，毕业时仍持有 {share:.1%}"
                         + ("  ✅ 留得多=有信心" if share >= 0.25 else "  ⚠️ 留得少=早期买家已砸盘"))
    # 第一项：官方 check 现成数据（bundle / 部署者 / 风险标记）
    bundle = c.get("_bundle") or {}
    if bundle.get("buyers_10s") is not None:
        share = bundle.get("supply_share")
        share_s = f"{float(share):.1%}" if share is not None else "?"
        lines.append(f"- 开局10秒：{bundle['buyers_10s']} 个钱包买入，占供应 {share_s}")
        if bundle.get("top_buyer_share") is not None:
            lines.append(f"- 开局最大买家占比：{float(bundle['top_buyer_share']):.1%}")
    dep = c.get("_deployer") or {}
    if dep.get("now_launches") is not None:
        lines.append(f"- 部署者历史：累计发币 {dep['now_launches']} 个 / 毕业 {dep.get('now_graduations')} 个"
                     + (f"（近1天 {dep['launches_last_day']} 个）" if dep.get("launches_last_day") else ""))
    ck_ins = c.get("_ck_insider")
    if ck_ins is not None:
        lines.append(f"- 官方内部人持仓：{float(ck_ins):.1%}")
    sold = c.get("_sold_together") or {}
    if sold.get("wallets"):
        lines.append(f"- 同步卖出：{sold['wallets']} 个钱包曾一起卖出 {float(sold.get('supply_share') or 0):.1%} 供应")
    for say in (c.get("_check_flag_says") or [])[:3]:
        lines.append(f"- ⚠️ 官方标记：{say}")

    # 独立可兑交叉校验（2026-12-21 加）：链上真金白银的池子，比 pumpdata 单源自证更硬
    tr = c.get("_tradability") or {}
    dex, gecko = tr.get("dex"), tr.get("gecko")
    if dex:
        lines.append(f"- 链上可兑(DexScreener)：**{dex['pools']} 个池** / 合计流动性 **{fmt_money(dex['liq_usd'])}**"
                     f" / 24h成交额 {fmt_money(dex['vol24_usd'])}")
    if gecko:
        lines.append(f"- 交叉确认(GeckoTerminal)：储备 {fmt_money(gecko['reserve_usd'])}"
                     + (" / 已毕业迁入池 ✅" if gecko.get("graduated") else " / 曲线中未毕业"))
    if tr.get("unverified"):
        lines.append("- ⚠️ 两个独立可兑源本轮都没数据，无法交叉确认能否成交，请务必在欧易 App 自己搜合约地址核验")

    # 同类历史币真实赔率：把"能赚钱的概率"用官方历史统计讲清楚，替代误导性的泛化回测百分比
    mt = c.get("_matches") or {}
    if mt.get("n"):
        dead = mt.get("dead_pct")
        dead_s = f" / 次日无成交视同归零 {dead}%" if dead is not None else ""
        lines.append(f"- 📊 同类历史币 {mt['n']} 个（{mt.get('at_age_h', '?')}h 状态相似）："
                     f"次日峰值中位 {mt.get('peak_p50', '?')}x / 前25% {mt.get('peak_p75', '?')}x"
                     f" / 前10% {mt.get('peak_p90', '?')}x{dead_s}")
        lines.append(f"- 📊 同类币次日收盘中位 {mt.get('close_p50', '?')}x，毕业比例 {mt.get('graduated_share', '?')}"
                     "（历史相似币的统计分布，不是对本币的预测）")
    return "\n".join(lines)


def batch_quotes(mints):
    """批量查当前报价。返回 {mint: market_cap_usd or None}。死币/无报价=None。"""
    out = {m: None for m in mints}
    for i in range(0, len(mints), 50):
        chunk = mints[i:i+50]
        try:
            p = get(PRICE_URL + "?" + urllib.parse.urlencode({"mints": ",".join(chunk)}))
            for x in (p.get("prices") or []):
                m = x.get("mint")
                if m in out:
                    mc = x.get("market_cap_usd")
                    out[m] = float(mc) if mc is not None else None
        except Exception as e:
            log(f"[可兑] 报价批量查询失败：{type(e).__name__} {e}")
        time.sleep(1)
    return out


def check_dex_liquidity(mint):
    """独立可兑源 DexScreener：返回该 mint 全部池的合计流动性/24h量/池数/最高FDV。
    失败或查不到返回 None。失败不硬拦（免费接口限流常见），由调用方按 DEX_FAIL_OPEN 决定。"""
    try:
        arr = get(f"{DEXSCREENER_URL}/{mint}", timeout=20)
        if not isinstance(arr, list) or not arr:
            return None
        liq = 0.0
        vol24 = 0.0
        fdv = 0.0
        pools = 0
        for p in arr:
            if (p.get("baseToken") or {}).get("address") != mint:
                continue
            pools += 1
            liq += float((p.get("liquidity") or {}).get("usd") or 0)
            vol24 += float((p.get("volume") or {}).get("h24") or 0)
            fdv = max(fdv, float(p.get("fdv") or 0))
        if pools == 0:
            return None
        return {"liq_usd": liq, "vol24_usd": vol24, "fdv_usd": fdv, "pools": pools}
    except Exception as e:
        log(f"[可兑DEX] DexScreener 拉取失败（{type(e).__name__}）：{mint[:8]}")
        return None


def check_gecko_reserve(mint):
    """独立可兑源 GeckoTerminal：返回储备/24h量/毕业状态。失败返回 None。"""
    try:
        d = get(f"{GECKO_URL}/{mint}", timeout=20)
        if not isinstance(d, dict):
            return None
        a = (d.get("data") or {}).get("attributes") or {}
        if not a:
            return None
        lp = a.get("launchpad_details") or {}
        return {
            "reserve_usd": float(a.get("total_reserve_in_usd") or 0),
            "vol24_usd": float((a.get("volume") or {}).get("h24") or 0),
            "graduated": bool(lp.get("completed")),
            "graduated_at": lp.get("completed_at"),
        }
    except Exception as e:
        log(f"[可兑DEX] GeckoTerminal 拉取失败（{type(e).__name__}）：{mint[:8]}")
        return None


def tradability_check(c):
    """独立可兑交叉校验：DexScreener + GeckoTerminal 双源。
    返回 (是否拦, 原因, 挂到币上的展示dict)。
    任一源明确给出"有池但流动性/成交量不达标"→ 拦；双源都拿不到 → 按 DEX_FAIL_OPEN 决定。"""
    mint = c["mint"]
    dex = check_dex_liquidity(mint)
    gecko = check_gecko_reserve(mint)
    info = {"dex": dex, "gecko": gecko}

    if dex is not None:
        if dex["liq_usd"] > 0 and dex["liq_usd"] < MIN_DEX_LIQUID_USD:
            return True, f"链上池合计流动性仅 {fmt_money(dex['liq_usd'])}（<{fmt_money(MIN_DEX_LIQUID_USD)}，买了卖不掉）", info
        if 0 < dex["vol24_usd"] < MIN_DEX_VOLUME_24H:
            return True, f"24h成交额仅 {fmt_money(dex['vol24_usd'])}（<{fmt_money(MIN_DEX_VOLUME_24H)}，死池）", info
    if gecko is not None:
        if 0 < gecko["reserve_usd"] < MIN_GECKO_RESERVE_USD:
            return True, f"GeckoTerminal 储备仅 {fmt_money(gecko['reserve_usd'])}（交叉验证流动性不足）", info

    if dex is None and gecko is None:
        if not DEX_FAIL_OPEN:
            return True, "两个独立可兑源都拉不到（限流或未被索引），宁缺毋滥", info
        info["unverified"] = True
    return False, "", info


def fetch_candles(mint, res=None, limit=None):
    """拉 pumpdata 官方OHLCV。返回 [{ts,open,high,low,close,vol_sol,vol_usd}, ...]（已按时间升序、按ts_ms去重）。
    数组顺序严格 [ts_ms, open, high, low, close, vol_sol, vol_usd]。失败/异常返回 []。"""
    res = res or ENTRY_RES
    limit = limit or ENTRY_BARS
    try:
        now = int(time.time())
        frm = now - max(limit, ENTRY_BARS) * 60 * (5 if res == "5m" else 1) - 120
        u = f"{CANDLES_URL}/{mint}.json?res={res}&from={frm}&to={now}&limit={max(limit, ENTRY_BARS)}"
        d = get(u, timeout=20)
        raw = (d or {}).get("candles") or []
        out = []
        seen_ts = set()
        for x in raw:
            if not isinstance(x, list) or len(x) < 7:
                continue
            try:
                ts, o, h, l, c, vs, vu = x[0], x[1], x[2], x[3], x[4], x[5], x[6]
                if c is None or float(c) <= 0 or ts in seen_ts:
                    continue
                seen_ts.add(ts)
                out.append({"ts": ts, "open": o, "high": h, "low": l,
                            "close": float(c), "vol_sol": float(vs or 0), "vol_usd": float(vu or 0)})
            except (TypeError, ValueError):
                continue
        out.sort(key=lambda z: z["ts"])
        return out
    except Exception as e:
        log(f"[承接] candles 拉取失败（{type(e).__name__}）：{mint[:8]}")
        return []


def second_entry_check(c):
    """二次承接/防追高硬条件。返回 (是否拦, 原因, snapshot)。
    snapshot 含 base_price(首根close)、last_price、peak_mult、chase_pct、bars 等，供文案与 push_log 使用。"""
    mint = c["mint"]
    bars = fetch_candles(mint)
    snap = {"res": ENTRY_RES, "bars": len(bars), "confirmed": False, "base_source": "pumpdata_candles_first_close"}
    if len(bars) < MIN_TREND_BARS:
        # 数据太薄（很多币毕业后K线稀疏），不硬判，按 fail-open 放行
        msg = f"二次承接：仅 {len(bars)} 根K线（<{MIN_TREND_BARS}），数据太薄放行"
        log(f"[承接] {c.get('symbol')} {msg}")
        if not ENTRY_FAIL_OPEN:
            return True, msg, snap
        snap["skip_reason"] = "thin_bars"
        return False, "", snap

    base = bars[0]["close"]               # 基准价=首根close（严格不用high/low）
    last = bars[-1]["close"]
    peak = max(max(b["high"] or b["close"], b["close"]) for b in bars)  # 峰值=max(high,close)
    chase_pct = (last / base - 1) * 100 if base > 0 else 0.0
    snap.update({"base_price": base, "last_price": last,
                 "peak_mult": round(peak / base, 3) if base > 0 else None,
                 "chase_pct": round(chase_pct, 2)})

    # 硬条件 b：防追高——当前价相对基准偏离超上限则跳过，且不占配额（在配额判断前拦）
    if chase_pct > MAX_CHASE_PCT:
        msg = f"防追高：现价较基准已 +{chase_pct:.1f}%（>{MAX_CHASE_PCT}%），跳过不占配额"
        log(f"[承接] 拦 {c.get('symbol')}：{msg}")
        return True, msg, snap

    # 硬条件 a：二次承接——最近至少2根K线未跌破关键低点（窗口内最低low），且买盘重新放量
    window_low = min((b["low"] if b["low"] is not None else b["close"]) for b in bars[:-2] or bars)
    last2 = bars[-2:]
    held = all(b["close"] >= window_low for b in last2)          # 最近2根收盘未跌破关键低点
    prev_vols = [b["vol_usd"] for b in bars[:-2] or bars]
    prev_avg = sum(prev_vols) / len(prev_vols) if prev_vols else 0
    recent_vol = max(b["vol_usd"] for b in last2)
    vol_re = recent_vol >= prev_avg if prev_avg > 0 else True     # 买盘/成交重新放量（以USD成交量代理）
    snap.update({"window_low": window_low, "held_above_low": held,
                 "prev_avg_vol_usd": round(prev_avg, 2), "recent_max_vol_usd": round(recent_vol, 2),
                 "vol_rebound": vol_re})

    if not held:
        msg = "二次承接：最近2根K线跌破关键低点（破位未承接），跳过"
        log(f"[承接] 拦 {c.get('symbol')}：{msg}")
        return True, msg, snap
    if not vol_re:
        msg = "二次承接：最近成交未放量（承接不足），跳过"
        log(f"[承接] 拦 {c.get('symbol')}：{msg}")
        return True, msg, snap

    snap["confirmed"] = True
    log(f"[承接] {c.get('symbol')} 通过：基准 {base:.3g}→现价 {last:.3g}（+{chase_pct:.1f}%）、"
        f"守住低点、成交重新放量")
    return False, "", snap


def append_push_log(rec):
    """仅在 Server酱真实推送成功后 append 一行 JSON。去重：冷却期内同 mint 不写第二条。"""
    try:
        existing = []
        if os.path.exists(PUSH_LOG_FILE):
            with open(PUSH_LOG_FILE, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        existing.append(json.loads(line))
                    except Exception:
                        continue
        # 去重检查：同一 mint 在冷却期内已有成功推送记录 → 不再写
        cutoff = rec["ts_epoch"] - RECOOL_HOURS * 3600
        if any(x.get("mint") == rec["mint"] and x.get("ts_epoch", 0) > cutoff for x in existing):
            log(f"[留痕] {rec['mint'][:8]} 冷却期内已有推送记录，跳过重复写入")
            return False
        with open(PUSH_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return True
    except Exception as e:
        log(f"[留痕] 写 push_log 失败（{type(e).__name__}）：{e}")
        return False


def fetch_rugcheck(mint):
    """免费增强：拉 RugCheck 报告。返回精简 dict 或 None（失败/限流）。"""
    try:
        d = get(f"{RUG_URL}/{mint}/report", timeout=15)
        risks = [{"name": r.get("name"), "level": r.get("level"),
                  "value": r.get("value", "")} for r in (d.get("risks") or [])]
        holders = []
        for h in (d.get("topHolders") or [])[:5]:
            holders.append({
                "pct": round(float(h.get("pct") or 0), 2),
                "owner": h.get("owner"), "insider": bool(h.get("insider")),
            })
        return {
            "score": d.get("score_normalised"),
            "total_holders": d.get("totalHolders"),
            "top_holders": holders,
            "liquidity_usd": d.get("totalMarketLiquidity") or 0,
            "mint_auth": d.get("mintAuthority"),
            "freeze_auth": d.get("freezeAuthority"),
            "creator_balance": d.get("creatorBalance"),
            "insider_nets": d.get("graphInsidersDetected") or 0,
            "risks": risks,
            "ready": True,
        }
    except Exception as e:
        log(f"[增强] RugCheck 拉取失败（{type(e).__name__}）：{mint[:8]}")
        return None


def fetch_free_launch(mint):
    """免费增强：pumpdata /free/launch（免key 300次/天）。内部人持仓/curve/同名币。"""
    try:
        d = get(f"{FREE_LAUNCH_URL}/{mint}", timeout=15)
        return {
            "insider_share": d.get("insider_supply_share"),
            "curve_progress": d.get("curve_progress"),
            "same_name_before": d.get("same_name_before"),
            "early_hold": d.get("early_buyers_hold"),
            "early_blocks": d.get("early_blocks"),
            "deployer": (d.get("deployer") or {}).get("address"),
            "ready": True,
        }
    except Exception as e:
        log(f"[增强] free/launch 拉取失败（{type(e).__name__}）：{mint[:8]}")
        return None


def hard_risk_check(rug):
    """客观致命风险拦截。返回 (是否拦, 原因)。只拦不误杀早期币的硬指标。"""
    if rug is None:
        return False, ""  # 拉不到 → 放行（RUG_FAIL_OPEN）
    if not rug.get("ready"):
        return False, ""
    # 权限未撤销：项目方能增发/冻结 → 致命
    if rug.get("mint_auth") not in (None, ""):
        return True, "铸币权限未撤销（可增发）"
    if rug.get("freeze_auth") not in (None, ""):
        return True, "冻结权限未撤销（可冻结持仓）"
    # 死池：流动性极低 → 买了卖不掉
    liq = float(rug.get("liquidity_usd") or 0)
    if liq > 0 and liq < MIN_POOL_LIQUID_USD:  # liq=0 视为数据缺失，不拦
        return True, f"池子流动性过低（{fmt_money(liq)}）"
    return False, ""


def load_seen():
    """兼容两种格式：旧 list（永久去重）→ 视为很久以前推过；新 dict {mint: ts}。"""
    raw = load_json(SEEN_FILE, [])
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, list):
        return {m: 0 for m in raw if isinstance(m, str)}  # ts=0 → 已过冷却期
    return {}


def is_cooling(seen, mint, now):
    ts = seen.get(mint)
    if ts is None:
        return False
    try:
        return (now - float(ts)) < RECOOL_HOURS * 3600
    except (TypeError, ValueError):
        return False


def check_exit_alerts(dry):
    """第3项：已推过的币，若从有报价变成没报价 → 发离场警报（单独推、不占新币额度）。"""
    watch = load_json(WATCH_FILE, {})
    exited = set(load_json(EXITED_FILE, []))
    if not watch:
        return
    active = [m for m in watch if not watch[m].get("exited") and m not in exited]
    if not active:
        return
    quotes = batch_quotes(active)
    log(f"[离场] 检查 {len(active)} 个已推币的报价")
    from radar import send_serverchan
    for m in active:
        mc = quotes.get(m)
        if mc is not None and mc >= MIN_LIQUID_MCAP:
            continue  # 还有报价，正常
        # 没报价了 → 离场警报
        info = watch[m] or {}
        base = info.get("base_cap") or 0
        sym = info.get("symbol") or "?"
        title = f"⚠️ 离场提醒 · {sym}"
        desp = (
            f"### 离场警报\n"
            f"- 你之前收到的币 **{sym}** 现在查不到报价了（或流动性已枯竭）。\n"
            f"- 合约地址：`{m}`\n"
            f"- 推送时基准市值：**{fmt_money(base)}**\n"
            f"- 查不到报价通常意味着：欧易链上已很难搜到 / 卖不掉（流动性撤了）。\n"
            f"- 请尽快去 App 核验；如果已无法成交，把它当作已出局，别再补仓。\n\n"
            f"- 这是客观状态提醒，不是价格预测。\n"
            f"👉 [点此打开欧易App·DEX兑换]({__import__('radar').okx_app_link(m)})\n"
            f"[核验页](https://pumpdata.fun/check/{m})"
        )
        if dry:
            log(f"  ⚠️ 离场（dry）：{sym} base={fmt_money(base)} 现无报价")
            continue
        ok, why = send_serverchan(title, desp, log)
        if ok:
            exited.add(m)
            watch[m]["exited"] = True
            log(f"  ⚠️ 离场已推：{sym}")
        else:
            log(f"  ⚠️ 离场推送失败：{why}")
    save_json(WATCH_FILE, watch)
    save_json(EXITED_FILE, sorted(exited)[-2000:])


def _alert_once(mint, info, stage, title, desp, sent, log, dry):
    """某阶段卖出提醒只发一次：已提醒过则跳过。返回本轮是否成功推送。"""
    alerted = info.get("alerted") or []
    if stage in alerted:
        return False
    if dry:
        log(f"  [卖出dry] {info.get('symbol') or mint[:6]} · {stage}")
        return False
    from radar import send_serverchan
    ok, why = send_serverchan(title, desp, log)
    if ok:
        alerted.append(stage)
        info["alerted"] = alerted
        log(f"  [卖出] 已推 {info.get('symbol') or mint[:6]} · {stage}")
    else:
        log(f"  [卖出] 推送失败（{stage}）：{why}")
    return ok


def check_take_profit_alerts(dry):
    """卖出纪律提醒：上涨里程碑分批止盈 / 冲高回落 / 时间止损。
    单独推、不占新币额度；每阶段只提醒一次（状态写在 trend_watch.json 的 alerted/peak_cap）。"""
    watch = load_json(WATCH_FILE, {})
    exited = set(load_json(EXITED_FILE, []))
    if not watch:
        return
    active = [m for m in watch if not watch[m].get("exited") and m not in exited]
    if not active:
        return
    quotes = batch_quotes(active)
    log(f"[卖出] 检查 {len(active)} 个已推币的止盈/止损条件")
    now = now_ts()
    sent = 0
    changed = False

    for m in active:
        if sent >= MAX_ALERTS_PER_RUN:
            log(f"[卖出] 本轮已达上限 {MAX_ALERTS_PER_RUN} 条，其余下一轮再查")
            break
        info = watch[m] or {}
        base = float(info.get("base_cap") or 0)
        if base <= 0:
            continue
        mc = quotes.get(m)
        sym = info.get("symbol") or "?"
        unit = (
            f"### 合约地址（复制去欧易 App 链上兑换搜索）\n`{m}`\n\n"
            f"- 推送基准市值：{fmt_money(base)}｜当前市值：{fmt_money(mc) if mc is not None else '查不到'}\n"
        )
        tail = "\n- 这是客观价格提醒，不是投资建议；币圈波动极大，盈亏自负。\n\n👉 [点此打开欧易App·DEX兑换](" + __import__('radar').okx_app_link(m) + ")\n[核验页](https://pumpdata.fun/check/" + m + ")"
        pushed_at = float(info.get("pushed_at") or now)

        # 更新历史峰值（有报价且更高才更新）
        peak = float(info.get("peak_cap") or base)
        if mc is not None and mc > peak:
            info["peak_cap"] = mc
            peak = mc
            changed = True

        # 1) 上涨里程碑：只推"当前跨过的最高且未提醒过"的一档
        if mc is not None:
            mult = mc / base
            hit = [x for x in TP_MILESTONES if mult >= x and f"tp{x}x" not in (info.get("alerted") or [])]
            if hit:
                x = max(hit)
                title = f"📈 止盈提醒 · {sym} 到 {x} 倍"
                desp = (
                    f"### 📈 上涨里程碑：{sym} 已到 {x} 倍\n"
                    f"- 你之前收到的 **{sym}** 现在市值 **{fmt_money(mc)}**，是推送基准 "
                    f"**{fmt_money(base)}** 的 **{mult:.1f} 倍**。\n\n"
                    + unit
                    + f"- 分批止盈思路：到 {x} 倍可考虑先出一部分锁定利润，剩余仓位继续看。\n"
                    f"- 全球实盘统计：meme 币持仓超过几小时多为负收益，赚的策略都靠**及时止盈**。\n"
                    + tail
                )
                ok = _alert_once(m, info, f"tp{x}x", title, desp, sent, log, dry)
                if ok:
                    sent += 1
                    changed = True

        # 2) 冲高回落：峰值曾≥2倍，当前从峰值回撤≥30%，且未提醒过
        if mc is not None and peak >= base * DRAWDOWN_MIN_MULT:
            drawdown = (peak - mc) / peak
            if drawdown >= DRAWDOWN_PCT and "drawdown" not in (info.get("alerted") or []):
                title = f"⚠️ 冲高回落 · {sym}"
                desp = (
                    f"### ⚠️ 冲高回落提醒：{sym}\n"
                    f"- **{sym}** 曾冲到 **{fmt_money(peak)}**（{peak/base:.1f} 倍），"
                    f"现在回落到 **{fmt_money(mc)}**，从最高点回撤 **{drawdown:.0%}**。\n\n"
                    + unit
                    + f"- 冲高回落通常是资金撤离信号，可考虑保护已有利润（减仓/离场），别坐过山车。\n"
                    + tail
                )
                ok = _alert_once(m, info, "drawdown", title, desp, sent, log, dry)
                if ok:
                    sent += 1
                    changed = True

        # 3) 时间止损：推后≥24h仍未达1.5倍，且未提醒过
        age_h = (now - pushed_at) / 3600
        if (mc is not None and age_h >= TIME_STOP_HOURS
                and mc < base * TIME_STOP_MAX_MULT and "timeout" not in (info.get("alerted") or [])):
            title = f"⏳ 时间止损 · {sym}"
            desp = (
                f"### ⏳ 热度衰减提醒：{sym}\n"
                f"- **{sym}** 推送已 **{age_h:.0f} 小时**，现在市值 **{fmt_money(mc)}**，"
                f"仅为基准的 **{mc/base:.2f} 倍**（未达 {TIME_STOP_MAX_MULT} 倍）。\n\n"
                + unit
                + f"- meme 币热度衰减极快，长时间不涨通常意味着资金已撤。可考虑换仓到新信号，别耗在冷币上。\n"
                + tail
            )
            ok = _alert_once(m, info, "timeout", title, desp, sent, log, dry)
            if ok:
                sent += 1
                changed = True

    if changed and not dry:
        save_json(WATCH_FILE, watch)
    log(f"[卖出] 本轮提醒 {sent} 条")


def main():
    args = sys.argv[1:]
    live = "--live" in args
    mode = "live" if live else "dry"
    log(f"=== 净流入趋势信号启动（{mode}）===")

    # 卖出时机由用户自己判断（2026-12-21 用户明确"你不管我怎么卖"）——停掉自动卖出提醒。
    # 函数体保留备查；需要恢复时取消下面两行注释即可。
    # check_exit_alerts(dry=not live)
    # check_take_profit_alerts(dry=not live)

    params = {"window": WINDOW, "lane": LANE, "limit": LIMIT}
    url = TRENDING_URL + "?" + urllib.parse.urlencode(params)
    try:
        d = get(url)
    except Exception as e:
        log(f"[错误] 拉取失败：{type(e).__name__} {e}")
        return

    backtest = d.get("backtest") or {}
    log(f"[信号] 官方回测：{json.dumps(backtest.get('new_6h', {}), ensure_ascii=False)}")

    coins = d.get("new") or []
    log(f"[数据] new 榜 {len(coins)} 个候选")
    if not coins:
        log("  （本轮 new 榜为空，正常——宁缺毋滥）")

    seen = load_seen()
    cnt = load_json(COUNT_FILE, {})
    watch = load_json(WATCH_FILE, {})
    today = today_str()
    now = now_ts()
    sent_today = int(cnt.get(today, 0)) if cnt.get("date") == today else 0
    quota = max(0, DAILY_LIMIT - sent_today)
    log(f"[额度] 今日已推 {sent_today}/{DAILY_LIMIT}，本轮可推 {quota}")

    passed = []
    for c in coins:
        mint = c.get("mint")
        if not mint:
            continue
        # 第4项：冷却期内不推；过了冷却期即使推过也可再推（当新信号，更新基准）
        if is_cooling(seen, mint, now):
            continue
        mcap = float(c.get("market_cap_usd_now") or 0)
        age = float(c.get("age_min") or 0)
        if mcap <= 0 or mcap > MAX_MCAP_USD:
            continue
        if age > MAX_AGE_MIN:
            continue
        # 交易活跃：最近1h净流入>0，拦掉"6h榜里早期冲过、后面已断流"的僵尸币
        if REQUIRE_ACTIVE_1H:
            net1h = c.get("net_sol_1h")
            if net1h is not None and float(net1h) <= 0:
                log(f"[活跃] 拦 {c.get('symbol')}：最近1h净流入={net1h}（已断流，6h数据是旧账）")
                continue
        passed.append(c)

    log(f"[初筛] 通过 {len(passed)} / {len(coins)}（市值≤{fmt_money(MAX_MCAP_USD)}、年龄≤{MAX_AGE_MIN}分钟、非冷却期、1h内有净流入）")

    # 二次确认：官方 check 的 rules_say，skip 的直接拦掉
    confirmed = []
    for c in passed:
        mint = c["mint"]
        try:
            ck = get(f"https://pumpdata.fun/check/{mint}.json", timeout=15)
        except Exception as e:
            log(f"[确认] {c.get('symbol')} check 拉取失败（{type(e).__name__}），宁缺毋滥跳过")
            continue
        rules = str(ck.get("rules_say") or "")
        flags = [f.get("flag") for f in (ck.get("flags") or [])]
        flag_says = [str(f.get("says") or "") for f in (ck.get("flags") or []) if f.get("says")]
        if "skip" in rules.lower():
            log(f"[确认] 拦 {c.get('symbol')}：官方 check 判 skip（{flags}）")
            continue
        c["_check_rules"] = rules
        c["_check_flags"] = flags
        c["_check_flag_says"] = flag_says
        # 第一项：把 check 里现成的 launch 数据挂上（无额外请求）
        launch_ck = ck.get("launch") or {}
        bundle = launch_ck.get("bundle_at_creation") or {}
        dep = launch_ck.get("deployer") or {}
        c["_bundle"] = {
            "buyers_10s": bundle.get("buyers_first_10s"),
            "supply_share": bundle.get("supply_share"),
            "top_buyer_share": bundle.get("top_buyer_share"),
        }
        c["_deployer"] = {
            "launches": dep.get("launches"),
            "graduations": dep.get("graduations"),
            "now_launches": (dep.get("now") or {}).get("launches"),
            "now_graduations": (dep.get("now") or {}).get("graduations"),
            "launches_last_day": dep.get("launches_last_day"),
        }
        c["_ck_insider"] = launch_ck.get("insider_supply_share")
        sold = launch_ck.get("sold_together") or {}
        c["_sold_together"] = {
            "wallets": sold.get("wallets"), "supply_share": sold.get("supply_share"),
        }
        # 同类历史币真实赔率（pumpdata 官方 matches，非本币预测、非臆造）
        matches = launch_ck.get("matches") or {}
        peak = matches.get("peak_day1") or {}
        close = matches.get("close_day1") or {}
        c["_matches"] = {
            "n": matches.get("n"),
            "graduated_share": matches.get("graduated_share"),
            "peak_p50": peak.get("p50"), "peak_p75": peak.get("p75"), "peak_p90": peak.get("p90"),
            "close_p50": close.get("p50"), "dead_pct": peak.get("dead"),
            "at_age_h": round(float(matches.get("at_age_s") or 0) / 3600, 1),
        }
        confirmed.append(c)
    passed = confirmed
    log(f"[过滤] 二次确认后通过 {len(passed)} 个（官方 check 未判 skip）")

    # 第1项：可兑校验——推送前查报价，确认欧易链上能搜到（有报价+市值≥门槛）
    mints = [c["mint"] for c in passed]
    quotes = batch_quotes(mints) if mints else {}
    tradable = []
    for c in passed:
        mc = quotes.get(c["mint"])
        if mc is None or mc < MIN_LIQUID_MCAP:
            log(f"[可兑] 拦 {c.get('symbol')}：当前无报价或市值<{fmt_money(MIN_LIQUID_MCAP)}（欧易可能搜不到/买不了）")
            continue
        c["_quote_mcap"] = mc
        tradable.append(c)
    passed = tradable
    log(f"[可兑] pumpdata报价校验后通过 {len(passed)} 个（有报价且市值≥{fmt_money(MIN_LIQUID_MCAP)}）")

    # 独立可兑交叉校验（2026-12-21 加）：不再只靠 pumpdata 自证，改查链上真实池/流动性/成交量
    cross_checked = []
    for c in passed:
        block, why, info = tradability_check(c)
        c["_tradability"] = info
        if block:
            log(f"[可兑DEX] 拦 {c.get('symbol')}：{why}")
            continue
        if info.get("unverified"):
            # 主线收紧：双源均未覆盖 → 跳过（至少一源确认才推；早期/放量线仍 fail-open）
            log(f"[可兑DEX] 拦 {c.get('symbol')}：双源均未覆盖（主线要求至少一源确认）")
            continue
        d = info.get("dex") or {}
        log(f"[可兑DEX] {c.get('symbol')}：池 {d.get('pools')} 个 / 流动性 {fmt_money(d.get('liq_usd'))} / 24h量 {fmt_money(d.get('vol24_usd'))}")
        cross_checked.append(c)
    passed = cross_checked
    log(f"[可兑DEX] 独立交叉校验后通过 {len(passed)} 个")

    # 增强层：RugCheck（持有人/流动性/权限/风险）+ free/launch（内部人/curve/同名币）
    # 只拦客观致命风险，其余数据挂到币上供推送展示，让用户自己判断
    enhanced = []
    for c in passed:
        mint = c["mint"]
        rug = fetch_rugcheck(mint)
        block, why = hard_risk_check(rug)
        if block:
            log(f"[增强] 拦 {c.get('symbol')}：{why}")
            continue
        launch = fetch_free_launch(mint)
        c["_rug"] = rug
        c["_launch"] = launch
        enhanced.append(c)
        time.sleep(0.5)  # 免费API温柔点，别触发限流
    passed = enhanced
    log(f"[增强] 风险核验后通过 {len(passed)} 个（权限正常、非死池）")

    # 二次承接 / 防追高：在配额切片之前做，被拦下的币不占每日2条配额。
    # candles 免key 300次/天，设调用上限：最多检查 quota*3+1 个候选，避免打爆额度。
    entry_checked = []
    entry_calls = 0
    entry_cap = min(quota * 3 + 1, 10) if quota > 0 else 0   # 单轮承接检查≤10次，免key candles 300次/天不被打爆
    for c in passed:
        if len(entry_checked) >= quota or entry_calls >= entry_cap:
            break
        if is_cooling(seen, c["mint"], now):
            continue
        block, why, snap = second_entry_check(c)
        entry_calls += 1
        c["_entry"] = snap
        if block:
            continue   # 防追高/破位/承接不足：跳过且不占配额
        entry_checked.append(c)
    passed = entry_checked
    log(f"[承接] 二次承接后通过 {len(passed)} 个（查了 {entry_calls} 个，上限 {entry_cap}；"
        f"防追高阈值 +{MAX_CHASE_PCT}%）")

    if mode == "dry":
        for c in passed[:10]:
            e = c.get("_entry") or {}
            base_p = e.get("base_price")
            log("  ✅ " + fmt_coin(c) + f" | 推送基准市值 {fmt_money(c.get('_quote_mcap'))}"
                + (f" | 承接基准价 {base_p:.3g} USDC（+{e.get('chase_pct')}%）" if base_p else " | 未做二次承接确认"))
            log("     " + fmt_enhanced(c))
        if not passed:
            log("  （本轮无新信号，正常——宁缺毋滥）")
        return

    # live：推送（增强：主备通道 + 全局日上限 + B级标签）
    from radar import push_notify, within_global_cap, audit_fields_for
    if not within_global_cap(log):
        log("[完成] 全局日上限已到，本轮不推送")
        return
    pushed = 0
    for c in passed[:quota]:
        title = f"净流入信号 · {c.get('symbol') or '?'}"
        base_cap = float(c.get("_quote_mcap") or 0)
        # 同类币赔率 _matches 仍在上方确认段提取并保留在币数据里，仅推送文案精简后不再展示（避免回测数字被误读为本币承诺）
        tr = c.get("_tradability") or {}
        dex = tr.get("dex") or {}
        # 文案只讲币本身：symbol + CA + 基准价 + 双源深度快照。卖出时机由用户自己判断，系统不再给止盈/离场线。
        e = c.get("_entry") or {}
        base_p = e.get("base_price")
        chase = e.get("chase_pct")
        base_line = (f"基准价 **{base_p:.3g} USDC**（pumpdata candles 首根close，收益=现价÷基准）"
                     if base_p else f"基准市值 **{fmt_money(base_cap)}**（收益=现价市值÷基准）")
        if e.get("skip_reason") == "thin_bars":
            base_line += "（K线太薄，未做二次承接确认）"
        gecko = (c.get("_tradability") or {}).get("gecko") or {}
        snap_line = (f"- 池子深度：DexScreener {dex.get('pools', '?')} 池 / 流动性 {fmt_money(dex.get('liq_usd'))} / 24h量 {fmt_money(dex.get('vol24_usd'))}"
                     if dex else "- 池子深度：DexScreener 本轮未覆盖")
        if gecko:
            snap_line += f"；GeckoTerminal 储备 {fmt_money(gecko.get('reserve_usd'))}"
        # 可兑分级标注：单源覆盖时醒目标注"未完全确认"
        if not dex or not gecko:
            snap_line += "\n> ⚠️ **可兑未完全确认**（仅单一链上源覆盖，请务必在欧易 App 搜 CA 核验能否成交）"
        desp = (
            f"**{c.get('symbol') or '?'}** · Solana\n\n"
            f"CA（欧易App链上兑换搜索）：\n`{c.get('mint')}`\n\n"
            f"{base_line}" + (f"；现价较基准 +{chase}%" if chase is not None else "") + "\n\n"
            f"池子深度快照：\n{snap_line}\n\n"
            f"---\n"
            f"系统只选币、不交易；何时卖出由你自己判断。早期币多数归零，务必小额试、自担风险。\n"
            f"👉 [点此打开欧易App·DEX兑换]({__import__('radar').okx_app_link(c.get('mint'))})\n"
            f"[核验页](https://pumpdata.fun/check/{c.get('mint')})"
        )
        ok, channel, why = push_notify(title, desp, log, priority="B", lane="main")
        if ok:
            bumped_channel = channel
            pushed += 1
            seen[c["mint"]] = now
            watch[c["mint"]] = {
                "symbol": c.get("symbol"), "base_cap": base_cap,
                "pushed_at": now, "exited": False,
                "peak_cap": base_cap, "alerted": [],  # 卖出纪律：历史峰值 + 已提醒档位
            }
            # 留痕：仅推送成功后 append（含去重）
            rec = {
                "ts_utc": datetime.now(timezone.utc).isoformat(),
                "ts_epoch": now,
                "run_id": RUN_ID,
                "code_commit": CODE_COMMIT,
                "chain": "solana",
                "mint": c["mint"],
                "symbol_snapshot": c.get("symbol"),
                "verify_sources": {
                    "dex": (c.get("_tradability") or {}).get("dex"),
                    "gecko": (c.get("_tradability") or {}).get("gecko"),
                    "unverified": bool((c.get("_tradability") or {}).get("unverified")),
                    "entry": {k: e.get(k) for k in ("res", "bars", "confirmed", "base_price", "chase_pct", "held_above_low", "vol_rebound")},
                },
                "baseline_price_usd": base_p,
                "baseline_source": "pumpdata_candles_first_close" if base_p else "pumpdata_quote_mcap_fallback",
                "liquidity_usd_snap": (dex or {}).get("liq_usd"),
                "serverchan_pushed": bumped_channel.startswith("serverchan"),
                "push_channel": bumped_channel,
                "rules_version": RULES_VERSION,
            }
            audit_fields_for(rec)
            append_push_log(rec)
            log(f"[推送] 已推 {c.get('symbol')}（基准 {fmt_money(base_cap)}）")
        else:
            log(f"[推送] 失败：{why}")
            break

    if pushed:
        cnt = {"date": today, today: sent_today + pushed}
        save_json(COUNT_FILE, cnt)
        save_json(SEEN_FILE, seen)
        save_json(WATCH_FILE, watch)
        log(f"[额度] 今日累计 {sent_today + pushed}/{DAILY_LIMIT}")
    log(f"[完成] 本轮推送 {pushed} 条")


if __name__ == "__main__":
    main()
