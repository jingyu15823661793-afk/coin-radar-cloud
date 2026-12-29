# -*- coding: utf-8 -*-
"""新币雷达 v5.2 —— 两阶段确认系统（2026-12-29 用户拍板「改」）

为什么换规则（46.8 小时、108,075 个全量新币实证，含前 60% 挖规则 / 后 40% 纯前向验证）：
  v5.1「10分持有人>=30 即推」在可执行口径下期望只有 0.89~0.94（四段全亏），线上 300 条真实
  推送 1 小时中位 0.44x、91% 止损或归零。「持有人>=30」是庄家派发的痕迹，不是热度。
  真正有区分度的是「买入之后人还在不在进来」：15 分持有人比 10 分增 >=50%，且 15 分价没跌破
  10 分价。配合真实成交过滤（10 分交易人数>=10、非对倒、非流水线部署者），可执行期望 1.21
  （扣 5% 成本 1.15），四段 1.13/0.95/1.23/1.41，放行约 34 条/天。
  只粗筛不确认是 0.97（不赚钱），所以 15 分确认是必须的一步，不能省。

规则单一真源=本文件顶部常量：
  节奏：出生第 5 分记价 -> 第 10 分粗筛（只进候选池，不推）-> 第 15 分确认（满足才推）
  第 10 分粗筛（全部满足）：
    ① 非 1 秒买光（same_second==1 才挡）；② 第 5 分市值 >= 1000U；③ 第 10 分市值 >= 1000U；
    ④ 第 10 分持有人 >= 10；⑤ 第 10 分交易人数 >= 10；⑥ 非对倒（双边量占比<0.99 且双向钱包占比<0.95）；
    ⑦ 非流水线部署者（历史发币数 < 50）。
  第 15 分确认（全部满足）：
    ① 15 分持有人 >= 1.5 × 10 分持有人；② 15 分市值 >= 10 分市值。
  推送时写明退出纪律：相对 15 分市值 -20% 止损 / +50% 止盈 / 满 30 分钟无条件退出。
  推后跟踪：第 20/25/30 分核对退出信号，再在 1h/6h/24h 各记一次真实价（写 v5_follow.jsonl）。

半自动模式（默认就是影子，不会真推）：
  python v5_radar.py --shadow   影子：粗筛/确认/退出/跟踪全跑、只写日志（v5_shadow.jsonl 等），
                                不发微信、不写 v4_push_log.jsonl。radar.yml 当前跑这个。
  python v5_radar.py --live     真推：必须同时设 V5_PUSH_ENABLED=1，否则自动降级为 --shadow。
                                带自动熔断：最近 50 条 1h 跟踪破发率 >80% 或平均 <0.95 自动停推。
  python v5_radar.py --dry      只打印，不写状态不写日志（本地测试用）。

数据来源（只读免费接口，不登录 OKX、不交易；Key 走环境变量 PDK，没有就退 PTKEY）：
  /launches/since.json?since=&price=1  -> 新币 + launch 字段（部署者历史发币数等，列随返回给）
  /now/{mint}.json                     -> market_cap_usd / curve_progress / holders / volume / flow
  /coin?q={mint}                       -> 仅确认通过时取币名（取不到用合约前6位）
  data_warehouse/self_mcap5.jsonl      -> 第5分市值兜底
  data_warehouse/self_grad.jsonl       -> 仅用于查 same_second==1

落叶归仓（沿用已受跟踪的旧状态文件，云端每5分钟自动回写）：
  v4_seen.json          -> {"_v5":true,"since":...,"watch":{...},"follow":{...}}
  v4_radar_status.json  -> 运行体检（mode/paused/breaker/计数）
  v4_push_log.jsonl     -> 只在真推时写（lane=v5, rules_version=v5.2-..., price_basis=v5_mcap15）
  v5_follow.jsonl       -> 真推的 20/25/30分/1h/6h/24h 跟踪
  v5_shadow.jsonl       -> 影子事件（粗筛通过/确认结果/退出信号，含 src=shadow|live）
  v5_shadow_follow.jsonl-> 影子的跟踪记录
  v5_daily_report.json  -> 每日可执行口径汇总（v5_daily_report.py 生成）

用法: python v5_radar.py --shadow | --live | --dry
"""
import os
import sys
import json
import time
import datetime
import urllib.parse
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
from radar import push_notify  # 复用统一微信通道（主 Server酱 / 备 PushPlus）

# ======================= 规则单一真源（阈值只改这里） =======================
VERSION = "v5.2-20261229"
SLOT5_S = 300.0            # 出生第5分：记价
SLOT10_S = 600.0           # 出生第10分：粗筛（只进候选池）
SLOT15_S = 900.0           # 出生第15分：确认，满足才推
TOL_S = 155.0              # 采样口径：|age-档位|<=155s 才记该档

