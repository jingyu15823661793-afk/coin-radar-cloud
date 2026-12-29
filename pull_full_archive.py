# -*- coding: utf-8 -*-
"""把「新币全量档案」从 GitHub Release 资产下载到本地 E 盘，供回测使用。

用法：
  python pull_full_archive.py 2026-12-30            # 下某一天（北京时间桶）
  python pull_full_archive.py 2026-12-30 2026-12-29 # 下多天
输出：E:/coin_archive/fa-YYYY-MM-DD/fa-YYYY-MM-DD-*.jsonl.gz（已存在的同大小文件自动跳过）
"""
import os
import sys
import json
import subprocess
import urllib.request
import urllib.error

REPO = "jingyu15823661793-afk/coin-radar-cloud"
OUT_ROOT = "E:/coin_archive"


def token():
    p = subprocess.run(["git", "credential", "fill"],
                       input="protocol=https\nhost=github.com\npath=%s.git\n\n" % REPO,
                       capture_output=True, text=True)
    for l in p.stdout.splitlines():
        if l.startswith("password="):
            return l.split("=", 1)[1].strip()
    raise SystemExit("no github token (git credential fill failed)")


class _NoRedir(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

    def http_error_302(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)
    http_error_301 = http_error_303 = http_error_307 = http_error_302


def api(path):
    req = urllib.request.Request("https://api.github.com" + path, headers={
        "Authorization": "Bearer " + token(), "User-Agent": "x", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


def download(url, dst):
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token(),
                                               "User-Agent": "x", "Accept": "application/octet-stream"})
    op = urllib.request.build_opener(_NoRedir)
    try:
        with op.open(req, timeout=180) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307):
            loc = e.headers.get("Location")
            with urllib.request.urlopen(urllib.request.Request(loc), timeout=180) as r:
                data = r.read()
        else:
            raise
    with open(dst + ".part", "wb") as f:
        f.write(data)
    os.replace(dst + ".part", dst)


def main():
    days = [a for a in sys.argv[1:] if not a.startswith("-")]
    if not days:
        raise SystemExit("用法: python pull_full_archive.py YYYY-MM-DD [更多天...]")
    for day in days:
        tag = "fa-" + day
        try:
            rel = api("/repos/%s/releases/tags/%s" % (REPO, tag))
        except Exception as e:
            print(tag, "没有这个 release:", e)
            continue
        assets = rel.get("assets") or []
        outdir = os.path.join(OUT_ROOT, tag)
        os.makedirs(outdir, exist_ok=True)
        got = skip = 0
        fail = 0
        for a in assets:
            fn = os.path.join(outdir, a["name"])
            if os.path.exists(fn) and os.path.getsize(fn) == a.get("size"):
                skip += 1
                continue
            try:
                download(a["url"], fn)
                got += 1
            except Exception as e:
                fail += 1
                print("  fail", a["name"], str(e)[:80])
        print("%s: 资产 %d 个 → 新下 %d / 跳过 %d / 失败 %d → %s" % (tag, len(assets), got, skip, fail, outdir))


if __name__ == "__main__":
    main()
