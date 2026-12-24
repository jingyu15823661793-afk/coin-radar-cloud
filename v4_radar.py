# -*- coding: utf-8 -*-
"""新币雷达 v4.2 线上唯一推送入口（用户 2026-12-24 拍板：旧线停用，只用今天改的规则）。

规则单一真源：data_warehouse/rules_v4.py（不在这里重写任何阈值）。
只用推送那一刻已确定的 5 个字段：
  /graduations/{day}.json : same_second, graduated_after_s, bundle_supply_share, buyers_first_10s
  /coin?q={mint}          : market_cap_usd_at_5m（即回测口径的 mcap5/推送价）, symbol
推送挡位全开、不按分数卡人、不设每日上限；只有欧易（5分市值>=1万打可搜标签，不硬卡）。
只读免费接口，不登录 OKX、不交易、不碰付费字段。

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


def load_seen():
    try:
        d = json.load(open(SEEN_FILE, encoding="utf-8"))
        return {k: v for k, v in d.items() if time.time() - float(v) < 7 * 86400}
    except Exception:
        return {}


def save_seen(seen):
    with open(SEEN_FILE, "w", encoding="utf-8") as fp:
        json.dump(seen, fp, ensure_ascii=False)


def recent_graduations(window_s=900):
    """取当天+昨天毕业榜里最近 window_s 秒内毕业的币（跨 UTC 日不漏）。"""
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
    d = get(URL_COIN.format(mint=mint))
    coins = (d.get("coins") or []) if isinstance(d, dict) else []
    return coins[0] if coins else {}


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
    print(f"=== 新币雷达 v4.2 唯一推送入口（{mode} | {rules_v4.VERSION}）===", flush=True)
    seen = load_seen()
    grads = recent_graduations()
    print(f"最近15分钟毕业 {len(grads)} 币", flush=True)
    cands = [r for m, r in grads.items() if m not in seen and prefilter(r)]
    print(f"粗筛后待查市值 {len(cands)} 币", flush=True)
    pushed = 0
    dropped = 0
    for r in cands:
        m = r["mint"]
        seen[m] = int(time.time())
        ci = coin_info(m)
        mcap5 = f(ci.get("market_cap_usd_at_5m"))
        symbol = ci.get("symbol") or r.get("symbol") or m[:6]
        dec, gray, reasons = rules_v4.push_decision(
            mcap5, r.get("same_second"), r.get("graduated_after_s"),
            r.get("bundle_supply_share"), r.get("buyers_first_10s"))
        if dec == "无数据":
            print(f"  [跳过] {symbol} 无5分市值数据", flush=True)
            continue
        if dec != "推送":
            dropped += 1
            print(f"  [筛掉] {symbol} {';'.join(reasons)}", flush=True)
            continue
        now = int(time.time())
        title = f"新币雷达 v4.2 · {symbol}"
        ref_line = prob_reference.reference_line(mcap5, r.get("graduated_after_s"), gray)
        desp = (f"币名：{symbol}\n合约：{m}\n推送价(5分市值)：{fmt_money(mcap5)}\n"
                f"毕业耗时：{round(f(r.get('graduated_after_s')) or 0)}秒\n"
                f"捆绑占比：{round(f(r.get('bundle_supply_share')) or 0, 4)}\n"
                f"前10秒买家：{r.get('buyers_first_10s')}\n"
                f"欧易可搜代理：{'是(>=1万U)' if rules_v4.okx_proxy(mcap5) else '否'}\n"
                f"灰区提醒：{'是·建议降仓/人工看' if gray else '否'}\n"
                f"判定：{'; '.join(reasons) if reasons else 'A档主区间'}\n"
                + ((ref_line + "\n") if ref_line else "")
                + f"规则：{rules_v4.VERSION}（挡位全开·每币10U由你自行决定）")
        ok, channel, why = push_notify(title, desp, print, lane="v4", dry=dry)
        rec = {"ts_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
               "ts_epoch": now, "lane": "v4", "mint": m, "symbol": symbol,
               "mcap5": mcap5, "same_second": r.get("same_second"),
               "graduated_after_s": f(r.get("graduated_after_s")),
               "bundle_supply_share": f(r.get("bundle_supply_share")),
               "buyers_first_10s": f(r.get("buyers_first_10s")),
               "gray": gray, "okx_proxy": rules_v4.okx_proxy(mcap5),
               "reasons": reasons, "rules_version": rules_v4.VERSION,
               "prob_ref_version": prob_reference.VERSION,
               "mode": mode, "push_channel": channel, "push_ok": ok}
        with open(LOG_FILE, "a", encoding="utf-8") as fp:
            fp.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        pushed += 1
        print(f"  [推送] {symbol} {fmt_money(mcap5)} 毕业{round(f(r.get('graduated_after_s')))}秒 "
              f"灰区={gray} 通道={channel}", flush=True)
    save_seen(seen)
    print(f"[完成] 扫描{len(grads)} 粗筛{len(cands)} 推送{pushed} 筛掉{dropped} | 模式={mode}", flush=True)


if __name__ == "__main__":
    main()
