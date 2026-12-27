# -*- coding: utf-8 -*-
"""新币雷达 v4.2 线上唯一推送入口（用户 2026-12-24 拍板：旧线停用，只用今天改的规则）。

规则单一真源：data_warehouse/rules_v4.py（不在这里重写任何阈值）。
只用推送那一刻已确定的 5 个字段：
  /graduations/{day}.json : same_second, graduated_after_s, bundle_supply_share, buyers_first_10s
  /coin?q={mint}          : market_cap_usd_at_5m（即回测口径的 mcap5/推送价）, symbol
推送挡位全开、不按分数卡人、不设每日上限；只有欧易（5分市值>=1万打可搜标签，不硬卡）。
只读免费接口，不登录 OKX、不交易、不碰付费字段。

2026-12-24 修漏单（数据源毕业榜滞后 30~70 分钟时的两个 bug，不动任何筛选门槛）：
  1) 不再用「最近15分钟毕业」死窗口，改「增量翻榜」：毕业榜上最近 LOOKBACK_S 内
     新出现、尚未处理过的币，一律按 v4.2 原门槛判定；配合去重不重推。
  2) 原来在查 /coin 之前就写入 seen，导致「暂无5分市值」的币被永久跳过；
     现在只有拿到真实 5 分市值并完成判定才写 seen，无数据的币进 pending 冷却重试。
  3) 毕业已超过 15 分钟的补判币，推送里如实写明滞后分钟与「推送价=出生5分市值、非当前价」。
  4) 2026-12-24 用户拍板 A+B：停用 DexScreener 应急现价线（那是几小时后的现价、口径不同）。
     官方 5 分市值缺失时，改用同源 1 分钟 K 线反算「出生第 5 分钟市值」（取第 5 分钟
     最高价 x 当时 SOL 价 x 10亿供应），并落盘到自建快照 v4_mcap5_snap.json；
     历史 149 币核对：中位比官方低约 3%，约一半误差在 1 成内，属于近似同口径，
     推送中如实标「K线估算」、概率行注明档位可能有偏差；官方恢复后自动切回并用于校准。
     实时事件流缺 bundle/buyers 两项必需字段，不能独立替代毕业榜，故仍以毕业榜为筛选来源。
  5) 2026-12-24 18:14 用户拍板升级「真价关卡」（解决数据商 coins 表停更导致拿估算价推死池）：
     每次开跑先查数据商「出生5分市值」那本账更新到几点（tables_as_of）；
     落后超过 TABLE_FRESH_S 就只存数据、不推送，并在日报写明原因；账一追上自动恢复推送。
     同时彻底停用「K线估算/自建快照」顶替推送（只保留存档），绝不拿不可成交的估算价硬套规则。
     推送条数仍全开（用户开会员后无每日上限），不登录 OKX、不交易、不碰付费。

用法: python v4_radar.py --dry    # 试运行，只打印不推送不写状态
      python v4_radar.py --live   # 真实推送
"""
import os, sys, json, time, datetime, urllib.parse, urllib.request, urllib.error

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(BASE, "data_warehouse"))
sys.path.insert(0, BASE)
import rules_v4
import prob_reference
from radar import push_notify

SEEN_FILE = os.path.join(BASE, "v4_seen.json")
LOG_FILE = os.path.join(BASE, "v4_push_log.jsonl")
SNAP_FILE = os.path.join(BASE, "v4_mcap5_snap.json")
STATUS_FILE = os.path.join(BASE, "v4_radar_status.json")
UA = "Mozilla/5.0"
URL_GRAD = "https://pumpdata.fun/graduations/{day}.json"
URL_COIN = "https://pumpdata.fun/coin?q={mint}"
URL_CANDLES = "https://pumpdata.fun/candles/{mint}.json?res=1m"
URL_EVENTS = "https://pumpdata.fun/events/since.json?since={since}"
KEY = os.environ.get("PTKEY", "").strip()
HEAD = {"User-Agent": UA, "Accept": "application/json"}
if KEY:
    HEAD["x-api-key"] = KEY

