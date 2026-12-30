# -*- coding: utf-8 -*-
"""旧 archive 存档搬家工具：数据不再塞进 git 仓库（仓库已被撑到 590MB+、每轮 checkout 都拉 500MB），
改为按天存 GitHub Release 资产（tag = arch-YYYY-MM-DD，永久保留、不占仓库体积）。

档案格式（每个资产都是一份 gzip 的 JSON）：
  {"day": "YYYY-MM-DD", "created_at": 123, "files": {"coins.jsonl": [记录,...], "batch.jsonl": [...], "push_logs.jsonl": [...]},
   "run_meta": {...}}

资产命名（按名字排序即时间顺序）：
  legacy-YYYY-MM-DD.jsonl.gz   搬家前仓库里的历史数据（一次性倒入）
  part-<unix秒>-<runid>.jsonl.gz  每轮新增的行（增量追加，不重复）

用法：
  python data_warehouse/archive_shipper.py pull            # 拉回「今天(北京时间)」已有的全部块到 archive/<今天>/
  python data_warehouse/archive_shipper.py pull 3          # 拉回最近 3 天（今天、昨天、前天）
  python data_warehouse/archive_shipper.py pull 2026-12-29 # 拉回指定某天
  python data_warehouse/archive_shipper.py push            # 把本轮新增的行打成一块上传（pull 之后调用）
  python data_warehouse/archive_shipper.py migrate 2026-12-29 <本地目录>  # 把本地旧 archive 文件一次性倒入

环境变量：GITHUB_TOKEN（Actions 自带）、GITHUB_REPOSITORY（Actions 自带）；本地没设时自动用 git credential。
"""
import os
import sys
import json
import gzip
import time
import subprocess
import datetime
import urllib.request
import urllib.error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ARCHIVE = os.path.join(ROOT, "archive")
CST = datetime.timezone(datetime.timedelta(hours=8))
REPO = os.environ.get("GITHUB_REPOSITORY") or "jingyu15823661793-afk/coin-radar-cloud"
FILES = ("coins.jsonl", "batch.jsonl", "push_logs.jsonl")


def token():
    t = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if t:
        return t
    try:
        p = subprocess.run(["git", "credential", "fill"], input="protocol=https\nhost=github.com\n\n",
                           capture_output=True, text=True, timeout=20)
        for line in p.stdout.splitlines():
            if line.startswith("password="):
                return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return ""


def api(path, method="GET", data=None, ctype="application/json", accept="application/vnd.github+json"):
    url = path if path.startswith("http") else ("https://api.github.com" + path)
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Authorization": "Bearer " + token(), "User-Agent": "archive-shipper",
                                          "Accept": accept, "Content-Type": ctype})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            raw = r.read()
            if accept == "application/octet-stream":
                return raw
            return json.loads(raw.decode("utf-8", "ignore")) if raw else {}
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        body = ""
        try:
            body = e.read().decode("utf-8", "ignore")[:300]
        except Exception:
            pass
        raise RuntimeError("HTTP %s %s %s %s" % (e.code, method, url[:90], body))


def find_release(tag):
    return api("/repos/%s/releases/tags/%s" % (REPO, tag))


def ensure_release(tag):
    r = find_release(tag)
    if r:
        return r
    r = api("/repos/%s/releases" % REPO, "POST", json.dumps({
        "tag_name": tag, "name": "旧存档 " + tag, "make_latest": "false",
        "body": "旧 archive 原始存档（coins/batch/push_logs），由 archive_shipper.py 按块追加；本地拉回："
                "python data_warehouse/archive_shipper.py pull %s" % tag.replace("arch-", "")}).encode())
    print("[shipper] 新建 Release %s" % tag, flush=True)
    return r


def list_assets(rel_id):
    out, page = [], 1
    while True:
        d = api("/repos/%s/releases/%s/assets?per_page=100&page=%d" % (REPO, rel_id, page)) or []
        out.extend(d)
        if len(d) < 100:
            break
        page += 1
    return out


def upload_asset(rel_id, name, blob):
    r = api("https://uploads.github.com/repos/%s/releases/%s/assets?name=%s" % (REPO, rel_id, name),
            "POST", blob, ctype="application/gzip")
    if not isinstance(r, dict) or not r.get("id"):
        raise RuntimeError("上传失败 %s: %s" % (name, str(r)[:200]))
    return r


