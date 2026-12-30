# -*- coding: utf-8 -*-
"""新币全量档案（云端）：把「每个币的所有字段 / 指标 / K 线」原样存下来，供以后回测改规则。

2026-12-30 用户要求：「该攒数据攒数据，每个币所有字段，指标 k线都保留好，如果 v6 不行我们就利用这些数据回测改方案」。

采什么：
  1) 所有新币（全量）出生那一眼的全部字段：/launches/since.json?t=&check=1&price=1
     → 每行 launches(11列) + checks(11列) + prices(5列) 原样存
  2) 所有毕业币（全量）的毕业行全部字段：/graduations/since.json + /graduations/{UTC日}.json
  3) 每个毕业币的关键时点「指标快照」（原样 JSON）：
     毕业后 +5 分钟、+1 小时、+6 小时： /coin?q= /check/ /now/ /holders/?count=1
     毕业后 +10/15/20/25/30 分钟：只存 /now/（2026-12-30 加，拿该时点市值用；只对 12-30 19:00 后毕业的币攒）
     毕业后 +24 小时： /now/ + /holders/
     （2026-12-30 用户要求：+1h/+6h 也按详细四样存，与 +5 分钟对齐）
  4) 每个毕业币的完整 1 分钟 K 线（含成交量）：从 max(出生-120s, 毕业-24h) 一路补到 毕业+24h
     bar = [ts_ms, o, h, l, c, vol_sol, vol_usd]（接口原样）

存哪：不往 git 仓库堆大文件（仓库已被旧 archive 撑大）——每轮把新采到的记录打成 gz，
     传到 GitHub Release 资产（tag = fa-YYYY-MM-DD，按北京时间日期分桶，永久保留、不占仓库历史）。
     仓库里只提交全量档案的「进度小账本」full_archive_state.json（几百 KB）。

用法：python full_archive.py [--budget 500] [--max-sec 480]
环境变量：PTKEY_POOL / PTKEY / PDK（pumpdata key 池）；GITHUB_TOKEN、GITHUB_REPOSITORY（传 release）。
"""
import os
import sys
import json
import time
import gzip
import ssl
import datetime
import argparse
import threading
import urllib.request
import urllib.error

URL = "https://pumpdata.fun"
UA = "Mozilla/5.0 (compatible; coin-radar-archive/2.0)"
CTX = ssl.create_default_context()
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(HERE, "full_archive_state.json")
CST = datetime.timezone(datetime.timedelta(hours=8))
MIN_GAP = 0.50

# ---------------------------------------------------------------- key 池
_KEYS = []
for _v in ((os.environ.get("PTKEY_POOL") or "") + "," + (os.environ.get("PTKEY") or "") + "," + (os.environ.get("PDK") or "")).split(","):
    _k = _v.strip()
    if _k and _k not in _KEYS:
        _KEYS.append(_k)
_BAD = set()
_LOCK = threading.Lock()
_KI = [0]
_TL = threading.local()


def _key():
    with _LOCK:
        ok = [k for k in _KEYS if k not in _BAD]
        if not ok:
            return None
        k = ok[_KI[0] % len(ok)]
        _KI[0] += 1
        return k


def _pace():
    last = getattr(_TL, "last", 0.0)
    gap = time.time() - last
    if gap < MIN_GAP:
        time.sleep(MIN_GAP - gap)
    _TL.last = time.time()


class Budget:
    def __init__(self, n):
        self.n = n
        self.used = 0
        self.dead = False

    def left(self):
        return self.n - self.used


def log(*a):
    print(*a, flush=True)


def http_json(url, B, tries=4):
    """GET JSON；429 按 retryAfter 等；4xx 返回 None；预算/时间到返回 None。"""
    for i in range(tries):
        if B.left() <= 0:
            return None
        _pace()
        k = _key()
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        if k:
            req.add_header("x-api-key", k)
        try:
            with urllib.request.urlopen(req, timeout=25, context=CTX) as r:
                B.used += 1
                return json.loads(r.read().decode("utf-8", "ignore"))
        except urllib.error.HTTPError as e:
            B.used += 1
            ra = 0.0
            try:
                ra = float(e.headers.get("Retry-After") or 0)
            except Exception:
                pass
            if e.code in (401, 402, 403):
                if k and len([x for x in _KEYS if x not in _BAD]) > 1:
                    with _LOCK:
                        _BAD.add(k)
                    continue
                return None
            if e.code in (429, 503):
                if ra > 120 and k and len([x for x in _KEYS if x not in _BAD]) > 1:
                    with _LOCK:
                        _BAD.add(k)
                    continue
                wait = min(max(ra or 2.0, 1.0), 20.0)
                time.sleep(wait)
                continue
            if e.code in (400, 404):
                return None
            time.sleep(1.0)
        except Exception:
            time.sleep(1.0)
    return None