LOOKBACK_S = 24 * 3600       # v4.6：毕业上限放宽到24小时，扫描窗口同步覆盖24小时
PENDING_COOLDOWN_S = 600     # 暂无任何价格的币，10分钟后再试一次
PENDING_MAX_AGE_S = 3 * 3600 # 连续3小时都拿不到价格则放弃，避免无限堆积
PENDING_PREFIX = "pending:"
MAX_CANDS_PER_RUN = 20       # 单轮最多查20币，保证5分钟调度内跑完；未查到的下轮继续，不标seen不漏单
MAX_SNAP_PER_RUN = 6         # 单轮最多补6个自建5分快照，控制总耗时
EST_MIN_MCAP = 1000.0        # 仅用于存档快照的下限；估算价已不再用于推送
TABLE_FRESH_S = 2 * 3600     # 数据商真价账允许的最大滞后；自记价上线后由自记接管、不再因此停推
# 2026-12-25 20:30 用户拍板：出生第5分真价改由自己当场记录（低价保护1000刀），规则一字不改
SELF_MCAP5_STATUS = os.path.join(BASE, "self_mcap5_status.json")
SELF_MCAP5_FILE = os.path.join(BASE, "data_warehouse/self_mcap5.jsonl")
SELF_MCAP5_MIN = 1000.0
SELF_MCAP5_ALIVE_S = 20 * 60  # 自记任务超过20分钟没跑就视为离线，退回原真价关卡
SELF_GRAD_STATUS = os.path.join(BASE, "self_grad_status.json")
SELF_GRAD_FILE = os.path.join(BASE, "data_warehouse/self_grad.jsonl")
SELF_GRAD_ALIVE_S = 20 * 60   # 自记毕业任务离线时回退官方毕业榜

def save_status(info):
    """落盘数据源体检状态，供日报读取「今天为什么没推」。"""
    try:
        with open(STATUS_FILE, "w", encoding="utf-8") as fp:
            json.dump(info, fp, ensure_ascii=False)
    except Exception as e:
        print(f"  [状态写入失败] {e}", flush=True)


def table_freshness():
    """查数据商 coins 账的更新时间。返回 (可用, tables_as_of原文, 落后分钟)。"""
    d = get("https://pumpdata.fun/launches/since.json", timeout=10)
    asof = (d.get("tables_as_of") or "") if isinstance(d, dict) else ""
    if not asof:
        return False, "", None
    try:
        ts = datetime.datetime.strptime(asof, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc).timestamp()
        lag_s = max(0, int(time.time() - ts))
        return lag_s <= TABLE_FRESH_S, asof, round(lag_s / 60)
    except Exception:
        return False, asof, None


def self_mcap5_ready():
    """自记第5分真价是否在线：最近20分钟跑过且抄到过有效价。"""
    try:
        st = json.load(open(SELF_MCAP5_STATUS, encoding="utf-8"))
        age = time.time() - float(st.get("checked_at") or 0)
        if age <= SELF_MCAP5_ALIVE_S and (
                int(st.get("this_run_ok") or 0) > 0 or int(st.get("recorded_today") or 0) > 0):
            return True, st
    except Exception:
        pass
    return False, None


def load_self_mcap5():
    """读近24小时自记的有效第5分真价：mint -> (mcap5_usd, age_s)。"""
    out = {}
    now = time.time()
    if not os.path.exists(SELF_MCAP5_FILE):
        return out
    try:
        for line in open(SELF_MCAP5_FILE, encoding="utf-8"):
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("gate") != "ok":
                continue
            if now - float(r.get("recorded_at") or 0) > 24 * 3600:
                continue
            v = f(r.get("mcap5_usd"))
            if v is None or v < SELF_MCAP5_MIN:
                continue
            m = r.get("mint")
            if m:
                out[m] = (v, int(r.get("age_s") or 0))
    except Exception as e:
        print(f"  [自记价读取失败] {e}", flush=True)
    return out


