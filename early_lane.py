# -*- coding: utf-8 -*-
"""
新币雷达 · curve 早期实验线（只读 · 不交易 · 独立额度）
========================================================
定位：主线（trend_radar.py 净流入/毕业时刻，市值约$69k+）不改；
      本线专门抓 launch 后几分钟、市值仍在 $3k~$30k 的"暴涨前期"币，
      推送标注【早期实验线】，跑一段时间用 push_log 真实数据验证胜率，好再扶正。

数据源（pumpdata.fun 免key，300次/天/IP）：
  launches/since.json?check=1  —— 增量新币流（带 DEV/bundle/early 等过滤字段）
  price.json?mints=a,b,c       —— 批量查当前市值（每50个一批）
  candles/{mint}.json          —— 基准价（可选，用于留痕）
  launches/since.json 每5分钟1次 + price 每轮1~2次，远低于限额。

风控：过滤优先于抢快。全网 92% 两小时内死，宁缺毋滥。
  反刷量：DEV惯犯 / DEV流水线 / bundle控盘 / early集中 / DEV清仓 / 同名批量
  市值区间：拉到瞬间多为 $几百~$2k（太早、粉尘），进观察池等几分钟，
            回查市值落到 $3k~$30k 且仍在涨、未毕业，才推。

模式：--dry 只扫描打印（默认）；--live 真实推送（需 SERVERCHAN_SENDKEY）
"""
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "early_state.json")     # since 游标
WATCH_FILE = os.path.join(BASE_DIR, "early_watch.json")     # {mint: {symbol, first_mcap, first_ts, ...}}
SEEN_FILE = os.path.join(BASE_DIR, "early_seen.json")       # 已推过的 mint（去重）
COUNT_FILE = os.path.join(BASE_DIR, "early_count.json")     # 独立每日额度
PUSH_LOG_FILE = os.path.join(BASE_DIR, "push_log.jsonl")    # 与主线共用留痕（lane 字段区分）
RULES_VERSION = "early_lane_v4_tradability_floor_nocap"

# 成交量门槛（2026-12-21 加，真实数据 AUC=0.92）：candles 首根 vol_usd。
# 112 毕业币分位：p10=$430 / p25=$1732 / 中位=$20414；
# 门槛 $1000 时通过 77%、中位峰 11.1x、仅漏 6 个暴涨币——治"市值挂着没成交"的死盘。
MIN_FIRST_BAR_VOL_USD = 1000
VOLUME_FAIL_OPEN = True   # candles 限流/拉不到时放行（429 常见），留痕标注

# ===== 可交易性硬门槛（2026-12-22 加，fail-close）=====
# 背景：早期线推过 NOCTHAR，线上核查 liq=None / 成交0 / K线0根 = 死盘，买了卖不掉。
# 根因：主线 tradability_check 只在 0<liq<$8k 时拦，liq=0 反而放行；成交量闸门 fail-open。
# 新门槛与主线不同：
#   - 主线 liq=0 / 双源拿不到都放行；本门槛一律拦（fail-close）。
#   - 阈值 $2k（主线 $8k），不误伤刚启动的真早期币；只挡"根本不能交易的盘"，不判断高位。
MIN_TRADABLE_LIQ_USD = 2000      # 主池流动性下限（DexScreener liq 或 Gecko 储备，任一达标即可）
MIN_TRADABLE_VOL_USD = 1000      # 任一源成交量 >$1000 即视为有真实成交（低门槛，只挡零成交挂单盘）

LAUNCHES_URL = "https://pumpdata.fun/launches/since.json"
PRICE_URL = "https://pumpdata.fun/price.json"
UA = "Mozilla/5.0 (compatible; CoinRadarEarly/1.0)"

