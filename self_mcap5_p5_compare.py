# -*- coding: utf-8 -*-
"""自记「出生第5分K线真价」旁跑对照（用户 2026-12-26 拍板②：只对照一天，不改正式价源）。

原理：
  1) 独立拉实时新币，找出生满 300~600 秒的币；
  2) 从该币自己的每分钟真实走势里，精确取 [出生+300秒, 出生+360秒) 那一根的收盘价；
     按 SOL 现价折算成美元市值（与 /now 的自记价同一口径，此前核过误差 <5%）；
  3) 与正式价源 self_mcap5.jsonl 里同币记录对照，记录差值与命中率；
  4) 只写 data_warehouse/self_mcap5_p5_compare.jsonl 和 self_mcap5_p5_compare_status.json；
     绝不改 self_mcap5.jsonl / self_mcap5_state.json / self_mcap5_status.json / rules_v4.py / v4_radar.py。

限流保护：每轮最多 60 次走势查询、间隔 0.35 秒、时间预算 90 秒；失败只计数不中断。
"""
import datetime, json, os, time, urllib.request

BASE = os.path.dirname(os.path.abspath(__file__)).replace('\\', '/') + '/'
STATE = BASE + 'self_mcap5_p5_compare_state.json'
STATUS = BASE + 'self_mcap5_p5_compare_status.json'
OUT = BASE + 'data_warehouse/self_mcap5_p5_compare.jsonl'
FORMAL = BASE + 'data_warehouse/self_mcap5.jsonl'
KEY = (os.environ.get('PTKEY') or '').strip()
HEAD = {'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'}
if KEY:
    HEAD['x-api-key'] = KEY
TZ = datetime.timezone(datetime.timedelta(hours=8))

WIN_LO = 300.0
WIN_HI = 600.0
MIN_MCAP = 1000.0
MAX_CALLS = 12          # 极轻量：绝不和正式价源抢接口额度
TIME_BUDGET_S = 45
SLEEP_S = 1.0
CONSEC_429_LIMIT = 3    # 连续限流立即收工，本轮不再请求


def get(url):
    req = urllib.request.Request(url, headers=HEAD)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode('utf-8', 'ignore'))


def today_cn():
    return datetime.datetime.now(TZ).strftime('%Y-%m-%d')


def load_state(now):
    s = {}
    if os.path.exists(STATE):
        try:
            s = json.load(open(STATE, encoding='utf-8'))
        except Exception:
            s = {}
    s.setdefault('since', int(now) - 600)
    s.setdefault('done', {})
    s.setdefault('day', today_cn())
    s.setdefault('today_ok', 0)
    s.setdefault('today_err', 0)
    if s['day'] != today_cn():
        s['day'] = today_cn()
        s['today_ok'] = 0
        s['today_err'] = 0
    # 只留最近 2 小时已完成记录，避免文件无限增长
    s['done'] = {m: t for m, t in s['done'].items() if now - int(t) < 7200}
    return s


def load_formal():
    out = {}
    if not os.path.exists(FORMAL):
        return out
    for line in open(FORMAL, encoding='utf-8'):
        try:
            d = json.loads(line)
            if d.get('mcap5_usd') is not None:
                out[d['mint']] = d
        except Exception:
            continue
    return out


