# -*- coding: utf-8 -*-
"""毕业雷达 v6 · 严格规则（宁缺勿滥）
=====================================
唯一入池条件（两条同时满足）：
  1) 非秒毕业，且毕业耗时 graduated_after_s >= 300 秒（慢毕业）
  2) 毕业（迁移）后第 5 分钟市值在 $40,000 ~ $60,000 区间（2027-01-01 晚改：原 >=$10万）

口径修正（2027-01-01 晚查明）：pumpdata /coin 的 market_cap_usd_at_5m 是【出生后第5分钟】的市值，
          不是【毕业后第5分钟】；旧 27 天回测（27 天 48 个、>=2x 90%）既用错了时点、又只统计了
          “后来真的毕业了”的币（实盘第5分钟并不知道它未来会毕业），结论作废，不再引用。
          现在这条规则的依据只有一个：近 8 天雷达自己按【毕业后第5分钟】真实测量的 176 个近线币，
          用 5 分钟 K 线回算的真实峰值（只算入场后）：
  · $4~6 万档 18 个：峰值中位 2.38x、>=2x 50%、>=3x 39%、>=5x 28%（全档 35%/17%/7%）
  · $6~10 万档 5 个：>=2x 20%（差）；$1~4 万档（153 个）：>=2x 约 35%
  · 全部 176 个：入场后 30 分钟收盘中位只剩 0.25x → 峰值不是落袋收益，必须按卖出纪律快进快出
  · 样本只有 8 天、4~6万档只有 18 个，属于“小样本先按这个跑、每天继续用真实回算复核”

停推只记（2027-01-01 晚，用户拍板）：上述依据是“最高摸到几倍”的纸面峰值，抓不到。
   用云端真实 5 分钟 K 线（12-30/12-31 共 197 币）按可执行的挂单/回落顺序逐笔回测，
   4~6 万档 24 笔全买 120U 收回 104.6U、净亏 15.40U，28 组止盈/回落组合全负，
   且 4~6 万是各市值档里唯一亏的一档 → 规则A 与规则P 一并停推、只记录不推送微信，
   雷达照常评测/记账/回算，继续攒真实数据；找到按真实买卖路径为正的条件再恢复推送。

数据源（都免费，带 key 不限次）：
  1) GET /graduations/since.json?since=   实时毕业事件（graduated_after_s / same_second / symbol）
  2) GET /candles/{mint}.json?res=1m      毕业后第 5 分钟那一根 1 分钟 K 的收盘价（SOL）
                                           × sol_usd × 1e9 = 市值
  3) GET /now/{mint}.json                 K 线取不到时的兜底（当前市值）

兜底（2026-12-31 用户拍板加，防漏币）：
  · 按日毕业名单回扫：每轮除 since 流外，再扫 /graduations/{UTC日}.json 最近 3 小时的慢毕业，
    补 since 流漏掉的（多为挂了很久才毕业的老币）；已评过/在队列的不重复进。
  · 测不到价不丢：K 线无价且 /now 也没数（或 target 已过 15 分钟、/now 不再代表第 5 分钟市值）
    → 留在 pending 按 RETRY_DELAYS 退避重试（10分/30分/2小时/6小时/12小时），用尽才记死盘到 v6_unmeasured.jsonl。

规则B（2026-12-31 用户拍板：先开影子，只记不推，微信别爆）：
  慢毕业 1~24 小时（3600 <= graduated_after_s < 86400）+ 毕业后第 5 分钟市值 $3,000~8,000
  + 捆绑盘占比 bundle 0.2~0.4 + 前 10 秒买家数 buyers10s 5~20（5 <= n < 20）。
  命中只写 v6_shadow.jsonl（pass=true/false 都记，含未过原因）+ 进 24h 路径跟踪，
  绝不推送微信、不进 v6_push_log。只有 v6 主规则没命中时才评规则B。
  字段来源：since 流不带 bundle/buyers，按毕业生日从 /graduations/{UTC日}.json 补齐。
  字段延迟修复（2026-12-31）：日名单的 bundle/买家数约比毕业晚 25 分钟才收录，毕业后 5 分钟
  评估时查不到 → 当轮记 bundle_na/buyers_na 并入 state["shadow_fix"]，之后每轮重查日名单，
  齐了追加一条 fix=true 的重判记录到 v6_shadow.jsonl（真通过则补进 24h 跟踪）；每轮还会
  从 v6_shadow.jsonl 自愈找回 6h 内未补过的 NA 记录（state 丢了也能补）。

规则N（被挡近线档观察，2026-12-31 用户要"持续观察"）：只记不推、不占微信额度。
  任何慢毕业币测完第 5 分钟市值后，若没到 10 万门槛但落在 $10,000~$100,000（近线档），
  立刻往 v6_near.jsonl 记一条 near（含 bundle/买家数等特征，缺的到结题时再查日名单补上），
  并进 state["near"] 队列；等它入场满 24 小时（+10 分钟缓冲）后抓 24 小时 5 分钟 K 线，
  算出这一档的真实成绩（峰值几倍、30分/2h/6h/24h 各跌到几倍、最低几倍、最后几倍），
  追加一条 near_done 记录后出队。抓不到 K 线就退避重试（15分/1h/3h/6h），用尽记 near_nodata。
  目的：攒 2~3 周真实数据，再决定"被挡的好币"值不值得另外开规则拉进来。

规则P（实时盯盘·能推再推；2026-12-31 用户拍板"实时观察，能推了再推，就像刚才那两个大牛币一样"）：
  近线档（第5分钟市值 $10,000~$100,000、当时被 10 万门槛挡住）的币，入场（毕业+5分钟）后
  6 小时内每轮（约5分钟）用 /now 查一次实时市值，第一次同时满足「实时市值 ≥ $100,000」
  且「≥ 入场市值的 2 倍」→ 立刻补推微信（同一币只推一次；每日上限 = 微信 5 条免费额度 - 主规则 A 当日已推条数，2027-01-01 由固定 3 条改为动态分配）。
  触发时点写 v6_near.jsonl（type=near_push / near_trig），补推记录写 v6_push_log.jsonl（rule=N-live）；
  触发信息存进 state["near"]，24h 回算时一并给出触发后还涨了几倍（peak_after_trig 等）。
  回测口径（197 个近线档、5分钟K线）：触发后 30 分钟中位 0.69 倍、7/17 还能再翻倍，
  faucet(+9分触发、之后还有8.4倍)、MM(+63分、5.7倍)、YUTO、Dittmann(3.6倍) 等能被抓到；
  是晚补推，必须快进快出；卖出纪律（2027-01-01 回测 24 个触发样本：死拿 6h 均值 0.56x，
  「从最高点回落 20% 就卖」均值 1.00x）已写入推送文案，near_done 加 trail20_exit 持续验证。
  只盯上线之后新进近线档的币，不追已经涨完的存量。

用法：
  python v6_graduation_radar.py --shadow   # 影子：只记账不推送（默认，workflow 现在跑这个）
  python v6_graduation_radar.py --live     # 真推（还需环境变量 V6_PUSH_ENABLED=1）
  python v6_graduation_radar.py --dry      # 只打印，不落盘、不推送
"""
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(BASE_DIR, "v6_state.json")
LOG = os.path.join(BASE_DIR, "v6_log.jsonl")
PUSH_LOG = os.path.join(BASE_DIR, "v6_push_log.jsonl")
STATUS = os.path.join(BASE_DIR, "v6_status.json")
PATH_LOG = os.path.join(BASE_DIR, "v6_path.jsonl")   # 命中币从入场起 24 小时的 1 分钟价格路径（用来回测退出规则）
UNMEASURED_LOG = os.path.join(BASE_DIR, "v6_unmeasured.jsonl")  # 重试用尽仍测不到价 → 死盘留痕（审计是否漏掉大币）
TRACK_S = 24 * 3600

URL = "https://pumpdata.fun"
KEY = (os.environ.get("PTKEY") or os.environ.get("PDK") or "").strip()