def download_asset(asset):
    url = asset.get("browser_download_url")
    req = urllib.request.Request(url, headers={"User-Agent": "archive-shipper"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return r.read()


def cst_today():
    return datetime.datetime.now(CST).strftime("%Y-%m-%d")


def day_dirs(days):
    """把 ['3'] / ['2026-12-29'] 解析成日期列表。"""
    res = []
    for a in days:
        if a.isdigit() and len(a) <= 2:
            now = datetime.datetime.now(CST)
            for i in range(int(a)):
                res.append((now - datetime.timedelta(days=i)).strftime("%Y-%m-%d"))
        else:
            res.append(a)
    return res


def pull(day):
    outd = os.path.join(ARCHIVE, day)
    os.makedirs(outd, exist_ok=True)
    rel = find_release("arch-" + day)
    counts = {}
    n_chunks = 0
    if rel:
        assets = sorted(list_assets(rel["id"]), key=lambda a: a["name"])
        for a in assets:
            nm = a["name"]
            if not nm.endswith(".jsonl.gz"):
                continue
            raw = download_asset(a)
            try:
                payload = json.loads(gzip.decompress(raw).decode("utf-8", "ignore"))
            except Exception as e:
                print("[shipper] 坏块跳过 %s: %s" % (nm, e), flush=True)
                continue
            files = payload.get("files") or {}
            for fn in FILES:
                lines = files.get(fn) or []
                if lines:
                    with open(os.path.join(outd, fn), "a", encoding="utf-8") as fp:
                        for rec in lines:
                            fp.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
                    counts[fn] = counts.get(fn, 0) + len(lines)
            if payload.get("run_meta"):
                with open(os.path.join(outd, "run_meta.json"), "w", encoding="utf-8") as fp:
                    json.dump(payload["run_meta"], fp, ensure_ascii=False)
            n_chunks += 1
    # 记录基线：本轮 push 只上传「超过基线的新行」
    base = {}
    for fn in FILES:
        p = os.path.join(outd, fn)
        base[fn] = sum(1 for _ in open(p, encoding="utf-8", errors="ignore")) if os.path.exists(p) else 0
    with open(os.path.join(outd, ".baseline.json"), "w", encoding="utf-8") as fp:
        json.dump(base, fp)
    print("[shipper] pull %s: 块 %d，累计 %s" % (day, n_chunks, base), flush=True)


def push(day=None):
    day = day or cst_today()
    outd = os.path.join(ARCHIVE, day)
    if not os.path.isdir(outd):
        print("[shipper] push: %s 目录不存在，跳过" % outd, flush=True)
        return
    base = {}
    bp = os.path.join(outd, ".baseline.json")
    if os.path.exists(bp):
        try:
            base = json.load(open(bp, encoding="utf-8"))
        except Exception:
            base = {}
    files = {}
    total = 0
    for fn in FILES:
        p = os.path.join(outd, fn)
        if not os.path.exists(p):
            continue
        with open(p, encoding="utf-8", errors="ignore") as fp:
            lines = fp.readlines()
        b = int(base.get(fn) or 0)
        new = lines[b:]
        if new:
            recs = []
            for l in new:
                l = l.strip()
                if not l:
                    continue
                try:
                    recs.append(json.loads(l))
                except Exception:
                    continue
            if recs:
                files[fn] = recs
                total += len(recs)
    run_meta = None
    mp = os.path.join(outd, "run_meta.json")
    if os.path.exists(mp):
        try:
            run_meta = json.load(open(mp, encoding="utf-8"))
        except Exception:
            run_meta = None
    if not files and not run_meta:
        print("[shipper] push %s: 本轮没有新增数据" % day, flush=True)
        return
    payload = {"day": day, "created_at": int(time.time()), "files": files, "run_meta": run_meta}
    blob = gzip.compress(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), mtime=0)
    rel = ensure_release("arch-" + day)
    runid = os.environ.get("GITHUB_RUN_ID") or str(int(time.time()))
    name = "part-%d-%s.jsonl.gz" % (int(time.time()), runid)
    upload_asset(rel["id"], name, blob)
    print("[shipper] push %s: %s %d 条(%.1fKB gz)" % (day, name, total, len(blob) / 1024.0), flush=True)


def migrate(day, srcdir):
    """搬家：把仓库里已有的 archive/<day>/ 文件打包成 legacy 块上传（一次性）。"""
    payload = {"day": day, "created_at": int(time.time()), "files": {}, "run_meta": None, "legacy": True}
    total = 0
    for fn in FILES:
        p = os.path.join(srcdir, fn)
        if not os.path.exists(p):
            continue
        recs = []
        with open(p, encoding="utf-8", errors="ignore") as fp:
            for l in fp:
                l = l.strip()
                if not l:
                    continue
                try:
                    recs.append(json.loads(l))
                except Exception:
                    continue
        if recs:
            payload["files"][fn] = recs
            total += len(recs)
    mp = os.path.join(srcdir, "run_meta.json")
    if os.path.exists(mp):
        try:
            payload["run_meta"] = json.load(open(mp, encoding="utf-8"))
        except Exception:
            pass
    rel = ensure_release("arch-" + day)
    name = "legacy-%s.jsonl.gz" % day
    if any(a["name"] == name for a in list_assets(rel["id"])):
        print("[shipper] %s 已有 %s，跳过" % (day, name), flush=True)
        return
    blob = gzip.compress(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), mtime=0)
    upload_asset(rel["id"], name, blob)
    print("[shipper] migrate %s: %d 条 -> %s (%.1fKB gz)" % (day, total, name, len(blob) / 1024.0), flush=True)


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    args = sys.argv[2:]
    if cmd == "pull":
        days = day_dirs(args or ["1"])
        for d in days:
            pull(d)
    elif cmd == "push":
        push(args[0] if args else None)
    elif cmd == "migrate":
        migrate(args[0], args[1])
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
