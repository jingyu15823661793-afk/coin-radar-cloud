# -*- coding: utf-8 -*-
"""用户自选盯盘通道（watchlist）：按用户指定的 mint 列表，每 1~5 分钟抓一次公开价格/市值。

数据源：pumpdata /now/{mint}.json 的公开字段（market_cap_usd / price_usd / venue / last_trade / as_of），
不依赖 key（有 PDK 就带上，没有也能跑；免费 key 被限流时公开字段照常）。

文件：
  user_watch.json        用户名单（coins 里加/删 mint 即可；added_at 为空时首次自动补）
  user_watch_log.jsonl   每次抓取一行（append-only，超 6000 行自动裁旧）
  user_watch_status.json 每个币的汇总（首价/最高/最低/最近一次推送/30 分小结是否已发）
  user_watch_push_log.jsonl 推送留痕

用法：
  python user_watch.py --live            # 线上：抓一次（有推送触发就推微信）
  python user_watch.py --live --ticks 2 --gap 45   # 一轮内抓 2 次、间隔 45 秒（radar.yml 默认）
  python user_watch.py --dry             # 只打印不落盘不推送
  python user_watch.py --live --no-push  # 落盘但不推送（本地调试用）

推送规则（都由 user_watch.json 控制）：
  push=true 时，满足任一条件就推一条微信汇总：
  1) 距上次推送 >= push_every_min 分钟（默认 15）
  2) 任一个币相对上次推送价变动 >= alert_move_pct %（默认 8）
  3) 有币从加入起满 30 分钟（一次性“30 分钟小结”）
  想每个采样点都推：push_every_min=1、alert_move_pct=0.5。
"""
import datetime
import json
import os
import sys
import time
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
CFG_FILE = os.path.join(BASE, "user_watch.json")
LOG_FILE = os.path.join(BASE, "user_watch_log.jsonl")
STATUS_FILE = os.path.join(BASE, "user_watch_status.json")
PUSH_LOG = os.path.join(BASE, "user_watch_push_log.jsonl")
NOW_URL = "https://pumpdata.fun/now/%s.json"
KEY = (os.environ.get("PDK") or os.environ.get("PTKEY") or "").strip()
LOG_MAX_LINES = 6000

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def bj(ts=None):
    t = datetime.datetime.fromtimestamp(ts if ts is not None else time.time(),
                                        datetime.timezone.utc) + datetime.timedelta(hours=8)
    return t.strftime("%m-%d %H:%M")


def fmt_money(v):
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


def fmt_px(v):
    if v is None:
        return "-"
    v = float(v)
    if v >= 1:
        return "%.3f" % v
    if v >= 0.01:
        return "%.4f" % v
    return "%.3e" % v


def pct(v):
    if v is None:
        return "-"
    return "%+.1f%%" % (v * 100)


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


def fetch_now(mint):
    req = urllib.request.Request(NOW_URL % mint, headers={"User-Agent": "Mozilla/5.0"})
    if KEY:
        req.add_header("x-api-key", KEY)
    try:
        with OPENER.open(req, timeout=15) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        return {"_error": str(e)[:120]}


def trim_log():
    try:
        if os.path.getsize(LOG_FILE) < 1_500_000:
            return
        with open(LOG_FILE, encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) > LOG_MAX_LINES:
            with open(LOG_FILE, "w", encoding="utf-8") as f:
                f.writelines(lines[-LOG_MAX_LINES:])
    except Exception:
        pass


