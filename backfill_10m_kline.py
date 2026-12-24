# -*- coding: utf-8 -*-
"""补采10天周期目标币出生头15分钟的原始K线（全量落盘，断点续跑，严格限速退避）。
Key 只从本地既有脚本读入内存，不打印、不写入任何输出文件。
"""
import csv, json, os, re, sys, time, urllib.request, urllib.error

BASE = os.path.dirname(os.path.abspath(__file__)).replace('\\', '/') + '/'
WORK = 'C:/Users/Administrator/WorkBuddy/2026-12-22-22-22-28/'
LOCAL_DATA = 'E:/stage3cloud_push_v2/data_warehouse/'
OUT = os.environ.get('OUT_PATH') or (BASE + 'data_warehouse/kline_10m_backfill.jsonl')
SLEEP_S = 0.75   # ~0.65 次/秒，低于 1.3 次/秒 429 阈值

def load_keys():
    ks = [k.strip() for k in os.environ.get('PTKEY_POOL', '').split(',') if k.strip()]
    if os.environ.get('PTKEY', '').strip():
        ks.append(os.environ['PTKEY'].strip())
    if not ks:
        for fn in ('_a18_final.py', '_alt.py', '_a18_dist.py'):
            p = BASE + fn
            if os.path.exists(p):
                m = re.search(r'pdk_[A-Za-z0-9_-]{10,}', open(p, encoding='utf-8', errors='ignore').read())
                if m:
                    ks.append(m.group())
                    break
    return ks

def csv_path(fn):
    for p in (BASE + 'data_warehouse/' + fn, LOCAL_DATA + fn, WORK + fn):
        if os.path.exists(p): return p
    return WORK + fn

def targets():
    # 云端优先读精简目标清单（mint -> [tag, created]），避免上传4.5MB全量毕业档
    tp = BASE + 'data_warehouse/backfill_10m_targets.json'
    if os.path.exists(tp):
        d = json.load(open(tp, encoding='utf-8'))
        return [(m, v[0], int(v[1])) for m, v in d.items()]
    mints = {}
    for fn, tag in (('新币雷达v4.2_10天周期_能推送逐币清单.csv', 'pushed5'),
                    ('新币雷达v4.2_10天周期_漏单大涨币清单.csv', 'missed5')):
        for r in csv.DictReader(open(csv_path(fn), encoding='utf-8-sig')):
            m = r['完整合约地址']
            if m and m not in mints:
                mints[m] = tag
    created = {}
    for l in open(LOCAL_DATA + 'daily_graduations.jsonl', encoding='utf-8'):
        d = json.loads(l)
        cols = d.get('columns') or []
        for row in (d.get('graduations') or []):
            x = dict(zip(cols, row))
            if x.get('mint'):
                created[x['mint']] = int(x['created'])
    return [(m, tag, created[m]) for m, tag in mints.items() if m in created]

def main():
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 0
    start = int(os.environ.get('START_IDX', '0'))
    keys = load_keys()
    if not keys:
        print('NO KEY', flush=True); return
    done = set()
    if os.path.exists(OUT):
        for l in open(OUT, encoding='utf-8'):
            try: done.add(json.loads(l)['mint'])
            except Exception: pass
    todo = [x for x in targets() if x[0] not in done]
    if start:
        todo = todo[start:]
    if limit:
        todo = todo[:limit]
    print(f'keys={len(keys)} 目标 {len(done)} 已存 / {len(todo)} 待采', flush=True)
    ki = 0
    H = {'x-api-key': keys[ki], 'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'}
    ok = 0; empty = 0; fail = 0
    t_start = time.time()
    for i, (m, tag, t0) in enumerate(todo):
        u = f'https://pumpdata.fun/candles/{m}.json?res=1m&from={t0-60}&to={t0+900}&limit=25'
        got = None
        for attempt in range(len(keys) + 1):
            try:
                req = urllib.request.Request(u, headers=H)
                d = json.loads(urllib.request.urlopen(req, timeout=15).read().decode('utf-8', 'ignore'))
                got = d
                break
            except urllib.error.HTTPError as e:
                body = e.read().decode('utf-8', 'ignore')
                if e.code == 429:
                    ra = 0
                    try: ra = int(json.loads(body).get('retryAfterMs', 0)) / 1000
                    except Exception: pass
                    if len(keys) > 1:
                        ki = (ki + 1) % len(keys)
                        H['x-api-key'] = keys[ki]
                        print(f'  429 at {i} switch key -> #{ki} (retryAfter {ra:.0f}s)', flush=True)
                        if ra > 300: return
                        continue
                    print(f'  429 at {i} retryAfter {ra:.0f}s ({body[:120]})', flush=True)
                    if ra > 45:
                        print('COOLDOWN_STOP_WILL_RESUME', flush=True); return
                    time.sleep(max(3, min(ra or 5, 30)))
                else:
                    print(f'  HTTP {e.code} at {i}', flush=True); time.sleep(2)
            except Exception as e:
                print(f'  ERR at {i}: {str(e)[:80]}', flush=True); time.sleep(2)
        if got is None:
            fail += 1
            if fail >= 5:
                print('TOO_MANY_FAILS_STOP_WILL_RESUME', flush=True); return
            continue
        bars = got.get('candles') or []
        rec = {'mint': m, 'tag': tag, 'created': t0, 'res': got.get('res'),
               'sol_usd': got.get('sol_usd'), 'note': got.get('note'),
               'oldest_hour': got.get('oldest_hour'), 'bars': bars}
        with open(OUT, 'a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
        if bars: ok += 1
        else: empty += 1
        if (i + 1) % 50 == 0:
            print(f'  {i+1}/{len(todo)} ok={ok} empty={empty} fail={fail} elapsed={int(time.time()-t_start)}s', flush=True)
        time.sleep(SLEEP_S)
    print(f'DONE ok={ok} empty={empty} fail={fail} elapsed={int(time.time()-t_start)}s', flush=True)

if __name__ == '__main__':
    main()
