# -*- coding: utf-8 -*-
"""
新币雷达 · Solana pump.fun 早期信号模块（只读 · 不交易）
========================================================
零成本方案：用 pumpdata.fun 免费 REST 接口（免 key）替代付费数据。

数据源：
  GET https://pumpdata.fun/launches/since.json?check=1
  - 每次带 since=上次位置 拉增量，天然适配 GitHub Actions 每5分钟短任务
  - 免费档：30次/5分钟/IP，300次/天/IP（每5分钟跑1次，远低于限额）
  - 直接带过滤字段：DEV历史发币数、bundle内幕占比、前10秒买家、DEV卖出等

设计原则（用户定调）：
  - 只信号+过滤+推送，绝不碰钱包/私钥/下单
  - 过滤优先于抢快：全网数据 pump.fun 92% 两小时内死，抢那几秒没意义
  - 独立模块，不动现有 V2.3 主雷达，零风险回退
  - 纯 Python 标准库，无需 pip 安装

模式：
  --dry   只扫描打印，不推送（默认）
  --live  真实推送（需 SERVERCHAN_SENDKEY）
"""
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "pump_state.json")   # 记录 since 游标 + 已推去重
SEEN_FILE = os.path.join(BASE_DIR, "pump_seen.json")

LAUNCHES_URL = "https://pumpdata.fun/launches/since.json"
UA = "Mozilla/5.0 (compatible; CoinRadarPump/1.0)"

# ===== 过滤门槛（宁缺毋滥，过滤优先）=====
# DEV 历史：发币太多且毕业率极低 = 流水线狗盘
MAX_DEV_LAUNCHES = 30          # DEV 历史发币 >30 且毕业率过低 → 拦截
MIN_DEV_GRAD_RATIO = 0.05      # DEV 毕业率 <5% → 惯犯（发一堆死币）
# 内幕/bundle：前10秒被打包控盘
MAX_BUNDLE_SHARE = 0.35        # 前10秒 bundle 供应占比 >35% → 拦截
MAX_EARLY_BUY_SHARE = 0.50     # 前10秒早期买入占比 >50% → 高度控盘，拦截
# DEV 行为
BLOCK_DEV_FULL_DUMP = True     # DEV 卖出所买 100% → 拦截
# 市值：过滤粉尘与已暴涨
MIN_MCAP_USD = 3000            # 市值 <$3000 太粉尘
MAX_MCAP_USD = 80000           # 市值 >$8万 已启动，不追
# 推送额度
DAILY_PUSH_LIMIT = 5
MAX_PUSH_PER_RUN = 2


def log(msg):
    ts = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def http_get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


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


def parse_launches(data):
    """把 columns/数组形式解析成 dict 列表。"""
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


def fnum(v, default=0.0):
    try:
        if v is None:
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def filter_coin(rec):
    """返回 (是否通过, 拦截原因)。过滤优先于抢快。"""
    sym = rec.get("symbol") or "?"
    mcap = fnum(rec.get("market_cap_usd_now"), 0)

    dev_launches = int(fnum(rec.get("deployer_launches_before"), 0))
    dev_grads = int(fnum(rec.get("deployer_graduations_before"), 0))
    bundle = fnum(rec.get("bundle_supply_share"), 0)
    early = fnum(rec.get("early_buy_share"), 0)
    dev_sold_ratio = fnum(rec.get("dev_sold_share_of_bought"), 0)
    grad_ratio = (dev_grads / dev_launches) if dev_launches > 0 else None

    # 市值缺失/为0：数据未就绪，拦截（dry 发现漏洞：0 被当假值跳过）
    if mcap <= 0:
        return False, "市值数据缺失"
    # DEV 惯犯①：发币多 + 毕业率极低
    if dev_launches >= MAX_DEV_LAUNCHES and grad_ratio is not None and grad_ratio < MIN_DEV_GRAD_RATIO:
        return False, f"DEV惯犯(发{dev_launches}币毕业{dev_grads})"
    # DEV 惯犯②：发币≥12 且毕业率=0（放宽：正常新DEV前几个币没毕业很常见；
    # 同名批量盘已由 dup_syms 拦，这条只抓真正的高产无毕业流水线）
    if dev_launches >= 12 and dev_grads == 0:
        return False, f"DEV流水线(发{dev_launches}币0毕业)"
    # bundle 内幕控盘
    if bundle > MAX_BUNDLE_SHARE:
        return False, f"bundle控盘({bundle:.0%})"
    # 前10秒高度集中
    if early > MAX_EARLY_BUY_SHARE:
        return False, f"early集中({early:.0%})"
    # DEV 全卖
    if BLOCK_DEV_FULL_DUMP and dev_sold_ratio >= 0.99:
        return False, "DEV清仓"
    # 市值区间
    if mcap < MIN_MCAP_USD:
        return False, f"市值过低(${mcap:.0f})"
    if mcap > MAX_MCAP_USD:
        return False, f"已启动(${mcap:.0f})不追"
    return True, "通过"


