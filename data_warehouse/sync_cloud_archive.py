# -*- coding: utf-8 -*-
"""把云端 archive/YYYY-MM-DD/ 的原始存档同步到本地，并幂等导入 radar_v4.sqlite。

只读 GitHub 公开仓库内容，不需要 token；不动线上任何文件、不推送、不交易。
用法:
  python sync_cloud_archive.py                 # 同步最近 7 天
  python sync_cloud_archive.py 2026-12-24      # 同步指定一天
"""
import os, sys, json, time, sqlite3, datetime, urllib.request, urllib.error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "radar_v4.sqlite")
LOCAL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "daily_archive", "cloud")
REPO = "jingyu15823661793-afk/coin-radar-cloud"
CST = datetime.timezone(datetime.timedelta(hours=8))
UA = {"User-Agent": "Mozilla/5.0", "Accept": "application/vnd.github+json"}


def fetch(url, timeout=25):
    try:
        r = urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout)
        return r.read()
    except Exception as e:
        print("  拉取失败", url.split("/")[-1], type(e).__name__, str(e)[:80], flush=True)
        return None


def api_json(url):
    raw = fetch(url)
    if raw is None:
        return None
    try:
        return json.loads(raw.decode("utf-8", "ignore"))
    except Exception:
        return None


def list_day(day):
    d = api_json(f"https://api.github.com/repos/{REPO}/contents/archive/{day}")
    if not isinstance(d, list):
        return []
    return [x for x in d if x.get("type") == "file" and x.get("name", "").endswith(".jsonl")]


def download(item):
    raw = fetch(item.get("download_url") or "")
    if raw is not None:
        return raw
    d = api_json(item.get("url") or "")
    if isinstance(d, dict) and d.get("encoding") == "base64" and d.get("content"):
        import base64
        try:
            return base64.b64decode(d["content"])
        except Exception:
            pass
    return None


def import_db(c, day, targets):
    n_coins = n_batch = n_push = 0
    for fn in ("coins.jsonl", "batch.jsonl", "push_logs.jsonl"):
        p = os.path.join(LOCAL, day, fn)
        if not os.path.exists(p):
            continue
        with open(p, encoding="utf-8") as fp:
            for line in fp:
                if not line.strip():
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                payload = json.dumps(r.get("payload"), ensure_ascii=False, separators=(",", ":")) \
                    if "payload" in r else line.strip()
                ts = int(r.get("collected_at") or time.time())
                if fn == "coins.jsonl":
                    exists = c.execute("select 1 from raw_hist where mint=? and kind=? and collected_at=?",
                                       (r.get("mint"), r.get("kind"), ts)).fetchone()
                    if not exists:
                        c.execute("insert into raw_hist (mint,kind,payload,collected_at,day) values (?,?,?,?,?)",
                                  (r.get("mint"), r.get("kind"), payload, ts, r.get("day") or day))
                        n_coins += 1
                elif fn == "batch.jsonl":
                    exists = c.execute("select 1 from batch_hist where kind=? and collected_at=?",
                                       (r.get("kind"), ts)).fetchone()
                    if not exists:
                        c.execute("insert into batch_hist (kind,payload,collected_at,day) values (?,?,?,?)",
                                  (r.get("kind"), payload, ts, r.get("day") or day))
                        n_batch += 1
                else:
                    n_push += 1
    c.commit()
    return n_coins, n_batch, n_push


def main():
    if len(sys.argv) > 1:
        days = [sys.argv[1]]
    else:
        days = [(datetime.datetime.now(CST) - datetime.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)]
    c = sqlite3.connect(DB)
    c.execute("""CREATE TABLE IF NOT EXISTS raw_hist (
        id INTEGER PRIMARY KEY AUTOINCREMENT, mint TEXT, kind TEXT, payload TEXT, collected_at INTEGER, day TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS batch_hist (
        id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, payload TEXT, collected_at INTEGER, day TEXT)""")
    c.commit()
    total = [0, 0, 0]
    for day in days:
        items = list_day(day)
        if not items:
            print(f"[{day}] 云端无存档", flush=True)
            continue
        dd = os.path.join(LOCAL, day)
        os.makedirs(dd, exist_ok=True)
        saved = 0
        for it in items:
            p = os.path.join(dd, it["name"])
            if os.path.exists(p) and os.path.getsize(p) == (it.get("size") or -1):
                continue
            b = download(it)
            if b is None:
                continue
            with open(p, "wb") as fp:
                fp.write(b)
            saved += 1
        a, b, d = import_db(c, day, items)
        total[0] += a; total[1] += b; total[2] += d
        print(f"[{day}] 云端文件 {len(items)} 个，新下载 {saved} 个，入库 原始{a} 批次{b} 推送行{d}", flush=True)
    print("同步完成，新增入库：原始", total[0], "批次", total[1], "推送行", total[2], flush=True)
    c.close()


if __name__ == "__main__":
    main()