def get(url, timeout=20):
    try:
        r = urllib.request.urlopen(urllib.request.Request(url, headers=HEAD), timeout=timeout)
        return json.loads(r.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        print(f"  [HTTP {e.code}] {url.split('?')[0][-60:]}", flush=True)
        return None
    except Exception as e:
        print(f"  [{type(e).__name__}] {str(e)[:80]}", flush=True)
        return None


def f(v):
    return rules_v4.f(v)


def load_state():
    """返回 (已完成判定的 seen, 待补5分市值的 pending)。兼容旧版纯 mint->时间戳 文件。"""
    seen, pending = {}, {}
    try:
        d = json.load(open(SEEN_FILE, encoding="utf-8"))
    except Exception:
        return seen, pending
    now = time.time()
    for k, v in d.items():
        if not k.startswith(PENDING_PREFIX):
            if isinstance(v, (int, float)) and now - float(v) < 7 * 86400:
                seen[k] = float(v)
            continue
        if isinstance(v, dict):
            first = float(v.get("first") or now)
            last = float(v.get("last") or first)
        else:
            first = last = float(v)
        if now - first < PENDING_MAX_AGE_S:
            pending[k[len(PENDING_PREFIX):]] = {"first": first, "last": last}
    return seen, pending


def save_state(seen, pending):
    d = dict(seen)
    for m, v in pending.items():
        d[PENDING_PREFIX + m] = v
    with open(SEEN_FILE, "w", encoding="utf-8") as fp:
        json.dump(d, fp, ensure_ascii=False)


def recent_graduations(window_s=LOOKBACK_S):
    """取当天+昨天毕业榜里最近 window_s 秒内毕业的币（跨 UTC 日不漏；不再卡15分钟死窗口）。"""
    now = int(time.time())
    out = {}
    for delta in (0, 1):
        day = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=delta)).strftime("%Y-%m-%d")
        d = get(URL_GRAD.format(day=day))
        if not isinstance(d, dict):
            continue
        cols = d.get("columns") or []
        for row in d.get("graduations") or []:
            r = dict(zip(cols, row))
            m = r.get("mint")
            g = f(r.get("graduated_at"))
            if not m or g is None:
                continue
            if 0 <= now - g <= window_s:
                out[m] = r
    return out


def coin_info(mint):
    d = get(URL_COIN.format(mint=mint), timeout=8)
    coins = (d.get("coins") or []) if isinstance(d, dict) else []
    return coins[0] if coins else {}