def load_active(cfg, st, now):
    """返回可用币列表：补 added_at、过滤过期配置的。"""
    out = []
    hrs = float(cfg.get("until_hours") or 24)
    for c in cfg.get("coins") or []:
        m = (c.get("mint") or "").strip()
        if not m:
            continue
        s = st["coins"].get(m)
        if not s:
            s = {"sym": c.get("symbol") or m[:6], "name": c.get("name") or "",
                 "added_ts": int(c.get("added_at") or now), "first_ts": None, "first_mcap": None,
                 "last_ts": None, "last_mcap": None, "hi": None, "lo": None, "n": 0,
                 "summary30_sent": False, "miss": 0}
            st["coins"][m] = s
        if c.get("added_at") and int(c["added_at"]) != int(s.get("added_ts") or 0):
            # 用户改了 added_at：重开一轮 30 分钟观察
            s["added_ts"] = int(c["added_at"])
            s["first_ts"] = None
            s["first_mcap"] = None
            s["summary30_sent"] = False
        s["sym"] = c.get("symbol") or s.get("sym") or m[:6]
        s["name"] = c.get("name") or s.get("name") or ""
        if now - s["added_ts"] <= hrs * 3600:
            out.append({"mint": m, "sym": s["sym"], "name": s["name"], "st": s})
    return out