def fmt_coin(rec):
    sym = rec.get("symbol") or "?"
    mint = rec.get("mint") or ""
    mcap = fnum(rec.get("market_cap_usd_now"), 0)
    dev_l = int(fnum(rec.get("deployer_launches_before"), 0))
    dev_g = int(fnum(rec.get("deployer_graduations_before"), 0))
    bundle = fnum(rec.get("bundle_supply_share"), 0)
    early = fnum(rec.get("early_buy_share"), 0)
    buyers = rec.get("buyers_first_10s")
    buyers = int(fnum(buyers, 0)) if buyers is not None else "?"
    return (f"[{sym}] 市值${mcap:.0f} | DEV发{dev_l}毕{dev_g} | "
            f"bundle{bundle:.0%} | 前10秒{buyers}人/{early:.0%} | "
            f"https://pump.fun/coin/{mint}")


def main():
    args = sys.argv[1:]
    live = "--live" in args
    mode = "live" if live else "dry"
    log(f"=== pump.fun 早期信号模块启动（{mode}）===")

    state = load_json(STATE_FILE, {})
    seen = set(load_json(SEEN_FILE, []))
    last_since = state.get("since")

    params = {"check": "1"}
    if last_since:
        params["t"] = last_since
    url = LAUNCHES_URL + "?" + urllib.parse.urlencode(params)
    log(f"[拉取] {url}")

    try:
        data = http_get_json(url)
    except Exception as e:
        log(f"[错误] 拉取失败：{type(e).__name__} {e}")
        return

    recs = parse_launches(data)
    log(f"[数据] 本批 {len(recs)} 个 launch（count={data.get('count')}）")

    # 同名批量检测（dry 发现：FuckDario 连发6个同名币 = 流水线复制盘）
    sym_count = {}
    for rec in recs:
        s = str(rec.get("symbol") or "?").strip()
        sym_count[s] = sym_count.get(s, 0) + 1
    dup_syms = {s for s, n in sym_count.items() if n >= 3 and s != "?"}
    if dup_syms:
        log(f"[反刷量] 同名批量 {len(dup_syms)} 组：{', '.join(list(dup_syms)[:8])}")

    passed = []
    blocked_reasons = {}
    for rec in recs:
        mint = rec.get("mint")
        if not mint or mint in seen:
            continue
        if str(rec.get("symbol") or "?").strip() in dup_syms:
            blocked_reasons["同名批量"] = blocked_reasons.get("同名批量", 0) + 1
            seen.add(mint)
            continue
        ok, reason = filter_coin(rec)
        if ok:
            passed.append(rec)
        else:
            key = reason.split("(")[0].strip()
            blocked_reasons[key] = blocked_reasons.get(key, 0) + 1
        seen.add(mint)

    log(f"[过滤] 通过 {len(passed)} / {len(recs)}；拦截分布：{blocked_reasons}")

    # dry：打印前若干个通过项
    if mode == "dry":
        for rec in passed[:15]:
            log("  ✅ " + fmt_coin(rec))
        if len(passed) > 15:
            log(f"  ...另有 {len(passed)-15} 个")
    else:
        # live：推送（复用 Server酱 + V2.3 的每日额度，共用 clock.json 记账）
        from radar import send_serverchan, check_daily_limit, write_field
        sent_today, today = check_daily_limit()
        quota = min(MAX_PUSH_PER_RUN, max(0, DAILY_PUSH_LIMIT - sent_today))
        pushed = 0
        for rec in passed[:quota]:
            title = f"pump早期信号 · {rec.get('symbol') or '?'}"
            desp = fmt_coin(rec) + "\n\n⚠️ 高风险，仅供参考，非投资建议。自行判断，风险自负。"
            ok, why = send_serverchan(title, desp, log)
            if ok:
                pushed += 1
                log(f"[推送] 已推 {rec.get('symbol')}")
            else:
                log(f"[推送] 失败：{why}")
                break
        if pushed:
            # 关键：写回 clock.json，与 V2.3 共用每日5条额度，绝不突破用户约束
            write_field("sent", sent_today + pushed)
            write_field("date", today)
            log(f"[额度] 已记账：今日 {sent_today + pushed}/{DAILY_PUSH_LIMIT}")
        log(f"[完成] 推送 {pushed} 条")

    # 更新游标：用响应的 next_since，避免漏/重
    new_since = data.get("next_since")
    if new_since:
        state["since"] = new_since
        state["last_run"] = datetime.now(timezone.utc).isoformat()
        save_json(STATE_FILE, state)
        save_json(SEEN_FILE, sorted(seen)[-3000:])
        log(f"[游标] since 更新为 {new_since}")
    else:
        log("[游标] 未拿到 next_since，本轮不更新（下轮可能重复，靠 seen 去重）")


if __name__ == "__main__":
    main()