def load_snap():
    try:
        d = json.load(open(SNAP_FILE, encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_snap(snap):
    # 只保留最近24小时的出生记录，防止文件无限膨胀
    now = time.time()
    keep = {m: v for m, v in snap.items()
            if isinstance(v, dict) and now - float(v.get("created") or now) < 24 * 3600}
    with open(SNAP_FILE, "w", encoding="utf-8") as fp:
        json.dump(keep, fp, ensure_ascii=False)


def candle_mcap5(mint, created):
    """用同源1分钟K线反算出生第5分钟市值：第5分钟附近(±2分内优先早)最高价 x 当时SOL价 x 10亿供应。
    历史158币核对：中位约为官方5分市值的0.97，约56%在±10%内，属近似口径。"""
    cr = f(created)
    if cr is None or cr <= 0:
        return None
    d = get(URL_CANDLES.format(mint=mint), timeout=8)
    if not isinstance(d, dict):
        return None
    sol_live = f(d.get("sol_usd"))
    t5 = (int(cr) // 60 * 60 + 300) * 1000
    cands = []
    for x in (d.get("candles") or []):
        if not isinstance(x, list) or len(x) < 7 or x[2] is None:
            continue
        if abs(x[0] - t5) > 120000:
            continue
        # 优先用同一根K线的 vol_usd/vol_sol 还原当时SOL价，否则退回接口给的当前SOL价
        sol = (float(x[6]) / float(x[5])) if (x[5] and x[6] and float(x[5]) > 0 and float(x[6]) > 0) else sol_live
        if not sol or sol < 10 or sol > 500:
            sol = sol_live
        if not sol or sol <= 0:
            continue
        val = float(x[2]) * sol * 1e9  # x[2] = 该分钟最高价(SOL计价)
        if val > 0:
            cands.append((abs(x[0] - t5), x[0] > t5, val))
    if not cands:
        return None
    cands.sort()
    return cands[0][2]


def collect_snapshot():
    """A+B 的 B：从实时事件流攒新币出生时间，出生满5分钟后存下自己的5分市值快照。"""
    snap = load_snap()
    now = int(time.time())
    since = now - 7200
    for _ in range(8):
        d = get(URL_EVENTS.format(since=since), timeout=8)
        if not isinstance(d, dict):
            break
        for e in (d.get("events") or []):
            if e.get("kind") != "create" or not e.get("mint"):
                continue
            m = e["mint"]
            if m in snap:
                continue
            cr = f(e.get("created") or e.get("ts"))
            if cr:
                snap[m] = {"created": cr, "symbol": e.get("symbol"), "val": None, "basis": None}
        if not d.get("more") or not d.get("next_since"):
            break
        since = d["next_since"]
    todo = [m for m, v in snap.items()
            if not v.get("val") and now - float(v.get("created") or now) >= 300]
    todo.sort(key=lambda m: float(snap[m].get("created") or 0), reverse=True)
    for m in todo[:MAX_SNAP_PER_RUN]:
        val = candle_mcap5(m, snap[m].get("created"))
        if val is not None:
            snap[m]["val"] = val
            snap[m]["basis"] = "candle_est"
            snap[m]["saved_at"] = now
    save_snap(snap)
    return snap


def resolve_price(mint, created=None, snap=None, self_map=None):
    """正式价源=自己当场记的出生第5分真价（>=1000刀）；没有就无价、不推送。
    绝不回落到估算价或数据商落后账。自记离线时才用回官方 market_cap_usd_at_5m。"""
    if self_map is not None:
        hit = self_map.get(mint)
        if hit:
            return hit[0], "self_mcap5", None
        return None, "none", None
    ci = coin_info(mint)
    m5 = f(ci.get("market_cap_usd_at_5m"))
    return m5, ("mcap5" if m5 is not None else "none"), ci.get("symbol")


ALIVE_RATIO_MIN = 0.70  # 推前活着检查：现价跌破自记5分价70%就不推（10天回测：挡36%砸穿、仅误杀6%的≥3倍大牛）


def alive_check(mint, mcap5_self):
    """推前活着检查：现价/自记5分价 < 70% 或池子塌成薄池就挡掉。
    返回 (True,说明) 通过；(False,原因) 确认已塌；(None,原因) 查询失败、留给下轮重试。"""
    d = get("https://pumpdata.fun/now/%s.json" % mint, timeout=12)
    if not isinstance(d, dict):
        return None, "实时价查询失败"
    mcap = f(d.get("market_cap_usd"))
    thin_sol = f(d.get("thin_market_cap_sol"))
    if mcap is None or mcap <= 0:
        if thin_sol is not None and thin_sol < 10.0:
            return False, "池子已塌(%.1f SOL)" % thin_sol
        # 只有明确测到池子<10 SOL 才算「确认塌了」；接口暂时没给出价不能当死币划掉，
        # 否则会把 Niche 这类仍活着、后来翻倍的币永久写进 seen 漏掉。
        return None, "实时暂定不出价（下轮重试，不硬推也不划掉）"
    ratio = mcap / mcap5_self if mcap5_self else 1.0
    if ratio < ALIVE_RATIO_MIN:
        return False, "现价$%.0f只剩自记价%.0f%%" % (mcap, ratio * 100)
    return True, "活着(现价/自记价=%.0f%%)" % (ratio * 100)


def self_grad_ready():
    """自记毕业名单是否在线：最近20分钟跑过 + 处于正式模式 + 记录文件非空。
    毕业事件是间歇性的，空轮(this_run_ok=0)不代表任务离线，
    绝不能因此退回慢一小时的数据商毕业榜。"""
    try:
        st = json.load(open(SELF_GRAD_STATUS, encoding="utf-8"))
        age = time.time() - float(st.get("checked_at") or 0)
        if age > SELF_GRAD_ALIVE_S:
            return False
        if str(st.get("mode") or "") != "live_self_grad":
            return False
        if not os.path.exists(SELF_GRAD_FILE) or os.path.getsize(SELF_GRAD_FILE) <= 0:
            return False
        return True
    except Exception:
        pass
    return False


def load_self_graduations(window_s=LOOKBACK_S):
    """读自己实时记的毕业名单，结构与 recent_graduations() 一致，不再等数据商小时补表。"""
    now = time.time()
    out = {}
    if not os.path.exists(SELF_GRAD_FILE):
        return out
    try:
        for line in open(SELF_GRAD_FILE, encoding="utf-8"):
            try:
                r = json.loads(line)
            except Exception:
                continue
            m = r.get("mint")
            ga = f(r.get("graduated_at"))
            if not m or ga is None or not (0 <= now - ga <= window_s):
                continue
            row = {
                "mint": m,
                "created": f(r.get("created")),
                "graduated_at": ga,
                "graduated_after_s": f(r.get("graduated_after_s")),
                "same_second": r.get("same_second"),
                "buyers_first_10s": f(r.get("buyers_first_10s")),
                "bundle_supply_share": f(r.get("bundle_supply_share")),
                "symbol": r.get("symbol"),
                "_rec": float(r.get("recorded_at") or 0),
            }
            prev = out.get(m)
            if prev is None or row["_rec"] >= prev["_rec"]:
                out[m] = row
    except Exception as e:
        print(f"  [自记毕业读取失败] {e}", flush=True)
    return out


def prefilter(r):
    """v4.6 粗筛：只按毕业耗时/捆绑/买家/同秒做粗筛，省 /now 调用；最终判定仍走 push_decision。"""
    g = f(r.get("graduated_after_s"))
    bu = f(r.get("bundle_supply_share"))
    b = f(r.get("buyers_first_10s"))
    if rules_v4.HARD_SCREEN_ENABLED:
        if g is None or g < rules_v4.HARD_MIN_GRAD_S or g > rules_v4.HARD_MAX_GRAD_S:
            return False
        if bu is None or bu > rules_v4.HARD_MAX_BUNDLE:
            return False
        if b is None or b > rules_v4.HARD_MAX_BUYERS:
            return False
    else:
        if g is None or g < rules_v4.GRAY_MIN_S or g > rules_v4.GRAD_MAX_S:
            return False
    if int(r.get("same_second") or 0) == 1:
        return False
    return True


def fmt_money(v):
    v = f(v)
    if v is None:
        return "-"
    return f"${v/1e6:.2f}M" if v >= 1e6 else (f"${v/1e3:.1f}K" if v >= 1e3 else f"${v:,.0f}")


def main():
    dry = "--dry" in sys.argv or "--live" not in sys.argv
    mode = "dry" if dry else "live"
    print(f"=== 新币雷达 v4.6 唯一推送入口（{mode} | {rules_v4.VERSION} | 价源=自记第5分真价·估算不推送）===", flush=True)
    seen, pending = load_state()
    snap = collect_snapshot()
    print(f"自建5分快照 {len(snap)} 币（已存市值 {sum(1 for v in snap.values() if v.get('val'))} 币，仅存档）", flush=True)
    fresh, asof, lag_tbl = table_freshness()
    self_ok, self_st = self_mcap5_ready()
    self_map = load_self_mcap5() if self_ok else None
    if not fresh and not self_ok:
        reason = (f"数据商出生5分市值账停在 {asof or '未知'}（落后 {lag_tbl if lag_tbl is not None else '?'} 分钟，"
                  f"阈值 {TABLE_FRESH_S//60} 分钟），且自记价离线，按真价关卡只存不推")
        print(f"[暂停推送] {reason}", flush=True)
        save_status({"checked_at": int(time.time()), "tables_as_of": asof,
                     "lag_min": lag_tbl, "fresh": False, "paused": True,
                     "price_source": "none", "reason": reason, "mode": mode})
        save_state(seen, pending)
        return
    if self_ok:
        note = ("" if fresh else "数据商补账滞后，已由自记第5分真价接管") + "；推前活着检查=开(现价<自记价70%或塌池不推)"
        print(f"[价源] 自记第5分真价生效：近24小时 {len(self_map)} 币有效价（最低{SELF_MCAP5_MIN:.0f}刀）；"
              f"数据商账 {asof or '未知'}（落后 {lag_tbl} 分钟）", flush=True)
        psrc = "self_mcap5"
    else:
        note = ""
        print(f"[真价关卡] 自记离线，回退官方：账更新到 {asof}（落后 {lag_tbl} 分钟）", flush=True)
        psrc = "official_mcap5"
    sg_ok = self_grad_ready()
    save_status({"checked_at": int(time.time()), "tables_as_of": asof,
                 "lag_min": lag_tbl, "fresh": fresh, "paused": False,
                 "price_source": psrc, "grad_source": "self_grad" if sg_ok else "official_graduations",
                 "self_mcap5_min": SELF_MCAP5_MIN if self_ok else None,
                 "self_mcap5_count": len(self_map) if self_map else 0,
                 "reason": note, "mode": mode})
    grads = load_self_graduations() if sg_ok else recent_graduations()
    now = int(time.time())
    lag_min = round((now - max([f(r.get("graduated_at")) or 0 for r in grads.values()] or [0])) / 60)
    print(f"最近{LOOKBACK_S//3600}小时毕业名单({'自记实时' if sg_ok else '官方榜'}) {len(grads)} 币（最新毕业距今约{lag_min}分钟）", flush=True)
    cands = []
    for m, r in grads.items():
        if m in seen or not prefilter(r):
            continue
        p = pending.get(m)
        if p and now - float(p["last"]) < PENDING_COOLDOWN_S:
            continue
        cands.append(r)
    # 优先处理最新毕业的币；本轮处理不完的留到下一轮（不写seen、不漏单）
    cands.sort(key=lambda r: f(r.get("graduated_at")) or 0, reverse=True)
    total_cands = len(cands)
    cands = cands[:MAX_CANDS_PER_RUN]
    print(f"粗筛后待查市值 {total_cands} 币，本轮查 {len(cands)} 币（待补重试 {len(pending)} 币）", flush=True)
    pushed = 0
    dropped = 0
    nodata = 0
    for r in cands:
        m = r["mint"]
        now = int(time.time())
        price, basis, sym_ci = resolve_price(m, r.get("created"), snap, self_map)
        symbol = sym_ci or r.get("symbol") or m[:6]
        dec, gray, reasons = rules_v4.push_decision(
            price, r.get("same_second"), r.get("graduated_after_s"),
            r.get("bundle_supply_share"), r.get("buyers_first_10s"))
        if dec == "无数据":
            nodata += 1
            first = (pending.get(m) or {}).get("first", now)
            pending[m] = {"first": first, "last": now}
            print(f"  [待补] {symbol} 尚无自记出生5分真价(或不足{SELF_MCAP5_MIN:.0f}刀)，{PENDING_COOLDOWN_S//60}分钟后重试（不拿估算价顶）", flush=True)
            continue
        # 拿到真实价格并完成判定后，才写入 seen；不再永久跳过无数据币
        pending.pop(m, None)
        seen[m] = now
        if dec != "推送":
            dropped += 1
            print(f"  [筛掉] {symbol}({basis}) {';'.join(reasons)}", flush=True)
            continue
        if basis == "self_mcap5":
            alive, why_alive = alive_check(m, price)
            if alive is None:
                seen.pop(m, None)
                pending[m] = {"first": (pending.get(m) or {}).get("first", now), "last": now}
                nodata += 1
                print(f"  [待补] {symbol} {why_alive}，下轮重试（不硬推）", flush=True)
                continue
            if not alive:
                dropped += 1
                print(f"  [推前挡掉] {symbol} {why_alive}（自记价{fmt_money(price)}，按推前活着检查不推）", flush=True)
                continue
        lag = round((now - (f(r.get("graduated_at")) or now)) / 60)
        is_est = False
        title = f"新币雷达 v4.6 · {symbol}"
        ref_line = prob_reference.reference_line(price, r.get("graduated_after_s"), gray)
        if is_est:
            basis_line = ("口径提醒：数据商暂缺官方出生5分市值，本条按出生第5分钟K线折算"
                          "（与官方值约3%中位差，档位可能有偏差，不是精确值）\n")
            lag_line = (f"数据时效：毕业已过{lag}分钟（数据源延迟）；推送价为出生第5分钟估算、非当前价\n"
                        if lag > 15 else "")
            price_label = "推送价(出生5分K线估算)"
        elif basis == "self_mcap5":
            basis_line = "价源：本币出生第5分真价由我们自己当场记录存档（不等数据商补账；不足1000刀按薄池不推）\n"
            lag_line = (f"数据时效：毕业已过{lag}分钟（数据源延迟）；推送价为出生5分自记真价、非当前价\n"
                        if lag > 15 else "")
            price_label = "推送价(出生5分自记真价)"
        else:
            basis_line = ""
            lag_line = (f"数据时效：毕业已过{lag}分钟（数据源延迟）；推送价为出生5分市值、非当前价\n"
                        if lag > 15 else "")
            price_label = "推送价(5分市值)"
        desp = (f"币名：{symbol}\n合约：{m}\n{price_label}：{fmt_money(price)}\n"
                f"毕业耗时：{round(f(r.get('graduated_after_s')) or 0)}秒\n"
                f"捆绑占比：{round(f(r.get('bundle_supply_share')) or 0, 4)}\n"
                f"前10秒买家：{r.get('buyers_first_10s')}\n"
                f"欧易可搜代理：{'是(>=1万U)' if rules_v4.okx_proxy(price) else '否'}\n"
                f"灰区提醒：{'是·建议降仓/人工看' if gray else '否'}\n"
                f"判定：{'; '.join(reasons) if reasons else 'A档主区间'}\n"
                + basis_line + lag_line
                + ((ref_line + "\n") if ref_line else "")
                + "操作提醒（每笔5U·总本金20U）：一天最多接4笔，别加码别补仓；跌破7成或收到『已塌别买』提醒立刻走。\n"
                + f"规则：{rules_v4.VERSION}（小本金硬筛：价≤8千、毕业5分钟~24小时、捆绑≤0.20、前10秒买家≤20人；宁可漏大牛也要少亏）")
        ok, channel, why = push_notify(title, desp, print, lane="v4", dry=dry)
        rec = {"ts_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
               "ts_epoch": now, "lane": "v4", "mint": m, "symbol": symbol,
               "price": price, "price_basis": basis, "mcap5": price if not is_est else None,
               "same_second": r.get("same_second"),
               "graduated_after_s": f(r.get("graduated_after_s")),
               "bundle_supply_share": f(r.get("bundle_supply_share")),
               "buyers_first_10s": f(r.get("buyers_first_10s")),
               "gray": gray, "okx_proxy": rules_v4.okx_proxy(price),
               "grad_lag_min": lag, "reasons": reasons, "rules_version": rules_v4.VERSION,
               "prob_ref_version": prob_reference.VERSION,
               "mode": mode, "push_channel": channel, "push_ok": ok}
        with open(LOG_FILE, "a", encoding="utf-8") as fp:
            fp.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        pushed += 1
        print(f"  [推送] {symbol} {fmt_money(price)}({basis}) 毕业{round(f(r.get('graduated_after_s')))}秒 "
              f"滞后{lag}分 灰区={gray} 通道={channel}", flush=True)
    save_state(seen, pending)
    print(f"[完成] 扫描{len(grads)} 粗筛{len(cands)} 推送{pushed} 筛掉{dropped} 待补{nodata} | 模式={mode}", flush=True)


if __name__ == "__main__":
    main()