# ---------------------------------------------------------------- GitHub release 资产上传
def gh_api(method, path, data=None, raw=False, ctype="application/json"):
    tok = os.environ.get("GITHUB_TOKEN") or ""
    if not tok:
        return None
    url = path if path.startswith("http") else ("https://api.github.com" + path)
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Authorization": "Bearer " + tok, "User-Agent": UA,
                                          "Accept": "application/vnd.github+json", "Content-Type": ctype})
    try:
        with urllib.request.urlopen(req, timeout=60, context=CTX) as r:
            b = r.read()
            return b if raw else (json.loads(b) if b else {})
    except urllib.error.HTTPError as e:
        body = e.read(300).decode("utf-8", "ignore")
        if e.code != 422:
            log("[gh] %s %s -> %s %s" % (method, path[:80], e.code, body[:180]))
        return {"_http": e.code}


def ensure_release(repo, day_cn):
    tag = "fa-" + day_cn
    r = gh_api("GET", "/repos/%s/releases/tags/%s" % (repo, tag))
    if isinstance(r, dict) and r.get("id"):
        return r["id"]
    r = gh_api("POST", "/repos/%s/releases" % repo,
               data=json.dumps({"tag_name": tag, "name": "新币全量档案 " + day_cn,
                                "body": "每币全字段/指标/K线原样存档（full_archive.py 自动上传）。tag 日期=北京时间。"}).encode())
    if isinstance(r, dict) and r.get("id"):
        return r["id"]
    r = gh_api("GET", "/repos/%s/releases/tags/%s" % (repo, tag))
    return (r or {}).get("id")


def upload_chunk(day_cn, chunk, now):
    """把本轮 chunk 打成 gz 传成 release 资产；成功返回 True。"""
    repo = os.environ.get("GITHUB_REPOSITORY") or ""
    if not repo or not chunk:
        return True
    txt = "\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in chunk).encode("utf-8")
    blob = gzip.compress(txt, 6)
    rel = ensure_release(repo, day_cn)
    if not rel:
        log("[upload] 建 release 失败")
        return False
    name = "fa-%s-%d-%s.jsonl.gz" % (day_cn, now, os.environ.get("GITHUB_RUN_ID") or "local")
    url = "https://uploads.github.com/repos/%s/releases/%s/assets?name=%s" % (repo, rel, name)
    r = gh_api("POST", url, data=blob, ctype="application/gzip")
    if isinstance(r, dict) and r.get("id"):
        log("[upload] %s %.1fKB records=%d" % (name, len(blob) / 1024.0, len(chunk)))
        return True
    log("[upload] 失败 %s (%s)" % (name, str(r)[:200]))
    return False


# ---------------------------------------------------------------- 小工具
def ts_of(x, default=0):
    """接口里的时间字段有数字也有 ISO 字符串（如 2026-12-29T19:38:25Z），统一成秒。"""
    if isinstance(x, (int, float)):
        return int(x)
    if isinstance(x, str):
        t = x.strip()
        try:
            return int(t)
        except Exception:
            pass
        try:
            return int(datetime.datetime.strptime(t[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc).timestamp())
        except Exception:
            return default
    return default


def rows_of(d, key, cols_key="columns"):
    if not isinstance(d, dict):
        return []
    cols = d.get(cols_key) or []
    out = []
    for x in (d.get(key) or []):
        if isinstance(x, dict):
            out.append(x)
        elif cols:
            out.append(dict(zip(cols, x)))
        else:
            out.append(x)
    return out


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, STATE_PATH)


PHASES = [
    ("g5", 300, 900, ["coin", "check", "now", "holders"]),
    # 2026-12-30 加：毕业后 10/15/20/25/30 分钟各存一次 /now（只为拿该时点市值，成本 1 次/币/档）
    ("g10", 600, 660, ["now"]),
    ("g15", 900, 960, ["now"]),
    ("g20", 1200, 1260, ["now"]),
    ("g25", 1500, 1560, ["now"]),
    ("g30", 1800, 1860, ["now"]),
    ("g60", 3600, 4200, ["coin", "check", "now", "holders"]),
    ("g6h", 21600, 22200, ["coin", "check", "now", "holders"]),
    ("g24h", 86400, 87000, ["now", "holders"]),
]

