# -*- coding: utf-8 -*-
"""新币雷达 v4.2 每日总结（云端跑：满 24 小时后结算，三本账 + 推微信）。

用户 2026-12-24 要求：每天云端采集 + 云端总结，结果推到微信。
结算原则：币不是同一时间发行，不能「当天看当天」。默认统计「至少满 24 小时」的滚动窗口
  UTC [now-48h, now-24h)  = 北京 [前天 10:00, 昨天 10:00)（若 10:00 定时跑），
  每天推进 24 小时、不重叠不遗漏，每批币都走完整首日结局。

三本账：
  1. 推送账：v4.2 推了几个、T+1 最高涨幅、10U 里程碑收益、赚/亏、净U、10倍+/百倍+
  2. 漏单账：同期全市场毕业但没推的币里，涨 >=3x / 10x / 100x 的有哪些、卡在哪条规则
  3. 存档账：云端当天采了多少币/多少条原始记录、是否撞限流

数据源：archive/*/coins.jsonl（云端存档，含 /coin 的 peak_day1_usd 与 market_cap_usd_at_5m）
        + archive/*/batch.jsonl（毕业榜）+ v4_push_log.jsonl（推送留痕）
        缺失结局时少量补查 /coin?q={mint}（<=250 次，防限流）。

红线：只读，不推送新币、不交易、不登录 OKX、不碰付费字段；Key 只走环境变量 PTKEY。
用法: python v4_daily_summary.py --dry      # 只算不推微信
      python v4_daily_summary.py --push     # 算完推微信并落盘
"""
import os, sys, json, time, datetime, urllib.request, urllib.error, collections

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "data_warehouse"))
import rules_v4
from radar import send_serverchan, send_pushplus

CST = datetime.timezone(datetime.timedelta(hours=8))
UTC = datetime.timezone.utc
ARCHIVE = os.path.join(ROOT, "archive")
V4_LOG = os.path.join(ROOT, "v4_push_log.jsonl")
STATUS_FILE = os.path.join(ROOT, "v4_radar_status.json")
EST_BASES = ("dex_now", "candle_est", "own_snap")  # 非官方5分市值口径，不与官方账本混算
KEY = os.environ.get("PTKEY", "").strip()
HEAD = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
if KEY:
    HEAD["x-api-key"] = KEY
CACHE = {}
FIXED = 0
STOP = False
MAX_FIX = 120