MIN_GRAD_S = 300           # 慢毕业门槛（也是“非秒毕业”的充分条件）
GRAD_PLUS_S = 300          # 毕业后第 5 分钟
MCAP_MIN = 40000.0         # 2027-01-01 晚：毕业后第5分钟市值区间下限（原 100000 门槛作废，依据见文件头）
MCAP_MAX = 60000.0         # 区间上限（不含）：$4~6万档是近8天真实回算里最好的一档
MAX_PAGES = 12
PENDING_TTL = 30 * 3600        # 待补测最长保留（2026-12-31 由 6h 放宽到 30h）：测不到价不立刻丢，退避重试
SEEN_TTL = 30 * 86400
RECON_WINDOW = 3 * 3600        # 按日毕业名单回扫最近 3 小时（名单约晚 1 小时齐，兜底 since 流漏掉的慢毕业）
NOW_FALLBACK_MAX_AGE = 900     # 只有 target 后 15 分钟内才允许 /now 兜底（延迟补测时 /now 已不是第 5 分钟市值）
RETRY_DELAYS = [600, 1800, 7200, 21600, 43200]   # 测不到价后的重试间隔：10分/30分/2小时/6小时/12小时

# 规则B（影子记账，只记不推；2026-12-31 用户拍板）
SHADOW_LOG = os.path.join(BASE_DIR, "v6_shadow.jsonl")  # 规则B影子记录（每行=一个进窗候选，pass=true/false）
B_GRAD_MIN, B_GRAD_MAX = 3600, 86400      # 慢毕业 1~24 小时
B_MCAP_MIN, B_MCAP_MAX = 3000.0, 8000.0   # 毕业后第 5 分钟市值 $3,000~8,000
B_BUNDLE_MIN, B_BUNDLE_MAX = 0.2, 0.4     # bundle 0.2~0.4
B_BUYERS_MIN, B_BUYERS_MAX = 5, 20        # 前 10 秒买家数 5~20（5 <= n < 20）
SHADOW_FIX_TTL = 6 * 3600                 # 影子待补字段最长等 6 小时（日名单约 25 分钟齐）

# 规则N（被挡近线档观察，只记不推；2026-12-31 用户要"持续观察"）
NEAR_LOG = os.path.join(BASE_DIR, "v6_near.jsonl")   # 规则N记录：near=进档留档，near_done=24h后回算，near_nodata=抓不到K线
NEAR_MCAP_MIN, NEAR_MCAP_MAX = 10000.0, 100000.0     # 第5分钟市值 $10,000~$100,000（不够10万门槛但接近）
NEAR_HORIZON = 24 * 3600                  # 入场后观察 24 小时
NEAR_GRACE = 600                          # 满 24h 后再等 10 分钟让 K 线落稳
NEAR_RETRY = [900, 3600, 10800, 21600]    # 抓不到 K 线时的重试间隔：15分/1小时/3小时/6小时

# 规则P（实时盯盘·能推再推；2026-12-31 用户拍板）
WATCH_H = 6 * 3600            # 入场后实时盯 6 小时（回测里 faucet +9分、MM +63分、VIRUS +223分触发，6h 盖住）
WATCH_TRIG_MCAP = 100000.0    # 触发条件1：实时市值 ≥ $10 万（重新站上主门槛）
WATCH_TRIG_MULT = 2.0         # 触发条件2：实时市值 ≥ 入场（第5分钟）市值的 2 倍
TOTAL_PUSH_DAILY_CAP = 5      # 微信免费额度 5 条/天：主规则A + 规则P 合计
NEAR_PUSH_ENABLED = False     # 2027-01-01：规则P 停推、只记（5 笔推送全在顶部；有肉的是主规则A）
A_PUSH_ENABLED = False        # 2027-01-01 晚：规则A 停推、只记（真实5mK线全买回测 4~6万档净亏 15.40U）
                              # 规则P 每日上限 = TOTAL_PUSH_DAILY_CAP - 主规则A当日已推条数（2027-01-01 优化）

TZ = datetime.timezone(datetime.timedelta(hours=8))


# ---------------------------------------------------------------- 基础工具
def bj(ts):
    return datetime.datetime.fromtimestamp(int(ts), TZ).strftime("%m-%d %H:%M")