# 10/15/20/25/30 分钟档只从 2026-12-30 19:00(北京) 之后毕业的币开始攒，之前的老任务不回头补采
GT5_CUTOFF = 1798628400
GT5_PHASES = ("g10", "g15", "g20", "g25", "g30")


def fetch_field(B, mint, name):
    if name == "coin":
        return http_json("%s/coin?q=%s" % (URL, mint), B)
    if name == "holders":
        return http_json("%s/holders/%s.json?count=1" % (URL, mint), B)
    if name == "check":
        return http_json("%s/check/%s.json" % (URL, mint), B)
    if name == "now":
        return http_json("%s/now/%s.json" % (URL, mint), B)
    return None


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--budget", type=int, default=500)
    ap.add_argument("--max-sec", type=int, default=480)
    args = ap.parse_args()
    B = Budget(args.budget)
    t0 = time.time()
    now = int(time.time())
    day_cn = datetime.datetime.fromtimestamp(now, CST).strftime("%Y-%m-%d")

    st = load_state()
    st.setdefault("grads", {})
    st.setdefault("tasks", {})
    for _t in st["tasks"].values():
        if int(_t.get("grad_ts") or 0) < GT5_CUTOFF:
            for _ph in GT5_PHASES:
                if _ph not in _t["fs"]:
                    _t["fs"].append(_ph)
    st.setdefault("grad_cursor", now - 3600)
    st.setdefault("launch_cursor", now - 900)
    chunk = []
    stat = {"launch_pages": 0, "launch_rows": 0, "grads_new": 0, "fields": 0, "kline_calls": 0, "bars": 0}

    # ---- 1) 所有新币出生字段（全量分页） ----
    cur = max(int(st["launch_cursor"]), now - 7200)
    for _ in range(12):
        if B.left() <= 0 or time.time() - t0 > args.max_sec * 0.4:
            break
        d = http_json("%s/launches/since.json?t=%d&check=1&price=1" % (URL, cur), B)
        if not isinstance(d, dict):
            break
        rows = d.get("launches") or []
        if rows:
            chunk.append({"k": "launch", "t": now, "since": cur,
                          "columns": d.get("columns"), "rows": rows,
                          "check_columns": d.get("check_columns"), "checks": d.get("checks"),
                          "price_columns": d.get("price_columns"), "prices": d.get("prices")})
            stat["launch_pages"] += 1
            stat["launch_rows"] += len(rows)
        nxt = ts_of(d.get("next_since") or 0)
        if not d.get("more") or nxt <= cur:
            cur = max(cur, ts_of(d.get("to"), now))
            break
        cur = nxt
        if cur >= now - 1:
            break
    st["launch_cursor"] = min(cur, now)

    # ---- 2) 毕业币（全量）：since 增量 + 今天/昨天的 UTC 日文件兜底 ----
    since = max(int(st["grad_cursor"]), now - 3600)
    for _ in range(6):
        if B.left() <= 0:
            break
        d = http_json("%s/graduations/since.json?since=%d" % (URL, since), B)
        if not isinstance(d, dict):
            break
        for g in (d.get("graduations") or []):
            m = g.get("mint")
            ga = int(g.get("ts") or 0)
            if not m or ga <= 0:
                continue
            if m not in st["grads"]:
                st["grads"][m] = ga
                stat["grads_new"] += 1
                chunk.append({"k": "grad", "t": now, "row": g})
            st["tasks"].setdefault(m, {"mint": m, "sym": g.get("symbol") or "", "name": g.get("name") or "",
                                       "created": int(g.get("created") or 0), "grad_ts": ga,
                                       "grad_after_s": int(g.get("graduated_after_s") or 0),
                                       "same_second": bool(g.get("same_second")),
                                       "until": ga + 86400, "fs": [], "last_bar": 0})
        nxt = ts_of(d.get("next_since") or 0)
        if not d.get("more") or nxt <= since:
            st["grad_cursor"] = max(since, ts_of(d.get("to"), now))
            break
        since = nxt
    for off in (0, 1):
        if B.left() <= 0:
            break
        dayu = (datetime.datetime.fromtimestamp(now, datetime.timezone.utc) - datetime.timedelta(days=off)).strftime("%Y-%m-%d")
        d = http_json("%s/graduations/%s.json" % (URL, dayu), B)
        for g in rows_of(d, "graduations"):
            m = g.get("mint")
            ga = int(g.get("graduated_at") or g.get("ts") or 0)
            if not m or ga <= 0 or m in st["grads"]:
                continue
            st["grads"][m] = ga
            stat["grads_new"] += 1
            chunk.append({"k": "grad", "t": now, "row": g})
            st["tasks"].setdefault(m, {"mint": m, "sym": g.get("symbol") or "", "name": g.get("name") or "",
                                       "created": int(g.get("created") or 0), "grad_ts": ga,
                                       "grad_after_s": int(g.get("graduated_after_s") or 0),
                                       "same_second": bool(g.get("same_second")),
                                       "until": ga + 86400, "fs": [], "last_bar": 0})

    tasks = st["tasks"]
    tlist = sorted(tasks.values(), key=lambda x: x["grad_ts"])

    # ---- 3) 指标快照（原样 JSON）：按截止时间最早优先排队 ----
    due = []
    for t in tlist:
        m = t["mint"]
        age = now - int(t["grad_ts"])
        for ph, lo, hi, names in PHASES:
            if ph in t["fs"] or age < lo:
                continue
            if age > lo + 3600 * 12:  # 错过太久（>12h）就不补这一档了
                t["fs"].append(ph)
                continue
            due.append((int(t["grad_ts"]) + lo, m, ph, names))
    due.sort()
    for dl, m, ph, names in due:
        if B.left() <= 0 or B.used >= int(args.budget * 0.5) or time.time() - t0 > args.max_sec * 0.8:
            break
        t = tasks.get(m)
        if not t or ph in t["fs"]:
            continue
        got = 0
        for nm in names:
            if B.left() <= 0:
                break
            p = fetch_field(B, m, nm)
            if p is not None:
                chunk.append({"k": "field", "mint": m, "phase": ph, "name": nm, "t": now, "payload": p})
                got += 1
                stat["fields"] += 1
        if got == len(names):
            t["fs"].append(ph)

    # ---- 4) 1m K 线（含成交量，补到毕业+24h） ----
    for t in tlist:
        if B.left() <= 3 or time.time() - t0 > args.max_sec:
            break
        m = t["mint"]
        until = int(t["until"])
        start = max(int(t.get("created") or 0) - 120, int(t["grad_ts"]) - 86400)
        if not t.get("last_bar"):
            frm = start
        else:
            frm = max(int(t["last_bar"]) + 60, start)
        end = min(now, until)
        if frm >= end - 30:
            continue
        got_any = False
        while frm < end and B.left() > 1 and time.time() - t0 < args.max_sec:
            to = min(frm + 480 * 60 - 60, end)
            d = http_json("%s/candles/%s.json?res=1m&from=%d&to=%d" % (URL, m, frm, to), B)
            stat["kline_calls"] += 1
            if not isinstance(d, dict):
                break
            cs = d.get("candles") or []
            if cs:
                chunk.append({"k": "kline", "mint": m, "t": now, "sol_usd": d.get("sol_usd"),
                              "frm": frm, "to": to, "bars": cs})
                stat["bars"] += len(cs)
                last = int(float(cs[-1][0])) // 1000 if float(cs[-1][0]) > 1e11 else int(float(cs[-1][0]))
                t["last_bar"] = last
                got_any = True
                if last >= end - 90:
                    break
                frm = last + 60
            else:
                frm = to + 60
        if got_any and int(t.get("last_bar") or 0) >= until - 90:
            t["bars_done"] = True

    # ---- 5) 清理：过了 until+3h 且快照都采完的任务删掉 ----
    for m in list(tasks.keys()):
        t = tasks[m]
        if now > int(t["until"]) + 3 * 3600 and len(t["fs"]) >= 2:
            tasks.pop(m, None)
        elif now > int(t["until"]) + 2 * 86400:
            tasks.pop(m, None)
    # grads 只留 3 天
    st["grads"] = {m: ga for m, ga in st["grads"].items() if now - int(ga) < 3 * 86400}

    # ---- 6) 上传 + 存账本 ----
    ok = upload_chunk(day_cn, chunk, now)
    if ok:
        st["last_ok"] = now
        save_state(st)
    log("[full_archive] %s used_calls=%d/%d tasks=%d %s" % (day_cn, B.used, args.budget, len(tasks), json.dumps(stat)))
    if not ok:
        sys.exit(3)


if __name__ == "__main__":
    main()