# 阶段一 第10分粗筛
MIN_MCAP5 = 1000.0         # 第5分市值下限
MIN_MCAP10 = 1000.0        # 第10分市值下限
MIN_HOLDERS10 = 10         # 第10分持有人数下限
MIN_TRADERS10 = 10         # 第10分交易人数下限（真实成交过滤）
MAX_V2S = 0.99             # 双边量占比 >=0.99 视为对倒/刷量
MAX_V2W = 0.95             # 双向钱包占比 >=0.95 视为对倒
MAX_DEP_LAUNCHES = 50      # 部署者历史发币数 >=50 视为流水线

# 阶段二 第15分确认
CONFIRM_HOLDER_GROWTH = 1.5  # 15分持有人 >= 1.5 × 10分持有人

# 退出纪律（写进推送；跟踪 20/25/30 分自动核对）
EXIT_STOP = 0.8            # 相对 15 分市值 -20% 止损
EXIT_TAKE = 1.5            # 相对 15 分市值 +50% 止盈
EXIT_DEADLINE_S = 1800     # 满 30 分钟无条件退出

# 推后跟踪
FOLLOW_AGES = (1200, 1500, 1800, 3600, 6 * 3600, 24 * 3600)  # 20/25/30分 + 1h/6h/24h
SMALL_FOLLOW_MAX = 1800    # <=30 分属于退出核对档
SMALL_GRACE_S = 250        # 小档宽限（每5分钟一轮 + 延迟余量）
BIG_GRACE_S = 900          # 大档宽限
FOLLOW_TTL_S = 27 * 3600   # 跟踪记录保留 27 小时

# 自动熔断（仅 live 生效）
BREAKER_MIN = 30           # 至少 30 条 1h 结果才评估
BREAKER_WINDOW = 50        # 看最近 50 条
BREAKER_BREAK_RATE = 0.80  # 破发（<=0.8x）比例超过 80% 熔断
BREAKER_MEAN = 0.95        # 或平均倍数低于 0.95 熔断
# ===========================================================================

STATE_FILE = os.path.join(BASE, "v4_seen.json")
STATUS_FILE = os.path.join(BASE, "v4_radar_status.json")
LOG_FILE = os.path.join(BASE, "v4_push_log.jsonl")
FOLLOW_LOG = os.path.join(BASE, "v5_follow.jsonl")
SHADOW_LOG = os.path.join(BASE, "v5_shadow.jsonl")
SHADOW_FOLLOW = os.path.join(BASE, "v5_shadow_follow.jsonl")
SELF_MCAP5_FILE = os.path.join(BASE, "data_warehouse", "self_mcap5.jsonl")
SELF_GRAD_FILE = os.path.join(BASE, "data_warehouse", "self_grad.jsonl")
URL_LAUNCHES = "https://pumpdata.fun/launches/since.json?since={since}&price=1"
URL_NOW = "https://pumpdata.fun/now/{mint}.json"
URL_COIN = "https://pumpdata.fun/coin?q={mint}"

KEY = (os.environ.get("PDK") or os.environ.get("PTKEY") or "").strip()
HEAD = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
if KEY:
    HEAD["x-api-key"] = KEY
TZ = datetime.timezone(datetime.timedelta(hours=8))

FIRST_LOOKBACK_S = 1200    # 首次运行/水位丢失时往前看 20 分钟
WATCH_TTL_S = 1600         # watch 保留出生 26.7 分钟内的币（15分档最晚到 1055 秒）
MAX_NOW_CALLS = 900        # 单轮最多 /now 调用数
TIME_BUDGET_S = 170        # 单轮抓取时间预算
WORKERS = 10
MAX_PAGES = 30
MODE_LABEL = {"dry": "试运行", "shadow": "影子（只记账不推送）", "live": "实时推送"}


def f(v):
    try:
        if v is None or v == "":
            return None
        x = float(v)
        return None if x != x else x
    except Exception:
        return None


def today_cn():
    return datetime.datetime.now(TZ).strftime("%Y-%m-%d")


def fmt_money(v):
    v = f(v)
    if v is None:
        return "-"
    return "$%.0f" % v


def http_get(url, timeout=15, tries=2, quiet=False):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=HEAD)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "ignore"))
        except urllib.error.HTTPError as e:
            last = "HTTP %s" % e.code
            if e.code in (401, 403, 404):
                break
        except Exception as e:
            last = "%s: %s" % (type(e).__name__, str(e)[:80])
        time.sleep(0.4 * (i + 1))
    if not quiet:
        print("  [抓取失败] %s -> %s" % (url.split("?")[0][-60:], last), flush=True)
    return None


def parse_mode():
    """--live 必须配合 V5_PUSH_ENABLED=1，否则自动降级影子，防误推。"""
    if "--dry" in sys.argv:
        return "dry"
    if "--live" in sys.argv:
        return "live" if os.environ.get("V5_PUSH_ENABLED", "0").strip() == "1" else "shadow"
    if "--shadow" in sys.argv:
        return "shadow"
    return "dry"


# ---------------------------- 状态 ----------------------------

