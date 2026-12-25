# -*- coding: utf-8 -*-
"""自己当场记「出生第5分钟真价」——2026-12-25 20:30 用户拍板正式作为推送价源。
低于 MIN_VALID_MCAP5（1000 刀）按薄池不记有效价；规则判定仍只走 rules_v4.py。

原理：
  1) /launches/since.json?since=... 实时给新币（只慢不到1分钟），按 next_since 翻页不重不漏；
  2) 等币出生满 300 秒，立刻调 /now/{mint}.json 抄下那一刻的 market_cap_usd；
  3) 池子太薄定不出价（market_cap_usd=null）就记 thin，不当有效价、不推；
  4) 全部写进 data_warehouse/self_mcap5.jsonl 留痕，供一天对照后决定是否切换。

线上规则、v4_radar.py、v4_seen.json、真价关卡一概不动。
"""
import datetime, json, os, time, urllib.request, urllib.error

BASE = os.path.dirname(os.path.abspath(__file__)).replace('\\', '/') + '/'
STATE = BASE + 'self_mcap5_state.json'
STATUS = BASE + 'self_mcap5_status.json'
OUT = BASE + 'data_warehouse/self_mcap5.jsonl'
KEY = (os.environ.get('PTKEY') or '').strip()
HEAD = {'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'}
if KEY:
    HEAD['x-api-key'] = KEY
TZ = datetime.timezone(datetime.timedelta(hours=8))

WIN_LO = 300.0   # 出生满5分钟才开始记
WIN_HI = 480.0   # 超过8分钟不再记（不能拿太晚的价冒充第5分）
MIN_VALID_MCAP5 = 1000.0   # 用户拍板的低价保护：不到1000刀按薄池不算有效价、不推
PENDING_TTL = 7200
MAX_NOW_CALLS = 220
TIME_BUDGET_S = 100
SLEEP_S = 0.2


def get(url):
    req = urllib.request.Request(url, headers=HEAD)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode('utf-8', 'ignore'))


def today_cn():
    return datetime.datetime.now(TZ).strftime('%Y-%m-%d')


def load_state(now):
    if os.path.exists(STATE):
        try:
            s = json.load(open(STATE, encoding='utf-8'))
        except Exception:
            s = {}
    else:
        s = {}
    s.setdefault('since', int(now) - 900)
    s.setdefault('pending', {})
    s.setdefault('day', today_cn())
    s.setdefault('recorded_today', 0)
    s.setdefault('thin_today', 0)
    s.setdefault('total_recorded', 0)
    if s['day'] != today_cn():
        s['day'] = today_cn()
        s['recorded_today'] = 0
        s['thin_today'] = 0
    # 清理过期 pending
    s['pending'] = {m: int(t) for m, t in s['pending'].items() if now - int(t) < PENDING_TTL}
    return s


def main():
    t_start = time.time()
    now = int(time.time())
    s = load_state(now)
    pages = 0
    new_launches = 0
    # 1) 拉实时新币（无缝翻页，最多10页防死循环）
    while pages < 10:
        try:
            d = get('https://pumpdata.fun/launches/since.json?since=%d&price=1' % int(s['since']))
        except Exception as e:
            print('[self_mcap5] launches 拉取失败:', str(e)[:100], flush=True)
            break
        pages += 1
        for row in (d.get('launches') or []):
            if not isinstance(row, list) or len(row) < 2:
                continue
            mint, created = row[0], int(row[1])
            if created > now + 60:
                continue
            s['pending'][mint] = created
            new_launches += 1
        ns = int(d.get('next_since') or 0)
        if ns <= int(s['since']):
            break
        s['since'] = ns
        if not d.get('more'):
            break
        time.sleep(0.2)

    # 2) 对刚满5分钟的币抄实时价
    todo = [(m, t) for m, t in s['pending'].items() if WIN_LO <= (now - t) <= WIN_HI]
    # 优先处理最接近「出生满5分钟」的币，保证记的是真第5分价，不是拖到最后的价
    todo.sort(key=lambda x: abs((now - x[1]) - 310))
    todo = todo[:MAX_NOW_CALLS]
    ok = thin = err = 0
    last_mcap = None
    for mint, created in todo:
        if time.time() - t_start > TIME_BUDGET_S:
            print('[self_mcap5] 到达单轮时间预算，剩余留下一轮', flush=True)
            break
        try:
            n = get('https://pumpdata.fun/now/%s.json' % mint)
        except Exception as e:
            err += 1
            print('[self_mcap5] now 失败 %s: %s' % (mint[:8], str(e)[:80]), flush=True)
            continue
        age = now - created
        mcap = n.get('market_cap_usd')
        rec = {
            'mint': mint,
            'created': created,
            'recorded_at': now,
            'age_s': age,
            'on_time': abs(age - 300) <= 90,
            'mcap5_usd': mcap,
            'mcap_sol': n.get('market_cap_sol'),
            'thin_market_cap_usd': n.get('thin_market_cap_usd'),
            'price_source': n.get('price_source'),
            'last_trade': n.get('last_trade'),
            'gate': 'ok' if (mcap is not None and float(mcap) >= MIN_VALID_MCAP5) else 'thin',
            'mode': 'live_self_mcap5',
        }
        os.makedirs(os.path.dirname(OUT), exist_ok=True)
        with open(OUT, 'a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
        s['pending'].pop(mint, None)
        if rec['gate'] == 'ok':
            ok += 1
            s['recorded_today'] += 1
            s['total_recorded'] += 1
            last_mcap = mcap
        else:
            thin += 1
            s['thin_today'] += 1
        time.sleep(SLEEP_S)

    # 丢弃 WIN_HI 之外仍未记的
    s['pending'] = {m: t for m, t in s['pending'].items() if now - t < WIN_HI}
    json.dump(s, open(STATE, 'w', encoding='utf-8'), ensure_ascii=False)
    st = {
        'checked_at': now,
        'checked_cn': datetime.datetime.fromtimestamp(now, TZ).strftime('%Y-%m-%d %H:%M:%S'),
        'day': today_cn(),
        'mode': 'live_self_mcap5',
        'min_valid_mcap5_usd': MIN_VALID_MCAP5,
        'note': '正式价源：自记出生第5分真价；低于1000刀按薄池不推，规则仍只走 rules_v4.py',
        'new_launches': new_launches,
        'this_run_ok': ok,
        'this_run_thin': thin,
        'this_run_err': err,
        'recorded_today': s['recorded_today'],
        'thin_today': s['thin_today'],
        'pending': len(s['pending']),
        'last_mcap5_usd': last_mcap,
        'elapsed_s': round(time.time() - t_start, 1),
    }
    json.dump(st, open(STATUS, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    print('[self_mcap5] 新币 %d，本轮有效价 %d / 薄池 %d / 失败 %d，今日累计有效 %d，待记 %d，耗时 %.1fs'
          % (new_launches, ok, thin, err, s['recorded_today'], len(s['pending']), st['elapsed_s']), flush=True)


if __name__ == '__main__':
    main()
