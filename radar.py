# -*- coding: utf-8 -*-
"""
新币雷达 - 双层结构（云端版）
================================

第一层 · 正式可交易推送（主策略，优先）：
    数据源 = 欧易主站 DEX 榜单 www.okx.com/priapi/v5/rubik/dex/web/rank
    条件   = 已进入欧易链上，且 firstpt（欧易首次记录时间）在 8 分钟内
    排序   = age_min 升序（越新越优先），次排序流动性降序，绝不用涨幅
    推送   = 可在欧易 App 直接交易，附风险分级与买入步骤

第二层 · 早期预警（辅助，不影响主策略准确性）：
    数据源 = DexScreener（新收录 / 提升代币 + 实时热度）
    条件   = 尚未进入欧易，但链上热度明显（成交额放大 + 交易笔数增加 + 非高危）
    推送   = 明确标注「尚未进入欧易，暂不能在 App 交易，仅提前关注」
    一个币只预警一次；之后若进入欧易，仍按第一层推正式消息

共享：微信推送、每日 5 条额度（正式优先、预警次之）、连续失败报警。
状态 seen.json / clock.json 由 workflow 自动提交回仓库。
    clock.json 承载：每日额度(date/sent/warn_sent) + 预警去重(warn_seen) + 健康状态(health)。
仅用 Python 标准库。模式：normal（默认）、--dry、--test。
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# =====================================================================
# 配置区：所有可调参数集中在此
# =====================================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SEEN_FILE = os.path.join(BASE_DIR, "seen.json")    # 第一层：已推正式消息的币
CLOCK_FILE = os.path.join(BASE_DIR, "clock.json")  # 额度 + 预警去重 + 健康状态
OKX_SEEN_FILE = os.path.join(BASE_DIR, "okx_seen.json")  # 历史确认进欧易的币（链:合约，小写，永久累积）

# ---------- 第一层：欧易主站 ----------
RANK_URL = "https://www.okx.com/priapi/v5/rubik/dex/web/rank"
RANK_PARAMS = {
    "categoryModuleId": 30, "uniqueKey": 30, "categoryType": 30,
    "rankBy": 8, "periodType": 4, "page": 1, "pageSize": 100,
    "chainId": "ALL", "tokenAgeMin": 0, "tokenAgeMax": 1, "tokenAgeType": 1,
    "inflowPeriod": 4, "changePeriod": 4, "tradeNumPeriod": 4,
    "txsPeriod": 4, "uniqueTraderPeriod": 4, "volumePeriod": 4, "mentionedPeriod": 4,
}
# 「欧易已收录」白名单：不带币龄过滤的全量榜单
WHITELIST_PARAMS = {"categoryModuleId": 30, "uniqueKey": 30, "categoryType": 30,
                    "rankBy": 9, "periodType": 4, "page": 1, "pageSize": 100,
                    "chainId": "ALL", "inflowPeriod": 4, "changePeriod": 4,
                    "tradeNumPeriod": 4, "txsPeriod": 4, "uniqueTraderPeriod": 4,
                    "volumePeriod": 4, "mentionedPeriod": 4}
WHITELIST_PAGES = 2                   # 约 150 个已收录币

MAX_AGE_MINUTES = 8                   # 正式推送：首次记录 8 分钟内
CLOCK_SKEW_MINUTES = 1.5              # 允许时钟误差
MAX_PAGES = 3                         # 候选多时最多翻页数

# ---------- 第二层：DexScreener 早期预警 ----------
DEX_PROFILES_URL = "https://api.dexscreener.com/token-profiles/latest/v1"
DEX_BOOSTS_URL = "https://api.dexscreener.com/token-boosts/latest/v1"
DEX_TOKENS_URL = "https://api.dexscreener.com/latest/dex/tokens/"  # 后缀逗号分隔地址
DEX_BATCH_SIZE = 30                   # 批量查询地址数

# 链上热度触发阈值（DexScreener 字段）
WARN_MIN_VOL_H1 = 20000               # 1 小时成交额 ≥ $20K（快速放大）
WARN_MIN_VOL_M5 = 3000                # 5 分钟成交额 ≥ $3K（当下有人在买）
WARN_MIN_TXNS_H1 = 80                 # 1 小时交易笔数（买+卖）≥ 80（参与者增加）
WARN_MIN_CHANGE_H1 = 5                # 1 小时涨幅 ≥ 5%（明显异动）
WARN_MAX_CHANGE_H1 = 800              # 1 小时涨幅 > 800% 视为已暴涨，不追
WARN_MIN_LIQ_USD = 8000               # 流动性 ≥ $8K（非死盘）
WARN_MAX_PAIR_AGE_HOURS = 48          # 上线不超过 48 小时（保持「早期」）
WARN_MIN_BUY_RATIO = 0.35             # 买/(买+卖) ≥ 0.35（排除单边砸盘盘）
WARN_MAX_PUSH_PER_RUN = 2             # 单轮最多预警 2 条
WARN_DAILY_LIMIT = 2                  # 每日最多预警 2 条（防刷屏）

# DexScreener 链名 -> 欧易链 ID（用于「已进欧易」比对与展示）
DEX_CHAIN_TO_OKX = {
    "solana": "501", "ethereum": "1", "base": "8453", "bsc": "56",
    "xlayer": "196", "arbitrum": "42161", "polygon": "137",
    "optimism": "10", "avalanche": "43114", "fantom": "250",
    "sui": "sui", "ton": "ton",
}

# ---------- 风控阈值（第一层，直接拦截）----------
BLOCK_HONEYPOT = "1"
BLOCK_FREEZE = "1"
BLOCK_PRICE_MAX = 0
BLOCK_CHANGE_MIN = -80
BLOCK_LIQ_MIN = 1500
BLOCK_TOP10_MIN = 75
BLOCK_DEV_MIN = 0.25

# ---------- 风控阈值（第一层，黄色警告）----------
WARN_MINT = "1"
WARN_TOP10_MIN = 60
WARN_DEV_MIN = 0.15
WARN_BUND_MIN = 0.08
WARN_SUSP_MIN = 15
WARN_OPEN_SOURCE = "0"
WARN_RISKL_MIN = 3

# ---------- 额度与容错 ----------
MAX_PUSH_PER_RUN = 5                  # 第一层单轮最多 5 条
DAILY_PUSH_LIMIT = 5                  # Server酱免费版：两层合计每日 5 条
RESERVE_FOR_MAIN = 3                  # 给正式信号预留的额度，预警不得占用
HTTP_TIMEOUT = 20
HTTP_RETRIES = 1                      # 失败重试 1 次（共 2 次尝试）
CONSECUTIVE_FAIL_ALERT = 3            # 连续 3 次运行失败发微信报警

BJ_TZ = timezone(timedelta(hours=8))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

CHAIN_LABELS = {
    "1": "Ethereum", "10": "Optimism", "25": "Cronos", "30": "Rootstock",
    "56": "BNB Chain", "66": "OKT Chain", "100": "Gnosis", "128": "OKT Chain",
    "137": "Polygon", "146": "Sonic", "196": "X Layer", "250": "Fantom",
    "321": "KCC", "324": "zkSync Era", "501": "Solana", "500": "ThunderCore",
    "888": "Chiliz", "1088": "Metis", "1101": "Polygon zkEVM",
    "1284": "Moonbeam", "1285": "Moonriver", "2222": "Kava",
    "5000": "Mantle", "8453": "Base", "9001": "Evmos", "59144": "Linea",
    "81457": "Blast", "42161": "Arbitrum", "43114": "Avalanche",
    "534352": "Scroll", "728126428": "Tron", "1666600000": "Harmony",
}


# =====================================================================
# 基础设施
# =====================================================================

def beijing_now():
    return datetime.now(BJ_TZ)


def log(msg):
    print(f"[{beijing_now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def http_get_json(url, timeout=HTTP_TIMEOUT, retries=HTTP_RETRIES):
    """GET JSON；失败后按配置重试，默认重试 1 次。"""
    headers = {"User-Agent": UA, "Accept": "application/json"}
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.build_opener().open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            last_err = e
            if attempt < retries:
                log(f"[网络] 请求失败，重试一次：{e}")
                time.sleep(1.5)
    raise last_err


def send_serverchan(title, desp, log_fn):
    """Server酱微信推送。必须解析返回 JSON、code==0 才算成功。"""
    key = (os.environ.get("SERVERCHAN_SENDKEY") or "").strip()
    if not key:
        log_fn("[推送] 未配置 SERVERCHAN_SENDKEY")
        return False, "no_sendkey"
    try:
        data = urllib.parse.urlencode({"title": title, "desp": desp}).encode("utf-8")
        req = urllib.request.Request(
            f"https://sctapi.ftqq.com/{key}.send", data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": UA})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
        # Server酱 response: {"code":0,"message":"","data":{"pushid":"...","readkey":"...","error":"SUCCESS","errno":0}}
        ok, code, msg = parse_serverchan_response(raw)
        if ok:
            log_fn(f"[推送] 成功 code={code}")
            return True, "ok"
        log_fn(f"[推送] 失败 code={code} msg={msg} raw={raw[:160]}")
        return False, f"code={code}"
    except Exception as e:
        log_fn(f"[推送] 异常: {e}")
        return False, "exception"


def parse_serverchan_response(raw):
    """解析 Server酱返回体。返回 (是否成功, code, message)。
    成功判定：HTTP 层已到；JSON 可解析；code==0；data.error==SUCCESS（若存在该字段）。"""
    try:
        d = json.loads(raw)
    except Exception as e:
        return False, "unparseable", f"json解析失败:{e}"
    if not isinstance(d, dict):
        return False, "bad_type", "返回非对象"
    code = d.get("code")
    # code==0 为主判定（兼容数字 0 与字符串 "0"）
    code_ok = (code == 0) or (str(code).strip() == "0")
    if not code_ok:
        return False, code, str(d.get("message") or "")
    data = d.get("data")
    if isinstance(data, dict):
        # Turbo 版带 data.error=="SUCCESS"；若存在则必须匹配
        err = data.get("error")
        if err is not None and str(err).upper() != "SUCCESS":
            return False, code, f"data.error={err}"
        errno = data.get("errno")
        if errno is not None and str(errno) not in ("0", "None"):
            return False, code, f"data.errno={errno}"
    return True, code, str(d.get("message") or "")


# =====================================================================
# 工具函数
# =====================================================================

def fnum(v, default=0.0):
    try:
        return float(v)
    except Exception:
        return default


def chain_label(v):
    s = str(v) if v not in (None, "") else ""
    return CHAIN_LABELS.get(s, f"链ID:{s}") if s else "未知链"


def fmt_price(v):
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


def parse_firstpt(v):
    """毫秒时间戳 -> 北京时间 datetime。"""
    try:
        ts = int(v)
        if ts > 1e11:
            ts /= 1000
        return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(BJ_TZ)
    except Exception:
        return None


def age_minutes(dt):
    if not dt:
        return None
    return (beijing_now() - dt).total_seconds() / 60.0


def make_key(chain, ca):
    """统一去重键：链:合约（小写）。"""
    return f"{chain}:{(ca or '').strip()}".lower()


# =====================================================================
# 第一层：欧易主站「刚进欧易」
# =====================================================================

def fetch_okx_whitelist():
    """拉欧易当前已收录（榜单内）币，构建 chain:ca 白名单。

    返回 (wl, status, detail)：
      wl     = 本次成功拉取到的 key 集合（小写 chain:ca）
      status = ok / partial / failed
        - ok      规划页全部成功，且最后一页不满（确认翻到尽头）
        - partial 至少一页成功，但存在失败页，或最后一页满页（可能还有更多）
        - failed  一页都没成功（wl 为空）
      detail = {pages_ok, pages_fail, pages_planned, last_page_full, rows}
    失败页只记录、不中止，覆盖是否完整由 status 表达，调用方据此决定预警行为。
    """
    wl = set()
    pages_ok = 0
    pages_fail = 0
    last_page_full = False
    total_rows = 0
    for page in range(1, WHITELIST_PAGES + 1):
        params = dict(WHITELIST_PARAMS)
        params["page"] = page
        url = RANK_URL + "?" + urllib.parse.urlencode(params)
        try:
            d = http_get_json(url)
        except Exception as e:
            pages_fail += 1
            log(f"[白名单] 第 {page} 页拉取失败：{e}")
            continue
        if str(d.get("code")) != "0":
            pages_fail += 1
            log(f"[白名单] 第 {page} 页返回异常 code={d.get('code')}")
            continue
        pages_ok += 1
        rows = ((d.get("data") or {}).get("marketListsTokenInfos") or [])
        total_rows += len(rows)
        for r in rows:
            ca = (r.get("ca") or "").strip()
            chain = str(r.get("chain") or "")
            if ca and chain:
                wl.add(make_key(chain, ca))
        if len(rows) < WHITELIST_PARAMS["pageSize"]:
            last_page_full = False
            break
        last_page_full = True  # 本页满，可能还有下一页未拉取

    if pages_ok == 0:
        status = "failed"
    elif pages_fail > 0 or last_page_full:
        status = "partial"   # 有失败页，或最后一页满（可能未翻尽）→ 覆盖不完整
    else:
        status = "ok"

    detail = {
        "pages_ok": pages_ok,
        "pages_fail": pages_fail,
        "pages_planned": WHITELIST_PAGES,
        "rows": total_rows,
        "keys": len(wl),
        "last_page_full": last_page_full,
    }
    log(f"[白名单] status={status} 收集 {len(wl)} 个（成功页{pages_ok}/{WHITELIST_PAGES}）")
    return wl, status, detail


def fetch_okx_recent_tokens():
    """拉约 1 小时候选，本地严卡 8 分钟。返回 (fresh, api_ok)。"""
    all_rows = []
    seen_key = set()
    api_ok = False

    for page in range(1, MAX_PAGES + 1):
        params = dict(RANK_PARAMS)
        params["page"] = page
        url = RANK_URL + "?" + urllib.parse.urlencode(params)
        try:
            d = http_get_json(url)
        except Exception as e:
            log(f"[正式·数据] 第 {page} 页请求失败：{e}")
            continue
        if str(d.get("code")) != "0":
            log(f"[正式·数据] 返回异常 code={d.get('code')} msg={d.get('msg')}")
            continue
        api_ok = True
        rows = ((d.get("data") or {}).get("marketListsTokenInfos") or [])
        log(f"[正式·数据] 欧易候选 第 {page} 页 {len(rows)} 条")
        for r in rows:
            ca = (r.get("ca") or "").strip()
            chain = str(r.get("chain") or "")
            k = make_key(chain, ca)
            if not ca or not chain or k in seen_key:
                continue
            seen_key.add(k)
            all_rows.append(r)
        if len(rows) < RANK_PARAMS["pageSize"]:
            break

    fresh = []
    older = 0
    bad_time = 0
    for r in all_rows:
        dt = parse_firstpt(r.get("firstpt"))
        m = age_minutes(dt)
        if dt is None or m is None:
            bad_time += 1
            continue
        if m < -CLOCK_SKEW_MINUTES or m > MAX_AGE_MINUTES + CLOCK_SKEW_MINUTES:
            older += 1
            continue
        ca = (r.get("ca") or "").strip()
        chain = str(r.get("chain") or "")
        tags = []
        for tag in (r.get("t") or []):
            if isinstance(tag, dict) and tag.get("k"):
                tags.append(str(tag.get("k")))
            elif tag:
                tags.append(str(tag))
        fresh.append({
            "key": make_key(chain, ca),
            "chain": chain, "chain_name": r.get("chainName") or chain_label(chain),
            "address": ca, "symbol": r.get("smbl") or "未知",
            "name": r.get("fullName") or r.get("smbl") or "未知",
            "first_time": dt.strftime("%Y-%m-%d %H:%M:%S"),
            "age_min": max(0, int(m)), "age_min_raw": max(0.0, m),
            "price": r.get("price") or "", "change": r.get("change") or "",
            "liq": r.get("liq") or 0, "mcap": r.get("mcap") or "",
            "vol24h": r.get("vol24h") or "",
            "honeypot": str(r.get("honeypotRisk") or "0"),
            "freeze": str(r.get("freezeRisk") or "0"),
            "mint": str(r.get("mintRisk") or "0"),
            "riskl": r.get("riskl"), "open_source": str(r.get("openSource") or ""),
            "top10": r.get("top10HoldRto") or "", "dev_hold": r.get("devHoldRto") or "",
            "bund_hold": r.get("bundHoldRto") or "", "susp_hold": r.get("suspHoldRto") or "",
            "tags": tags,
        })
    log(f"[正式·筛选] 约1小时候选 {len(all_rows)} -> 最近 {MAX_AGE_MINUTES} 分钟刚录入 "
        f"{len(fresh)} 个（超时丢弃 {older}，时间无效 {bad_time}）")
    return fresh, api_ok


def check_risk(t):
    """第一层风控：返回 (level, reasons)。danger 拦截 / warn 标注 / safe。"""
    danger, warn = [], []
    if t.get("honeypot") == BLOCK_HONEYPOT:
        danger.append("貔貅盘（买入后可能无法卖出）")
    if t.get("freeze") == BLOCK_FREEZE:
        danger.append("可冻结持仓")
    if fnum(t.get("price")) <= BLOCK_PRICE_MAX:
        danger.append("价格已归零")
    if fnum(t.get("change")) <= BLOCK_CHANGE_MIN:
        danger.append(f"跌幅 {fnum(t.get('change')):.1f}%（≤{BLOCK_CHANGE_MIN}%）")
    if fnum(t.get("liq")) < BLOCK_LIQ_MIN:
        danger.append(f"流动性 {fmt_money(t.get('liq'))}（<{BLOCK_LIQ_MIN}）")
    if fnum(t.get("top10")) >= BLOCK_TOP10_MIN:
        danger.append(f"前十地址持仓 {fnum(t.get('top10')):.1f}%（≥{BLOCK_TOP10_MIN}%）")
    if fnum(t.get("dev_hold")) >= BLOCK_DEV_MIN:
        danger.append(f"开发地址持仓 {fnum(t.get('dev_hold'))*100:.1f}%（≥{BLOCK_DEV_MIN*100:.0f}%）")
    # 黄色警告（与拦截同字段时避免重复）
    if t.get("mint") == WARN_MINT:
        warn.append("可增发")
    top10 = fnum(t.get("top10"))
    if WARN_TOP10_MIN <= top10 < BLOCK_TOP10_MIN:
        warn.append(f"前十地址持仓 {top10:.1f}%（≥{WARN_TOP10_MIN}%）")
    dev = fnum(t.get("dev_hold"))
    if WARN_DEV_MIN <= dev < BLOCK_DEV_MIN:
        warn.append(f"开发地址持仓 {dev*100:.1f}%（≥{WARN_DEV_MIN*100:.0f}%）")
    bund = fnum(t.get("bund_hold"))
    if bund >= WARN_BUND_MIN:
        warn.append(f"捆绑地址持仓 {bund*100:.1f}%（≥{WARN_BUND_MIN*100:.0f}%）")
    susp = fnum(t.get("susp_hold"))
    if susp >= WARN_SUSP_MIN:
        warn.append(f"可疑持仓 {susp:.1f}%（≥{WARN_SUSP_MIN}%）")
    if t.get("open_source") == WARN_OPEN_SOURCE:
        warn.append("合约未开源")
    try:
        riskl = int(t.get("riskl") or 0)
    except Exception:
        riskl = 0
    if riskl >= WARN_RISKL_MIN:
        warn.append(f"欧易风险等级 {riskl}（≥{WARN_RISKL_MIN}）")

    info = "欧易标签：" + "、".join(t["tags"][:6]) if t.get("tags") else "欧易未标记异常标签"
    if danger:
        return "danger", danger + warn
    if warn:
        return "warn", warn + [info]
    return "safe", [info]


def build_message(t):
    """第一层推送正文。"""
    sym = t.get("symbol") or "未知"
    name = t.get("name") or sym
    n = t.get("age_min", 0)
    level = t.get("risk_level", "safe")
    reasons = t.get("risk_reasons") or []
    if level == "warn":
        title = f"⚠️ 刚进欧易（有风险）· {sym} · {n}分钟前"
        verdict = "🟡 **黄色警告**：以下风险项请务必看清再决定"
    else:
        title = f"🆕 刚进欧易 · {sym} · {n}分钟前"
        verdict = "🟢 **绿色**：欧易未标记高危风险"
    reason_lines = "\n".join(f"- {x}" for x in reasons[:8]) or "- 无"
    desp = f"""### 一、风险结论
{verdict}

