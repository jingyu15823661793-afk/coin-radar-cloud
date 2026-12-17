# -*- coding: utf-8 -*-
"""
新币雷达 - 欧易 DEX「刚录入」监控（云端版）
============================================
数据源只认用户手机/网页一致的主站接口：
    https://www.okx.com/priapi/v5/rubik/dex/web/rank

判定口径：
  1. 用 firstpt（欧易首次记录时间）判断「刚录入」，不用建池时间、不用涨幅榜。
  2. 只保留最近 MAX_AGE_MINUTES 分钟内首次记录的币，超时直接丢弃、不补推。
  3. honeypotRisk/freezeRisk/mintRisk 等字段先做貔貅、冻结、增发、控盘体检。
  4. 推送里显示欧易自己的价格、涨跌、流动性和合约地址。

- 无第三方依赖，只用 Python 标准库
- seen.json / clock.json 由 workflow 自动提交回仓库，跨运行去重、控每日额度
- SendKey 只从环境变量 SERVERCHAN_SENDKEY 读取
- 参数：--test 测推送，--dry 只扫描不推送
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

SEEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen.json")
CLOCK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "clock.json")

RANK_URL = "https://www.okx.com/priapi/v5/rubik/dex/web/rank"

# 欧易主站 DEX 榜单默认请求参数；rankBy=8 表示按 firstPriceTime 取候选。
# tokenAgeType=1 & tokenAgeMax=1 经实测是「首次记录后 1 小时内」，
# 再由本地 MAX_AGE_MINUTES 严格卡到 5 分钟，避免服务端参数粒度不够细。
RANK_PARAMS = {
    "categoryModuleId": 30,
    "uniqueKey": 30,
    "categoryType": 30,
    "rankBy": 8,
    "periodType": 4,
    "page": 1,
    "pageSize": 100,
    "chainId": "ALL",
    "tokenAgeMin": 0,
    "tokenAgeMax": 1,
    "tokenAgeType": 1,
    "inflowPeriod": 4,
    "changePeriod": 4,
    "tradeNumPeriod": 4,
    "txsPeriod": 4,
    "uniqueTraderPeriod": 4,
    "volumePeriod": 4,
    "mentionedPeriod": 4,
}

# 核心：只要「刚进入」的。超过 5 分钟即使后面暴涨也不追。
MAX_AGE_MINUTES = 5
MIN_LIQUIDITY = 1000          # 欧易榜单 liq 字段，低于此值不推
MAX_PUSH_PER_RUN = 5
DAILY_PUSH_LIMIT = 5          # Server酱免费版每天 5 条
MAX_PAGES = 3                 # 1 小时内候选多时最多翻 3 页

BJ_TZ = timezone(timedelta(hours=8))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

CHAIN_LABELS = {
    "1": "Ethereum", "501": "Solana", "8453": "Base",
    "196": "X Layer", "42161": "Arbitrum", "137": "Polygon",
    "56": "BNB Chain", "10": "Optimism", "43114": "Avalanche",
}


def beijing_now():
    return datetime.now(BJ_TZ)


def log(msg):
    print(f"[{beijing_now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def http_get_json(url, timeout=25, retries=4):
    last_err = None
    headers = {
        "User-Agent": UA,
        "Accept": "application/json",
        "Referer": "https://www.okx.com/zh-hans/markets/dex",
    }
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.build_opener().open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            last_err = e
            if i < retries - 1:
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


def chain_label(v):
    return CHAIN_LABELS.get(str(v), str(v or "未知链"))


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


def age_text(dt):
    m = age_minutes(dt)
    if m is None:
        return ""
    if m < 0:
        return "刚刚"
    if m < 1:
        return "刚刚"
    return f"{int(m)}分钟前"


def fetch_okx_recent_tokens():
    """从欧易主站 DEX 榜单拉取「1 小时内首次记录」的候选，再本地严卡 5 分钟。"""
    all_rows = []
    seen_key = set()

    for page in range(1, MAX_PAGES + 1):
        params = dict(RANK_PARAMS)
        params["page"] = page
        url = RANK_URL + "?" + urllib.parse.urlencode(params)
        try:
            d = http_get_json(url)
        except Exception as e:
            log(f"[数据] 第 {page} 页拉取失败: {e}")
            break
        if str(d.get("code")) != "0":
            log(f"[数据] 欧易返回异常 code={d.get('code')} msg={d.get('msg')}")
            break
        rows = ((d.get("data") or {}).get("marketListsTokenInfos") or [])
        log(f"[数据] 欧易主站 DEX 候选 第 {page} 页 {len(rows)} 条")
        for r in rows:
            ca = (r.get("ca") or "").strip()
            chain = str(r.get("chain") or "")
            if not ca or not chain:
                continue
            key = f"{chain}:{ca}"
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
        # 允许 1 分钟时钟误差；超过 5 分钟一律不要，不追涨、不补推。
        if m < -1 or m > MAX_AGE_MINUTES:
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
            "key": f"{chain}:{ca}",
            "chain": chain,
            "chain_name": r.get("chainName") or chain_label(chain),
            "address": ca,
            "symbol": r.get("smbl") or "未知",
            "name": r.get("fullName") or r.get("smbl") or "未知",
            "firstpt": r.get("firstpt") or "",
            "first_time": dt.strftime("%Y-%m-%d %H:%M:%S"),
            "age_min": max(0, int(m)),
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

    log(f"[筛选] 1小时内候选 {len(all_rows)} -> 最近 {MAX_AGE_MINUTES} 分钟刚录入 {len(fresh)} 个"
        f"（超时丢弃 {older}，无时间 {bad_time}）")
    return fresh


def fnum(v, default=0.0):
    try:
        return float(v)
    except Exception:
        return default


def check_risk(t):
    """按欧易自己的风险字段做拦截。返回 (level, label, detail_lines)。"""
    danger, warn, info = [], [], []

    if t.get("honeypot") == "1":
        danger.append("欧易标记：貔貅盘（买入后可能卖不出）")
    if t.get("freeze") == "1":
        danger.append("欧易标记：可冻结持仓")
    price = fnum(t.get("price"))
    change = fnum(t.get("change"))
    if price <= 0:
        danger.append("欧易显示价格已归零")
    if change <= -90:
        danger.append(f"欧易显示已暴跌 {change:.1f}%（疑似归零盘）")

    if t.get("mint") == "1":
        warn.append("欧易标记：可增发")
    top10 = fnum(t.get("top10"))
    dev = fnum(t.get("dev_hold"))
    bund = fnum(t.get("bund_hold"))
    susp = fnum(t.get("susp_hold"))
    if top10 >= 70:
        warn.append(f"前十地址持仓 {top10:.1f}%（控盘风险）")
    if dev >= 0.2:
        warn.append(f"开发地址持仓 {dev*100:.1f}%")
    if bund >= 0.1:
        warn.append(f"捆绑地址持仓 {bund*100:.1f}%")
    if susp >= 20:
        warn.append(f"可疑持仓 {susp:.1f}%")
    if str(t.get("open_source")) == "0":
        warn.append("合约未开源")
    try:
        riskl = int(t.get("riskl") or 0)
        if riskl >= 4:
            warn.append(f"欧易风险等级 {riskl}")
    except Exception:
        pass

    if t.get("tags"):
        info.append("欧易标签：" + "、".join(t["tags"][:6]))
    info.append(f"首次记录：{t['first_time']}（{t['age_min']} 分钟前）")

    if danger:
        return "danger", "🔴 高危·不推", danger + warn
    if warn:
        return "warn", "🟡 有风险·谨慎", warn + info
    return "safe", "🟢 欧易未标记异常", info


def build_message(t):
    sym = t.get("symbol") or "未知"
    name = t.get("name") or sym
    risk_level = t.get("risk_level", "unknown")
    risk_label = t.get("risk_label", "⚪ 未检测")
    risk_detail = t.get("risk_detail") or []
    emoji = {"safe": "🟢", "warn": "🟡", "danger": "🔴", "unknown": "⚪"}.get(risk_level, "⚪")

    title = f"🆕 刚进欧易 · {sym} · {t.get('age_min', 0)}分钟前"
    lines = [
        f"### 🆕 欧易 DEX 刚录入：{name} ({sym})",
        f"> ## {emoji} {risk_label}",
    ]
    for d in risk_detail[:8]:
        lines.append(f"> - {d}")
    lines += [
        "",
        f"**判定依据**：欧易主站 `firstpt` 首次记录时间，不是涨幅榜、不是建池时间。",
        f"**首次记录**：{t.get('first_time')}（{t.get('age_min')} 分钟前）",
        f"**链**：{t.get('chain_name') or chain_label(t.get('chain'))}",
        f"**欧易价格**：{fmt_price(t.get('price'))}",
        f"**欧易涨跌**：{fnum(t.get('change')):+.2f}%",
        f"**流动性**：{fmt_money(t.get('liq'))}",
    ]
    if t.get("mcap"):
        lines.append(f"**市值**：{fmt_money(t.get('mcap'))}")
    if t.get("vol24h"):
        lines.append(f"**24h 成交额**：{fmt_money(t.get('vol24h'))}")
    lines += [
        "",
        f"**合约**：`{t['address']}`",
        "",
        "---",
        "**📲 在欧易 App 买入（照着做）**：",
        "1. 复制上面合约地址",
        "2. 打开欧易 App → 行情 → DEX / 链上 → 兑换 → 顶部搜索框粘贴",
        "3. 选对链 → 先买 1–2U → 立刻试着卖一次，卖得掉再考虑加量",
        "",
        "[👉 打开欧易 DEX 榜单](https://www.okx.com/zh-hans/markets/dex)",
        "",
        "---",
        "**⏱ 买前 60 秒自查**：貔貅标记必须是「否」；已跌 90% 以上放弃；"
        "只投全亏也不心疼的钱，绝不追高、绝不 all in。",
    ]
    return title, "\n".join(lines)


def send_serverchan(title, desp, log_fn):
    key = (os.environ.get("SERVERCHAN_SENDKEY") or "").strip()
    if not key:
        log_fn("[推送] 未配置 SERVERCHAN_SENDKEY")
        return False
    try:
        data = urllib.parse.urlencode({"title": title, "desp": desp}).encode("utf-8")
        req = urllib.request.Request(
            f"https://sctapi.ftqq.com/{key}.send", data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": UA})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=20) as resp:
            result = resp.read().decode("utf-8")
        log_fn(f"[推送] Server酱返回: {result[:160]}")
        return True
    except Exception as e:
        log_fn(f"[推送] 失败: {e}")
        return False


def check_daily_limit():
    c = load_json(CLOCK_FILE, {})
    today = beijing_now().strftime("%Y-%m-%d")
    if c.get("date") != today:
        return 0, today
    try:
        return int(c.get("sent", 0)), today
    except Exception:
        return 0, today


def main():
    args = sys.argv[1:]

    if "--test" in args:
        log("=== 测试推送模式 ===")
        ok = send_serverchan("新币雷达·云端测试 ✅", "微信收到这条，说明推送通道正常。", log)
        log("测试完成：" + ("成功" if ok else "失败，请检查 SERVERCHAN_SENDKEY"))
        return

    seen = set(load_json(SEEN_FILE, []))
    log("=== 新币雷达开始（口径：欧易主站刚录入 5 分钟内）===")

    candidates = fetch_okx_recent_tokens()
    new = [t for t in candidates if t["key"] not in seen]
    log(f"[去重] 未推送过 {len(new)} 个")

    if MIN_LIQUIDITY > 0:
        before = len(new)
        new = [t for t in new if fnum(t.get("liq")) >= MIN_LIQUIDITY]
        log(f"[过滤] 流动性≥{fmt_money(MIN_LIQUIDITY)} 剩 {len(new)} 个（滤掉 {before-len(new)}）")

    checked = []
    for t in new:
        level, label, detail = check_risk(t)
        t["risk_level"], t["risk_label"], t["risk_detail"] = level, label, detail
        if level == "danger":
            seen.add(t["key"])
            log(f"  [拦截·高危] {t['symbol']}: {'; '.join(detail[:2])}")
            continue
        checked.append(t)

    # 越新越靠前；绝不用涨幅排序。
    checked.sort(key=lambda x: (x.get("age_min", 999), x.get("symbol", "")))

    sent_today, today = check_daily_limit()
    remain = max(0, DAILY_PUSH_LIMIT - sent_today) if DAILY_PUSH_LIMIT > 0 else 999
    quota = min(MAX_PUSH_PER_RUN, remain)
    log(f"[额度] 今日已推 {sent_today}/{DAILY_PUSH_LIMIT or '∞'}，本轮可推 {quota}")

    if "--dry" in args:
        log("[试运行] 不推送。待推列表：")
        for t in checked[:10]:
            log(f"  {t['symbol']} | {t['chain_name']} | {t['first_time']} | "
                f"{t['age_min']}分钟前 | 价 {fmt_price(t['price'])} | 涨跌 {t['change']}% | "
                f"流动性 {fmt_money(t['liq'])} | {t['risk_label']}")
        return

    pushed = 0
    for t in checked[:quota]:
        title, desp = build_message(t)
        if send_serverchan(title, desp, log):
            pushed += 1
            seen.add(t["key"])
        else:
            log(f"[推送] {t['symbol']} 失败，留待下轮重试")

    bump = load_json(CLOCK_FILE, {})
    save_json(CLOCK_FILE, {"date": today, "sent": sent_today + pushed})
    save_json(SEEN_FILE, list(seen)[-3000:])
    log(f"[完成] 本轮推送 {pushed} 条，累计记录 {len(seen)} 个币")


if __name__ == "__main__":
    main()
