# -*- coding: utf-8 -*-
"""新币雷达 v5.1 —— 全新选币系统（2026-12-29 用户拍板：按热度门上线，边观察边推、不限条数）

规则单一真源=本文件顶部常量（阈值只在这里改一次）：
  节奏：出生第5分记价 -> 出生第10分主判（合格即推），之后不再等。
  第10分合格必须同时满足（全量新币 25.5 小时、约 6 万个出生币实证筛出来的“热度门”）：
    ① 不是1秒买光（查到毕业记录 same_second==1 才挡）；
    ② 第5分市值 >= 1000U（太薄不碰）；
    ③ 第10分市值 >= 1000U；
    ④ 第10分持有人数 >= 30 个（热度门核心）。
  为什么是这几条（2026-12-29 用全部新出生币重算，不是“后来毕业的币”）：
    全部新币 10 分钟后 30 分钟内摸 2 倍的比例是 0.26%；加上“持有人>=30”后是 6.4%（约 25 倍），
    符合条件的约 21 个/小时（约 500 个/天）；实测“越冷越好、市值≤5000”是幸存者样本造成的错觉，已废弃。
    旧条件（市值≤5000+进度<1+双边≥0.8）在全量新币上一天过 2.4 万个（42%），等于没筛。

  推送后跟踪（只读 /now，不推消息）：推出去的每个币，在此后约 1 小时、6 小时、24 小时各记一次
  市值/持有人写到 v5_follow.jsonl，用来验证“推完到底涨没涨”。

数据来源（只读免费接口，不登录 OKX、不交易、不碰付费字段；Key 走环境变量 PDK，没有就退 PTKEY）：
  /launches/since.json?since=&price=1  -> 新币 mint + created（增量翻页，状态记 since 水位）
  /now/{mint}.json                     -> market_cap_usd / curve_progress / holders.count / volume
  /coin?q={mint}                       -> 仅推中时取币名（取不到用合约前6位）
  data_warehouse/self_mcap5.jsonl      -> 第5分市值兜底（本系统自己记不到时查它）
  data_warehouse/self_grad.jsonl       -> 仅用于查 same_second==1

落叶归仓（不改文件名、沿用已受跟踪的 3 个旧状态文件，云端每5分钟自动回写）：
  v4_seen.json          -> {"_v5":true,"since":...,"watch":{...},"follow":{...}}
  v4_radar_status.json  -> 运行体检
  v4_push_log.jsonl     -> 推送留痕（下游 push_aftercheck / push_fastcheck / 每日总结 照常能读）
    lane=v5, rules_version=v5.1-..., price_basis=v5_mcap10, price=10分市值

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
VERSION = "v5.1-20261229"
SLOT5_S = 300.0            # 出生第5分：记价
SLOT10_S = 600.0           # 出生第10分：主判，合格即推
TOL_S = 155.0              # 采样口径：|age-档位|<=155s 才记该档
MIN_MCAP5 = 1000.0         # 第5分市值下限
MIN_MCAP10 = 1000.0        # 第10分市值下限
MIN_HOLDERS10 = 30         # 第10分持有人数下限（热度门核心）
FOLLOW_AGES = (3600, 6 * 3600, 24 * 3600)  # 推后跟踪时点：1h / 6h / 24h
FOLLOW_GRACE_S = 900       # 跟踪宽限：到点后 15 分钟内补记都算
FOLLOW_TTL_S = 27 * 3600   # 跟踪记录保留 27 小时（超过 24h 时点即可清）
# ===========================================================================

STATE_FILE = os.path.join(BASE, "v4_seen.json")          # 复用已受跟踪的状态文件
STATUS_FILE = os.path.join(BASE, "v4_radar_status.json")  # 复用运行体检文件
LOG_FILE = os.path.join(BASE, "v4_push_log.jsonl")        # 复用推送留痕（下游照常读）
FOLLOW_LOG = os.path.join(BASE, "v5_follow.jsonl")        # 推后 1h/6h/24h 跟踪（新增，已在 radar.yml 加进提交清单）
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

FIRST_LOOKBACK_S = 1200    # 首次运行/水位丢失时往前看 20 分钟（保证在途币不漏）
WATCH_TTL_S = 1500         # watch 只保留出生 25 分钟内的币（10分档最晚到 755 秒，留足余量）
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
    return {"_v5": True, "since": int(now) - FIRST_LOOKBACK_S, "watch": {}, "follow": {},
            "day": today_cn(), "pushed_today": 0, "pass_today": 0, "judged_today": 0}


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
    st.setdefault("since", int(now) - FIRST_LOOKBACK_S)
    st.setdefault("day", today_cn())
    if st["day"] != today_cn():
        st["day"] = today_cn()
        st["pushed_today"] = 0
        st["pass_today"] = 0
        st["judged_today"] = 0
    for k in ("pushed_today", "pass_today", "judged_today"):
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
    """holders 字段两种形态：dict(count...) 或 数字，统一成数字。"""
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
        "holders": _holders_count(n),
        "trades": f(vol.get("trades")),
        "traders": f(vol.get("traders")),
        "buyers5": f(f5.get("buyers")),
        "liq_sol": f(n.get("liquidity_sol")),
        "window": vol.get("window"),
    }


# ---------------------------- 判定 ----------------------------

def judge10(mint, snap5, snap10, m5_fallback=None, same_second=False):
    """第10分热度门主判。返回 (是否通过, 不通过原因列表, 用的第5分市值)。"""
    fails = []
    s5 = snap5 or {}
    m5 = s5.get("mcap")
    if m5 is None and m5_fallback is not None:
        m5 = m5_fallback
    s10 = snap10 or {}
    m10 = s10.get("mcap")
    holders = s10.get("holders")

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
    return len(fails) == 0, fails, m5


def push_pass(mint, w, s10, m5, dry, symbol=None):
    """第10分热度门通过 -> 推送并写留痕。"""
    sym = symbol or coin_symbol(mint) or mint[:6]
    mc = s10.get("mcap")
    prog = s10.get("prog")
    holders = s10.get("holders")
    trades = s10.get("trades")
    traders = s10.get("traders")
    buyers5 = s10.get("buyers5")
    age = s10.get("age_s")
    created = w.get("created")
    title = "新币雷达 v5.1 · %s" % sym
    desp = (
        "币名：%s\n合约：%s\n"
        "判定：出生第10分·热度门通过（新系统 v5.1）\n"
        "判定价（10分市值）：%s\n"
        "第5分市值：%s（≥1000U）\n"
        "10分钟持有人数：%d 个（≥%d 才推）\n"
        "曲线进度：%.2f\n"
        "10分交易：%s 笔 / %s 人；近5分买家：%s 个\n"
        "判定时年龄：%s 秒\n"
        "规则：%s（5分市值≥1000U；10分市值≥1000U；10分持有人≥%d；非1秒买光）\n"
        "节奏：10分合格即推。推后我会在约1小时/6小时/24小时各记一次它的价，用真实结果检验这条规则。\n"
        "提醒：新币风险大，仓位自己把控，别追高、别加码。"
        % (sym, mint, fmt_money(mc), fmt_money(m5),
           int(holders or 0), MIN_HOLDERS10,
           prog if prog is not None else -1,
           ("%.0f" % trades) if trades is not None else "-",
           ("%.0f" % traders) if traders is not None else "-",
           ("%.0f" % buyers5) if buyers5 is not None else "-",
           int(age or 0), VERSION, MIN_HOLDERS10)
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
        "holders10": holders,
        "trades10": trades,
        "traders10": traders,
        "buyers5m10": buyers5,
        "prog10": prog,
        "age10_s": age,
        "created": created,
        "gray": False,
        "okx_proxy": bool(mc is not None and mc >= 10000),
        "reasons": ["10分热度门通过(持有人>=%d)" % MIN_HOLDERS10],
        "rules_version": VERSION,
        "mode": "dry" if dry else "live",
        "push_channel": channel,
        "push_ok": ok,
    }
    if not dry:
        with open(LOG_FILE, "a", encoding="utf-8") as fp:
            fp.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    print("  [推送] %s %s 10分市值%s 持有人%d 交易%s笔/%.0f人 age=%ss 通道=%s"
          % (sym, mint[:8], fmt_money(mc), int(holders or 0),
             ("%.0f" % trades) if trades is not None else "-", traders or 0,
             int(age or 0), channel), flush=True)
    return ok


# ---------------------------- 主流程 ----------------------------

def main():
    dry = "--dry" in sys.argv or "--live" not in sys.argv
    t0 = time.time()
    now = time.time()
    print("=== 新币雷达 v5.1（%s | %s | 5分记价→10分热度门：持有人≥%d 即推）==="
          % ("dry" if dry else "live", VERSION, MIN_HOLDERS10), flush=True)
    st = load_state(now)
    watch = st["watch"]
    follow = st["follow"]

    # 1) 拉新币
    added, pages = pull_launches(st, now)
    watch = {m: w for m, w in watch.items() if now - float(w.get("created") or 0) <= WATCH_TTL_S}
    st["watch"] = watch
    print("[拉新] 本轮新登记 %d 币（翻 %d 页），watch 在册 %d 币，since 距今 %ds"
          % (added, pages, len(watch), int(now - st["since"])), flush=True)

    # 2) 决定这轮要抓哪些档位（5分、10分）
    todo = []  # (mint, slot, age)
    for m, w in watch.items():
        created = float(w.get("created") or 0)
        age = now - created
        snaps = w.setdefault("snaps", {})
        if "5" not in snaps and abs(age - SLOT5_S) <= TOL_S:
            todo.append((m, 5, age))
        if "10" not in snaps and abs(age - SLOT10_S) <= TOL_S:
            todo.append((m, 10, age))
    todo.sort(key=lambda x: abs(x[2] - x[1] * 60))
    todo = todo[:MAX_NOW_CALLS]
    print("[待抓] 档位任务 %d 个" % len(todo), flush=True)

    same_second_set = load_same_second_set()
    mcap5_map = load_self_mcap5()
    pushed = judged = passed = fetch_err = 0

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

    # 4) 第10分主判（热度门）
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
            if not dry:
                follow[m] = {
                    "created": int(w.get("created") or 0),
                    "symbol": w["symbol"],
                    "mcap10": s10.get("mcap"),
                    "holders10": s10.get("holders"),
                    "push_ts": int(time.time()),
                    "at": {},
                }
        else:
            print("  [10分不合格] %s %s 持有人%s：%s"
                  % (m[:8], fmt_money(s10.get("mcap")),
                     s10.get("holders") if s10.get("holders") is not None else "-",
                     "；".join(fails)), flush=True)

    # 5) 推后跟踪：1h / 6h / 24h 各记一次 /now
    ftodo = []
    for m, fo in follow.items():
        created = float(fo.get("created") or 0)
        age = now - created
        at = fo.setdefault("at", {})
        for tgt in FOLLOW_AGES:
            k = str(tgt)
            if k in at:
                continue
            if age < tgt:
                continue
            if age <= tgt + FOLLOW_GRACE_S:
                ftodo.append((m, tgt, age))
            else:
                at[k] = {"skipped": True, "ts": int(time.time())}
    follow_done = 0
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
                fo.setdefault("at", {})[str(tgt)] = {
                    "age_s": round(age, 1), "mcap": snap.get("mcap"),
                    "holders": snap.get("holders"), "ts": int(time.time()),
                }
                follow_done += 1
                rec = {
                    "ts_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "ts_epoch": int(time.time()),
                    "lane": "v5", "kind": "followup",
                    "mint": m, "symbol": fo.get("symbol"),
                    "follow_age_s": tgt, "actual_age_s": round(age, 1),
                    "mcap": snap.get("mcap"), "holders": snap.get("holders"),
                    "mcap10": fo.get("mcap10"), "holders10": fo.get("holders10"),
                    "rules_version": VERSION,
                }
                if not dry:
                    with open(FOLLOW_LOG, "a", encoding="utf-8") as fp:
                        fp.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
                print("  [跟踪] %s age=%ds 市值%s 持有人%s"
                      % ((fo.get("symbol") or m[:8]), int(age), fmt_money(snap.get("mcap")),
                         snap.get("holders")), flush=True)
    # 清掉超期跟踪记录（24h 时点已记完即可出队）
    st["follow"] = {m: fo for m, fo in follow.items()
                    if now - float(fo.get("created") or 0) <= FOLLOW_TTL_S}
    # 记录每天 1h 跟踪的市值，供状态体检
    print("[跟踪] 本轮到期 %d 个，完成 %d 个" % (len(ftodo), follow_done), flush=True)

    # 6) 计数 + 落盘
    st["pass_today"] = int(st.get("pass_today") or 0) + passed
    st["pushed_today"] = int(st.get("pushed_today") or 0) + pushed
    st["judged_today"] = int(st.get("judged_today") or 0) + judged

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
        "reason": "新系统 v5.1：5分记价→10分热度门(持有人≥%d)合格即推；推后1h/6h/24h跟踪" % MIN_HOLDERS10,
        "rules": {"min_mcap5": MIN_MCAP5, "min_mcap10": MIN_MCAP10,
                  "min_holders10": MIN_HOLDERS10},
        "this_run": {"new_watch": added, "slot_tasks": len(todo), "fetch_err": fetch_err,
                     "judged": judged, "passed": passed, "pushed": pushed,
                     "follow_due": len(ftodo), "follow_done": follow_done},
        "today": {"judged": st["judged_today"], "passed": st["pass_today"],
                  "pushed": st["pushed_today"]},
        "watch_size": len(st["watch"]),
        "follow_size": len(st["follow"]),
        "elapsed_s": round(time.time() - t0, 1),
    }
    if not dry:
        save_state(st)
        save_status(status)
    print("[完成] 判定%d 通过%d 推送%d 抓取失败%d 跟踪%d 耗时%.1fs | 今日 判定%d 推送%d"
          % (judged, passed, pushed, fetch_err, follow_done, status["elapsed_s"],
             st["judged_today"], st["pushed_today"]), flush=True)


if __name__ == "__main__":
    main()