def sample(now, st, coins, cfg, dry, allow_push):
    """抓一轮，写日志/状态，按规则决定是否推送。返回是否推送。"""
    lines = []
    for c in coins:
        m, s = c["mint"], c["st"]
        d = fetch_now(m)
        if "_error" in d:
            s["miss"] = int(s.get("miss") or 0) + 1
            lines.append("[抓取失败] %s %s %s" % (c["sym"], m[:8], d["_error"]))
            continue
        mc = d.get("market_cap_usd")
        px = d.get("price_usd")
        ven = d.get("venue")
        lt = d.get("last_trade") or ""
        if mc is None:
            s["miss"] = int(s.get("miss") or 0) + 1
            if not dry:
                with open(LOG_FILE, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"t": int(now), "iso": bj(now), "m": m, "sym": c["sym"],
                                        "mc": None, "px": None, "ven": ven}, ensure_ascii=False) + "\n")
            lines.append("[无报价] %s 最新成交 %s" % (c["sym"], lt or "-"))
            continue
        mc = float(mc)
        prev = s.get("last_mcap")
        if s.get("first_mcap") is None:
            s["first_mcap"] = mc
            s["first_ts"] = int(now)
        s["last_mcap"] = mc
        s["last_ts"] = int(now)
        s["last_px"] = px
        s["last_venue"] = ven
        s["last_trade"] = lt
        s["hi"] = mc if s.get("hi") is None else max(s["hi"], mc)
        s["lo"] = mc if s.get("lo") is None else min(s["lo"], mc)
        s["n"] = int(s.get("n") or 0) + 1
        s["miss"] = 0
        rec = {"t": int(now), "iso": bj(now), "m": m, "sym": c["sym"], "mc": round(mc, 1),
               "px": px, "ven": ven,
               "d_first": round(mc / s["first_mcap"] - 1, 4) if s["first_mcap"] else None,
               "d_prev": round(mc / prev - 1, 4) if prev else None}
        if not dry:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            trim_log()
        lines.append("[采样] %s %s 市值%s 价%s %s 自加入%s 本步%s"
                     % (c["sym"], m[:8], fmt_money(mc), fmt_px(px), ven or "-",
                        pct(rec["d_first"]), pct(rec["d_prev"])))
        c["mc"] = mc
    print("\n".join(lines) if lines else "[采样] 无有效币", flush=True)

    # ---------- 推送判定 ----------
    if dry or not allow_push or not cfg.get("push", True):
        return False
    alive = [c for c in coins if c.get("mc") is not None]
    if not alive:
        return False
    every_s = max(1, int(cfg.get("push_every_min") or 15)) * 60
    alert = float(cfg.get("alert_move_pct") or 8) / 100.0
    last_push = int(st.get("last_push_ts") or 0)
    due_30 = [c for c in alive if (not c["st"].get("summary30_sent"))
              and (now - c["st"]["added_ts"] >= 1800)]
    moves = []
    for c in alive:
        ref = c["st"].get("last_push_mcap")
        if ref:
            mv = c["mc"] / ref - 1
            if abs(mv) >= alert:
                moves.append((c, mv))
    periodic = (now - last_push) >= every_s
    if not (periodic or moves or due_30):
        return False

    kind = "30m" if due_30 else ("alert" if moves else "periodic")
    if kind == "alert":
        c0, mv0 = max(moves, key=lambda t: abs(t[1]))
        title = "自选盯盘异动 · %s %s" % (c0["sym"], pct(mv0))
    elif kind == "30m":
        title = "自选盯盘 · 30分钟小结"
    else:
        title = "自选盯盘 · " + "/".join(c["sym"] for c in alive[:3])
    rows = ["自选盯盘（每 1~5 分钟抓一次公开价，共 %d 个）" % len(alive), ""]
    for c in alive:
        s = c["st"]
        age_min = int((now - s["added_ts"]) / 60)
        rows.append("【%s】%s" % (c["sym"], c["name"] or ""))
        rows.append("  市值 %s · 价 %s · %s" % (fmt_money(c["mc"]), fmt_px(s.get("last_px")), s.get("last_venue") or "-"))
        rows.append("  自加入 %s（%d 分钟前）· 区间高 %s / 低 %s · 距高点 %s"
                    % (pct(c["mc"] / s["first_mcap"] - 1), age_min,
                       fmt_money(s.get("hi")), fmt_money(s.get("lo")),
                       pct(c["mc"] / s["hi"] - 1) if s.get("hi") else "-"))
        rows.append("  最近成交 %s UTC · 样本 %d 个 · 合约 %s" % (s.get("last_trade") or "-", int(s.get("n") or 0), c["mint"]))
    if kind == "30m":
        rows.append("")
        rows.append("30 分钟窗口小结：" + "；".join(
            "%s 自起点 %s、区间高 %s 低 %s" % (c["sym"], pct(c["mc"] / c["st"]["first_mcap"] - 1),
                                         pct(c["st"]["hi"] / c["st"]["first_mcap"] - 1),
                                         pct(c["st"]["lo"] / c["st"]["first_mcap"] - 1)) for c in due_30))
    rows.append("")
    rows.append("口径：pumpdata /now 最新成交价×供应量，只做你指定币的观察记录，不是买入信号；想停掉就把 user_watch.json 里对应币删掉。")
    desp = "\n".join(rows)
    try:
        from radar import push_notify
        ok, channel, why = push_notify(title, desp, print, lane="userwatch", dry=False)
    except Exception as e:
        ok, channel, why = False, "error", str(e)[:120]
    print("[推送] %s kind=%s ok=%s channel=%s why=%s" % (title, kind, ok, channel, why), flush=True)
    if not dry:
        with open(PUSH_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": int(now), "iso": bj(now), "kind": kind, "ok": bool(ok),
                                "channel": channel, "title": title,
                                "coins": [{"m": c["mint"], "sym": c["sym"], "mc": c.get("mc")} for c in alive]},
                               ensure_ascii=False) + "\n")
    if ok:
        st["last_push_ts"] = int(now)
        for c in alive:
            c["st"]["last_push_mcap"] = c["mc"]
        for c in due_30:
            c["st"]["summary30_sent"] = True
    return bool(ok)


def main():
    argv = sys.argv[1:]
    dry = "--dry" in argv
    allow_push = "--no-push" not in argv
    ticks, gap = 1, 0
    for i, a in enumerate(argv):
        if a == "--ticks" and i + 1 < len(argv):
            ticks = max(1, int(argv[i + 1]))
        if a == "--gap" and i + 1 < len(argv):
            gap = max(0, int(argv[i + 1]))
    cfg = load_json(CFG_FILE, {"coins": []})
    st = load_json(STATUS_FILE, {"coins": {}})
    st.setdefault("coins", {})
    if not cfg.get("coins"):
        print("[自选盯盘] user_watch.json 没有 coins，跳过")
        return
    for t in range(ticks):
        now = time.time()
        coins = load_active(cfg, st, now)
        sample(now, st, coins, cfg, dry, allow_push)
        if not dry:
            st["updated_ts"] = int(now)
            save_json(STATUS_FILE, st)
        if t + 1 < ticks and gap:
            time.sleep(gap)
    print("[自选盯盘] 完成 ticks=%d 币=%d dry=%s" % (ticks, len(cfg.get("coins") or []), dry), flush=True)


if __name__ == "__main__":
    main()