def new_state(now):
    return {"_v5": True, "since": int(now) - FIRST_LOOKBACK_S, "watch": {}, "follow": {},
            "day": today_cn(), "pushed_today": 0, "pass_today": 0, "judged_today": 0,
            "shadow_pass_today": 0, "conf_today": 0}


def load_state(now):
    st = None
    if os.path.exists(STATE_FILE):
        try:
            st = json.load(open(STATE_FILE, encoding="utf-8"))
        except Exception:
            st = None
    if not isinstance(st, dict) or not st.get("_v5"):
        print("[状态] v4_seen.json 为旧版格式或无文件，按新系统 v5 重置", flush=True)
        return new_state(now)
    st.setdefault("watch", {})
    st.setdefault("follow", {})
    # v5.2 切换清理：v5.1 留下的 watch（带 judged 字段、按旧规则判过）与 follow（无 src 字段）不再沿用，
    # 否则旧币会在 20 分钟后被新规则"补推"、旧跟踪记录会混进 v5.2 日志。
    st["watch"] = {m: w for m, w in st["watch"].items() if "judged" not in w}
    st["follow"] = {m: fo for m, fo in st["follow"].items() if isinstance(fo, dict) and fo.get("src")}
    st.setdefault("since", int(now) - FIRST_LOOKBACK_S)
    st.setdefault("day", today_cn())
    if st["day"] != today_cn():
        st["day"] = today_cn()
        st["pushed_today"] = 0
        st["pass_today"] = 0
        st["judged_today"] = 0
        st["shadow_pass_today"] = 0
        st["conf_today"] = 0
    for k in ("pushed_today", "pass_today", "judged_today", "shadow_pass_today", "conf_today"):
        st.setdefault(k, 0)
    return st


def save_state(st):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(st, fp, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, STATE_FILE)


def save_status(info):
    try:
        tmp = STATUS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(info, fp, ensure_ascii=False, indent=1)
        os.replace(tmp, STATUS_FILE)
    except Exception as e:
        print("  [状态写入失败] %s" % e, flush=True)


def load_same_second_set():
    """读到过 same_second==1 的币（毕业记录里的1秒买光）。"""
    out = set()
    if not os.path.exists(SELF_GRAD_FILE):
        return out
    try:
        for line in open(SELF_GRAD_FILE, encoding="utf-8", errors="ignore"):
            try:
                r = json.loads(line)
            except Exception:
                continue
            if int(r.get("same_second") or 0) == 1 and r.get("mint"):
                out.add(r["mint"])
    except Exception:
        pass
    return out


def load_self_mcap5():
    """自记第5分真价（兜底）：mint -> mcap5_usd，取最近24小时最后一条。"""
    out = {}
    if not os.path.exists(SELF_MCAP5_FILE):
        return out
    now = time.time()
    try:
        for line in open(SELF_MCAP5_FILE, encoding="utf-8", errors="ignore"):
            try:
                r = json.loads(line)
            except Exception:
                continue
            if now - float(r.get("recorded_at") or 0) > 24 * 3600:
                continue
            v = f(r.get("mcap5_usd"))
            if v is None or not r.get("mint"):
                continue
            out[r["mint"]] = v
    except Exception:
        pass
    return out


# ---------------------------- 抓取 ----------------------------

def pull_launches(st, now):
    """增量拉新币（翻页不重不漏），登记 mint+created 与 launch 字段（部署者历史等）。"""
    added = 0
    pages = 0
    while pages < MAX_PAGES:
        d = http_get(URL_LAUNCHES.format(since=int(st["since"])))
        if not isinstance(d, dict):
            break
        pages += 1
        if d.get("tables_as_of"):
            st["_tables_as_of"] = d.get("tables_as_of")
        cols = d.get("columns") or []

        def ci(name):
            return cols.index(name) if name in cols else None

        mi = ci("mint") if ci("mint") is not None else 0
        cci = ci("created") if ci("created") is not None else 1
        dli = ci("deployer_launches_before")
        bsi = ci("bundle_supply_share")
        sri = ci("source")
        for row in d.get("launches") or []:
            if not isinstance(row, list) or len(row) <= max(mi, cci):
                continue
            mint = row[mi]
            created = f(row[cci])
            if not mint or created is None or created <= 0:
                continue
            if created > now + 60:
                continue
            if now - created > WATCH_TTL_S:
                continue
            if mint not in st["watch"]:
                w = {"created": int(created), "snaps": {}}
                if dli is not None and len(row) > dli:
                    w["dep_lb"] = f(row[dli])
                if bsi is not None and len(row) > bsi:
                    w["bundle"] = f(row[bsi])
                if sri is not None and len(row) > sri:
                    w["lsrc"] = row[sri]
                st["watch"][mint] = w
                added += 1
        ns = f(d.get("next_since")) or 0
        if ns <= float(st["since"]):
            break
        st["since"] = int(ns)
        if not d.get("more"):
            break
        time.sleep(0.12)
    if st["since"] < int(now) - 3600:
        st["since"] = int(now) - FIRST_LOOKBACK_S
    return added, pages