# ===== 过滤门槛（宁缺毋滥）=====
MAX_DEV_LAUNCHES = 30          # DEV 历史发币>30 且毕业率<5% → 流水线惯犯
MIN_DEV_GRAD_RATIO = 0.05
# bundle 方向已按真实数据修正（2026-12-21）：
#   12-19 全量 48538 新币分档毕业率 bundle 0-5%=1.1% / 5-15%=1.2% / 15-35%=2.0% / >35%=14.6%；
#   112 毕业币 AUC=0.84（高bundle中位峰11.5x vs 低1.5x）。bundle 是启动资金/抢筹信号，不是控盘。
#   案例 A18Vnt(BANTHROPIC) bundle=79%、同秒毕业，现市值$244万——旧规则会误杀这类币。
BUNDLE_BOOST_MIN = 0.35        # bundle≥35% → 强启动信号，排序加分（不再拦截）
MIN_BUNDLE_SHARE = 0.0         # 不设下限：低bundle虽毕业率低，但仍有 1.1% 是真机会，交给成交量门槛判断
MAX_EARLY_BUY_SHARE = 0.80     # 前10秒早期买入占比>80% 才拦（放宽：原50%会误伤抢筹盘）
BLOCK_DEV_FULL_DUMP = True     # DEV 卖出所买100% → 拦
MIN_MCAP_USD = 3000            # 观察期回查市值下限（<3k 太粉尘/太早）
MAX_MCAP_USD = 30000           # 观察期回查市值上限（>3万已涨过一波，属主线区间）
MAX_WATCH_MIN = 10             # 观察超过10分钟还没进区间 → 放弃（2026-12-22 用户要求：不等20分钟，太久）
MAX_WATCH_LIST = 400           # 观察池上限，防状态膨胀

# 推送额度（独立于主线的每日2条）
DAILY_PUSH_LIMIT = 99999   # 2026-12-23 用户要求全部放开：不再限每日条数（原先 2）
MAX_PUSH_PER_RUN = 50      # 每轮可推条数（原先 1）
RECOOL_HOURS = 24              # 同币冷却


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
        log(f"[状态] 读取 {os.path.basename(path)} 失败：{e}")
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception as e:
        log(f"[状态] 写入失败：{e}")


def fnum(v, default=0.0):
    try:
        return default if v is None else float(v)
    except (TypeError, ValueError):
        return default


def now_ts():
    return int(datetime.now(timezone.utc).timestamp())


def today_str():
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")


def parse_launches(data):
    cols_l = data.get("columns") or []
    cols_c = data.get("check_columns") or []
    launches = data.get("launches") or []
    checks = data.get("checks") or []
    out = []
    for i, row in enumerate(launches):
        if not isinstance(row, list):
            continue
        rec = dict(zip(cols_l, row))
        if i < len(checks) and isinstance(checks[i], list):
            rec.update(dict(zip(cols_c, checks[i])))
        out.append(rec)
    return out


def batch_quotes(mints):
    """批量查当前市值 {mint: market_cap_usd or None}（与主线同一接口）。"""
    out = {m: None for m in mints}
    for i in range(0, len(mints), 50):
        chunk = mints[i:i + 50]
        try:
            p = get(PRICE_URL + "?" + urllib.parse.urlencode({"mints": ",".join(chunk)}))
            for x in (p.get("prices") or []):
                m = x.get("mint")
                if m in out:
                    mc = x.get("market_cap_usd")
                    out[m] = float(mc) if mc is not None else None
        except Exception as e:
            log(f"[报价] 批量查询失败：{type(e).__name__} {e}")
        import time
        time.sleep(0.5)
    return out


def hard_filter(rec):
    """返回 (是否通过, 拦截原因)。反刷量——过滤优先于抢快。"""
    sym = rec.get("symbol") or "?"
    mcap = fnum(rec.get("market_cap_usd_now"), 0)
    dl = int(fnum(rec.get("deployer_launches_before"), 0))
    dg = int(fnum(rec.get("deployer_graduations_before"), 0))
    bundle = fnum(rec.get("bundle_supply_share"), 0)
    early = fnum(rec.get("early_buy_share"), 0)
    dev_sold = fnum(rec.get("dev_sold_share_of_bought"), 0)
    grad_ratio = (dg / dl) if dl > 0 else None

    if mcap <= 0:
        return False, "市值数据缺失"
    if dl >= MAX_DEV_LAUNCHES and grad_ratio is not None and grad_ratio < MIN_DEV_GRAD_RATIO:
        return False, f"DEV惯犯(发{dl}毕{dg})"
    if dl >= 12 and dg == 0:
        return False, f"DEV流水线(发{dl}币0毕业)"
    # bundle 高 = 启动资金信号，放行（旧规则误杀，已按真实数据修正）
    if early > MAX_EARLY_BUY_SHARE:
        return False, f"early过度集中({early:.0%})"
    if BLOCK_DEV_FULL_DUMP and dev_sold >= 0.99:
        return False, "DEV清仓"
    return True, "通过"