def get(url, timeout=8):
    global STOP
    if STOP:
        return None
    try:
        r = urllib.request.urlopen(urllib.request.Request(url, headers=HEAD), timeout=timeout)
        return json.loads(r.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        if e.code in (402, 429, 503):
            STOP = True
        return None
    except Exception:
        return None


def coin_outcome(mint):
    """返回 (mcap5, peak_mult, symbol, dead1)；优先读云端存档，缺失才补查 /coin。"""
    global FIXED
    if mint in CACHE:
        return CACHE[mint]
    c = (CACHE.get("__coin_index") or {}).get(mint)
    if c is None:
        if FIXED < MAX_FIX:
            FIXED += 1
            r = get("https://pumpdata.fun/coin?q=" + mint)
            cs = (r.get("coins") or []) if isinstance(r, dict) else []
            c = cs[0] if cs else None
    if not isinstance(c, dict):
        CACHE[mint] = (None, None, None, None)
        return CACHE[mint]
    mcap5 = rules_v4.f(c.get("market_cap_usd_at_5m"))
    peak = rules_v4.f(c.get("peak_day1_usd"))
    pm = (peak / mcap5) if (mcap5 and peak and mcap5 > 0) else None
    val = (mcap5, pm, c.get("symbol"), c.get("dead_day1"))
    CACHE[mint] = val
    return val


def load_archive():
    """读 archive/*/coins.jsonl 与 batch.jsonl，返回 (coin_rows, grads_by_day, metas)。"""
    coin_rows, grads, metas = [], {}, []
    if not os.path.isdir(ARCHIVE):
        return coin_rows, grads, metas
    for day in sorted(os.listdir(ARCHIVE)):
        dd = os.path.join(ARCHIVE, day)
        if not os.path.isdir(dd):
            continue
        p = os.path.join(dd, "coins.jsonl")
        if os.path.exists(p):
            with open(p, encoding="utf-8", errors="ignore") as fp:
                for line in fp:
                    try:
                        d = json.loads(line)
                        if d.get("kind") == "coin" and isinstance(d.get("payload"), dict):
                            cs = d["payload"].get("coins") or []
                            if cs and isinstance(cs[0], dict):
                                c = dict(cs[0]); c["mint"] = d.get("mint") or c.get("mint"); c["_collected_at"] = d.get("collected_at")
                                coin_rows.append(c)
                    except Exception:
                        pass
        p = os.path.join(dd, "batch.jsonl")
        if os.path.exists(p):
            with open(p, encoding="utf-8", errors="ignore") as fp:
                for line in fp:
                    try:
                        d = json.loads(line)
                        payload = d.get("payload") or {}
                        if str(d.get("kind") or "").startswith("graduations") and isinstance(payload, dict):
                            cols = payload.get("columns") or []
                            for row in (payload.get("graduations") or []):
                                if isinstance(row, list) and len(row) == len(cols):
                                    r = dict(zip(cols, row))
                                    if r.get("mint"):
                                        grads[r["mint"]] = r
                    except Exception:
                        pass
        p = os.path.join(dd, "run_meta.json")
        if os.path.exists(p):
            try:
                metas.append(json.load(open(p, encoding="utf-8")))
            except Exception:
                pass
    return coin_rows, grads, metas


def table_health(start_ts, end_ts):
    """数据源体检：读雷达最近一次状态；过期则现场查一次 tables_as_of。返回 (文案, 字典)。"""
    st = None
    if os.path.exists(STATUS_FILE):
        try:
            d = json.load(open(STATUS_FILE, encoding="utf-8"))
            if int(d.get("checked_at") or 0) >= start_ts - 3600:
                st = d
        except Exception:
            pass
    if st is None:
        d = get("https://pumpdata.fun/launches/since.json", timeout=8)
        asof = (d.get("tables_as_of") or "") if isinstance(d, dict) else ""
        lag = None
        if asof:
            try:
                ts = datetime.datetime.strptime(asof, "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=UTC).timestamp()
                lag = round(max(0, int(time.time() - ts)) / 60)
            except Exception:
                pass
        st = {"tables_as_of": asof, "lag_min": lag, "paused": (lag is None or lag > 120),
              "reason": "数据商出生5分市值账滞后超过120分钟，暂停推送" if (lag is None or lag > 120) else ""}
    bj = ""
    if st.get("tables_as_of"):
        try:
            t = datetime.datetime.strptime(st["tables_as_of"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
            bj = t.astimezone(CST).strftime("%m-%d %H:%M")
        except Exception:
            pass
    lag = st.get("lag_min")
    lag_s = f"{lag} 分钟" if lag is not None else "未知"
    if st.get("paused"):
        line = (f"出生5分市值账更新到 {bj or '未知'}（落后 {lag_s}），"
                f"真价未到：本窗口自动暂停推送、只存数据，不拿估算价顶（恢复后自动开推）")
    elif st.get("price_source") == "self_mcap5":
        line = (f"价源=自记第5分真价（近24小时有效 {st.get('self_mcap5_count', '?')} 币，不足1000刀不推）；"
                f"数据商慢账停在 {bj or '未知'}（落后 {lag_s}），不影响推送")
    else:
        line = f"出生5分市值账更新到 {bj or '未知'}（落后 {lag_s}），真价正常，推送照常"
    return line, st


def cloud_health():
    """云端自身体检：主轮回写、自记价心跳、推后快查活动与塌池提醒数。返回 (文案, 字典)。"""
    now = time.time()

    def rd(fn):
        try:
            return json.load(open(os.path.join(ROOT, fn), encoding="utf-8"))
        except Exception:
            return None

    def jl(fn):
        try:
            return [json.loads(l) for l in open(os.path.join(ROOT, fn), encoding="utf-8") if l.strip()]
        except Exception:
            return []

    def age_min(ts):
        try:
            return max(0, int((now - float(ts)) / 60))
        except Exception:
            return None

    hb = rd("heartbeat.json") or {}
    hb_ts = None
    if hb.get("last_run"):
        try:
            hb_ts = datetime.datetime.strptime(hb["last_run"], "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=UTC).timestamp()
        except Exception:
            pass
    hb_age = age_min(hb_ts)
    m5 = rd("self_mcap5_status.json") or {}
    m5_age = age_min(m5.get("checked_at"))
    fs = rd("push_fastcheck_state.json") or {}
    fs_ages = [age_min(v.get("checked_at")) for v in fs.values() if isinstance(v, dict) and v.get("checked_at")]
    fs_age = min([a for a in fs_ages if a is not None], default=None)

    def recent(fn):
        return [r for r in jl(fn) if now - int(r.get("checked_at") or 0) < 24 * 3600]

    fast_24 = recent("data_warehouse/push_fastcheck.jsonl")
    ac_24 = recent("data_warehouse/push_aftercheck.jsonl")
    alerts = sum(1 for r in fast_24 + ac_24 if r.get("bad"))
    ok_main = hb_age is not None and hb_age <= 30
    ok_m5 = m5_age is not None and m5_age <= 30
    ok_fast = fs_age is not None and fs_age <= 10
    line = (f"主轮回写{'正常' if ok_main else '异常'}（{hb_age if hb_age is not None else '?'}分钟前）·"
            f"自记价{'正常' if ok_m5 else '异常'}（{m5_age if m5_age is not None else '?'}分钟前）·"
            f"推后快查{'在线' if ok_fast else '待查'}（{fs_age if fs_age is not None else '?'}分钟前），"
            f"近24h复查 {len(fast_24) + len(ac_24)} 次、塌池提醒 {alerts} 条")
    return line, {"ok_main": ok_main, "ok_m5": ok_m5, "ok_fast": ok_fast,
                  "hb_age": hb_age, "m5_age": m5_age, "fast_age": fs_age,
                  "checks_24h": len(fast_24) + len(ac_24), "alerts_24h": alerts}


def stat(rows):
    n = len(rows)
    pms = [r["pm"] for r in rows if r.get("pm") is not None]
    mile = [rules_v4.pnl_of(x) for x in pms] if pms else []
    win = sum(1 for x in mile if x > 0)
    loss = sum(1 for x in mile if x < 0)
    return {
        "n": n, "settled": len(pms), "win": win, "loss": loss,
        "win_pct": round(100 * win / len(pms), 1) if pms else 0,
        "loss_pct": round(100 * loss / len(pms), 1) if pms else 0,
        "net": round(sum(mile)), "avg": round(sum(mile) / len(pms), 2) if pms else 0,
        "big10": sum(1 for x in pms if x >= 10),
        "big100": sum(1 for x in pms if x >= 100),
        "peak_max": round(max(pms), 1) if pms else 0,
    }


def main():
    dry = "--push" not in sys.argv
    end_h = 24
    span_h = 24
    for i, a in enumerate(sys.argv):
        if a == "--end-hours-ago" and i + 1 < len(sys.argv):
            end_h = int(sys.argv[i + 1])
        if a == "--span-hours" and i + 1 < len(sys.argv):
            span_h = int(sys.argv[i + 1])
    now = time.time()
    today_cn = datetime.datetime.now(CST).strftime("%Y-%m-%d")
    done_flag = os.path.join(ARCHIVE, today_cn, "daily_summary.json")
    # 去重：主轮触发 + GitHub 定时兜底可能同时来，同一天只推一次微信
    if not dry and os.path.exists(done_flag) and "--force" not in sys.argv:
        print(f"[每日总结] 今日 {today_cn} 已推送过，跳过（--force 可重推）", flush=True)
        return
    end_ts = int(now - end_h * 3600)
    start_ts = int(end_ts - span_h * 3600)
    fmt = lambda ts: datetime.datetime.fromtimestamp(ts, CST).strftime("%m-%d %H:%M")
    label = f"{fmt(start_ts)} ~ {fmt(end_ts)}（北京·全满24h）"
    print(f"=== 新币雷达 v4.2 每日总结（{label} | {'试算' if dry else '推送微信'}）===", flush=True)

    coin_rows, grads, metas = load_archive()
    CACHE["__coin_index"] = {r["mint"]: r for r in coin_rows if r.get("mint")}
    print(f"存档读取：/coin 结局 {len(coin_rows)} 条 | 毕业榜 {len(grads)} 币 | 运行记录 {len(metas)} 次", flush=True)

    # 1) 推送账：v4.2 推送留痕落在窗口内
    pushed = []
    if os.path.exists(V4_LOG):
        with open(V4_LOG, encoding="utf-8", errors="ignore") as fp:
            for line in fp:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                ts = d.get("ts_epoch")
                if ts is None:
                    continue
                if start_ts <= int(ts) < end_ts:
                    mcap5, pm, sym, dead1 = coin_outcome(d.get("mint"))
                    # 非官方5分市值口径（应急现价/K线估算/自建快照）不并入官方账本赚亏
                    if d.get("price_basis") in EST_BASES:
                        pm = None
                        mcap5 = None
                    pushed.append({**d, "pm": pm, "mcap5_out": mcap5,
                                   "symbol": d.get("symbol") or sym or "未记录"})
    ps = stat(pushed)
    print("推送账：", ps, flush=True)

    # 2) 漏单账：窗口内毕业、但未被 v4.2 推送的币
    pushed_mints = set(r.get("mint") for r in pushed)
    # 也排除窗口前后 48h 内推过的（避免去重窗口边界误判）
    if os.path.exists(V4_LOG):
        with open(V4_LOG, encoding="utf-8", errors="ignore") as fp:
            for line in fp:
                try:
                    d = json.loads(line)
                    if d.get("mint") and abs(int(d.get("ts_epoch") or 0) - end_ts) < 72 * 3600:
                        pushed_mints.add(d["mint"])
                except Exception:
                    pass
    grad_rows = [r for r in grads.values()
                 if int(r.get("graduated_at") or 0) >= start_ts
                 and int(r.get("graduated_at") or 0) < end_ts
                 and r.get("mint") not in pushed_mints]
    if not grad_rows:
        # 存档毕业榜缺失时，直接按天补取（最多 2 天）
        for dday in sorted(set(datetime.datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%d")
                               for t in (start_ts, end_ts - 1))):
            d = get("https://pumpdata.fun/graduations/" + dday + ".json")
            if isinstance(d, dict) and d.get("columns"):
                cols = d["columns"]
                for row in (d.get("graduations") or []):
                    if isinstance(row, list) and len(row) == len(cols):
                        r = dict(zip(cols, row))
                        ga = int(r.get("graduated_at") or 0)
                        if start_ts <= ga < end_ts and r.get("mint") and r["mint"] not in pushed_mints:
                            grad_rows.append(r)
    missed = []
    for r in grad_rows:
        mcap5, pm, sym, dead1 = coin_outcome(r.get("mint"))
        if pm is None:
            continue
        dec, gray, reasons = rules_v4.push_decision(
            mcap5, r.get("same_second"), rules_v4.f(r.get("graduated_after_s")),
            rules_v4.f(r.get("bundle_supply_share")), rules_v4.f(r.get("buyers_first_10s")))
        missed.append({"mint": r.get("mint"), "symbol": sym or r.get("symbol") or "未记录",
                       "pm": pm, "mcap5": mcap5, "grad": rules_v4.f(r.get("graduated_after_s")),
                       "dec": dec, "reasons": reasons})
    ms = stat(missed)
    print("漏单账：", ms, "| 补查 /coin", FIXED, "次", flush=True)

    big3 = [x for x in missed if x["pm"] >= 3]
    big10 = [x for x in missed if x["pm"] >= 10]
    big100 = [x for x in missed if x["pm"] >= 100]
    reason_cnt = collections.Counter(";".join(x["reasons"]) or "未判" for x in big3)
    top_missed = sorted(big3, key=lambda x: -x["pm"])[:10]

    # 3) 存档账
    arch = [m for m in metas if start_ts - 86400 <= int(m.get("started_at") or 0) < end_ts + 86400]
    arch_sum = {
        "runs": len(arch),
        "coins": sum(int(m.get("coins") or 0) for m in arch),
        "records": sum(int(m.get("records") or 0) for m in arch),
        "calls": sum(int(m.get("calls") or 0) for m in arch),
        "ptkey": any(m.get("ptkey") for m in arch),
        "limited": any("限流" in str(m.get("stopped_reason") or "") for m in arch),
    }

    health_line, health = table_health(start_ts, end_ts)
    print("数据源体检：", health_line, flush=True)
    cloud_line, cloud_h = cloud_health()
    print("云端体检：", cloud_line, flush=True)

    # 生成微信文案（Server酱 Markdown，控制长度）
    lines = [
        f"### 新币雷达 v4.2 · 每日总结",
        f"结算窗口：{label}",
        "",
        "**1. 推送账**",
        f"推送 {ps['n']} 币，已结算 {ps['settled']}：赚 **{ps['win']}** / 亏 **{ps['loss']}**（赚率 {ps['win_pct']}%）",
        f"10U 里程碑净 **{ps['net']:+}U**，均 {ps['avg']:+}U；10倍+ {ps['big10']}，百倍+ {ps['big100']}，最高 {ps['peak_max']} 倍",
    ]
    if ps["settled"] == 0:
        lines.append("（本窗口尚无 v4.2 推送记录或结局未出，等下一轮补结算）")
    emg_n = sum(1 for x in pushed if x.get("price_basis") in EST_BASES)
    if emg_n:
        lines.append(f"（其中非官方5分市值口径 {emg_n} 币：应急现价/K线估算，与官方账本不同，未并入上面赚亏统计）")
    emg_bad = sum(1 for x in pushed
                  if x.get("price_basis") == "dex_now" and (x.get("price") or 0) < 1000)
    if emg_bad:
        lines.append(f"（另含应急上线初期 {emg_bad} 条低于1000U的异常小池推送，已剔除赚亏统计）")
    lines += [
        "",
        "**2. 漏单账（没推但涨了）**",
        f"同期已结算 {ms['settled']} 币：≥3倍 **{len(big3)}** / ≥10倍 **{len(big10)}** / ≥100倍 **{len(big100)}**",
    ]
    if top_missed:
        lines.append("涨幅前几：" + "、".join(
            f"{x['symbol']} {round(x['pm'])}倍({';'.join(x['reasons']) or '未判'})" for x in top_missed[:5]))
        if reason_cnt:
            lines.append("主要卡点：" + "；".join(f"{k} ×{v}" for k, v in reason_cnt.most_common(3)))
    lines += [
        "",
        "**3. 存档账**",
        f"云端跑 {arch_sum['runs']} 次，采 {arch_sum['coins']} 币 / {arch_sum['records']} 条原始记录"
        f"，{'已撞限流（部分币未采全）' if arch_sum['limited'] else '未撞限流'}，PTKEY={'有' if arch_sum['ptkey'] else '未配置'}",
        "",
        "**4. 数据源体检**",
        health_line,
        "",
        "**5. 云端体检**",
        cloud_line,
        "",
        f"规则 {rules_v4.VERSION} · 实盘每笔5U（历史累计按当时10U里程碑止盈对照） · 本消息每日自动结算，不影响推送",
    ]
    desp = "\n".join(lines)
    print("\n" + desp, flush=True)

    out_day = today_cn
    out_dir = os.path.join(ARCHIVE, out_day)
    os.makedirs(out_dir, exist_ok=True)
    summary = {"label": label, "start_ts": start_ts, "end_ts": end_ts,
               "pushed": ps, "missed": ms, "big3": len(big3), "big10": len(big10),
               "big100": len(big100), "reason_cnt": dict(reason_cnt),
               "top_missed": top_missed, "archive": arch_sum,
               "table_health": health, "table_health_line": health_line,
               "cloud_health": cloud_h, "cloud_health_line": cloud_line,
               "coin_fix_calls": FIXED, "version": rules_v4.VERSION}
    with open(os.path.join(out_dir, "daily_summary.json"), "w", encoding="utf-8") as fp:
        json.dump(summary, fp, ensure_ascii=False, indent=2)
    with open(os.path.join(out_dir, "daily_summary.md"), "w", encoding="utf-8") as fp:
        fp.write(desp + "\n")

    if not dry:
        title = f"新币雷达 v4.2 · 每日总结（{fmt(end_ts)}）"
        ok, why = send_serverchan(title, desp, print)
        if ok:
            ch = "serverchan"
        else:
            ok2, why2 = send_pushplus("[备通道]" + title, desp, print)
            ch, why = ("pushplus", why2) if ok2 else ("failed", f"serverchan:{why}|pushplus:{why2}")
            ok = ok2
        print(f"[微信推送] ok={ok} 通道={ch} 原因={why}", flush=True)
    else:
        print("[试算完成，未推微信]", flush=True)


if __name__ == "__main__":
    main()