{reason_lines}

### 二、基本信息
- **币名**：{name}（{sym}）
- **链**：{t.get('chain_name') or chain_label(t.get('chain'))}
- **首次记录**：{t.get('first_time')}（已过去 {n} 分钟）
- **合约地址**：`{t['address']}`

### 三、欧易实时数据
- **价格**：{fmt_price(t.get('price'))}
- **涨跌**：{fnum(t.get('change')):+.2f}%
- **流动性**：{fmt_money(t.get('liq'))}
- **市值**：{fmt_money(t.get('mcap')) if t.get('mcap') else '-'}

### 四、欧易 App 买入步骤
1. 复制上方合约地址
2. 打开欧易 App → 行情
3. 进入「链上 / DEX」→「兑换」
4. 顶部搜索框粘贴合约地址
5. 确认链与上面一致，别选错
6. 先买 1–3U 测试
7. 立刻尝试卖出，卖得掉再考虑加量

[👉 打开欧易 DEX 榜单](https://www.okx.com/zh-hans/markets/dex)

### 五、重要提醒
- 判定依据是欧易主站 `firstpt` 首次记录时间：只推刚录入的币。
- 超过 {MAX_AGE_MINUTES} 分钟的币不推送、不补推、不追涨。
- 风险字段来自欧易自身，仅供参考；小额试水，绝不追高，绝不 all in。
"""
    return title, desp


# =====================================================================
# 第二层：DexScreener 早期预警
# =====================================================================

def fetch_dex_candidates():
    """从 DexScreener 拉新收录/提升代币 + 批量热度，返回 (候选, api_ok)。"""
    candidates = {}
    api_ok = False
    for label, url in [("新收录", DEX_PROFILES_URL), ("热度提升", DEX_BOOSTS_URL)]:
        try:
            d = http_get_json(url)
            api_ok = True
        except Exception as e:
            log(f"[预警·数据] {label}列表拉取失败：{e}")
            continue
        if not isinstance(d, list):
            continue
        log(f"[预警·数据] DexScreener {label} {len(d)} 条")
        for x in d:
            chain = str(x.get("chainId") or "").lower()
            ca = (x.get("tokenAddress") or "").strip()
            if not chain or not ca or chain not in DEX_CHAIN_TO_OKX:
                continue  # 只保留欧易 DEX 支持的链
            k = make_key(DEX_CHAIN_TO_OKX[chain], ca)
            if k not in candidates:
                candidates[k] = {
                    "key": k, "dex_chain": chain, "chain": DEX_CHAIN_TO_OKX[chain],
                    "chain_name": chain_label(DEX_CHAIN_TO_OKX[chain]), "address": ca,
                }
    addrs = list({v["address"] for v in candidates.values()})
    pairs_by_addr = {}
    for i in range(0, len(addrs), DEX_BATCH_SIZE):
        chunk = addrs[i:i + DEX_BATCH_SIZE]
        try:
            d = http_get_json(DEX_TOKENS_URL + ",".join(chunk))
            api_ok = True
        except Exception as e:
            log(f"[预警·数据] 批量热度拉取失败：{e}")
            continue
        for p in (d.get("pairs") or []):
            a = (p.get("baseToken") or {}).get("address") or ""
            pairs_by_addr.setdefault(a.lower(), []).append(p)

    result = []
    for k, c in candidates.items():
        plist = pairs_by_addr.get(c["address"].lower(), [])
        if not plist:
            continue
        p = max(plist, key=lambda x: fnum((x.get("liquidity") or {}).get("usd")))
        bt = p.get("baseToken") or {}
        sym = bt.get("symbol") or "未知"
        vol = p.get("volume") or {}
        pc = p.get("priceChange") or {}
        txns = p.get("txns") or {}
        buys = fnum((txns.get("h1") or {}).get("buys"))
        sells = fnum((txns.get("h1") or {}).get("sells"))
        total_tx = buys + sells
        created = p.get("pairCreatedAt")
        age_h = None
        if created:
            dt = parse_firstpt(created)
            am = age_minutes(dt)
            age_h = am / 60.0 if am is not None else None
        c.update({
            "symbol": sym, "name": bt.get("name") or sym,
            "price": p.get("priceUsd") or "", "change_h1": fnum(pc.get("h1")),
            "vol_h1": fnum(vol.get("h1")), "vol_m5": fnum(vol.get("m5")),
            "vol_h24": fnum(vol.get("h24")),
            "txns_h1": total_tx, "buy_ratio": buys / total_tx if total_tx > 0 else 0,
            "liq_usd": fnum((p.get("liquidity") or {}).get("usd")),
            "mcap": fnum(p.get("marketCap") or p.get("fdv")), "age_h": age_h,
        })
        result.append(c)
    log(f"[预警·数据] 汇总候选 {len(result)} 个（含热度）")
    return result, api_ok


def check_warn_trigger(c):
    """第二层热度触发判定：返回 (是否触发, 原因列表)。"""
    if c["vol_h1"] < WARN_MIN_VOL_H1:
        return False, [f"1h成交额 {fmt_money(c['vol_h1'])}<{fmt_money(WARN_MIN_VOL_H1)}"]
    if c["vol_m5"] < WARN_MIN_VOL_M5:
        return False, [f"5m成交额 {fmt_money(c['vol_m5'])}<{fmt_money(WARN_MIN_VOL_M5)}"]
    if c["txns_h1"] < WARN_MIN_TXNS_H1:
        return False, [f"1h交易笔数 {int(c['txns_h1'])}<{WARN_MIN_TXNS_H1}"]
    if c["change_h1"] < WARN_MIN_CHANGE_H1:
        return False, [f"1h涨幅 {c['change_h1']:.1f}%<{WARN_MIN_CHANGE_H1}%"]
    if c["change_h1"] > WARN_MAX_CHANGE_H1:
        return False, [f"1h已暴涨 {c['change_h1']:.0f}%（>{WARN_MAX_CHANGE_H1}%，不追高）"]
    if c["liq_usd"] < WARN_MIN_LIQ_USD:
        return False, [f"流动性 {fmt_money(c['liq_usd'])}<{fmt_money(WARN_MIN_LIQ_USD)}"]
    if c["buy_ratio"] < WARN_MIN_BUY_RATIO:
        return False, [f"买盘占比 {c['buy_ratio']*100:.0f}% 偏低（疑似砸盘）"]
    age_h = c.get("age_h")
    if age_h is None or age_h > WARN_MAX_PAIR_AGE_HOURS:
        return False, [f"上线时长 {age_h:.1f}h 超出早期窗口" if age_h else "无上线时间"]
    reasons = [
        f"1h成交额 {fmt_money(c['vol_h1'])}，5m {fmt_money(c['vol_m5'])}",
        f"1h交易 {int(c['txns_h1'])} 笔，买盘占比 {c['buy_ratio']*100:.0f}%",
        f"1h涨幅 {c['change_h1']:+.1f}%，流动性 {fmt_money(c['liq_usd'])}",
    ]
    if age_h is not None:
        reasons.append(f"上线约 {age_h:.1f} 小时")
    return True, reasons


def build_warn_message(c, reasons, coverage="ok"):
    """第二层预警正文：收录状态一律标为未确认，绝不断言"尚未进入欧易"。
    coverage=ok/partial 只影响措辞强度，均不声称可交易或不可交易。"""
    sym = c.get("symbol") or "未知"
    title = f"⚡ 早期预警（收录状态未确认）· {sym}"
    reason_lines = "\n".join(f"- {x}" for x in reasons[:6]) or "- 无"
    if coverage == "partial":
        cover_note = ("> 本轮欧易已收录名单仅**部分获取、覆盖不完整**，因此**无法确认**该币是否已被欧易收录。\n")
    else:
        cover_note = ("> 该币在**当前已收录名单**中暂未检索到；名单并非全量，**实际收录状态尚未确认**。\n")
    desp = f"""> ## ⚠️ 欧易收录状态未确认，仅作提前关注
> 本条为链上早期异动预警，**未确认该币能否在欧易 App 交易**，请勿据此下单。
{cover_note}> 若之后确认进入欧易，会另推「🆕 刚进欧易」正式消息。

### 一、预警原因（链上热度）
{reason_lines}

### 二、基本信息
- **币名**：{c.get('name')}（{sym}）
- **链**：{c.get('chain_name') or chain_label(c.get('chain'))}
- **合约地址**：`{c['address']}`

### 三、链上实时数据（DexScreener）
- **价格**：{fmt_price(c.get('price'))}
- **1h 涨跌**：{fnum(c.get('change_h1')):+.2f}%
- **1h 成交额**：{fmt_money(c.get('vol_h1'))} ／ **5m**：{fmt_money(c.get('vol_m5'))}
- **流动性**：{fmt_money(c.get('liq_usd'))}
- **市值**：{fmt_money(c.get('mcap')) if c.get('mcap') else '-'}

### 四、现在能做什么
1. 先把合约地址存好，是否已在欧易收录请以 App 实际搜索为准。
2. 可去 DexScreener 观察走势：
   [🔍 查看该币](https://dexscreener.com/{c.get('dex_chain')}/{c['address']})
3. 等收到「🆕 刚进欧易」正式推送后，再按其中的步骤在 App 买入。

### 五、重要提醒
- 预警来自链上热度（成交额/交易笔数/涨幅），**不等于**欧易已收录。
- 早期币风险极高，本条仅提前关注，**不构成买入建议**；尤慎貔貅/归零盘。
"""
    return title, desp


# =====================================================================
# 状态、额度、健康（都存 clock.json，workflow 会自动提交）
# =====================================================================

def read_state():
    return load_json(CLOCK_FILE, {})


def write_field(field, value):
    """只更新一个字段，保留其余（date/sent/warn_sent/warn_seen/health 互不覆盖）。"""
    c = read_state()
    c[field] = value
    save_json(CLOCK_FILE, c)


def load_okx_seen():
    """读取历史确认进欧易的币。返回 (set, err)；err 非空表示读取/解析失败。
    兼容格式：list[str] 或 {"keys":[str]} 或旧纯字符串列表；统一小写。
    文件不存在返回空集合、无错误（首次运行）。读取异常时绝不返回空集合冒充正常。"""
    if not os.path.exists(OKX_SEEN_FILE):
        return set(), None
    try:
        with open(OKX_SEEN_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception as e:
        return None, f"读取异常:{e}"
    keys = set()
    try:
        if isinstance(d, dict):
            seq = d.get("keys", [])
        elif isinstance(d, list):
            seq = d
        else:
            return None, "格式非法"
        for x in seq:
            if not isinstance(x, str):
                continue
            x = x.strip().lower()
            if x:
                keys.add(x)
    except Exception as e:
        return None, f"解析异常:{e}"
    return keys, None


def save_okx_seen(keys):
    """原子写入 okx_seen.json（临时文件+os.replace），避免写一半损坏历史。
    成功返回 True；任何异常返回 False 且不触碰原文件。"""
    tmp = OKX_SEEN_FILE + ".tmp"
    payload = {"keys": sorted({str(k).strip().lower() for k in keys if str(k).strip()})}
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, OKX_SEEN_FILE)
        return True
    except Exception as e:
        log(f"[okx_seen] 写入失败（历史未改动）:{e}")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False


def check_daily_limit():
    c = read_state()
    today = beijing_now().strftime("%Y-%m-%d")
    if c.get("date") != today:
        return 0, 0, today
    try:
        return int(c.get("sent", 0)), int(c.get("warn_sent", 0)), today
    except Exception:
        return 0, 0, today


def load_health():
    h = read_state().get("health", {})
    try:
        h["consecutive_fail"] = int(h.get("consecutive_fail", 0))
    except Exception:
        h["consecutive_fail"] = 0
    return h


def mark_run_failure(h, reason):
    h["consecutive_fail"] += 1
    h["last_fail"] = beijing_now().strftime("%Y-%m-%d %H:%M:%S")
    h["last_reason"] = str(reason)[:200]
    write_field("health", h)
    log(f"[健康] 连续失败 {h['consecutive_fail']}/{CONSECUTIVE_FAIL_ALERT} 次：{reason}")
    if h["consecutive_fail"] >= CONSECUTIVE_FAIL_ALERT and not h.get("alerted"):
        ok, _ = send_serverchan(
            "🚨 雷达异常",
            f"新币雷达连续 {h['consecutive_fail']} 次运行失败，请检查。\n\n"
            f"- 时间：{h['last_fail']}\n- 原因：{h['last_reason']}", log)
        if ok:
            h["alerted"] = True
            h["last_alert"] = h["last_fail"]
            write_field("health", h)


def mark_run_success(h):
    if h.get("consecutive_fail") or h.get("alerted"):
        log(f"[健康] 运行恢复，清除此前 {h.get('consecutive_fail', 0)} 次失败记录")
    write_field("health", {
        "consecutive_fail": 0, "alerted": False,
        "last_ok": beijing_now().strftime("%Y-%m-%d %H:%M:%S"), "last_reason": "",
    })


# =====================================================================
# 第二层：早期预警（独立函数，整体异常隔离）
# =====================================================================

def run_warning_layer(mode, warn_candidates, main_tokens, sent_today,
                      warn_sent_today, total_remain, main_pushed):
    """执行第二层预警，返回 (本轮预警推送数, warn_seen集合)。
    本函数吞掉所有异常：任何失败只记录日志并安全停止第二层，绝不影响第一层。"""
    pushed = 0
    warn_seen = set()
    try:
        log("---- 第二层 · 早期预警（收录状态未确认）----")

        # 1) 历史确认名单：读取失败 -> 停止第二层
        hist, err = load_okx_seen()
        if err:
            log(f"[预警·停止] 历史确认名单读取失败（{err}），本轮停止第二层预警")
            return 0, warn_seen
        if hist is None:
            log("[预警·停止] 历史确认名单不可用，本轮停止第二层预警")
            return 0, warn_seen

        # 2) 当前白名单：failed -> 停止第二层
        wl, status, detail = fetch_okx_whitelist()
        if status == "failed":
            log("[预警·停止] 白名单全部获取失败，本轮停止第二层预警（防止空白名单放行）")
            return 0, warn_seen

        # 3) 排除集合 = 当前白名单 ∪ 历史确认 ∪ 本轮第一层正式币
        main_keys = {t.get("key") for t in (main_tokens or []) if t.get("key")}
        exclude = set(wl) | set(hist) | main_keys
        log(f"[预警·排除] 当前白名单{len(wl)} + 历史确认{len(hist)} + 本轮正式{len(main_keys)} "
            f"= 排除 {len(exclude)} 个（status={status}）")

        # 4) 累积写回：把本轮成功拉到的白名单并入历史（失败 -> 停止第二层，历史不丢）
        merged = set(hist) | set(wl)
        if not save_okx_seen(merged):
            log("[预警·停止] 历史确认名单写入失败，本轮停止第二层预警（历史未被清空）")
            return 0, warn_seen

        # 5) 去重与热度筛选
        warn_seen = set(str(x).lower() for x in read_state().get("warn_seen", []))
        fresh_warn = []
        skip_in_okx = skip_seen = skip_heat = 0
        for c in warn_candidates:
            if c["key"] in exclude:
                skip_in_okx += 1
                continue
            if c["key"] in warn_seen:
                skip_seen += 1
                continue
            fired, reasons = check_warn_trigger(c)
            if not fired:
                skip_heat += 1
                continue
            c["warn_reasons"] = reasons
            c["coverage"] = status
            fresh_warn.append(c)
        log(f"[预警·筛选] 候选 {len(warn_candidates)} -> 触发 {len(fresh_warn)} 个"
            f"（已确认收录/正式排除 {skip_in_okx}，已预警 {skip_seen}，热度不足 {skip_heat}）")

        # 6) 额度（与阶段1一致：三重约束，正式优先）
        fresh_warn.sort(key=lambda x: -x.get("vol_h1", 0))
        remain_after_main = max(0, total_remain - main_pushed)
        warn_pool = max(0, DAILY_PUSH_LIMIT - RESERVE_FOR_MAIN) if DAILY_PUSH_LIMIT > 0 else 999
        warn_remain_pool = max(0, warn_pool - warn_sent_today)
        warn_remain_day = max(0, WARN_DAILY_LIMIT - warn_sent_today)
        warn_quota = min(WARN_MAX_PUSH_PER_RUN, warn_remain_day, warn_remain_pool, remain_after_main)
        log(f"[预警·额度] 预警池{warn_pool}(预留正式{RESERVE_FOR_MAIN})/单轮{WARN_MAX_PUSH_PER_RUN}"
            f"/池剩余{warn_remain_pool}/每日上限余{warn_remain_day}/共享剩余{remain_after_main}"
            f" -> 本轮可预警 {warn_quota}")

        # 7) 推送 / 试运行
        if mode == "dry":
            log("[预警·试运行] 待预警列表：")
            for c in fresh_warn[:10]:
                log(f"  {c['symbol']} | {c['chain_name']} | 1h额 {fmt_money(c['vol_h1'])} | "
                    f"1h涨 {c['change_h1']:+.1f}% | 笔数 {int(c['txns_h1'])} | 合约 {c['address'][:12]}…")
        else:
            for c in fresh_warn[:warn_quota]:
                title, desp = build_warn_message(c, c["warn_reasons"], c.get("coverage", "ok"))
                ok, why = send_serverchan(title, desp, log)
                if ok:
                    pushed += 1
                    warn_seen.add(c["key"])
                else:
                    log(f"[预警·推送] {c['symbol']} 未成功（{why}），本条不去重，下轮重试；停止本层")
                    break
            write_field("warn_seen", list(warn_seen)[-2000:])
        return pushed, warn_seen
    except Exception as e:
        log(f"[预警·隔离] 第二层内部异常，已安全停止（不影响第一层）：{e}")
        return pushed, warn_seen


# =====================================================================
# 主流程
# =====================================================================

def main():
    args = sys.argv[1:]
    mode = "dry" if "--dry" in args else ("test" if "--test" in args else "normal")
    h = load_health()

    if mode == "test":
        log("=== 测试推送模式 ===")
        ok, _ = send_serverchan("新币雷达·云端测试 ✅", "微信收到这条，说明推送通道正常。", log)
        log("测试完成：" + ("成功" if ok else "失败，请检查 SERVERCHAN_SENDKEY"))
        return

    log(f"=== 新币雷达开始（双层 | 正式窗口 {MAX_AGE_MINUTES} 分钟 | 模式：{mode}）===")

    # ---- 两层数据抓取 ----
    try:
        main_tokens, main_ok = fetch_okx_recent_tokens()
    except Exception as e:
        main_tokens, main_ok = [], False
        log(f"[正式·数据] 抓取异常：{e}")
    try:
        warn_candidates, warn_ok = fetch_dex_candidates()
    except Exception as e:
        warn_candidates, warn_ok = [], False
        log(f"[预警·数据] 抓取异常：{e}")

    if not (main_ok or warn_ok):
        mark_run_failure(h, "两层数据源均请求失败")
        log("[完成] 两层数据源均失败，结束")
        return
    mark_run_success(h)

    sent_today, warn_sent_today, today = check_daily_limit()
    used_today = sent_today + warn_sent_today
    # 共享额度：正式 + 预警合计，必须从总量里扣掉两者，不能只扣正式
    total_remain = max(0, DAILY_PUSH_LIMIT - used_today) if DAILY_PUSH_LIMIT > 0 else 999
    log(f"[额度] 今日已用 正式{sent_today}+预警{warn_sent_today}={used_today}，"
        f"共享上限 {DAILY_PUSH_LIMIT}，剩余 {total_remain}")

    results = {"main_pushed": 0, "warn_pushed": 0}

    # ---------- 第一层：正式推送 ----------
    log("---- 第一层 · 刚进欧易（正式）----")
    seen = set(str(x).lower() for x in load_json(SEEN_FILE, []))
    new = [t for t in main_tokens if t["key"] not in seen]
    log(f"[正式·去重] 未推送过 {len(new)} 个")
    checked = []
    for t in new:
        level, reasons = check_risk(t)
        t["risk_level"], t["risk_reasons"] = level, reasons
        if level == "danger":
            seen.add(t["key"])
            log(f"  [正式·拦截] {t['symbol']}：{'; '.join(reasons[:2])}")
            continue
        checked.append(t)
    checked.sort(key=lambda x: (x.get("age_min_raw", 9999), -fnum(x.get("liq"))))
    log("[正式·排序] 首次记录时间升序 + 流动性降序（未用涨幅）")
    main_quota = min(MAX_PUSH_PER_RUN, total_remain)
    log(f"[正式·额度] 本轮可推 {main_quota}")

    if mode == "dry":
        log("[正式·试运行] 待推列表：")
        for t in checked[:10]:
            log(f"  {t['symbol']} | {t['chain_name']} | {t['first_time']} | "
                f"{t['age_min']}分钟前 | 价 {fmt_price(t['price'])} | {t['risk_level']}")
    else:
        for t in checked[:main_quota]:
            title, desp = build_message(t)
            ok, why = send_serverchan(title, desp, log)
            if ok:
                results["main_pushed"] += 1
                seen.add(t["key"])   # 只有确认 code==0 才写入去重
            else:
                # 发送失败/未确认成功：不写 seen，下一轮仍会重试
                log(f"[正式·推送] {t['symbol']} 未成功（{why}），本条不去重，下轮重试；停止本层")
                break
        # 只保存成功推送过的 key（danger 拦截的 key 也在此集合中）
        save_json(SEEN_FILE, list(seen)[-3000:])

    # ---------- 第二层：早期预警（整体异常隔离，绝不影响第一层）----------
    warn_seen = set()  # 供末尾日志使用；隔离函数内会重新加载
    try:
        results["warn_pushed"], warn_seen = run_warning_layer(
            mode, warn_candidates, main_tokens, sent_today, warn_sent_today,
            total_remain, results["main_pushed"])
    except Exception as e:
        # 兜底：即便隔离函数自身有漏网异常，也绝不让第二层中断主流程
        log(f"[预警·隔离] 第二层未预期异常，已安全停止（不影响第一层）：{e}")

    # ---- 保存额度 ----
    if mode != "dry":
        write_field("date", today)
        write_field("sent", sent_today + results["main_pushed"])
        write_field("warn_sent", warn_sent_today + results["warn_pushed"])
    log(f"[完成] 正式 {results['main_pushed']} 条 + 预警 {results['warn_pushed']} 条；"
        f"累计记录 正式 {len(seen)} / 预警 {len(warn_seen)}")


if __name__ == "__main__":
    main()
