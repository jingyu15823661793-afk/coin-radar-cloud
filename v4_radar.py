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
  4) 应急现价线（2026-12-24 用户拍板）：数据商 5 分市值整日缺失时，改用 DexScreener 实时市值
     顶上，仍走 v4.2 全套门槛不硬推；应急币明确标「现价口径」并自动隐藏历史同档倍数参考
     （那行数字只按 5 分市值统计，套现价就是乱写）；数据商恢复后自动切回原口径。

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
UA = "Mozilla/5.0"
URL_GRAD = "https://pumpdata.fun/graduations/{day}.json"
URL_COIN = "https://pumpdata.fun/coin?q={mint}"
KEY = os.environ.get("PTKEY", "").strip()
HEAD = {"User-Agent": UA, "Accept": "application/json"}
if KEY:
    HEAD["x-api-key"] = KEY

LOOKBACK_S = 6 * 3600        # 只追最近6小时内毕业的币（防恢复时一次补几天老币、价格失真）
PENDING_COOLDOWN_S = 600     # 暂无任何价格的币，10分钟后再试一次
PENDING_MAX_AGE_S = 3 * 3600 # 连续3小时都拿不到价格则放弃，避免无限堆积
PENDING_PREFIX = "pending:"
MAX_CANDS_PER_RUN = 20      # 单轮最多查20币，保证5分钟调度内跑完；未查到的下轮继续，不标seen不漏单
URL_DEX = "https://api.dexscreener.com/token-pairs/v1/solana/{mint}"
EMERGENCY_ENABLED = os.environ.get("V4_EMERGENCY_DEX", "1").strip() not in ("0", "false", "False")
EMERGENCY_MIN_MCAP = 1000.0   # 应急现价下限：低于1000U多为近乎无流动性的异常池，不当「便宜冷启动」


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


def dex_now_mcap(mint):
    """应急实时市值：DexScreener 公共接口，取流动性最大的有效池子。返回 (市值, 币名)。"""
    try:
        d = get(URL_DEX.format(mint=mint), timeout=8)
    except Exception:
        return None, None
    if not isinstance(d, list):
        return None, None
    pairs = [p for p in d if isinstance(p, dict) and f(p.get("marketCap"))]
    if not pairs:
        return None, None
    pairs.sort(key=lambda p: f((p.get("liquidity") or {}).get("usd")) or 0, reverse=True)
    p = pairs[0]
    return f(p.get("marketCap")), (p.get("baseToken") or {}).get("symbol")


def resolve_price(mint):
    """原口径优先；拿不到5分市值才走应急现价。返回 (价格, 口径, 币名)。"""
    ci = coin_info(mint)
    m5 = f(ci.get("market_cap_usd_at_5m"))
    sym = ci.get("symbol")
    if m5 is not None:
        return m5, "mcap5", sym
    if EMERGENCY_ENABLED:
        mnow, dsym = dex_now_mcap(mint)
        if mnow is not None and mnow >= EMERGENCY_MIN_MCAP:
            return mnow, "dex_now", sym or dsym
    return None, "none", sym


def prefilter(r):
    """只按毕业耗时/捆绑/买家做粗筛，省 /coin 调用；最终判定仍走 push_decision。"""
    g = f(r.get("graduated_after_s"))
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
    print(f"=== 新币雷达 v4.2 唯一推送入口（{mode} | {rules_v4.VERSION} | 应急现价={'开' if EMERGENCY_ENABLED else '关'}）===", flush=True)
    seen, pending = load_state()
    grads = recent_graduations()
    now = int(time.time())
    lag_min = round((now - max([f(r.get("graduated_at")) or 0 for r in grads.values()] or [0])) / 60)
    print(f"最近{LOOKBACK_S//3600}小时毕业榜 {len(grads)} 币（榜上最新毕业距今约{lag_min}分钟）", flush=True)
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
        price, basis, sym_ci = resolve_price(m)
        symbol = sym_ci or r.get("symbol") or m[:6]
        dec, gray, reasons = rules_v4.push_decision(
            price, r.get("same_second"), r.get("graduated_after_s"),
            r.get("bundle_supply_share"), r.get("buyers_first_10s"))
        if dec == "无数据":
            nodata += 1
            first = (pending.get(m) or {}).get("first", now)
            pending[m] = {"first": first, "last": now}
            print(f"  [待补] {symbol} 两种价格源都无数据，{PENDING_COOLDOWN_S//60}分钟后重试", flush=True)
            continue
        # 拿到真实价格并完成判定后，才写入 seen；不再永久跳过无数据币
        pending.pop(m, None)
        seen[m] = now
        if dec != "推送":
            dropped += 1
            print(f"  [筛掉] {symbol}({basis}) {';'.join(reasons)}", flush=True)
            continue
        lag = round((now - (f(r.get("graduated_at")) or now)) / 60)
        is_emg = (basis == "dex_now")
        title = f"新币雷达 v4.2 · {symbol}" + (" · 应急现价" if is_emg else "")
        # 应急现价口径与历史按5分市值统计的概率不是一套账，绝不显示历史倍数参考
        ref_line = "" if is_emg else prob_reference.reference_line(price, r.get("graduated_after_s"), gray)
        if is_emg:
            basis_line = "口径提醒：数据商暂缺出生5分市值，本条按实时市值判定；历史同档倍数参考暂不显示\n"
            lag_line = (f"数据时效：毕业已过{lag}分钟（数据源延迟），实时市值为当前估值、非回测推送价\n"
                        if lag > 15 else "")
            price_label = "推送价(应急·实时市值)"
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
                + f"规则：{rules_v4.VERSION}（挡位全开·每币10U由你自行决定）")
        ok, channel, why = push_notify(title, desp, print, lane="v4", dry=dry)
        rec = {"ts_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
               "ts_epoch": now, "lane": "v4", "mint": m, "symbol": symbol,
               "price": price, "price_basis": basis, "mcap5": price if not is_emg else None,
               "same_second": r.get("same_second"),
               "graduated_after_s": f(r.get("graduated_after_s")),
               "bundle_supply_share": f(r.get("bundle_supply_share")),
               "buyers_first_10s": f(r.get("buyers_first_10s")),
               "gray": gray, "okx_proxy": rules_v4.okx_proxy(price),
               "grad_lag_min": lag, "reasons": reasons, "rules_version": rules_v4.VERSION,
               "prob_ref_version": None if is_emg else prob_reference.VERSION,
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