def fetch_now(mint):
    return http_get(URL_NOW.format(mint=mint), timeout=12, tries=2, quiet=True)


def coin_symbol(mint):
    d = http_get(URL_COIN.format(mint=urllib.parse.quote(mint)), timeout=8, tries=1)
    try:
        coins = (d.get("coins") or []) if isinstance(d, dict) else []
        if coins:
            return coins[0].get("symbol") or coins[0].get("name")
    except Exception:
        pass
    return None


def _holders_count(n):
    """holders 字段两种形态：dict(count...) 或 数字，统一成数字（seeding 时为 None）。"""
    h = n.get("holders")
    if isinstance(h, dict):
        h = h.get("count")
    return f(h)


def snap_of(n, age):
    vol = n.get("volume") if isinstance(n.get("volume"), dict) else {}
    flow = n.get("flow") if isinstance(n.get("flow"), dict) else {}
    f5 = flow.get("5m") if isinstance(flow.get("5m"), dict) else {}
    return {
        "age_s": round(age, 1),
        "ts": int(time.time()),
        "mcap": f(n.get("market_cap_usd")),
        "prog": f(n.get("curve_progress")),
        "v2s": f(vol.get("two_sided_volume_share")),
        "v2w": f(vol.get("two_sided_wallet_share")),
        "holders": _holders_count(n),
        "trades": f(vol.get("trades")),
        "traders": f(vol.get("traders")),
        "buyers5": f(f5.get("buyers")),
        "net5": f(f5.get("net_usd")),
        "liq_sol": f(n.get("liquidity_sol")),
        "window": vol.get("window"),
    }


# ---------------------------- 判定 ----------------------------

def judge_pre(mint, w, snap5, snap10, m5_fallback=None, same_second=False):
    """第10分粗筛（只进候选池、不推）。返回 (是否通过, 不通过原因列表, 用的第5分市值)。"""
    fails = []
    s5 = snap5 or {}
    m5 = s5.get("mcap")
    if m5 is None and m5_fallback is not None:
        m5 = m5_fallback
    s10 = snap10 or {}
    m10 = s10.get("mcap")
    holders = s10.get("holders")
    traders = s10.get("traders")
    v2s = s10.get("v2s")
    v2w = s10.get("v2w")
    dep = w.get("dep_lb")

    if same_second:
        fails.append("1秒买光")
    if m5 is None:
        fails.append("缺第5分市值")
    elif m5 < MIN_MCAP5:
        fails.append("第5分市值<%.0fU" % MIN_MCAP5)
    if m10 is None:
        fails.append("缺10分市值")
    elif m10 < MIN_MCAP10:
        fails.append("10分市值<%.0fU" % MIN_MCAP10)
    if holders is None:
        fails.append("缺10分持有人数")
    elif holders < MIN_HOLDERS10:
        fails.append("10分持有人%d<%d" % (int(holders), MIN_HOLDERS10))
    if traders is None or traders < MIN_TRADERS10:
        fails.append("10分交易人数%s<%d" % ("-" if traders is None else int(traders), MIN_TRADERS10))
    if (v2s is not None and v2s >= MAX_V2S) or (v2w is not None and v2w >= MAX_V2W):
        fails.append("疑似对倒(双边量%.2f/双向钱包%.2f)" % (v2s or 0, v2w or 0))
    if dep is not None and dep >= MAX_DEP_LAUNCHES:
        fails.append("流水线部署者(发币%d个)" % int(dep))
    return len(fails) == 0, fails, m5


def judge_conf(snap10, snap15):
    """第15分确认（满足才推）。返回 (是否通过, 不通过原因列表)。"""
    fails = []
    s10 = snap10 or {}
    s15 = snap15 or {}
    h10 = s10.get("holders")
    h15 = s15.get("holders")
    m10 = s10.get("mcap")
    m15 = s15.get("mcap")
    if not h10 or h10 <= 0:
        fails.append("缺10分持有人数")
    elif h15 is None:
        fails.append("缺15分持有人数")
    elif h15 < CONFIRM_HOLDER_GROWTH * h10:
        fails.append("15分持有人%d<%.1f×10分%d" % (int(h15), CONFIRM_HOLDER_GROWTH, int(h10)))
    if m10 is None or m10 <= 0:
        fails.append("缺10分市值")
    elif m15 is None:
        fails.append("缺15分市值")
    elif m15 < m10:
        fails.append("15分市值%s<10分市值%s" % (fmt_money(m15), fmt_money(m10)))
    return len(fails) == 0, fails