def money(v):
    if v is None:
        return "-"
    v = float(v)
    if v >= 1e8:
        return "$%.2f亿" % (v / 1e8)
    if v >= 1e6:
        return "$%.2fM" % (v / 1e6)
    if v >= 1e4:
        return "$%.1fK" % (v / 1e3)
    return "$%.0f" % v


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def hget(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    if KEY:
        req.add_header("x-api-key", KEY)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def hget_retry(url, tries=3):
    for i in range(tries):
        try:
            return hget(url)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(3 + 2 * i)
                continue
            if e.code in (400, 401, 402, 403, 404):
                return None
            time.sleep(1.0 + i)
        except Exception:
            time.sleep(1.0 + i)
    return None


def iso_ts(s):
    try:
        return int(datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp())
    except Exception:
        return None


# ---------------------------------------------------------------- 1) 毕业事件
def norm_event(g):
    return {
        "mint": g.get("mint"),
        "created": int(g.get("created") or 0),
        "ts": int(g.get("ts") or 0),
        "grad": int(g.get("graduated_after_s") or 0),
        "same_second": bool(g.get("same_second")),
        "symbol": g.get("symbol") or "",
        "name": g.get("name") or "",
        "bundle": g.get("bundle_supply_share"),
        "buyers10s": g.get("buyers_first_10s"),
        "top": g.get("top_buyer_share"),
    }


def fetch_since(cursor):
    """从 /graduations/since.json 拉 since 之后的事件；返回 (events, covered_from)。"""
    events = []
    covered_from = None
    since = int(cursor)
    for _ in range(MAX_PAGES):
        d = hget_retry("%s/graduations/since.json?since=%d" % (URL, since))
        if not d:
            break
        if covered_from is None:
            ks = iso_ts(d.get("kept_since") or "")
            covered_from = ks if ks is not None else int(d.get("since") or since)
        for g in d.get("graduations") or []:
            if g.get("mint"):
                events.append(norm_event(g))
        nxt = int(d.get("next_since") or 0)
        if not d.get("more") or nxt <= since:
            break
        since = nxt
    return events, covered_from


def fetch_from_day_files(from_ts, to_ts):
    """接口只保留最近 1 小时；空窗用按日毕业名单补齐。"""
    out = []
    d0 = datetime.datetime.fromtimestamp(from_ts, datetime.timezone.utc).date()
    d1 = datetime.datetime.fromtimestamp(to_ts, datetime.timezone.utc).date()
    day = d0
    while day <= d1:
        d = hget_retry("%s/graduations/%s.json" % (URL, day.isoformat()))
        if d:
            cols = d.get("columns") or []
            for row in d.get("graduations") or []:
                r = dict(zip(cols, row))
                ts = int(r.get("graduated_at") or 0)
                if from_ts < ts <= to_ts and r.get("mint"):
                    out.append({
                        "mint": r.get("mint"),
                        "created": int(r.get("created") or 0),
                        "ts": ts,
                        "grad": int(r.get("graduated_after_s") or 0),
                        "same_second": bool(r.get("same_second")),
                        "symbol": "",
                        "name": "",
                        "bundle": r.get("bundle_supply_share"),
                        "buyers10s": r.get("buyers_first_10s"),
                        "top": r.get("top_buyer_share"),
                    })
        day += datetime.timedelta(days=1)
    return out


def fetch_day_slow(from_ts, to_ts):
    """按日毕业名单回扫：返回 (from_ts, to_ts] 内慢毕业（非秒毕业 & grad>=MIN_GRAD_S）的事件。
    用于兜底 since 流漏掉的慢毕业；symbol 名单里没有，留空。"""
    out = []
    d0 = datetime.datetime.fromtimestamp(from_ts, datetime.timezone.utc).date()
    d1 = datetime.datetime.fromtimestamp(to_ts, datetime.timezone.utc).date()
    day = d0
    while day <= d1:
        d = hget_retry("%s/graduations/%s.json" % (URL, day.isoformat()))
        if d:
            cols = d.get("columns") or []
            for row in d.get("graduations") or []:
                r = dict(zip(cols, row))
                ts = int(r.get("graduated_at") or 0)
                if not (from_ts < ts <= to_ts) or not r.get("mint"):
                    continue
                if r.get("same_second") or int(r.get("graduated_after_s") or 0) < MIN_GRAD_S:
                    continue
                out.append({
                    "mint": r.get("mint"),
                    "created": int(r.get("created") or 0),
                    "ts": ts,
                    "grad": int(r.get("graduated_after_s") or 0),
                    "same_second": False,
                    "symbol": "",
                    "name": "",
                    "bundle": r.get("bundle_supply_share"),
                    "buyers10s": r.get("buyers_first_10s"),
                    "top": r.get("top_buyer_share"),
                })
        day += datetime.timedelta(days=1)
    return out


_DAY_CACHE = {}


def day_rows(day_iso):
    """按 UTC 日拉毕业名单并缓存（本轮内复用）：mint -> 该行 dict。"""
    if day_iso in _DAY_CACHE:
        return _DAY_CACHE[day_iso]
    rows = {}
    d = hget_retry("%s/graduations/%s.json" % (URL, day_iso))
    if d:
        cols = d.get("columns") or []
        for row in d.get("graduations") or []:
            r = dict(zip(cols, row))
            if r.get("mint"):
                rows[r["mint"]] = r
    _DAY_CACHE[day_iso] = rows
    return rows


def lookup_early(mint, grad_ts):
    """since 流不带 bundle/买家数，按毕业生日从日名单补：返回 bundle/buyers10s/top 或 None。"""
    d = datetime.datetime.fromtimestamp(int(grad_ts or 0), datetime.timezone.utc).date()
    for off in (0, 1):
        r = day_rows((d + datetime.timedelta(days=off)).isoformat()).get(mint)
        if r and (r.get("bundle_supply_share") is not None or r.get("buyers_first_10s") is not None):
            return {"bundle": r.get("bundle_supply_share"),
                    "buyers10s": r.get("buyers_first_10s"),
                    "top": r.get("top_buyer_share")}
    return None


def _judge_b(bundle, buyers):
    """规则B两个软条件判定：返回 (bundle值, 买家数, 没过原因列表)。"""
    try:
        b = float(bundle) if bundle is not None else None
    except Exception:
        b = None
    try:
        y = int(buyers) if buyers is not None else None
    except Exception:
        y = None
    fails = []
    if b is None:
        fails.append("bundle_na")
    elif not (B_BUNDLE_MIN <= b < B_BUNDLE_MAX):
        fails.append("bundle_out")
    if y is None:
        fails.append("buyers_na")
    elif not (B_BUYERS_MIN <= y < B_BUYERS_MAX):
        fails.append("buyers_out")
    return b, y, fails


def load_shadow_unfixed(now):
    """自愈：扫 v6_shadow.jsonl，找 6h 内记成 bundle_na/buyers_na 且还没补过(fix)的候选。"""
    try:
        if not os.path.exists(SHADOW_LOG):
            return []
        rows = []
        done = set()
        with open(SHADOW_LOG, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if r.get("fix"):
                    done.add((r.get("mint"), r.get("ts")))
                else:
                    rows.append(r)
        out = []
        for r in rows:
            if r.get("pass"):
                continue
            fails = r.get("fail") or []
            if "bundle_na" not in fails and "buyers_na" not in fails:
                continue
            if (r.get("mint"), r.get("ts")) in done:
                continue
            if now - int(r.get("ts") or 0) > SHADOW_FIX_TTL:
                continue
            out.append(r)
        return out
    except Exception:
        return []


def heal_shadow_fix(st, now):
    """把 v6_shadow.jsonl 里 6h 内未补的 NA 记录重新放回待补队列（state 丢了也能补）。"""
    n = 0
    for r in load_shadow_unfixed(now):
        m = r.get("mint")
        if not m or m in st["shadow_fix"]:
            continue
        st["shadow_fix"][m] = {
            "mint": m, "symbol": r.get("symbol") or "",
            "created": r.get("created"), "graduated_at": r.get("graduated_at"),
            "grad_after_s": r.get("grad_after_s"), "mcap_g5": r.get("mcap_g5"),
            "rec_ts": r.get("ts"), "rec_iso": r.get("iso"),
            "bundle": r.get("bundle"), "buyers10s": r.get("buyers10s"), "top": r.get("top"),
            "added": now, "tries": 0,
        }
        n += 1
    return n


def apply_shadow_fix(st, now):
    """对 st["shadow_fix"] 里的候选补查日名单字段并重判；返回 fix 记录列表（调用方负责落盘/统计）。
    字段齐了（bundle 与 buyers10s 都非 None）→ 重判、出 fix 记录、从队列移除；pass 则补进 24h 跟踪。
    还没齐 → tries+1 留队；超过 SHADOW_FIX_TTL 仍不齐 → 放弃（原 NA 记录保留）。"""
    out = []
    sfix = st.get("shadow_fix") or {}
    for mint in list(sfix.keys()):
        f = sfix[mint]
        if now - int(f.get("added") or 0) > SHADOW_FIX_TTL:
            sfix.pop(mint, None)
            print("[v6][shadowB] %s %s 待补字段超 %dh 仍未齐 → 放弃" % (
                mint[:8], f.get("symbol") or "?", SHADOW_FIX_TTL // 3600), flush=True)
            continue
        lu = lookup_early(mint, int(f.get("graduated_at") or 0)) or {}
        b_raw = f.get("bundle") if f.get("bundle") is not None else lu.get("bundle")
        y_raw = f.get("buyers10s") if f.get("buyers10s") is not None else lu.get("buyers10s")
        t_raw = f.get("top") if f.get("top") is not None else lu.get("top")
        if b_raw is None or y_raw is None:
            f["tries"] = int(f.get("tries") or 0) + 1
            continue
        bval, yval, fails = _judge_b(b_raw, y_raw)
        rec_ts = int(f.get("rec_ts") or now)
        rec2 = {
            "ts": rec_ts, "iso": f.get("rec_iso") or bj(rec_ts),
            "rule": "B", "mode": "shadow", "fix": True,
            "fixed_at": now, "fixed_iso": bj(now),
            "pass": not fails, "fail": fails, "mint": mint, "symbol": f.get("symbol") or "",
            "created": f.get("created"), "graduated_at": f.get("graduated_at"),
            "grad_after_s": f.get("grad_after_s"), "mcap_g5": f.get("mcap_g5"),
            "bundle": bval, "buyers10s": yval, "top": t_raw,
        }
        out.append(rec2)
        sfix.pop(mint, None)
        print("[v6][shadowB] 补字段 %s %s bundle=%s buyers=%s -> %s %s" % (
            mint[:8], f.get("symbol") or "?", bval, yval,
            "PASS" if rec2["pass"] else "-", ",".join(fails)), flush=True)
        if rec2["pass"]:
            entry_ts = int(f.get("graduated_at") or 0) + GRAD_PLUS_S
            st["track"].setdefault(mint, {
                "sym": rec2["symbol"],
                "rule": "B",
                "entry_ts": entry_ts,
                "mcap_g5": f.get("mcap_g5"),
                "until": entry_ts + TRACK_S,
                "added": now,
                "bars": 0,
            })
    st["shadow_fix"] = sfix
    return out


def eval_shadow_b(p, mcap, now):
    """规则B影子判定（只记账不推送，不进 v6_push_log）：
    慢毕业 1~24h + 毕业第5分钟市值 $3,000~8,000 的候选逐条记下 bundle/买家数；
    pass=两个软条件（bundle 0.2~0.4、前10秒买家 5~20）都过，不过的记 fail 原因。
    返回 dict（待写 v6_shadow.jsonl），不在窗口内返回 None。"""
    grad = int(p.get("grad") or 0)
    if not (B_GRAD_MIN <= grad < B_GRAD_MAX) or not (B_MCAP_MIN <= mcap < B_MCAP_MAX):
        return None
    mint = p["mint"]
    bundle = p.get("bundle")
    buyers = p.get("buyers10s")
    top = p.get("top")
    if bundle is None or buyers is None:
        lu = lookup_early(mint, int(p.get("ts") or 0))
        if lu:
            if bundle is None:
                bundle = lu.get("bundle")
            if buyers is None:
                buyers = lu.get("buyers10s")
            if top is None:
                top = lu.get("top")
    b, y, fails = _judge_b(bundle, buyers)
    return {
        "ts": now,
        "iso": bj(now),
        "rule": "B",
        "mode": "shadow",
        "pass": not fails,
        "fail": fails,
        "mint": mint,
        "symbol": p.get("symbol") or "",
        "created": p.get("created"),
        "graduated_at": p.get("ts"),
        "grad_after_s": p.get("grad"),
        "mcap_g5": round(mcap, 2),
        "bundle": b,
        "buyers10s": y,
        "top": top,
    }


def collect_events(cursor, now):
    """拉本轮新增毕业事件（含空窗补齐）；返回 (events, new_cursor, ok)。
    ok=False（接口失败）时不动 cursor，避免漏掉下轮还能补到的事件。"""
    ev, covered_from = fetch_since(cursor)
    if covered_from is None:
        return [], cursor, False
    if cursor < covered_from - 5:
        ev += fetch_from_day_files(cursor, covered_from)
    new_cursor = cursor
    for g in ev:
        new_cursor = max(new_cursor, g["ts"])
    if not ev:
        new_cursor = max(new_cursor, now)
    return ev, new_cursor, True


# ---------------------------------------------------------------- 2) 市值测量
def measure_mcap(mint, target, grad_ts, now=None):
    """取“毕业后第 GRAD_PLUS_S 秒”那一刻的市值。
    优先 1 分钟 K：取覆盖 target 的那一根的收盘价（SOL）× sol_usd × 1e9。
    取不到再用 /now 当前市值兜底（并标 src=now）；但只有 target 后 15 分钟内才允许，
    延迟补测（now 明显晚于 target）时 /now 已不是第 5 分钟市值，只认 K 线，取不到返回 None 等下次重试。"""
    d = hget_retry("%s/candles/%s.json?res=1m&from=%d&to=%d" % (URL, mint, target - 180, target + 120))
    if d:
        sol = d.get("sol_usd")
        bars = d.get("candles") or []
        pick = None
        for b in bars:
            s = int(b[0]) // 1000
            if s <= target < s + 60 and b[4]:
                pick = b
                break
        if pick is None:
            prev = [b for b in bars if int(b[0]) // 1000 <= target and b[4]]
            if prev:
                pick = prev[-1]
        if pick and sol:
            try:
                return float(pick[4]) * float(sol) * 1e9, "candle"
            except Exception:
                pass
    if now is not None and now - target > NOW_FALLBACK_MAX_AGE:
        return None, None
    n = hget_retry("%s/now/%s.json" % (URL, mint))
    if n and n.get("market_cap_usd") is not None:
        return float(n["market_cap_usd"]), "now"
    return None, None


# ---------------------------------------------------------------- 2b) 命中币 24h 路径记录
def fetch_bars(mint, frm, to):
    """取 [frm, to] 的 1 分钟 K（升序）。接口单窗最多 500 分钟，按 480 分钟一段切。"""
    out = {}
    cur = int(frm)
    to = int(to)
    while cur < to:
        end = min(cur + 480 * 60, to)
        d = hget_retry("%s/candles/%s.json?res=1m&from=%d&to=%d" % (URL, mint, cur, end))
        cs = (d or {}).get("candles") or []
        for c in cs:
            if c and c[4] is not None:
                out[int(c[0]) // 1000] = [int(c[0]) // 1000, c[1], c[2], c[3], c[4]]
        if cs:
            nxt = int(cs[-1][0]) // 1000 + 60
            cur = max(nxt, cur + 60)
        else:
            cur = end
    return [out[k] for k in sorted(out)]


def update_tracks(st, now, dry):
    """给每个命中币续抓 1 分钟 K 到 24 小时，追加到 v6_path.jsonl（验证退出规则用）。
    记录格式（一行 = 一次抓取）：mint / entry_ts / mcap_g5 / bars=[[ts_s,o,h,l,c],...]。"""
    track = st.get("track") or {}
    if not track:
        return 0
    for mint, t in list(track.items()):
        until = int(t["until"])
        last = int(t.get("last_ms") or 0) // 1000
        frm = max(int(t["entry_ts"]), last + 60 if last else int(t["entry_ts"]))
        to = min(int(now), until + 900)
        if frm < to:
            bars = fetch_bars(mint, frm, to)
            if bars:
                if not dry:
                    with open(PATH_LOG, "a", encoding="utf-8") as f:
                        f.write(json.dumps({"mint": mint, "sym": t.get("sym") or "",
                                            "rule": t.get("rule") or "A",
                                            "entry_ts": int(t["entry_ts"]),
                                            "mcap_g5": t.get("mcap_g5"),
                                            "until": until, "got": int(now),
                                            "bars": bars}, ensure_ascii=False) + "\n")
                t["last_ms"] = bars[-1][0] * 1000
                t["bars"] = int(t.get("bars") or 0) + len(bars)
        if now > until + 1800:
            track.pop(mint, None)
    st["track"] = track
    return len(track)


# ---------------------------------------------------------------- 2d) 规则N：被挡近线档 24h 回算
def fetch_bars5(mint, frm, to):
    """取 [frm, to] 的 5 分钟 K（升序）与 sol_usd。单窗最多 480 分钟，24h 约 3 次请求。"""
    out = {}
    sol = None
    cur = int(frm)
    to = int(to)
    while cur < to:
        end = min(cur + 480 * 60, to)
        d = hget_retry("%s/candles/%s.json?res=5m&from=%d&to=%d" % (URL, mint, cur, end))
        if d and d.get("sol_usd"):
            try:
                sol = float(d["sol_usd"])
            except Exception:
                pass
        cs = (d or {}).get("candles") or []
        for c in cs:
            if c and len(c) >= 5 and c[4] is not None:
                out[int(c[0]) // 1000] = c
        if cs:
            nxt = int(cs[-1][0]) // 1000 + 300
            cur = max(nxt, cur + 300)
        else:
            cur = end
    return [out[k] for k in sorted(out)], sol


def update_near(st, now, dry):
    """规则N：对 state["near"] 里到期的币抓 24h 5分钟K线，算真实成绩后出队。
    返回 (还在观察的数量, 本轮新产生的记录列表)。记录：near_done / near_nodata。"""
    near = st.get("near") or {}
    out = []
    if not near:
        return 0, out
    for mint, n in list(near.items()):
        due = int(n.get("due") or 0) + NEAR_GRACE
        if now < due or now < int(n.get("next") or 0):
            continue
        entry = int(n.get("entry_ts") or 0)
        sentry = float(n.get("mcap_g5") or 0)
        bars, sol = fetch_bars5(mint, entry, entry + NEAR_HORIZON)
        hi = hi_ts = lo = None
        k = float(sol) * 1e9 if sol else 0.0
        if bars and k > 0:
            for c in bars:
                ts = int(c[0]) // 1000
                if ts < entry - 300 or ts > entry + NEAR_HORIZON:
                    continue
                try:
                    h = float(c[2]) * k
                    l = float(c[3]) * k
                except Exception:
                    continue
                if h > 0 and (hi is None or h > hi):
                    hi, hi_ts = h, ts
                if l > 0 and (lo is None or l < lo):
                    lo = l
        if hi is None or sentry <= 0:
            n["tries"] = int(n.get("tries") or 0) + 1
            if n["tries"] > len(NEAR_RETRY):
                near.pop(mint, None)
                out.append({"type": "near_nodata", "ts": now, "iso": bj(now), "mint": mint,
                            "symbol": n.get("sym") or "", "mcap_g5": n.get("mcap_g5"),
                            "tries": n["tries"], "reason": "no_candle"})
                print("[v6][near] %s %s 24h后仍抓不到K线 → 记无数据" % (mint[:8], n.get("sym") or "?"), flush=True)
            else:
                dly = NEAR_RETRY[n["tries"] - 1]
                n["next"] = now + dly
                print("[v6][near] %s %s 到期但抓不到K线，第 %d 次重试排到 %ds 后" % (
                    mint[:8], n.get("sym") or "?", n["tries"], dly), flush=True)
            continue

        def at(t):
            pick = None
            for c in bars:
                if int(c[0]) // 1000 <= t:
                    pick = c
            if pick is None:
                return None
            try:
                return float(pick[4]) * k
            except Exception:
                return None

        def mul(v):
            return round(v / sentry, 3) if v and sentry else None

        lu = None
        try:
            lu = lookup_early(mint, int(n.get("graduated_at") or 0))
        except Exception:
            lu = None
        lu = lu or {}
        bundle = n.get("bundle") if n.get("bundle") is not None else lu.get("bundle")
        buyers = n.get("buyers10s") if n.get("buyers10s") is not None else lu.get("buyers10s")
        top = n.get("top") if n.get("top") is not None else lu.get("top")
        rec = {
            "type": "near_done", "ts": now, "iso": bj(now), "mint": mint,
            "symbol": n.get("sym") or "", "entry_ts": entry, "entry_iso": bj(entry),
            "graduated_at": n.get("graduated_at"), "grad_after_s": n.get("grad_after_s"),
            "mcap_g5": round(sentry, 2),
            "bundle": bundle, "buyers10s": buyers, "top": top,
            "peak_mcap": round(hi, 2), "peak_ts": hi_ts, "peak_iso": bj(hi_ts), "peak_mult": mul(hi),
            "low_mult": mul(lo),
            "m30": mul(at(entry + 1800)), "h2": mul(at(entry + 7200)),
            "h6": mul(at(entry + 21600)), "h24": mul(at(entry + 86400)),
            "last_ts": int(bars[-1][0]) // 1000, "last_mult": mul(at(bars[-1][0] // 1000)),
            "bars": len(bars),
        }
        # 若曾被规则P补推（有触发记录）：另外给「相对触发时市值」的成绩
        if n.get("trig_ts"):
            t0 = int(n["trig_ts"])
            tp = float(n.get("trig_mcap") or 0)
            thi = tlo = None
            for c in bars:
                ts = int(c[0]) // 1000
                if ts < t0:
                    continue
                try:
                    hh = float(c[2]) * k
                    ll = float(c[3]) * k
                except Exception:
                    continue
                if thi is None or hh > thi:
                    thi = hh
                if tlo is None or ll < tlo:
                    tlo = ll

            def tmul(v):
                return round(v / tp, 3) if v and tp else None

            rec.update({
                "trig_ts": t0, "trig_iso": bj(t0), "trig_mcap": round(tp, 2),
                "trig_mins": int((t0 - entry) // 60),
                "peak_after_trig": tmul(thi), "low_after_trig": tmul(tlo),
                "t30": tmul(at(t0 + 1800)), "t1h": tmul(at(t0 + 3600)), "t2h": tmul(at(t0 + 7200)),
            })
            # 卖出纪律回测：触发后「从最高点回落 20% 就走」（5 分钟 K 线，不含触发当根）
            _tr_peak, _trail = tp, None
            for c in bars:
                _ts = int(c[0]) // 1000
                if _ts <= t0 or _ts > entry + NEAR_HORIZON:
                    continue
                try:
                    _hh = float(c[2]) * k
                    _ll = float(c[3]) * k
                except Exception:
                    continue
                if _hh > _tr_peak:
                    _tr_peak = _hh
                if _ll <= _tr_peak * 0.8:
                    _trail = _tr_peak * 0.8
                    break
            rec["trail20_exit"] = tmul(_trail if _trail is not None else at(int(bars[-1][0]) // 1000))
        near.pop(mint, None)
        out.append(rec)
        print("[v6][near] %s %s mcap5=%s 峰值 %sx（%s） 30m %s 2h %s 6h %s 24h %s" % (
            mint[:8], rec["symbol"] or "?", money(sentry), rec["peak_mult"], rec["peak_iso"],
            rec["m30"], rec["h2"], rec["h6"], rec["h24"]), flush=True)
    st["near"] = near
    return len(near), out


def backfill_near(st, now):
    """把最近 36 小时 v6_log.jsonl 里"已测完、没到 10 万门槛、但落在近线档 1万~10万"的币补进
    state["near"] 队列（本规则上线前已评测过的币不用等下一天；已记过的跳过，幂等）。
    返回补进的 near 记录列表（由调用方写入 v6_near.jsonl）。"""
    near = st.get("near") or {}
    done = set(near.keys())
    try:
        with open(NEAR_LOG, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    done.add(json.loads(line).get("mint"))
                except Exception:
                    pass
    except Exception:
        pass
    out = []
    try:
        rows = []
        with open(LOG, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
    except Exception:
        rows = []
    for r in rows[-4000:]:
        mint = r.get("mint")
        if not mint or mint in done or r.get("hit"):
            continue
        if int(r.get("ts") or 0) < now - 36 * 3600:
            continue
        try:
            mcap = float(r.get("mcap_g5") or 0)
        except Exception:
            continue
        if not (NEAR_MCAP_MIN <= mcap < NEAR_MCAP_MAX):
            continue
        grad_ts = int(r.get("graduated_at") or 0)
        entry_ts = grad_ts + GRAD_PLUS_S
        rec = {
            "type": "near", "ts": now, "iso": bj(now), "mint": mint,
            "symbol": r.get("symbol") or "", "name": r.get("name") or "",
            "created": r.get("created"), "graduated_at": r.get("graduated_at"),
            "grad_after_s": r.get("grad_after_s"), "mcap_g5": round(mcap, 2),
            "bundle": None, "buyers10s": None, "top": None, "backfill": True,
        }
        near[mint] = {
            "mint": mint, "sym": r.get("symbol") or "", "entry_ts": entry_ts,
            "mcap_g5": round(mcap, 2), "graduated_at": r.get("graduated_at"),
            "grad_after_s": r.get("grad_after_s"),
            "due": entry_ts + NEAR_HORIZON, "added": now, "tries": 0,
            "bundle": None, "buyers10s": None, "top": None,
        }
        out.append(rec)
        done.add(mint)
    st["near"] = near
    return out


# ---------------------------------------------------------------- 2e) 规则P：实时盯盘·能推再推
def now_mcap(mint):
    """实时市值（/now 接口，免 key 也能用）。返回 (市值, 最近成交时间) 或 (None, None)。"""
    d = hget_retry("%s/now/%s.json" % (URL, mint))
    if not d:
        return None, None
    try:
        v = d.get("market_cap_usd")
        return (float(v) if v is not None else None), d.get("last_trade")
    except Exception:
        return None, None


def watch_cond(mcap, mcap_g5):
    """规则P 触发条件：实时市值 ≥ $10 万 且 ≥ 入场市值 2 倍。"""
    return mcap >= WATCH_TRIG_MCAP and mcap >= mcap_g5 * WATCH_TRIG_MULT


def build_near_push(w, mcap, now):
    sym = w.get("sym") or (w.get("mint") or "?")[:6]
    m0 = float(w.get("mcap_g5") or 0)
    mult = (mcap / m0) if m0 else 0.0
    mins = int((now - int(w.get("entry_ts") or now)) // 60)
    title = "毕业雷达v6·补推 %s 实时%s（入场%.1f倍）" % (sym, money(mcap), mult)
    rows = []
    rows.append("**%s**（实时盯盘补推）" % sym)
    rows.append("`%s`" % w["mint"])
    rows.append("")
    rows.append("出生 %s（北京） · 毕业耗时 %d 秒（%.1f 分钟，慢毕业）" % (
        bj(w.get("created") or 0), int(w.get("grad_after_s") or 0), float(w.get("grad_after_s") or 0) / 60.0))
    rows.append("入场（毕业后第 5 分钟）市值：%s（当时不到 $10 万门槛、被挡在门外）" % money(m0))
    rows.append("现在（入场后 %d 分钟）市值：%s，是入场的 %.2f 倍" % (mins, money(mcap), mult))
    rows.append("触发：入场后每轮盯一次实时市值，第一次同时满足「市值 ≥ $10 万」+「≥ 入场 2 倍」")
    extra = []
    if w.get("bundle") is not None:
        extra.append("捆绑盘占比 %.2f" % float(w["bundle"]))
    if w.get("buyers10s") is not None:
        extra.append("前 10 秒买家 %s" % w["buyers10s"])
    if w.get("top") is not None:
        extra.append("最大买家 %.2f" % float(w["top"]))
    if extra:
        rows.append("当时特征：" + " · ".join(extra))
    rows.append("")
    rows.append("提醒：这是「先被挡、后来走强」的晚补推，冲高回落居多。24 个触发样本回测：死拿 6 小时均值仅 0.56 倍；改成「从最高点回落 20% 就卖」均值回到 1.00 倍。建议：推后不涨反跌就果断走；涨上去一旦从最高点回落约 20% 立刻卖——宜快进快出、别死拿。")
    rows.append("不是买入信号，自己判断、自己止损。")
    return title, "\n".join(rows)


def update_watch(st, now, dry, live, main_hits_today=None):
    """规则P：近线档入场后实时盯盘。每轮（约5分钟）查一次 /now 市值，第一次满足触发条件就补推微信。
    返回 (本轮日志记录列表, 本次成功补推条数)。"""
    watch = st.get("near_watch") or {}
    out = []
    pushed_n = 0
    if not watch:
        return out, 0
    stat = st.get("stat") or {}
    today = datetime.datetime.fromtimestamp(now, TZ).strftime("%Y-%m-%d")
    pushed_today = int(stat.get("near_pushed") or 0) if stat.get("day") == today else 0
    if main_hits_today is None:
        main_hits_today = int(stat.get("hits") or 0) if stat.get("day") == today else 0
    cap_today = max(0, TOTAL_PUSH_DAILY_CAP - int(main_hits_today or 0))   # 微信免费额度先给主规则
    mints = list(watch.keys())
    quotes = {}
    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=6) as ex:
            for m, q in zip(mints, ex.map(lambda x: now_mcap(x), mints)):
                quotes[m] = q
    except Exception:
        for m in mints:
            quotes[m] = now_mcap(m)
    for mint in list(watch.keys()):
        w = watch[mint]
        entry = int(w.get("entry_ts") or 0)
        if now > entry + WATCH_H:
            # 盯满 6 小时都没触发 → 退出盯盘（near 队列里的记录还在，24h 后照常回算）
            watch.pop(mint, None)
            continue
        if now < entry:
            continue
        mcap, _lt = quotes.get(mint) or (None, None)
        if mcap is None:
            continue
        m0 = float(w.get("mcap_g5") or 0)
        w["polls"] = int(w.get("polls") or 0) + 1
        w["last_poll"] = now
        w["last_mcap"] = round(mcap, 2)
        w["peak_mcap"] = max(float(w.get("peak_mcap") or 0), round(mcap, 2))
        if m0 <= 0 or not watch_cond(mcap, m0):
            continue
        mult = mcap / m0
        mins = int((now - entry) // 60)
        n = (st.get("near") or {}).get(mint)
        if n is not None:
            n["trig_ts"] = now
            n["trig_mcap"] = round(mcap, 2)
        title, desp = build_near_push(w, mcap, now)
        capped = pushed_today >= cap_today
        ok, channel, why = False, "shadow", "shadow"
        if capped:
            channel, why = "cap", "daily_cap"
        elif live and NEAR_PUSH_ENABLED:
            ok, channel, why = push(title, desp, False)
        if not dry and live and not capped:
            with open(PUSH_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": now, "iso": bj(now), "mint": mint, "symbol": w.get("sym") or "",
                                    "rule": "N-live", "mcap_entry": round(m0, 2), "mcap_now": round(mcap, 2),
                                    "mult": round(mult, 3), "mins_after_entry": mins,
                                    "live": True, "ok": bool(ok), "channel": channel,
                                    "why": str(why)[:120]}, ensure_ascii=False) + "\n")
        pushed = bool(live and not capped and ok)
        out.append({"type": "near_push" if pushed else "near_trig", "ts": now, "iso": bj(now),
                    "mint": mint, "symbol": w.get("sym") or "", "name": w.get("name") or "",
                    "grad_after_s": w.get("grad_after_s"), "mcap_g5": round(m0, 2),
                    "mcap_now": round(mcap, 2), "mult": round(mult, 3), "mins_after_entry": mins,
                    "pushed": pushed, "capped": capped, "channel": channel})
        if capped:
            print("[v6][watch] %s %s 触发（%s %.1f倍）但今日补推已满（上限%d条=微信5条-主规则已推%d条）→ 不推" % (
                mint[:8], w.get("sym") or "?", money(mcap), mult, cap_today, int(main_hits_today or 0)), flush=True)
        else:
            print("[v6][watch] %s %s 触发%s！入场 %s → 现在 %s（%.2f 倍，入场后 %d 分钟）推送 ok=%s %s" % (
                mint[:8], w.get("sym") or "?", ("补推" if NEAR_PUSH_ENABLED else "仅记录"), money(m0), money(mcap), mult, mins, ok, channel), flush=True)
            if pushed:
                pushed_today += 1
                pushed_n += 1
        watch.pop(mint, None)
    st["near_watch"] = watch
    return out, pushed_n


# ---------------------------------------------------------------- 3) 推送
def build_push(p, mcap):
    sym = p.get("symbol") or (p.get("mint") or "?")[:6]
    nm = p.get("name") or ""
    title = "毕业雷达v6 · %s 毕业后5分 %s" % (sym, money(mcap))
    rows = []
    rows.append("**%s** %s" % (sym, ("(%s)" % nm) if nm and nm != sym else ""))
    rows.append("`%s`" % p["mint"])
    rows.append("")
    rows.append("出生 %s（北京） · 毕业耗时 %d 秒（%.1f 分钟，非秒毕业）" % (bj(p["created"]), p["grad"], p["grad"] / 60.0))
    rows.append("毕业后第 5 分钟市值：%s（规则区间 $4~6 万）" % money(mcap))
    rows.append("")
    rows.append("规则：慢毕业（≥5 分钟）+ 毕业后 5 分钟市值 $4 万~$6 万。")
    rows.append("近 8 天真实回算（176 个近线币，同一时点入场）：$4~6 万档 18 个，峰值中位 2.38x、≥2x 50%、≥3x 39%、≥5x 28%；同批 30 分钟后收盘中位只剩 0.25x——峰值不是落袋收益。")
    rows.append("")
    rows.append("卖出纪律（近 8 天 176 个真实回算：30 分钟后中位只剩 0.25 倍）：推价买入，1.5 倍挂单卖一半、2 倍挂单卖另一半；没成交的部分从最高点回落约 20% 立刻卖。")
    rows.append("不是买入信号，自己判断、自己止损。")
    return title, "\n".join(rows)


def push(title, desp, dry):
    try:
        from radar import push_notify
        ok, channel, why = push_notify(title, desp, print, lane="v6", dry=dry)
    except Exception as e:
        ok, channel, why = False, "error", str(e)[:120]
    return ok, channel, why


# ---------------------------------------------------------------- main
def main():
    argv = sys.argv[1:]
    dry = "--dry" in argv
    live = ("--live" in argv) and (os.environ.get("V6_PUSH_ENABLED") == "1")
    now = int(time.time())

    st = load_json(STATE, {}) if not dry else {}
    st.setdefault("cursor", now - 3600)
    st.setdefault("pending", {})
    st.setdefault("seen", {})
    st.setdefault("stat", {})
    st.setdefault("track", {})
    st.setdefault("shadow_fix", {})
    st.setdefault("near", {})
    st.setdefault("near_watch", {})

    # 日常滚动
    st["seen"] = {m: t for m, t in st["seen"].items() if now - int(t) < SEEN_TTL}
    st["pending"] = {m: p for m, p in st["pending"].items() if now - int(p.get("ts", 0)) < PENDING_TTL}

    # 0) 影子待补字段自愈：v6_shadow.jsonl 里 6h 内记成字段缺失、还没补过的候选重新入队
    n_heal = heal_shadow_fix(st, now)
    if n_heal:
        print("[v6] 影子待补字段自愈找回 %d 个" % n_heal, flush=True)

    # 1) 拉新毕业事件
    events, new_cursor, ok = collect_events(int(st["cursor"]), now)
    if ok:
        st["cursor"] = new_cursor

    # 1b) 按日名单回扫兜底：最近 RECON_WINDOW 的慢毕业若 since 流没给到（多为老币拖很久才毕业）就补进来
    n_recon = 0
    ev_mints = {g["mint"] for g in events}
    for g in fetch_day_slow(now - RECON_WINDOW, now):
        if g["mint"] in ev_mints:
            continue
        events.append(g)
        ev_mints.add(g["mint"])
        n_recon += 1
    if n_recon:
        print("[v6] 日名单回扫补进 %d 个慢毕业事件" % n_recon, flush=True)

    n_new = n_slow = 0
    for g in events:
        mint = g["mint"]
        if mint in st["seen"] or mint in st["pending"]:
            continue
        n_new += 1
        if g["same_second"] or g["grad"] < MIN_GRAD_S:
            continue
        n_slow += 1
        g["added"] = now
        st["pending"][mint] = g

    # 2) 到期（毕业后 5 分钟）的币逐个测市值
    hits = []
    shadow_recs = []
    near_new = []
    near_bf = backfill_near(st, now)
    if near_bf:
        near_new.extend(near_bf)
        print("[v6][near] 回填近 36h 已评的近线档 %d 个" % len(near_bf), flush=True)
    for mint, p in list(st["pending"].items()):
        target = int(p["ts"]) + GRAD_PLUS_S
        if now < target + 20 or now < int(p.get("next") or 0):
            continue
        mcap, src = measure_mcap(mint, target, int(p["ts"]), now)
        if mcap is None:
            p["retry"] = int(p.get("retry") or 0) + 1
            if p["retry"] > len(RETRY_DELAYS):
                st["pending"].pop(mint, None)
                st["seen"][mint] = now
                if not dry:
                    with open(UNMEASURED_LOG, "a", encoding="utf-8") as f:
                        f.write(json.dumps({"ts": now, "iso": bj(now), "mint": mint,
                                            "symbol": p.get("symbol") or "",
                                            "graduated_at": p.get("ts"),
                                            "grad_after_s": p.get("grad"),
                                            "tries": p["retry"], "reason": "no_price_data"},
                                           ensure_ascii=False) + "\n")
                print("[v6] %s %s 重试 %d 次仍无价 → 记死盘" % (mint[:8], p.get("symbol") or "?", p["retry"]), flush=True)
            else:
                p["next"] = now + RETRY_DELAYS[p["retry"] - 1]
                print("[v6] %s %s 暂时无价，第 %d 次重试排到 %ds 后" % (mint[:8], p.get("symbol") or "?", p["retry"], RETRY_DELAYS[p["retry"] - 1]), flush=True)
            continue
        hit = MCAP_MIN <= mcap < MCAP_MAX
        rec = {
            "ts": now,
            "mint": mint,
            "symbol": p.get("symbol") or "",
            "name": p.get("name") or "",
            "created": p.get("created"),
            "graduated_at": p.get("ts"),
            "grad_after_s": p.get("grad"),
            "mcap_g5": round(mcap, 2),
            "src": src,
            "thresh": MCAP_MIN,
            "thresh_max": MCAP_MAX,
            "hit": bool(hit),
            "mode": "live" if live else "shadow",
        }
        st["pending"].pop(mint, None)
        st["seen"][mint] = now
        print("[v6] %s %s grad=%ss mcap_g5=%s %s" % (mint[:8], p.get("symbol") or "?", p.get("grad"), money(mcap), "HIT" if hit else "-"), flush=True)
        if hit:
            hits.append((rec, p, mcap))
            # 记下这个币，从入场那一刻起抓 24 小时 1 分钟 K，供退出规则回测（v6_path.jsonl）
            entry_ts = int(p.get("ts") or 0) + GRAD_PLUS_S
            st["track"].setdefault(mint, {
                "sym": rec["symbol"],
                "rule": "A",
                "entry_ts": entry_ts,
                "mcap_g5": round(mcap, 2),
                "until": entry_ts + TRACK_S,
                "added": now,
                "bars": 0,
            })
        # 规则B（影子，只记不推）：主规则没命中时，看是否进「慢1~24h + 第5分钟市值 3000~8000」窗口
        if not hit:
            srec = eval_shadow_b(p, mcap, now)
            if srec is not None:
                shadow_recs.append(srec)
                if any(x in srec["fail"] for x in ("bundle_na", "buyers_na")):
                    st["shadow_fix"].setdefault(mint, {
                        "mint": mint, "symbol": rec["symbol"] or "",
                        "created": rec.get("created"), "graduated_at": rec.get("graduated_at"),
                        "grad_after_s": rec.get("grad_after_s"), "mcap_g5": rec.get("mcap_g5"),
                        "rec_ts": srec["ts"], "rec_iso": srec["iso"],
                        "bundle": srec["bundle"], "buyers10s": srec["buyers10s"], "top": srec["top"],
                        "added": now, "tries": 0,
                    })
                if srec["pass"]:
                    entry_ts = int(p.get("ts") or 0) + GRAD_PLUS_S
                    st["track"].setdefault(mint, {
                        "sym": rec["symbol"],
                        "rule": "B",
                        "entry_ts": entry_ts,
                        "mcap_g5": round(mcap, 2),
                        "until": entry_ts + TRACK_S,
                        "added": now,
                        "bars": 0,
                    })
                print("[v6][shadowB] %s %s grad=%ss mcap5=%s bundle=%s buyers=%s -> %s %s" % (
                    mint[:8], rec["symbol"] or "?", p.get("grad"), money(mcap),
                    srec["bundle"], srec["buyers10s"], "PASS" if srec["pass"] else "-",
                    ",".join(srec["fail"])), flush=True)
        # 规则N（被挡近线档观察，只记不推）：10k<=mcap5<100k 留档，24h 后回算真实峰值
        if (not hit) and (NEAR_MCAP_MIN <= mcap < NEAR_MCAP_MAX) and (mint not in st["near"]):
            near_new.append({
                "type": "near", "ts": now, "iso": bj(now), "mint": mint,
                "symbol": rec["symbol"], "name": rec["name"],
                "created": rec["created"], "graduated_at": rec["graduated_at"],
                "grad_after_s": rec["grad_after_s"], "mcap_g5": rec["mcap_g5"],
                "bundle": p.get("bundle"), "buyers10s": p.get("buyers10s"), "top": p.get("top"),
            })
            entry_ts = int(p.get("ts") or 0) + GRAD_PLUS_S
            st["near"][mint] = {
                "mint": mint, "sym": rec["symbol"] or "", "entry_ts": entry_ts,
                "mcap_g5": rec["mcap_g5"], "graduated_at": p.get("ts"),
                "grad_after_s": rec.get("grad_after_s"),
                "due": entry_ts + NEAR_HORIZON, "added": now, "tries": 0,
                "bundle": p.get("bundle"), "buyers10s": p.get("buyers10s"), "top": p.get("top"),
            }
            # 规则P：从入场起实时盯盘（只对新进近线档的币开盯，不追已涨完的存量）
            st.setdefault("near_watch", {})[mint] = {
                "mint": mint, "sym": rec["symbol"] or "", "name": rec["name"] or "",
                "entry_ts": entry_ts, "mcap_g5": round(mcap, 2),
                "created": p.get("created"), "grad_after_s": rec.get("grad_after_s"),
                "bundle": p.get("bundle"), "buyers10s": p.get("buyers10s"), "top": p.get("top"),
                "added": now, "last_mcap": round(mcap, 2), "peak_mcap": round(mcap, 2),
                "polls": 0, "last_poll": 0,
            }
        if not dry:
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # 2c) 影子待补字段：日名单的 bundle/买家数晚约 25 分钟才齐，上一轮记成 NA 的这里补查、重判
    shadow_fix_recs = apply_shadow_fix(st, now)

    # 2b) 规则B影子记录落盘（只记不推；攒 2~3 周用 24h 路径对账后再决定要不要真推）
    for srec in shadow_recs + shadow_fix_recs:
        if not dry:
            with open(SHADOW_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(srec, ensure_ascii=False) + "\n")

    # 3) 命中 → 推送（shadow 只记账）
    for rec, p, mcap in hits:
        title, desp = build_push(p, mcap)
        ok, channel, why = (False, "shadow", "shadow")
        print("[v6] HIT%s %s | %s" % ("" if A_PUSH_ENABLED else "(仅记录)", title, desp.replace("\n", " / ")[:220]), flush=True)
        if live and A_PUSH_ENABLED:
            ok, channel, why = push(title, desp, False)
        elif live:
            ok, channel, why = (False, "shadow", "A_paused_record_only")
        if not dry:
            with open(PUSH_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": now, "iso": bj(now), "mint": rec["mint"], "symbol": rec["symbol"],
                                    "mcap_g5": rec["mcap_g5"], "live": live, "ok": bool(ok),
                                    "channel": channel, "why": str(why)[:120]}, ensure_ascii=False) + "\n")

    # 3b) 命中币续抓 24h 路径（退出规则回测的原料）
    n_track = update_tracks(st, now, dry)
    if n_track:
        print("[v6] 跟踪中 %d 个命中币的 24h 路径" % n_track, flush=True)

    # 3d) 规则P：近线档实时盯盘 → 达标补推（写 v6_push_log.jsonl + v6_near.jsonl）
    _day0 = datetime.datetime.fromtimestamp(now, TZ).strftime("%Y-%m-%d")
    _stat0 = st.get("stat") or {}
    _mh = (int(_stat0.get("hits") or 0) if _stat0.get("day") == _day0 else 0) + len(hits)
    watch_recs, watch_pushed = update_watch(st, now, dry, live, _mh)

    # 3c) 规则N：被挡近线档到期回算（24h 5分钟K线）
    n_near_wait, near_done_recs = update_near(st, now, dry)
    if not dry:
        for nrec in near_new + near_done_recs + watch_recs:
            with open(NEAR_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(nrec, ensure_ascii=False) + "\n")

    # 4) 状态落盘
    day = datetime.datetime.fromtimestamp(now, TZ).strftime("%Y-%m-%d")
    stat = st.get("stat") or {}
    if stat.get("day") != day:
        stat = {"day": day, "events": 0, "slow": 0, "hits": 0, "hits_list": [], "recon": 0,
                "shadow": 0, "shadow_hits": 0, "shadow_list": [], "near": 0, "near_done": 0,
                "near_pushed": 0}
    stat["events"] = int(stat.get("events", 0)) + n_new
    stat["slow"] = int(stat.get("slow", 0)) + n_slow
    stat["recon"] = int(stat.get("recon", 0)) + n_recon
    for rec, p, mcap in hits:
        stat["hits"] = int(stat.get("hits", 0)) + 1
        stat["hits_list"] = (stat.get("hits_list") or [])[-20:] + [{"mint": rec["mint"], "symbol": rec["symbol"],
                                                                  "mcap_g5": rec["mcap_g5"], "ts": now}]
    stat["shadow"] = int(stat.get("shadow", 0)) + len(shadow_recs)
    for srec in shadow_recs:
        if srec["pass"]:
            stat["shadow_hits"] = int(stat.get("shadow_hits", 0)) + 1
            stat["shadow_list"] = (stat.get("shadow_list") or [])[-20:] + [{
                "mint": srec["mint"], "symbol": srec["symbol"], "mcap_g5": srec["mcap_g5"],
                "bundle": srec["bundle"], "buyers10s": srec["buyers10s"], "ts": now}]
    for srec in shadow_fix_recs:
        if srec["pass"]:
            stat["shadow_hits"] = int(stat.get("shadow_hits", 0)) + 1
            stat["shadow_list"] = (stat.get("shadow_list") or [])[-20:] + [{
                "mint": srec["mint"], "symbol": srec["symbol"], "mcap_g5": srec["mcap_g5"],
                "bundle": srec["bundle"], "buyers10s": srec["buyers10s"], "ts": now, "fix": True}]
    stat["near"] = int(stat.get("near", 0)) + len(near_new)
    stat["near_done"] = int(stat.get("near_done", 0)) + sum(
        1 for r in near_done_recs if r.get("type") == "near_done")
    stat["near_pushed"] = int(stat.get("near_pushed") or 0) + watch_pushed
    st["stat"] = stat
    if not dry:
        save_json(STATE, st)
        save_json(STATUS, {
            "checked_at": now,
            "checked_cn": bj(now),
            "mode": "live" if live else "shadow",
            "cursor": st["cursor"],
            "pending": len(st["pending"]),
            "waiting": sum(1 for p in st["pending"].values() if int(p.get("retry") or 0) > 0),
            "recon_today": stat.get("recon", 0),
            "tracking": len(st.get("track") or {}),
            "today_events": stat.get("events"),
            "today_slow": stat.get("slow"),
            "today_hits": stat.get("hits", 0),
            "today_hits_list": stat.get("hits_list"),
            "shadow_today": stat.get("shadow", 0),
            "shadow_hits_today": stat.get("shadow_hits", 0),
            "shadow_pass_list": stat.get("shadow_list") or [],
            "shadow_fix_waiting": len(st.get("shadow_fix") or {}),
            "shadow_rule": "B(只记不推): 3600<=grad<86400 & 3000<=mcap5<8000 & 0.2<=bundle<0.4 & 5<=buyers10s<20",
            "near_waiting": len(st.get("near") or {}),
            "near_today": stat.get("near", 0),
            "near_done_today": stat.get("near_done", 0),
            "near_rule": "N(只记不推): 10000<=mcap5<100000，24h后回算5mK线峰值",
            "near_watch_waiting": len(st.get("near_watch") or {}),
            "near_pushed_today": stat.get("near_pushed") or 0,
            "near_watch_rule": "P(实时盯盘补推): 入场后6h内每轮查实时市值，首次>=10万且>=入场2倍→补推微信；卖出=从最高点回落约20%走；每日上限=微信5条-主规则当日已推(" + str(max(0, TOTAL_PUSH_DAILY_CAP - int(stat.get("hits") or 0))) + "条)",
            "a_push_enabled": A_PUSH_ENABLED,
            "rule": "A(停推只记: 4~6万真实5mK线全买亏15.40U): same_second=false & graduated_after_s>=300 & 40000<=mcap@grad+300s<60000",
        })
    print("[v6] 事件 %d（慢毕业 %d，日名单回扫 +%d） 待评测 %d 命中 %d 今日命中 %d 影子补字段 %d（待补 %d） 近线观察 %d（今日+%d 回算%d）" %
          (n_new, n_slow, n_recon, len(st["pending"]), len(hits), stat.get("hits", 0),
           len(shadow_fix_recs), len(st.get("shadow_fix") or {}), n_near_wait,
           len(near_new), sum(1 for r in near_done_recs if r.get("type") == "near_done")), flush=True)
    if watch_recs:
        print("[v6][watch] 本轮触发/补推 %d 条（成功补推 %d）；盯盘中 %d" % (
            len(watch_recs), watch_pushed, len(st.get("near_watch") or {})), flush=True)


if __name__ == "__main__":
    main()