def main():
    t0 = time.time()
    now = int(time.time())
    s = load_state(now)
    pages = 0
    cands = []
    while pages < 10:
        try:
            d = get('https://pumpdata.fun/launches/since.json?since=%d&price=1' % int(s['since']))
        except Exception as e:
            print('[p5_compare] launches 拉取失败:', str(e)[:100], flush=True)
            break
        pages += 1
        for row in (d.get('launches') or []):
            if not isinstance(row, list) or len(row) < 2:
                continue
            mint, created = row[0], int(row[1])
            age = now - created
            if WIN_LO <= age <= WIN_HI and mint not in s['done']:
                cands.append((mint, created))
        ns = int(d.get('next_since') or 0)
        if ns <= int(s['since']):
            break
        s['since'] = ns
        if not d.get('more'):
            break
        time.sleep(0.2)

    # 优先处理刚满5分钟的币
    cands.sort(key=lambda x: abs((now - x[1]) - 310))
    cands = cands[:MAX_CALLS]
    formal = load_formal()
    ok = thin = err = matched = 0
    diffs = []
    consec_429 = 0
    rate_limited = False
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, 'a', encoding='utf-8') as fout:
        for mint, created in cands:
            if time.time() - t0 > TIME_BUDGET_S or ok + thin + err >= MAX_CALLS:
                print('[p5_compare] 到达本轮上限/预算，剩余下一轮', flush=True)
                break
            try:
                c = get('https://pumpdata.fun/candles/%s.json?res=1m' % mint)
                sol_usd = float(c.get('sol_usd') or 0)
                bar = next((b for b in (c.get('candles') or [])
                            if created + 300 <= int(b[0]) / 1000 < created + 360 and b[4] is not None), None)
                consec_429 = 0
            except Exception as e:
                err += 1
                s['today_err'] += 1
                if '429' in str(e):
                    consec_429 += 1
                    if consec_429 >= CONSEC_429_LIMIT:
                        rate_limited = True
                        print('[p5_compare] 连续限流，本轮提前收工避让正式价源', flush=True)
                        break
                print('[p5_compare] candles 失败 %s: %s' % (mint[:8], str(e)[:70]), flush=True)
                time.sleep(SLEEP_S)
                continue
            if bar is None or sol_usd <= 0:
                thin += 1
                s['done'][mint] = now
                continue
            p5 = round(float(bar[4]) * sol_usd * 1e9, 2)
            fm = formal.get(mint)
            formal_p = fm.get('mcap5_usd') if fm else None
            diff_pct = round((float(formal_p) - p5) / p5 * 100, 1) if (formal_p and p5 > 0) else None
            rec = {
                'checked_at': now, 'mint': mint, 'created': created,
                'p5_kline_usd': p5, 'p5_bar_close_sol': bar[4], 'sol_usd': sol_usd,
                'formal_mcap5_usd': formal_p, 'formal_age_s': fm.get('age_s') if fm else None,
                'diff_pct': diff_pct, 'gate': 'ok' if p5 >= MIN_MCAP else 'thin',
                'mode': 'shadow_compare_only',
            }
            fout.write(json.dumps(rec, ensure_ascii=False) + '\n')
            fout.flush()
            s['done'][mint] = now
            if p5 >= MIN_MCAP:
                ok += 1
                s['today_ok'] += 1
                if diff_pct is not None:
                    matched += 1
                    diffs.append(abs(diff_pct))
            else:
                thin += 1
            time.sleep(SLEEP_S)

    json.dump(s, open(STATE, 'w', encoding='utf-8'), ensure_ascii=False)
    st = {
        'checked_at': now,
        'checked_cn': datetime.datetime.fromtimestamp(now, TZ).strftime('%Y-%m-%d %H:%M:%S'),
        'day': today_cn(),
        'mode': 'shadow_compare_only',
        'is_formal_price_source': False,
        'note': '旁跑对照：从出生第5分K线取真价，与正式自记价并列记录；不改正式价源、不推币',
        'candidates': len(cands), 'this_run_ok': ok, 'this_run_thin': thin, 'this_run_err': err,
        'today_ok': s['today_ok'], 'today_err': s['today_err'],
        'rate_limited_this_run': rate_limited,
        'matched_with_formal': matched,
        'median_abs_diff_pct': round(sorted(diffs)[len(diffs)//2], 1) if diffs else None,
        'elapsed_s': round(time.time() - t0, 1),
    }
    json.dump(st, open(STATUS, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    print('[p5_compare] 候选 %d，第5分取价有效 %d / 薄池 %d / 失败 %d，对照 %d，耗时 %.1fs'
          % (len(cands), ok, thin, err, matched, st['elapsed_s']), flush=True)


if __name__ == '__main__':
    main()