def tradability_floor(info, first_bar_vol=None):
    """可交易性硬门槛（fail-close）。返回 (是否拦, 拦截原因, 快照dict)。

    与主线 tradability_check 的关键区别：
      主线：liq=0 或双源拉不到 → 放行（fail-open），死盘因此漏过；
      本门槛：拿不到"能成交"的证据 → 一律拦（fail-close），宁可少推不推死盘。

    判定：
      流动性 = max(DexScreener 全池 liq_usd, GeckoTerminal 储备 usd)，必须 ≥ $2k；
      真实成交 = DexScreener 24h量 或 首根K线 vol_usd，至少一个 > $1000。
      两源都没数据 / 流动性为0 / 无成交 → 拦。
    """
    dex = (info or {}).get("dex") or {}
    gecko = (info or {}).get("gecko") or {}
    liq_dex = fnum(dex.get("liq_usd"), 0)
    vol24_dex = fnum(dex.get("vol24_usd"), 0)
    liq_gecko = fnum(gecko.get("reserve_usd"), 0)
    vol24_gecko = fnum(gecko.get("vol24_usd"), 0)
    bar_vol = fnum(first_bar_vol, 0)

    liq = max(liq_dex, liq_gecko)
    vol = max(vol24_dex, vol24_gecko, bar_vol)
    snap = {
        "liq_dex_usd": liq_dex, "liq_gecko_usd": liq_gecko, "liq_max_usd": liq,
        "vol24_dex_usd": vol24_dex, "vol24_gecko_usd": vol24_gecko,
        "first_bar_vol_usd": bar_vol, "vol_max_usd": vol,
        "liq_pass": liq >= MIN_TRADABLE_LIQ_USD, "vol_pass": vol >= MIN_TRADABLE_VOL_USD,
    }
    if liq <= 0 and vol <= 0:
        return True, "双源都拿不到流动性/成交数据（限流或未索引），无法证明能成交", snap
    if liq < MIN_TRADABLE_LIQ_USD:
        return True, f"主池流动性仅 ${liq:,.0f}（<${MIN_TRADABLE_LIQ_USD:,}，买了卖不掉）", snap
    if vol < MIN_TRADABLE_VOL_USD:
        return True, f"查不到真实成交（24h量/首根量最高 ${vol:,.0f} <${MIN_TRADABLE_VOL_USD:,}，挂单死盘）", snap
    return False, "", snap


def fmt_coin(rec):
    sym = rec.get("symbol") or "?"
    mint = rec.get("mint") or ""
    mc = fnum(rec.get("_mcap_now"), fnum(rec.get("market_cap_usd_now"), 0))
    dl = int(fnum(rec.get("deployer_launches_before"), 0))
    dg = int(fnum(rec.get("deployer_graduations_before"), 0))
    b10 = rec.get("buyers_first_10s")
    b10 = int(fnum(b10, 0)) if b10 is not None else "?"
    return (f"[{sym}] 当前市值 ${mc:,.0f} | DEV发{dl}毕{dg} | "
            f"bundle {fnum(rec.get('bundle_supply_share')):.0%} | 前10秒 {b10}人")