def push_pass(mint, w, s10, s15, m5, dry, symbol=None):
    """第15分确认通过 -> 推送并写留痕。"""
    sym = symbol or coin_symbol(mint) or mint[:6]
    mc10 = s10.get("mcap")
    mc15 = s15.get("mcap")
    h10 = s10.get("holders")
    h15 = s15.get("holders")
    tr10 = s10.get("traders")
    tr15 = s15.get("traders")
    net5 = s10.get("net5")
    dep = w.get("dep_lb")
    age = s15.get("age_s")
    created = w.get("created")
    grow = (h15 / h10) if (h10 and h15) else None
    title = "新币雷达 v5.2 · %s" % sym
    desp = (
        "币名：%s\n合约：%s\n"
        "判定：出生第15分·确认通过（新系统 v5.2）\n"
        "判定价（15分市值）：%s（10分→15分 %s→%s）\n"
        "持有人：10分 %s 个 → 15分 %s 个（%s）\n"
        "10分交易人数：%s；10分近5分净流入：%s\n"
        "第5分市值：%s；部署者历史发币：%s 个\n"
        "规则：10分粗筛(市值≥1000U/持有人≥%d/交易人≥%d/非对倒/非流水线) → 15分确认(持有人≥%.1f×10分 且 价格不低于10分)\n"
        "退出纪律：相对15分市值 -20%% 止损 / +50%% 止盈 / 满30分钟无条件退出\n"
        "节奏：15分确认即推，推后第20/25/30分核对退出信号，1h/6h/24h 各记一次真实价。\n"
        "提醒：新币风险大，仓位自己把控，严格执行退出纪律，别追高、别加码。"
        % (sym, mint, fmt_money(mc15), fmt_money(mc10), fmt_money(mc15),
           ("%d" % int(h10)) if h10 is not None else "-", ("%d" % int(h15)) if h15 is not None else "-",
           ("%.2f倍" % grow) if grow else "-",
           ("%d" % int(tr10)) if tr10 is not None else "-",
           ("$%.0f" % net5) if net5 is not None else "-",
           fmt_money(m5), ("%d" % int(dep)) if dep is not None else "-",
           MIN_HOLDERS10, MIN_TRADERS10, CONFIRM_HOLDER_GROWTH)
    )
    ok, channel, why = push_notify(title, desp, print, lane="v5", dry=dry)
    rec = {
        "ts_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "ts_epoch": int(time.time()),
        "lane": "v5",
        "kind": "push",
        "mint": mint,
        "symbol": sym,
        "price": mc15,
        "price_basis": "v5_mcap15",
        "mcap5": m5,
        "mcap10": mc10,
        "mcap15": mc15,
        "holders10": h10,
        "holders15": h15,
        "traders10": tr10,
        "traders15": tr15,
        "net5m10": net5,
        "prog10": s10.get("prog"),
        "age15_s": age,
        "created": created,
        "dep_lb": dep,
        "gray": False,
        "okx_proxy": bool(mc15 is not None and mc15 >= 10000),
        "reasons": ["10分粗筛通过+15分确认通过(持有人%+.0f%%)" % ((grow - 1) * 100 if grow else 0)],
        "rules_version": VERSION,
        "mode": "dry" if dry else "live",
        "push_channel": channel,
        "push_ok": ok,
    }
    if not dry:
        with open(LOG_FILE, "a", encoding="utf-8") as fp:
            fp.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    print("  [推送] %s %s 15分市值%s 持有人%s→%s 交易%s人 age=%ss 通道=%s"
          % (sym, mint[:8], fmt_money(mc15), h10, h15,
             ("%.0f" % tr10) if tr10 is not None else "-", int(age or 0), channel), flush=True)
    return ok


def log_event(rec, mode):
    """事件日志：shadow 模式写全部事件；live 模式也写（作为留痕/日报依据）。dry 不写。"""
    if mode == "dry":
        return
    with open(SHADOW_LOG, "a", encoding="utf-8") as fp:
        fp.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")


# ---------------------------- 熔断 ----------------------------

def evaluate_breaker(mode):
    """最近 BREAKER_WINDOW 条 1h 跟踪的破发率/平均倍数，超线则熔断（仅 live 生效）。"""
    out = {"on": False, "n": 0, "break_rate": None, "mean": None, "why": ""}
    if mode != "live":
        return out
    if not os.path.exists(FOLLOW_LOG):
        return out
    try:
        rows = []
        with open(FOLLOW_LOG, encoding="utf-8", errors="ignore") as fp:
            lines = fp.readlines()[-4000:]
        for ln in lines:
            try:
                r = json.loads(ln)
            except Exception:
                continue
            if r.get("follow_age_s") != 3600:
                continue
            if r.get("rules_version") != VERSION:
                continue  # 只看当前版本自己的 1h 结果（别被 v5.1 旧记录误触发）
            if r.get("mcap") is None or not r.get("mcap15") and not r.get("mcap10"):
                continue
            base = r.get("mcap15") or r.get("mcap10")
            rows.append(r["mcap"] / base)
        rows = rows[-BREAKER_WINDOW:]
        out["n"] = len(rows)
        if len(rows) >= BREAKER_MIN:
            br = sum(1 for x in rows if x <= EXIT_STOP) / len(rows)
            mean = sum(rows) / len(rows)
            out["break_rate"] = round(br, 3)
            out["mean"] = round(mean, 3)
            if br > BREAKER_BREAK_RATE or mean < BREAKER_MEAN:
                out["on"] = True
                out["why"] = "熔断：最近%d条1h破发率%.0f%%/平均%.2f" % (len(rows), br * 100, mean)
    except Exception as e:
        out["why"] = "熔断评估异常:%s" % e
    return out


