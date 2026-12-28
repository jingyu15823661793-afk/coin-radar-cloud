# -*- coding: utf-8 -*-
"""新币雷达 v5 —— 全新选币系统（2026-12-29 用户拍板：写入新系统，按新系统运行）

规则单一真源=本文件顶部常量（阈值只在这里改一次）：
  节奏：出生第5分记价 -> 出生第10分主判（合格即推） -> 出生第15分轻复核（不合格补发『复核不合格』提醒）
        出生第20分后不再等。
  第10分合格必须同时满足（用户 2026-12-29 加严：10分市值上限从 1.5 万 U 收到 5000U）：
    ① 第5分市值 >= 1000U（太薄不碰）；
    ② 第10分市值 1000 ~ 5000U；
    ③ 曲线进度 < 1（没冲满）；
    ④ 双边真实成交占比 >= 0.8；
    ⑤ 不是1秒买光（查到毕业记录 same_second==1 才挡）。
  明确不看：近5分钟涨跌、近5分钟净流入、毕业耗时、捆绑占比、头10秒买家。

数据来源（只读免费接口，不登录 OKX、不交易、不碰付费字段；Key 只走环境变量 PTKEY）：
  /launches/since.json?since=&price=1  -> 新币 mint + created（增量翻页，状态记 since 水位）
  /now/{mint}.json                     -> market_cap_usd / curve_progress / volume.two_sided_volume_share
  /coin?q={mint}                       -> 仅推中时取币名（取不到用合约前6位）
  data_warehouse/self_mcap5.jsonl      -> 第5分市值兜底（本系统自己记不到时查它）
  data_warehouse/self_grad.jsonl       -> 仅用于查 same_second==1

落叶归仓（不改文件名、沿用已受跟踪的 3 个旧状态文件，云端每5分钟自动回写，不用改 workflow）：
  v4_seen.json          -> 新版存 {"_v5":true,"since":...,"watch":{mint:{...}}}（自动识别旧格式并重置）
  v4_radar_status.json  -> 运行体检（checked_at/次日计数等）
  v4_push_log.jsonl     -> 推送留痕（下游 push_aftercheck / push_fastcheck / 每日总结 照常能读）
    记录带 "lane":"v5"、"rules_version":"v5-...", "price_basis":"v5_mcap10"、price=10分市值

用法: python v5_radar.py --dry    # 只打印不推送不写状态
      python v5_radar.py --live   # 真实运行（radar.yml 每5分钟调一次）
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
VERSION = "v5-20261229"
SLOT5_S = 300.0            # 出生第5分：记价
SLOT10_S = 600.0           # 出生第10分：主判，合格即推
SLOT15_S = 900.0           # 出生第15分：轻复核（不合格补发提醒）
TOL_S = 155.0              # 与旁路回测采样同口径：|age-档位|<=155s 才记该档
MIN_MCAP5 = 1000.0         # 第5分市值下限
MIN_MCAP10 = 1000.0        # 第10分市值下限
MAX_MCAP10 = 5000.0        # 第10分市值上限（2026-12-29 加严：市值≤5000U）
PROG_MAX = 1.0             # 曲线进度必须 < 1（未冲满）
V2S_MIN = 0.8              # 双边真实成交占比下限
RECHECK_PROG_MAX = 1.0     # 15分复核：进度 < 1
RECHECK_V2S_MIN = 0.8      # 15分复核：双边占比 >= 0.8
# ===========================================================================

STATE_FILE = os.path.join(BASE, "v4_seen.json")          # 复用已受跟踪的状态文件
STATUS_FILE = os.path.join(BASE, "v4_radar_status.json")  # 复用运行体检文件
LOG_FILE = os.path.join(BASE, "v4_push_log.jsonl")        # 复用推送留痕（下游照常读）
SELF_MCAP5_FILE = os.path.join(BASE, "data_warehouse", "self_mcap5.jsonl")
SELF_GRAD_FILE = os.path.join(BASE, "data_warehouse", "self_grad.jsonl")
URL_LAUNCHES = "https://pumpdata.fun/launches/since.json?since={since}&price=1"
URL_NOW = "https://pumpdata.fun/now/{mint}.json"
URL_COIN = "https://pumpdata.fun/coin?q={mint}"

KEY = (os.environ.get("PDK") or os.environ.get("PTKEY") or "").strip()  # 优先用与旁路采样同源的 PDK（PUMPDATA_KEY，可读 volume/holders 全字段）
HEAD = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
if KEY:
    HEAD["x-api-key"] = KEY
TZ = datetime.timezone(datetime.timedelta(hours=8))

FIRST_LOOKBACK_S = 1200    # 首次运行/水位丢失时往前看 20 分钟（保证在途币不漏）
WATCH_TTL_S = 1500         # watch 只保留出生 25 分钟内的币（15分档最晚到 1055 秒）
MAX_NOW_CALLS = 900        # 单轮最多 /now 调用数
TIME_BUDGET_S = 170        # 单轮抓取时间预算（整步超时 4 分钟）
WORKERS = 10
MAX_PAGES = 30             # 单轮翻 launches 最大页数（每页约500条）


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


# ---------------------------- 状态 ----------------------------

def new_state(now):
    return {"_v5": True, "since": int(now) - FIRST_LOOKBACK_S, "watch": {},
            "day": today_cn(), "pushed_today": 0, "pass_today": 0, "judged_today": 0,
            "recalled_today": 0}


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
    st.setdefault("since", int(now) - FIRST_LOOKBACK_S)
    st.setdefault("day", today_cn())
    if st["day"] != today_cn():
        st["day"] = today_cn()
        st["pushed_today"] = 0
        st["pass_today"] = 0
        st["judged_today"] = 0
        st["recalled_today"] = 0
    for k in ("pushed_today", "pass_today", "judged_today", "recalled_today"):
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
    """增量拉新币（翻页不重不漏），只登记 mint+created。"""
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
        mi = cols.index("mint") if "mint" in cols else 0
        ci = cols.index("created") if "created" in cols else 1
        for row in d.get("launches") or []:
            if not isinstance(row, list) or len(row) <= max(mi, ci):
                continue
            mint = row[mi]
            created = f(row[ci])
            if not mint or created is None or created <= 0:
                continue
            if created > now + 60:
                continue
            if now - created > WATCH_TTL_S:
                continue  # 太老的不用管
            if mint not in st["watch"]:
                st["watch"][mint] = {"created": int(created), "snaps": {}}
                added += 1
        ns = f(d.get("next_since")) or 0
        if ns <= float(st["since"]):
            break
        st["since"] = int(ns)
        if not d.get("more"):
            break
        time.sleep(0.12)
    # 水位别落到太老（避免丢状态后一次翻几千页）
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


def snap_of(n, age):
    vol = n.get("volume") if isinstance(n.get("volume"), dict) else {}
    return {
        "age_s": round(age, 1),
        "ts": int(time.time()),
        "mcap": f(n.get("market_cap_usd")),
        "prog": f(n.get("curve_progress")),
        "v2s": f(vol.get("two_sided_volume_share")),
        "liq_sol": f(n.get("liquidity_sol")),
        "holders": n.get("holders") if isinstance(n.get("holders"), (int, float)) else None,
        "window": vol.get("window"),
    }


# ---------------------------- 判定 ----------------------------

def judge10(mint, snap5, snap10, m5_fallback=None, same_second=False):
    """第10分主判。返回 (是否通过, 不通过原因列表, 用的第5分市值)。"""
    fails = []
    s5 = snap5 or {}
    m5 = s5.get("mcap")
    if m5 is None and m5_fallback is not None:
        m5 = m5_fallback
    m10 = (snap10 or {}).get("mcap")
    prog = (snap10 or {}).get("prog")
    v2s = (snap10 or {}).get("v2s")

    if same_second:
        fails.append("1秒买光")
    if m5 is None:
        fails.append("缺第5分市值")
    elif m5 < MIN_MCAP5:
        fails.append("第5分市值<%.0fU" % MIN_MCAP5)
    if m10 is None:
        fails.append("缺10分市值")
    else:
        if m10 < MIN_MCAP10:
            fails.append("10分市值<%.0fU" % MIN_MCAP10)
        if m10 > MAX_MCAP10:
            fails.append("10分市值>%.0fU(加严上限)" % MAX_MCAP10)
    if prog is None:
        fails.append("缺曲线进度")
    elif prog >= PROG_MAX:
        fails.append("曲线已冲满(进度>=1)")
    if v2s is None:
        fails.append("缺双边占比")
    elif v2s < V2S_MIN:
        fails.append("双边占比<%.2f" % V2S_MIN)
    return len(fails) == 0, fails, m5


def recheck15(snap15):
    """第15分轻复核：仍要 进度<1 且 双边占比>=0.8 才合格。返回 (是否合格, 原因列表)。"""
    fails = []
    s15 = snap15 or {}
    prog = s15.get("prog")
    v2s = s15.get("v2s")
    if prog is None:
        fails.append("15分缺曲线进度")
    elif prog >= RECHECK_PROG_MAX:
        fails.append("15分曲线已冲满(进度%.2f>=1)" % prog)
    if v2s is None:
        fails.append("15分缺双边占比")
    elif v2s < RECHECK_V2S_MIN:
        fails.append("15分双边占比%.2f<%.2f" % (v2s, RECHECK_V2S_MIN))
    return len(fails) == 0, fails


def push_pass(mint, w, s10, m5, dry, symbol=None):
    """第10分合格 -> 推送并写留痕。"""
    sym = symbol or coin_symbol(mint) or mint[:6]
    mc = s10.get("mcap")
    prog = s10.get("prog")
    v2s = s10.get("v2s")
    age = s10.get("age_s")
    created = w.get("created")
    title = "新币雷达 v5 · %s" % sym
    desp = (
        "币名：%s\n合约：%s\n"
        "判定：出生第10分主判·通过（新系统 v5）\n"
        "判定价(第10分市值)：%s\n"
        "第5分市值：%s（≥1000U）\n"
        "曲线进度：%.2f（<1 未冲满）\n"
        "双边真实成交占比：%.2f（≥0.8）\n"
        "判定时年龄：%s 秒\n"
        "规则：%s（第5分≥1000U；10分市值1000~5000U；进度<1；双边≥0.8；非1秒买光）\n"
        "节奏：10分合格即推；15分再复核，不合格会补发『复核不合格』提醒；20分后不再等。\n"
        "操作提醒（每笔5U·总本金20U）：一天最多接4笔，别加码别补仓；跌破7成或收到『复核不合格/已塌』提醒立刻走。"
        % (sym, mint, fmt_money(mc), fmt_money(m5), prog if prog is not None else -1,
           v2s if v2s is not None else -1, int(age or 0), VERSION)
    )
    ok, channel, why = push_notify(title, desp, print, lane="v5", dry=dry)
    rec = {
        "ts_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "ts_epoch": int(time.time()),
        "lane": "v5",
        "kind": "push",
        "mint": mint,
        "symbol": sym,
        "price": mc,
        "price_basis": "v5_mcap10",
        "mcap5": m5,
        "mcap10": mc,
        "prog10": prog,
        "v2s10": v2s,
        "age10_s": age,
        "created": created,
        "gray": False,
        "okx_proxy": bool(mc is not None and mc >= 10000),
        "reasons": ["10分观察通过"],
        "rules_version": VERSION,
        "mode": "dry" if dry else "live",
        "push_channel": channel,
        "push_ok": ok,
    }
    if not dry:
        with open(LOG_FILE, "a", encoding="utf-8") as fp:
            fp.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    print("  [推送] %s %s 第10分市值%s 进度%.2f 双边%.2f age=%ss 通道=%s"
          % (sym, mint[:8], fmt_money(mc), prog or -1, v2s or -1, int(age or 0), channel), flush=True)
    return ok


def push_recall(mint, w, s15, fails, dry):
    """第15分轻复核不合格 -> 补发提醒（每币只发一次）。"""
    sym = w.get("symbol") or mint[:6]
    mc10 = (w.get("snaps", {}).get("10") or {}).get("mcap")
    title = "⚠️ 新币雷达 v5 · 15分复核不合格 · %s" % sym
    desp = (
        "币名：%s\n合约：%s\n"
        "10分主判时曾通过并推送；15分轻复核未通过：%s\n"
        "10分判定价：%s\n15分市值：%s\n"
        "请按规则处理：未买则别买；已买请看是否跌破成本，跌穿7成立刻走。\n"
        "规则：%s（10分合格即推，15分复核不合格补发本条）"
        % (sym, mint, "；".join(fails), fmt_money(mc10), fmt_money((s15 or {}).get("mcap")), VERSION)
    )
    ok, channel, why = push_notify(title, desp, print, lane="v5", dry=dry)
    print("  [15分复核不合格] %s %s %s 通道=%s" % (sym, mint[:8], "；".join(fails), channel), flush=True)
    return ok


# ---------------------------- 主流程 ----------------------------

def main():
    dry = "--dry" in sys.argv or "--live" not in sys.argv
    t0 = time.time()
    now = time.time()
    print("=== 新币雷达 v5（%s | %s | 5分记价→10分主判→15分复核，10分市值≤5000U）==="
          % ("dry" if dry else "live", VERSION), flush=True)
    st = load_state(now)
    watch = st["watch"]

    # 1) 拉新币
    added, pages = pull_launches(st, now)
    # 清理过老的 watch
    watch = {m: w for m, w in watch.items() if now - float(w.get("created") or 0) <= WATCH_TTL_S}
    st["watch"] = watch
    print("[拉新] 本轮新登记 %d 币（翻 %d 页），watch 在册 %d 币，since 距今 %ds"
          % (added, pages, len(watch), int(now - st["since"])), flush=True)

    # 2) 决定这轮要抓哪些档位
    todo = []  # (mint, slot, age)
    need_15 = 0
    for m, w in watch.items():
        created = float(w.get("created") or 0)
        age = now - created
        snaps = w.setdefault("snaps", {})
        s5k, s10k, s15k = "5", "10", "15"
        if s5k not in snaps and abs(age - SLOT5_S) <= TOL_S:
            todo.append((m, 5, age))
        if s10k not in snaps and abs(age - SLOT10_S) <= TOL_S:
            todo.append((m, 10, age))
        # 15分复核只对已推且未撤回的币做（其余币旁路任务照常在记，省调用）
        if w.get("pushed") and not w.get("recalled") and s15k not in snaps and abs(age - SLOT15_S) <= TOL_S:
            todo.append((m, 15, age))
            need_15 += 1
    # 优先最接近目标档位的（保证记到的 age 尽量贴近档位）
    todo.sort(key=lambda x: abs(x[2] - x[1] * 60))
    todo = todo[:MAX_NOW_CALLS]
    print("[待抓] 档位任务 %d 个（其中15分复核 %d）" % (len(todo), need_15), flush=True)

    same_second_set = load_same_second_set()
    mcap5_map = load_self_mcap5()
    pushed = judged = passed = recalled = fetch_err = 0

    # 3) 抓 /now 并落快照
    results = []
    if todo:
        done = {}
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

    # 4) 第10分主判
    for m, w in watch.items():
        snaps = w.get("snaps") or {}
        s10 = snaps.get("10")
        if not s10 or w.get("judged"):
            continue
        w["judged"] = True
        judged += 1
        m5_fb = mcap5_map.get(m)
        ok_pass, fails, m5 = judge10(m, snaps.get("5"), s10, m5_fallback=m5_fb,
                                     same_second=(m in same_second_set))
        w["m5_used"] = m5
        w["dec"] = "pass" if ok_pass else "fail"
        w["why"] = fails
        if ok_pass:
            passed += 1
            sym = coin_symbol(m)
            w["symbol"] = sym or w.get("symbol") or m[:6]
            w["pushed"] = True
            w["push_ts"] = int(time.time())
            ok = push_pass(m, w, s10, m5, dry, symbol=w["symbol"])
            w["push_ok"] = bool(ok)
            if ok:
                pushed += 1
        else:
            print("  [10分不合格] %s %s：%s" % (m[:8], fmt_money(s10.get("mcap")), "；".join(fails)), flush=True)

    # 5) 第15分轻复核（只对已推未撤回的）
    for m, w in watch.items():
        if not w.get("pushed") or w.get("recalled"):
            continue
        s15 = (w.get("snaps") or {}).get("15")
        if not s15 or w.get("rechecked"):
            continue
        w["rechecked"] = True
        ok15, fails15 = recheck15(s15)
        w["recheck"] = "ok" if ok15 else "fail"
        w["recheck_why"] = fails15
        if not ok15:
            ok = push_recall(m, w, s15, fails15, dry)
            if ok:
                recalled += 1
                w["recalled"] = True
                w["recall_ts"] = int(time.time())
        else:
            print("  [15分复核通过] %s 继续持有纪律不变" % (w.get("symbol") or m[:8]), flush=True)

    # 6) 计数 + 落盘
    st["pass_today"] = int(st.get("pass_today") or 0) + passed
    st["pushed_today"] = int(st.get("pushed_today") or 0) + pushed
    st["judged_today"] = int(st.get("judged_today") or 0) + judged
    st["recalled_today"] = int(st.get("recalled_today") or 0) + recalled

    # 再清一次过老/已完成态记录，控制 v4_seen.json 体积
    st["watch"] = {m: w for m, w in watch.items() if now - float(w.get("created") or 0) <= WATCH_TTL_S}
    asof = st.get("_tables_as_of")
    lag_min = None
    if asof:
        try:
            ts = datetime.datetime.strptime(asof, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=datetime.timezone.utc).timestamp()
            lag_min = round(max(0, int(time.time() - ts)) / 60)
        except Exception:
            pass
    status = {
        "checked_at": int(time.time()),
        "checked_cn": datetime.datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "version": VERSION,
        "day": st["day"],
        "mode": "dry" if dry else "live",
        "paused": False,
        "tables_as_of": asof,
        "lag_min": lag_min,
        "price_source": "self_mcap5",
        "grad_source": "v5_observe",
        "self_mcap5_count": len(mcap5_map),
        "reason": "新系统 v5：5分记价→10分主判(合格即推)→15分复核；10分市值1000~5000U+进度<1+双边≥0.8",
        "rules": {"min_mcap5": MIN_MCAP5, "mcap10_min": MIN_MCAP10, "mcap10_max": MAX_MCAP10,
                  "prog_max": PROG_MAX, "v2s_min": V2S_MIN},
        "this_run": {"new_watch": added, "slot_tasks": len(todo), "fetch_err": fetch_err,
                     "judged": judged, "passed": passed, "pushed": pushed, "recalled": recalled},
        "today": {"judged": st["judged_today"], "passed": st["pass_today"],
                  "pushed": st["pushed_today"], "recalled": st["recalled_today"]},
        "watch_size": len(st["watch"]),
        "elapsed_s": round(time.time() - t0, 1),
    }
    if not dry:
        save_state(st)
        save_status(status)
    print("[完成] 判定%d 通过%d 推送%d 复核撤回%d 抓取失败%d 耗时%.1fs | 今日 判定%d 推送%d"
          % (judged, passed, pushed, recalled, fetch_err, status["elapsed_s"],
             st["judged_today"], st["pushed_today"]), flush=True)


if __name__ == "__main__":
    main()