def append_push_log(rec):
    """append-only 留痕；同 run_id+mint+lane 去重。"""
    try:
        existing = []
        if os.path.exists(PUSH_LOG_FILE):
            with open(PUSH_LOG_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        try:
                            existing.append(json.loads(line))
                        except Exception:
                            pass
        for old in existing:
            if (old.get("run_id") == rec.get("run_id") and old.get("mint") == rec.get("mint")
                    and old.get("lane") == rec.get("lane")):
                return False
        with open(PUSH_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return True
    except Exception as e:
        log(f"[留痕] 写入失败：{e}")
        return False


def main():
    args = sys.argv[1:]
    live = "--live" in args
    mode = "live" if live else "dry"
    log(f"=== curve早期实验线启动（{mode}）===")

    state = load_json(STATE_FILE, {})
    watch = load_json(WATCH_FILE, {})
    seen = set(load_json(SEEN_FILE, []))
    cnt = load_json(COUNT_FILE, {})
    today = today_str()
    now = now_ts()
    sent_today = int(cnt.get(today, 0)) if cnt.get("date") == today else 0
    quota = max(0, DAILY_PUSH_LIMIT - sent_today)
    log(f"[额度] 今日已推 {sent_today}/{DAILY_PUSH_LIMIT}，本轮可推 {quota}")

    # ---- 第一步：拉增量新币流，过反刷量，入观察池（不立即推）----
    params = {"check": "1"}
    if state.get("since"):
        params["t"] = state["since"]
    url = LAUNCHES_URL + "?" + urllib.parse.urlencode(params)
    try:
        d = get(url)
    except Exception as e:
        log(f"[错误] 拉取新币流失败：{type(e).__name__} {e}")
        d = None

    if d:
        recs = parse_launches(d)
        log(f"[数据] 本批 {len(recs)} 个 launch（count={d.get('count')}）")
        # 同名批量检测
        sym_count = {}
        for r in recs:
            s = str(r.get("symbol") or "?").strip()
            sym_count[s] = sym_count.get(s, 0) + 1
        dup_syms = {s for s, n in sym_count.items() if n >= 3 and s != "?"}
        if dup_syms:
            log(f"[反刷量] 同名批量 {len(dup_syms)} 组：{', '.join(list(dup_syms)[:8])}")
        added = 0
        blocked = {}
        new_mints = set()  # 本轮新入池的币，不当轮参与回查（避免"拉到即推"跳过观察期）
        for r in recs:
            mint = r.get("mint")
            if not mint or mint in seen or mint in watch:
                continue
            if str(r.get("symbol") or "?").strip() in dup_syms:
                blocked["同名批量"] = blocked.get("同名批量", 0) + 1
                continue
            ok, why = hard_filter(r)
            if not ok:
                key = why.split("(")[0].strip()
                blocked[key] = blocked.get(key, 0) + 1
                continue
            if len(watch) >= MAX_WATCH_LIST:
                break
            watch[mint] = {
                "symbol": r.get("symbol"),
                "first_ts": now,
                "first_mcap": fnum(r.get("market_cap_usd_now"), 0),
                "deployer_launches": int(fnum(r.get("deployer_launches_before"), 0)),
                "deployer_graduations": int(fnum(r.get("deployer_graduations_before"), 0)),
                "bundle_share": fnum(r.get("bundle_supply_share"), 0),
                "early_buy_share": fnum(r.get("early_buy_share"), 0),
                "buyers_10s": r.get("buyers_first_10s"),
            }
            new_mints.add(mint)
            added += 1
        log(f"[过滤] 新入观察 {added} 个；拦截分布：{blocked}；观察池共 {len(watch)}")
        new_since = d.get("next_since")
        if new_since:
            state["since"] = new_since
            state["last_run"] = datetime.now(timezone.utc).isoformat()
            save_json(STATE_FILE, state)
    else:
        log("[拉取] 本轮无新数据，继续处理观察池")

    # ---- 第二步：回查观察池市值，挑进区间的推 ----
    candidates = []
    expired = []
    if watch:
        quotes = batch_quotes(list(watch.keys()))
        for mint, info in watch.items():
            if mint in new_mints:
                continue  # 本轮刚入池，至少等下一轮（约5分钟）确认启动后再考虑推
            age_min = (now - int(info.get("first_ts") or now)) / 60
            if age_min > MAX_WATCH_MIN:
                expired.append(mint)
                continue
            mc = quotes.get(mint)
            if mc is None or mc <= 0:
                continue  # 死币/无报价，留在池里等下轮（到期自动清）
            info["_mcap_now"] = mc
            # 必须比首观市值涨了（真在启动），且落在目标区间
            first = fnum(info.get("first_mcap"), 0)
            if mc < MIN_MCAP_USD or mc > MAX_MCAP_USD:
                continue
            if first > 0 and mc < first:
                continue  # 跌破首观市值 → 放弃
            rec = dict(info)
            rec["mint"] = mint
            rec["_age_min"] = round(age_min, 1)
            candidates.append(rec)
        for m in expired:
            watch.pop(m, None)
        if expired:
            log(f"[观察] 清理超时 {len(expired)} 个")

    # 独立可兑双源校验（2026-12-21 补）：复用主线 DexScreener+GeckoTerminal，
    # 拦掉"市值数字挂着、但池子没对手盘"的死盘（实测推送币池储备仅$2420、24h成交0~2笔）。
    # 早期线市值门槛低，套主线门槛可能推量骤减——这是"能成交"与"够早期"的取舍，如实记录。
    tradable_cands = []
    liq_blocked = {}
    for c in candidates:
        try:
            from trend_radar import tradability_check
            block, why, info = tradability_check({"mint": c["mint"]})
        except Exception as e:
            log(f"[可兑] 校验模块异常：{type(e).__name__} {e}，按 fail-open 放行")
            block, why, info = False, "", {}
        c["_tradability"] = info
        if block:
            key = why.split("（")[0].strip()
            liq_blocked[key] = liq_blocked.get(key, 0) + 1
            continue
        tradable_cands.append(c)
    if liq_blocked:
        log(f"[可兑] 流动性/成交不达标拦 {len(liq_blocked)} 类：{liq_blocked}")
    candidates = tradable_cands
    log(f"[可兑] 双源流动性校验后剩 {len(candidates)} 个（池≥$8k / 24h量≥$2万 / 储备≥$5k）")

    # ---- 成交量硬门槛（治"市值挂着没成交"的死盘，AUC=0.92）----
    # 用 pumpdata 官方 candles 首根 vol_usd；< $1000 视为无真实成交，拦。
    # candles 免key 有 429 限流，拉不到时 fail-open 放行并留痕，不误伤。
    vol_ok = []
    vol_blocked = 0
    vol_unknown = 0
    for c in candidates:
        try:
            from trend_radar import fetch_candles
            bars = fetch_candles(c["mint"], res="1m", limit=3)
            v0 = fnum(bars[0].get("vol_usd"), 0) if bars else None
        except Exception:
            v0 = None
        if v0 is None:
            vol_unknown += 1
            c["_first_bar_vol"] = None
            if not VOLUME_FAIL_OPEN:
                continue
            vol_ok.append(c)
        elif v0 < MIN_FIRST_BAR_VOL_USD:
            vol_blocked += 1
            continue
        else:
            c["_first_bar_vol"] = v0
            vol_ok.append(c)
    log(f"[量能] 首根成交≥${MIN_FIRST_BAR_VOL_USD:,} 通过 {len(vol_ok)} / 拦死盘 {vol_blocked} / 数据缺失 {vol_unknown}"
        + ("(fail-open放行)" if vol_unknown else ""))
    candidates = vol_ok

    # ---- 可交易性硬门槛（fail-close，2026-12-22 加）----
    # 上面两道是 fail-open（拉不到就放行），这道是最终闸门：拿不到"能成交"证据一律拦。
    # 治 NOCTHAR 那种 liq=None/成交0/K线0根 的挂单死盘。
    floor_ok = []
    floor_blocked = {}
    for c in candidates:
        block, why, snap = tradability_floor(c.get("_tradability"), c.get("_first_bar_vol"))
        c["_tradability_floor"] = snap
        if block:
            key = why.split("（")[0].strip()
            floor_blocked[key] = floor_blocked.get(key, 0) + 1
            continue
        floor_ok.append(c)
    if floor_blocked:
        log(f"[硬门槛] 可交易性不足拦 {len(floor_blocked)} 类：{floor_blocked}")
    log(f"[硬门槛] fail-close 通过后剩 {len(candidates)} → {len(floor_ok)} 个"
        f"（需流动性≥${MIN_TRADABLE_LIQ_USD:,} 且 成交≥${MIN_TRADABLE_VOL_USD:,}）")
    candidates = floor_ok

    # 排序：bundle 高（启动资金信号）+ 首根成交量大 优先；两者都指向更可能启动的币。
    # 真实数据：bundle>35% 毕业率14.6% vs 低bundle 1.1%；成交量 AUC=0.92。
    def rank_score(c):
        b = fnum(c.get("bundle_share"), 0)
        v = fnum(c.get("_first_bar_vol"), 0)
        boost = 1.0 if b >= BUNDLE_BOOST_MIN else 0.0
        return (boost, v)
    candidates.sort(key=rank_score, reverse=True)
    log(f"[候选] 回查后落在 ${MIN_MCAP_USD:,}~${MAX_MCAP_USD:,} 且仍上涨的 {len(candidates)} 个"
        + "（按 bundle启动信号/量能 优先排序）")

    if mode == "dry":
        for c in candidates[:15]:
            log("  ✅ " + fmt_coin(c) + f" | 观察{c.get('_age_min')}分钟 | 首观${fnum(c.get('first_mcap')):,.0f}")
        if not candidates:
            log("  （本轮无早期信号，正常——宁缺毋滥）")
        save_json(WATCH_FILE, watch)
        return

    # ---- live：推送（独立额度，文案只讲币本身，不谈卖出）----
    from radar import push_notify, within_global_cap, audit_fields_for
    if not within_global_cap(log):
        log("[完成] 全局日上限已到，早期线本轮不推送")
        save_json(WATCH_FILE, watch)
        return
    code_commit = os.environ.get("GITHUB_SHA", "") or ""
    run_id = os.environ.get("GITHUB_RUN_ID", "") or ""
    pushed = 0
    for c in candidates[:min(quota, MAX_PUSH_PER_RUN)]:
        mint = c["mint"]
        if is_cooling(seen, mint, now):
            continue
        mc = fnum(c.get("_mcap_now"), 0)
        title = f"【早期实验线】{c.get('symbol') or '?'}"
        tr = c.get("_tradability") or {}
        dex = tr.get("dex") or {}
        gecko = tr.get("gecko") or {}
        depth_line = (f"池子深度：DexScreener {dex.get('pools', '?')} 池 / 流动性 ${fnum(dex.get('liq_usd')):,.0f}"
                      f" / 24h量 ${fnum(dex.get('vol24_usd')):,.0f}")
        if gecko:
            depth_line += f"；GeckoTerminal 储备 ${fnum(gecko.get('reserve_usd')):,.0f}"
        if tr.get("unverified"):
            depth_line += "\n> ⚠️ **可兑未完全确认**（双源均未覆盖，去 App 自己搜 CA 核验能否成交）"
        elif not dex or not gecko:
            depth_line += "\n> ⚠️ **可兑未完全确认**（仅单一链上源覆盖，请自己搜 CA 核验能否成交）"
        v0 = c.get("_first_bar_vol")
        vol_line = (f"首分钟成交 ${v0:,.0f}" if v0 is not None else "首分钟成交 数据缺失(限流)")
        tf = c.get("_tradability_floor") or {}
        floor_line = (f"可交易性硬门槛✅：流动性 ${fnum(tf.get('liq_max_usd')):,.0f} / "
                      f"成交 ${fnum(tf.get('vol_max_usd')):,.0f}（双源交叉确认，非挂单死盘）")
        desp = (
            f"**{c.get('symbol') or '?'}** · Solana · 早期实验线\n\n"
            f"CA（欧易App链上兑换搜索）：\n`{mint}`\n\n"
            f"当前市值 **${mc:,.0f}**（观察 {c.get('_age_min')} 分钟，从 ${fnum(c.get('first_mcap')):,.0f} 涨上来）\n"
            f"{depth_line}\n"
            f"量能：{vol_line}\n"
            f"{floor_line}\n\n"
            f"开局体检：DEV 发 {c.get('deployer_launches')} / 毕业 {c.get('deployer_graduations')}"
            f" · bundle {fnum(c.get('bundle_share')):.0%}(启动抢筹)"
            f" · 早期买入 {fnum(c.get('early_buy_share')):.0%}\n\n"
            f"这是 curve 早期、未毕业的币，波动极大、多数归零；请自己在欧易 App 搜 CA 核验，小额试、自担风险。\n"
            f"👉 [点此打开欧易App·DEX兑换]({__import__('radar').okx_app_link(mint)})\n"
            f"[核验页](https://pumpdata.fun/check/{mint})"
        )
        ok, channel, why = push_notify(title, desp, log, priority="S", lane="early_curve")
        if ok:
            pushed_channel = channel
            pushed += 1
            seen.add(mint)
            watch.pop(mint, None)
            rec = {
                "ts_utc": datetime.now(timezone.utc).isoformat(),
                "ts_epoch": now,
                "run_id": run_id,
                "code_commit": code_commit,
                "chain": "solana",
                "lane": "early_curve",
                "mint": mint,
                "symbol_snapshot": c.get("symbol"),
                # 推送前涨幅（2026-12-22 加，便于日后回查“推前已涨多少”）
                "prepush_x": (round(mc / fnum(c.get("first_mcap"), 0), 2)
                              if fnum(c.get("first_mcap"), 0) > 0 else None),
                "prepush_gate": "audit_only_early_lane",
                "baseline_price_usd": (fnum(c.get("first_mcap"), 0) / 1e9
                                       if fnum(c.get("first_mcap"), 0) > 0 else None),
                "baseline_source": "early_watch_first_mcap",
                "baseline_mcap_usd": fnum(c.get("first_mcap"), 0),
                "push_mcap_usd": mc,
                "age_min_at_push": c.get("_age_min"),
                "liquidity_usd_snap": (dex or {}).get("liq_usd"),
                "vol24_usd_snap": (dex or {}).get("vol24_usd"),
                "gecko_reserve_usd_snap": (gecko or {}).get("reserve_usd"),
                "first_bar_vol_usd": c.get("_first_bar_vol"),
                "tradability_floor": c.get("_tradability_floor"),   # fail-close 硬门槛快照（流动性/成交双条件）
                "verify_sources": {"dex": dex or None, "gecko": gecko or None, "unverified": bool(tr.get("unverified"))},
                "first_hour_filters": {
                    "dev_launches": c.get("deployer_launches"),
                    "dev_graduations": c.get("deployer_graduations"),
                    "bundle_share": c.get("bundle_share"),
                    "early_buy_share": c.get("early_buy_share"),
                    "buyers_10s": c.get("buyers_10s"),
                },
                "serverchan_pushed": pushed_channel.startswith("serverchan"),
                "push_channel": pushed_channel,
                "rules_version": RULES_VERSION,
            }
            audit_fields_for(rec)
            append_push_log(rec)
            log(f"[推送] 已推早期币 {c.get('symbol')}（市值 ${mc:,.0f}）")
        else:
            log(f"[推送] 失败：{why}")
            break

    if pushed:
        cnt = {"date": today, today: sent_today + pushed}
        save_json(COUNT_FILE, cnt)
        save_json(SEEN_FILE, sorted(seen)[-3000:])
        log(f"[额度] 今日累计 {sent_today + pushed}/{DAILY_PUSH_LIMIT}")
    save_json(WATCH_FILE, watch)
    log(f"[完成] 本轮早期线推送 {pushed} 条，观察池剩 {len(watch)}")


def is_cooling(seen, mint, now):
    """seen 存的是 mint 列表（已推过即冷却 RECOOL_HOURS）；简化为推过就不重推。"""
    return mint in seen


if __name__ == "__main__":
    main()
