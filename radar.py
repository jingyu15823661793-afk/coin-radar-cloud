# -*- coding: utf-8 -*-
"""
新币雷达 - 欧易 DEX 刚录入监控（云端版）
=========================================

数据来源：欧易主站 DEX 榜单接口
    https://www.okx.com/priapi/v5/rubik/dex/web/rank

核心原则：
    只推「刚进入欧易」的币。以欧易自己的 firstpt（首次记录时间）为准，
    只保留最近 MAX_AGE_MINUTES 分钟内首次记录的币；超时的币一律丢弃，
    不推送、不补推、不追涨。排序只按「越新越优先」，其次按流动性，
    绝不按涨幅排序。

推送前按欧易自身风险字段做分级体检，高危直接拦截，风险项醒目标注。

- 仅用 Python 标准库，无第三方依赖
- seen.json / clock.json 由 workflow 自动提交回仓库；健康状态并入 clock.json
- SendKey 只从环境变量 SERVERCHAN_SENDKEY 读取
- 运行模式：normal（默认）、--dry（只扫描不推送）、--test（测推送通道）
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
SEEN_FILE = os.path.join(BASE_DIR, "seen.json")
CLOCK_FILE = os.path.join(BASE_DIR, "clock.json")
# 健康状态并入 clock.json（workflow 已提交回仓库，无需改动 workflow 文件）
HEALTH_FILE = CLOCK_FILE

RANK_URL = "https://www.okx.com/priapi/v5/rubik/dex/web/rank"

# 服务端先取约 1 小时候选，本地再严格过滤。
RANK_PARAMS = {
    "categoryModuleId": 30,
    "uniqueKey": 30,
    "categoryType": 30,
    "rankBy": 8,            # 按首次记录时间取候选
    "periodType": 4,
    "page": 1,
    "pageSize": 100,
    "chainId": "ALL",
    "tokenAgeMin": 0,
    "tokenAgeMax": 1,       # 服务端候选窗口：约 1 小时
    "tokenAgeType": 1,
    "inflowPeriod": 4,
    "changePeriod": 4,
    "tradeNumPeriod": 4,
    "txsPeriod": 4,
    "uniqueTraderPeriod": 4,
    "volumePeriod": 4,
    "mentionedPeriod": 4,
}

# ---- 时间窗口 ----
MAX_AGE_MINUTES = 8           # 只推 8 分钟内首次记录的币
CLOCK_SKEW_MINUTES = 1.5      # 允许的时钟误差（分钟）
MAX_PAGES = 3                 # 候选多时最多翻页数

# ---- 风控阈值：直接拦截（不推）----
BLOCK_HONEYPOT = "1"          # honeypotRisk
BLOCK_FREEZE = "1"            # freezeRisk
BLOCK_PRICE_MAX = 0           # price <= 0
BLOCK_CHANGE_MIN = -80        # change <= -80%
BLOCK_LIQ_MIN = 1500          # liq < 1500
BLOCK_TOP10_MIN = 75          # top10HoldRto >= 75（百分比）
BLOCK_DEV_MIN = 0.25          # devHoldRto >= 0.25（比例）

# ---- 风控阈值：黄色警告（可推但醒目标注）----
WARN_MINT = "1"               # mintRisk
WARN_TOP10_MIN = 60           # top10HoldRto >= 60（百分比）
WARN_DEV_MIN = 0.15           # devHoldRto >= 0.15（比例）
WARN_BUND_MIN = 0.08          # bundHoldRto >= 0.08（比例）
WARN_SUSP_MIN = 15            # suspHoldRto >= 15（百分比）
WARN_OPEN_SOURCE = "0"        # openSource
WARN_RISKL_MIN = 3            # riskl >= 3

# ---- 额度 ----
MAX_PUSH_PER_RUN = 5          # 单轮最多推 5 条
DAILY_PUSH_LIMIT = 5          # Server酱免费版每天 5 条（只统计币种推送）

# ---- 网络与容错 ----
HTTP_TIMEOUT = 25
HTTP_RETRIES = 1              # 请求失败后重试 1 次（共 2 次尝试）
CONSECUTIVE_FAIL_ALERT = 3    # 连续 N 次运行失败发「雷达异常」提醒

BJ_TZ = timezone(timedelta(hours=8))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

# 欧易 DEX 常见链 ID 映射；未收录的链直接显示 ID。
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
    headers = {
        "User-Agent": UA,
        "Accept": "application/json",
        "Referer": "https://www.okx.com/zh-hans/markets/dex",
    }
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.build_opener().open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            last_err = e
            if attempt < retries:
                log(f"[网络] 第 {attempt + 1} 次请求失败，重试一次：{e}")
                time.sleep(1.5)
    raise last_err


def send_serverchan(title, desp, log_fn):
    """Server酱微信推送。返回是否成功。"""
    key = (os.environ.get("SERVERCHAN_SENDKEY") or "").strip()
    if not key:
        log_fn("[推送] 未配置 SERVERCHAN_SENDKEY")
        return False
    try:
        data = urllib.parse.urlencode({"title": title, "desp": desp}).encode("utf-8")
        req = urllib.request.Request(
            f"https://sctapi.ftqq.com/{key}.send",
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": UA},
        )
        # 推送通道不走系统代理，避免代理波动影响微信到达。
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=20) as resp:
            result = resp.read().decode("utf-8")
        log_fn(f"[推送] Server酱返回: {result[:160]}")
        return True
    except Exception as e:
        log_fn(f"[推送] 失败: {e}")
        return False


# =====================================================================
# 工具函数
# =====================================================================

def fnum(v, default=0.0):
    try:
        return float(v)
    except Exception:
        return default


def chain_label(v):
    """返回链名称；未收录的链显示 ID。"""
    s = str(v) if v not in (None, "") else ""
    if not s:
        return "未知链"
    return CHAIN_LABELS.get(s, f"链ID:{s}")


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
    """firstpt 是毫秒时间戳，返回北京时间 datetime。"""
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


# =====================================================================
# 数据抓取与筛选
# =====================================================================

def fetch_okx_recent_tokens():
    """
    从欧易主站 DEX 榜单拉取约 1 小时内的候选，本地严格过滤到 8 分钟内。
    返回 (fresh_tokens, api_ok)：api_ok 表示至少一次请求成功拿到合法响应。
    """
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
            log(f"[数据] 第 {page} 页请求失败：{e}")
            continue
        if str(d.get("code")) != "0":
            log(f"[数据] 欧易返回异常 code={d.get('code')} msg={d.get('msg')}")
            continue

        api_ok = True
        rows = ((d.get("data") or {}).get("marketListsTokenInfos") or [])
        log(f"[数据] 欧易主站候选 第 {page} 页 {len(rows)} 条")
        for r in rows:
            ca = (r.get("ca") or "").strip()
            chain = str(r.get("chain") or "")
            if not ca or not chain:
                continue
            key = f"{chain}:{ca}".lower()   # 去重键统一小写
            if key in seen_key:
                continue
            seen_key.add(key)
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
        # 允许 ±CLOCK_SKEW_MINUTES 的时钟误差，超过 8 分钟一律丢弃。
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
            "key": f"{chain}:{ca}".lower(),
            "chain": chain,
            "chain_name": r.get("chainName") or chain_label(chain),
            "address": ca,
            "symbol": r.get("smbl") or "未知",
            "name": r.get("fullName") or r.get("smbl") or "未知",
            "firstpt": r.get("firstpt") or "",
            "first_time": dt.strftime("%Y-%m-%d %H:%M:%S"),
            "age_min": max(0, int(m)),
            "age_min_raw": max(0.0, m),
            "price": r.get("price") or "",
            "change": r.get("change") or "",
            "liq": r.get("liq") or 0,
            "mcap": r.get("mcap") or "",
            "vol24h": r.get("vol24h") or "",
            "high24h": r.get("high24h") or "",
            "low24h": r.get("low24h") or "",
            "open24h": r.get("open24h") or "",
            "honeypot": str(r.get("honeypotRisk") or "0"),
            "freeze": str(r.get("freezeRisk") or "0"),
            "mint": str(r.get("mintRisk") or "0"),
            "riskconl": r.get("riskconl"),
            "riskl": r.get("riskl"),
            "open_source": str(r.get("openSource") or ""),
            "top10": r.get("top10HoldRto") or "",
            "dev_hold": r.get("devHoldRto") or "",
            "bund_hold": r.get("bundHoldRto") or "",
            "susp_hold": r.get("suspHoldRto") or "",
            "tags": tags,
        })

    log(f"[筛选] 约1小时候选 {len(all_rows)} -> 最近 {MAX_AGE_MINUTES} 分钟刚录入 "
        f"{len(fresh)} 个（超时丢弃 {older}，时间无效 {bad_time}）")
    return fresh, api_ok


# =====================================================================
# 风控
# =====================================================================

def check_risk(t):
    """
    分级体检，返回 (level, reasons)。
    level: 'danger' 直接拦截 / 'warn' 可推但需标注 / 'safe' 正常。
    """
    danger, warn = [], []

    # ---- 直接拦截 ----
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

    # ---- 黄色警告（与拦截同一字段时避免重复提示）----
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

    if t.get("tags"):
        info = "欧易标签：" + "、".join(t["tags"][:6])
    else:
        info = "欧易未标记异常标签"
    if danger:
        return "danger", danger + warn
    if warn:
        return "warn", warn + [info]
    return "safe", [info]


# =====================================================================
# 推送内容
# =====================================================================

def build_message(t):
    """按标准结构生成 Server酱 Markdown，返回 (title, desp)。"""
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
- **24h 成交额**：{fmt_money(t.get('vol24h')) if t.get('vol24h') else '-'}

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
# 状态与额度
# =====================================================================

def read_state():
    """clock.json 同时承载每日额度(date/sent)与健康状态(health)。"""
    return load_json(CLOCK_FILE, {})


def write_health(h):
    """只更新 health 字段，保留 date/sent，避免相互覆盖。"""
    c = read_state()
    c["health"] = h
    save_json(CLOCK_FILE, c)


def write_daily(today, sent):
    """只更新 date/sent，保留 health 字段。"""
    c = read_state()
    c["date"] = today
    c["sent"] = sent
    save_json(CLOCK_FILE, c)


def check_daily_limit():
    """返回 (今日已推币种数, 今天日期)。"""
    c = read_state()
    today = beijing_now().strftime("%Y-%m-%d")
    if c.get("date") != today:
        return 0, today
    try:
        return int(c.get("sent", 0)), today
    except Exception:
        return 0, today


def load_health():
    h = read_state().get("health", {})
    try:
        h["consecutive_fail"] = int(h.get("consecutive_fail", 0))
    except Exception:
        h["consecutive_fail"] = 0
    return h


def mark_run_failure(h, reason):
    """记录一次失败；达到阈值时发一次异常提醒（同一连续失败周期只提醒一次）。"""
    h["consecutive_fail"] += 1
    h["last_fail"] = beijing_now().strftime("%Y-%m-%d %H:%M:%S")
    h["last_reason"] = str(reason)[:200]
    write_health(h)
    log(f"[健康] 连续失败 {h['consecutive_fail']}/{CONSECUTIVE_FAIL_ALERT} 次：{reason}")
    if h["consecutive_fail"] >= CONSECUTIVE_FAIL_ALERT and not h.get("alerted"):
        ok = send_serverchan(
            "🚨 雷达异常",
            f"新币雷达连续 {h['consecutive_fail']} 次运行失败，请检查。\n\n"
            f"- 时间：{h['last_fail']}\n- 原因：{h['last_reason']}",
            log,
        )
        if ok:
            h["alerted"] = True
            h["last_alert"] = h["last_fail"]
            write_health(h)


def mark_run_success(h):
    """记录一次成功；此前若有失败计数则清零。"""
    if h.get("consecutive_fail") or h.get("alerted"):
        log(f"[健康] 运行恢复，清除此前 {h.get('consecutive_fail', 0)} 次失败记录")
    write_health({
        "consecutive_fail": 0,
        "alerted": False,
        "last_ok": beijing_now().strftime("%Y-%m-%d %H:%M:%S"),
        "last_reason": "",
    })


# =====================================================================
# 主流程
# =====================================================================

def main():
    args = sys.argv[1:]
    mode = "dry" if "--dry" in args else ("test" if "--test" in args else "normal")
    h = load_health()

    if mode == "test":
        log("=== 测试推送模式 ===")
        ok = send_serverchan(
            "新币雷达·云端测试 ✅",
            "微信收到这条，说明推送通道正常。",
            log,
        )
        log("测试完成：" + ("成功" if ok else "失败，请检查 SERVERCHAN_SENDKEY"))
        # 测试模式不涉及榜单抓取，不计入健康检查。
        return

    log(f"=== 新币雷达开始（模式：{mode}，刚录入窗口：{MAX_AGE_MINUTES} 分钟）===")

    # ---- 抓取 ----
    try:
        candidates, api_ok = fetch_okx_recent_tokens()
        if not api_ok:
            raise RuntimeError("榜单接口所有请求均未返回合法数据")
    except Exception as e:
        mark_run_failure(h, e)
        log("[完成] 本轮抓取失败，结束")
        return
    mark_run_success(h)

    # ---- 去重（历史 key 统一小写）----
    seen = set(str(x).lower() for x in load_json(SEEN_FILE, []))
    new = [t for t in candidates if t["key"] not in seen]
    log(f"[去重] 未推送过 {len(new)} 个")

    # ---- 风控分级 ----
    checked = []
    for t in new:
        level, reasons = check_risk(t)
        t["risk_level"], t["risk_reasons"] = level, reasons
        if level == "danger":
            seen.add(t["key"])   # 高危不再重复检查
            log(f"  [拦截] {t['symbol']}：{'; '.join(reasons[:2])}")
            continue
        checked.append(t)
    log(f"[风控] 高危拦截 {len(new) - len(checked)} 个，可推 {len(checked)} 个")

    # ---- 排序：越新越优先，其次流动性降序；不用涨幅 ----
    checked.sort(key=lambda x: (x.get("age_min_raw", 9999), -fnum(x.get("liq"))))
    log("[排序] 已按首次记录时间升序 + 流动性降序排列（未使用涨幅）")

    # ---- 额度 ----
    sent_today, today = check_daily_limit()
    remain = max(0, DAILY_PUSH_LIMIT - sent_today) if DAILY_PUSH_LIMIT > 0 else 999
    quota = min(MAX_PUSH_PER_RUN, remain)
    log(f"[额度] 今日已推 {sent_today}/{DAILY_PUSH_LIMIT or '∞'}，本轮可推 {quota}")

    # ---- 试运行 ----
    if mode == "dry":
        log("[试运行] 不推送。待推列表：")
        for t in checked[:10]:
            log(f"  {t['symbol']} | {t['chain_name']} | {t['first_time']} | "
                f"{t['age_min']}分钟前 | 价 {fmt_price(t['price'])} | "
                f"涨跌 {fnum(t['change']):+.2f}% | 流动性 {fmt_money(t['liq'])} | "
                f"{t['risk_level']}")
        return

    # ---- 推送 ----
    pushed = 0
    for t in checked[:quota]:
        title, desp = build_message(t)
        if send_serverchan(title, desp, log):
            pushed += 1
            seen.add(t["key"])
        else:
            log(f"[推送] {t['symbol']} 失败，留待下轮重试")
            break   # 推送通道异常时不再继续消耗剩余额度

    write_daily(today, sent_today + pushed)
    save_json(SEEN_FILE, list(seen)[-3000:])
    log(f"[完成] 本轮推送 {pushed} 条，累计记录 {len(seen)} 个币")


if __name__ == "__main__":
    main()