# ---------------------------- 主流程 ----------------------------

def main():
    mode = parse_mode()
    dry = (mode == "dry")
    t0 = time.time()
    now = time.time()
    print("=== 新币雷达 %s（%s | %s | 10分粗筛→15分确认→推送）==="
          % (VERSION, mode, MODE_LABEL[mode]), flush=True)
    st = load_state(now)
    watch = st["watch"]
    follow = st["follow"]

    breaker = evaluate_breaker(mode)
    can_push = (mode == "live") and not breaker["on"]
    if breaker["why"]:
        print("  [%s]" % breaker["why"], flush=True)

    # 1) 拉新币
    added, pages = pull_launches(st, now)
    watch = {m: w for m, w in watch.items() if now - float(w.get("created") or 0) <= WATCH_TTL_S}
    st["watch"] = watch
    print("[拉新] 本轮新登记 %d 币（翻 %d 页），watch 在册 %d 币，since 距今 %ds"
          % (added, pages, len(watch), int(now - st["since"])), flush=True)

    # 2) 决定这轮要抓哪些档位（5分、10分、15分；粗筛已否的不用抓15分）
    todo = []  # (mint, slot, age)
    for m, w in watch.items():
        created = float(w.get("created") or 0)
        age = now - created
        snaps = w.setdefault("snaps", {})
        if "5" not in snaps and abs(age - SLOT5_S) <= TOL_S:
            todo.append((m, 5, age))
        if "10" not in snaps and abs(age - SLOT10_S) <= TOL_S:
            todo.append((m, 10, age))
        if "15" not in snaps and abs(age - SLOT15_S) <= TOL_S and w.get("pre") is not False:
            todo.append((m, 15, age))
    todo.sort(key=lambda x: abs(x[2] - x[1] * 60))
    todo = todo[:MAX_NOW_CALLS]
    print("[待抓] 档位任务 %d 个" % len(todo), flush=True)

    same_second_set = load_same_second_set()
    mcap5_map = load_self_mcap5()
    pushed = judged = passed = pre_passed = conf_passed = conf_judged = fetch_err = 0

    # 3) 抓 /now 并落快照
    if todo:
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futs = {}
            for idx, (m, slot, age) in enumerate(todo):
                if time.time() - t0 > TIME_BUDGET_S:
                    print("[预算] 到时间预算，剩余任务留到下一轮（若出窗则按错过计）", flush=True)
                    break
                futs[pool.submit(fetch_now, m)] = (m, slot, age)
            for fut in as_completed(futs):
                m, slot, age = futs[fut]
                try:
                    n = fut.result()
                except Exception:
                    n = None
                if not isinstance(n, dict):
                    fetch_err += 1
                    continue
                snap = snap_of(n, age)
                w = watch.get(m)
                if w is None:
                    continue
                w["snaps"][str(slot)] = snap

    # 4) 第10分粗筛（只进候选池，不推）
    for m, w in watch.items():
        snaps = w.get("snaps") or {}
        s10 = snaps.get("10")
        if not s10 or w.get("pre_done"):
            continue
        w["pre_done"] = True
        judged += 1
        m5_fb = mcap5_map.get(m)
        ok_pre, why_pre, m5 = judge_pre(m, w, snaps.get("5"), s10, m5_fallback=m5_fb,
                                        same_second=(m in same_second_set))
        w["pre"] = bool(ok_pre)
        w["pre_why"] = why_pre
        w["m5_used"] = m5
        if ok_pre:
            pre_passed += 1
            print("  [粗筛通过] %s 10分市值%s 持有人%s 交易%s人 部署者发币%s"
                  % (m[:8], fmt_money(s10.get("mcap")), s10.get("holders"),
                     ("%.0f" % s10.get("traders")) if s10.get("traders") is not None else "-",
                     ("%.0f" % w["dep_lb"]) if w.get("dep_lb") is not None else "-"), flush=True)
        else:
            print("  [10分粗筛淘汰] %s：%s" % (m[:8], "；".join(why_pre)), flush=True)

    # 5) 第15分确认（通过才推/记账）
    for m, w in watch.items():
        snaps = w.get("snaps") or {}
        s10 = snaps.get("10")
        s15 = snaps.get("15")
        if not s15 or not w.get("pre") or w.get("conf_done"):
            continue
        w["conf_done"] = True
        conf_judged += 1
        ok_conf, why_conf = judge_conf(s10, s15)
        w["conf"] = bool(ok_conf)
        w["conf_why"] = why_conf
        nrec = {
            "ts_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "ts_epoch": int(time.time()),
            "lane": "v5", "kind": "confirm", "src": mode,
            "mint": m, "created": w.get("created"),
            "mcap10": s10.get("mcap"), "mcap15": s15.get("mcap"),
            "holders10": s10.get("holders"), "holders15": s15.get("holders"),
            "traders10": s10.get("traders"), "traders15": s15.get("traders"),
            "net5m10": s10.get("net5"), "dep_lb": w.get("dep_lb"),
            "confirm": bool(ok_conf), "why": why_conf,
            "rules_version": VERSION,
        }
        if ok_conf:
            conf_passed += 1
            passed += 1
            sym = coin_symbol(m)
            w["symbol"] = sym or w.get("symbol") or m[:6]
            nrec["symbol"] = w["symbol"]
            if can_push:
                w["pushed"] = True
                w["push_ts"] = int(time.time())
                ok = push_pass(m, w, s10, s15, w.get("m5_used"), False, symbol=w["symbol"])
                w["push_ok"] = bool(ok)
                if ok:
                    pushed += 1
                nrec["pushed"] = bool(ok)
            else:
                nrec["pushed"] = False
                nrec["push_skipped"] = ("影子模式" if mode == "shadow" else breaker["why"])
                print("  [确认通过·%s] %s 15分市值%s 持有人 %s→%s"
                      % ("影子只记账" if mode == "shadow" else "熔断不推", w["symbol"], fmt_money(s15.get("mcap")),
                         s10.get("holders"), s15.get("holders")), flush=True)
            log_event(nrec, mode)
            if not dry:
                follow[m] = {
                    "created": int(w.get("created") or 0),
                    "symbol": w["symbol"],
                    "src": mode if can_push else "shadow",
                    "mcap10": s10.get("mcap"), "mcap15": s15.get("mcap"),
                    "holders10": s10.get("holders"), "holders15": s15.get("holders"),
                    "push_ts": int(time.time()),
                    "at": {}, "exit": None,
                }
        else:
            # 确认失败只打印不进日志（失败量约 30/小时，写文件会让每次 commit 体积膨胀）
            print("  [15分确认失败] %s：%s" % (m[:8], "；".join(why_conf)), flush=True)

    # 6) 推后跟踪：20/25/30 分核对退出 + 1h/6h/24h
    ftodo = []
    for m, fo in follow.items():
        created = float(fo.get("created") or 0)
        age = now - created
        at = fo.setdefault("at", {})
        for tgt in FOLLOW_AGES:
            k = str(tgt)
            if k in at:
                continue
            grace = SMALL_GRACE_S if tgt <= SMALL_FOLLOW_MAX else BIG_GRACE_S
            if age < tgt:
                continue
            if age <= tgt + grace:
                ftodo.append((m, tgt, age))
            else:
                at[k] = {"skipped": True, "ts": int(time.time())}
    follow_done = 0
    exit_n = 0
    if ftodo and time.time() - t0 <= TIME_BUDGET_S:
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futs = {pool.submit(fetch_now, m): (m, tgt, age) for m, tgt, age in ftodo}
            for fut in as_completed(futs):
                m, tgt, age = futs[fut]
                try:
                    n = fut.result()
                except Exception:
                    n = None
                if not isinstance(n, dict):
                    continue
                fo = follow.get(m) or {}
                snap = snap_of(n, age)
                entry = fo.get("mcap15") or fo.get("mcap10")
                mc = snap.get("mcap")
                mult = round(mc / entry, 4) if (mc is not None and entry) else None
                fo.setdefault("at", {})[str(tgt)] = {
                    "age_s": round(age, 1), "mcap": mc, "holders": snap.get("holders"),
                    "mult": mult, "ts": int(time.time()),
                }
                follow_done += 1
                rec = {
                    "ts_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "ts_epoch": int(time.time()),
                    "lane": "v5", "kind": "followup", "src": fo.get("src", "live"),
                    "mint": m, "symbol": fo.get("symbol"),
                    "follow_age_s": tgt, "actual_age_s": round(age, 1),
                    "mcap": mc, "holders": snap.get("holders"),
                    "mcap10": fo.get("mcap10"), "mcap15": fo.get("mcap15"),
                    "holders10": fo.get("holders10"), "holders15": fo.get("holders15"),
                    "mult": mult,
                    "rules_version": VERSION,
                }
                if not dry:
                    tgt_log = FOLLOW_LOG if fo.get("src", "live") == "live" else SHADOW_FOLLOW
                    with open(tgt_log, "a", encoding="utf-8") as fp:
                        fp.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
                print("  [跟踪] %s age=%ds 市值%s 倍数%s 持有人%s"
                      % ((fo.get("symbol") or m[:8]), int(age), fmt_money(mc),
                         ("%.2fx" % mult) if mult is not None else "-", snap.get("holders")), flush=True)
                # 退出信号核对（仅 20/25/30 分档，首次触发为准）
                if tgt <= EXIT_DEADLINE_S and fo.get("exit") is None and entry and mc is not None:
                    reason = None
                    if mult is not None and mult >= EXIT_TAKE:
                        reason = "take"
                    elif mult is not None and mult <= EXIT_STOP:
                        reason = "stop"
                    elif tgt >= EXIT_DEADLINE_S:
                        reason = "deadline"
                    if reason:
                        fo["exit"] = {"reason": reason, "age_s": tgt, "mult": mult,
                                      "ts": int(time.time())}
                        exit_n += 1
                        log_event({
                            "ts_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                            "ts_epoch": int(time.time()),
                            "lane": "v5", "kind": "exit", "src": fo.get("src", "live"),
                            "mint": m, "symbol": fo.get("symbol"),
                            "exit_reason": reason, "exit_age_s": tgt, "mult": mult,
                            "mcap15": entry, "rules_version": VERSION,
                        }, mode)
                        print("  [退出信号] %s %s @%ds 倍数%.2f"
                              % ((fo.get("symbol") or m[:8]), reason, tgt, mult), flush=True)
    # 清掉超期跟踪记录
    st["follow"] = {m: fo for m, fo in follow.items()
                    if now - float(fo.get("created") or 0) <= FOLLOW_TTL_S}
    print("[跟踪] 本轮到期 %d 个，完成 %d 个，触发退出 %d 个" % (len(ftodo), follow_done, exit_n), flush=True)

    # 7) 计数 + 落盘
    st["pass_today"] = int(st.get("pass_today") or 0) + passed
    st["pushed_today"] = int(st.get("pushed_today") or 0) + pushed
    st["judged_today"] = int(st.get("judged_today") or 0) + judged
    st["shadow_pass_today"] = int(st.get("shadow_pass_today") or 0) + (conf_passed if mode == "shadow" else 0)
    st["conf_today"] = int(st.get("conf_today") or 0) + conf_passed

    st["watch"] = {m: w for m, w in watch.items()
                   if now - float(w.get("created") or 0) <= WATCH_TTL_S}
    asof = st.get("_tables_as_of")
    lag_min = None
    if asof:
        try:
            ts = datetime.datetime.strptime(asof, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=datetime.timezone.utc).timestamp()
            lag_min = round(max(0, int(time.time() - ts)) / 60)
        except Exception:
            pass
    paused = (mode != "live") or breaker["on"]
    if mode == "shadow":
        reason = "v5.2 影子模式：10分粗筛(市值≥1000U/持有人≥%d/交易人≥%d/非对倒/非流水线)→15分确认(持有人≥%.1f×10分且不破价)；只记账不推送，等影子期验证" % (
            MIN_HOLDERS10, MIN_TRADERS10, CONFIRM_HOLDER_GROWTH)
    elif mode == "live":
        reason = "v5.2 实盘：10分粗筛→15分确认→推送；退出 -20%%/+50%%/30分强退" + ("；" + breaker["why"] if breaker["why"] else "")
    else:
        reason = "v5.2 试运行(dry)"
    status = {
        "checked_at": int(time.time()),
        "checked_cn": datetime.datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "version": VERSION,
        "day": st["day"],
        "mode": mode,
        "paused": paused,
        "breaker": breaker,
        "tables_as_of": asof,
        "lag_min": lag_min,
        "price_source": "self_mcap5",
        "grad_source": "v5_observe",
        "self_mcap5_count": len(mcap5_map),
        "reason": reason,
        "rules": {"min_mcap5": MIN_MCAP5, "min_mcap10": MIN_MCAP10,
                  "min_holders10": MIN_HOLDERS10, "min_traders10": MIN_TRADERS10,
                  "max_v2s": MAX_V2S, "max_v2w": MAX_V2W,
                  "max_dep_launches": MAX_DEP_LAUNCHES,
                  "confirm_holder_growth": CONFIRM_HOLDER_GROWTH,
                  "exit_stop": EXIT_STOP, "exit_take": EXIT_TAKE,
                  "exit_deadline_s": EXIT_DEADLINE_S},
        "this_run": {"new_watch": added, "slot_tasks": len(todo), "fetch_err": fetch_err,
                     "judged": judged, "pre_passed": pre_passed,
                     "conf_judged": conf_judged, "conf_passed": conf_passed,
                     "passed": passed, "pushed": pushed,
                     "follow_due": len(ftodo), "follow_done": follow_done, "exit_n": exit_n},
        "today": {"judged": st["judged_today"], "conf_passed": st["conf_today"],
                  "passed": st["pass_today"], "pushed": st["pushed_today"],
                  "shadow_pass": st["shadow_pass_today"]},
        "watch_size": len(st["watch"]),
        "follow_size": len(st["follow"]),
        "elapsed_s": round(time.time() - t0, 1),
    }
    if not dry:
        save_state(st)
        save_status(status)
    print("[完成] 粗筛判%d 过%d 确认判%d 过%d 推送%d 抓取失败%d 跟踪%d 退出%d 耗时%.1fs | 今日 确认过%d 推送%d 影子过%d"
          % (judged, pre_passed, conf_judged, conf_passed, pushed, fetch_err, follow_done, exit_n,
             status["elapsed_s"], st["conf_today"], st["pushed_today"], st["shadow_pass_today"]), flush=True)


if __name__ == "__main__":
    main()
