# -*- coding: utf-8 -*-
"""自己实时记「哪些币毕业了 + 规则5字段」——2026-12-25 21:15 起作为正式毕业名单来源。

5 个规则字段全部来自 pumpdata 实时接口（与毕业榜同源同口径，只是不走滞后表）：
  /events/since.json 的 graduation 事件 -> created, graduated_after_s, same_second, symbol, ts
  /check/{mint}.json 的 launch.bundle_at_creation -> buyers_first_10s, supply_share
第5分真价由 self_mcap5_recorder.py 自己当场记录。
"""
import datetime, json, os, sys, time, urllib.request, urllib.error

BASE = os.path.dirname(os.path.abspath(__file__)).replace('\\', '/') + '/'
sys.path.insert(0, BASE + 'data_warehouse')
import rules_v4 as R

STATE = BASE + 'self_grad_state.json'
STATUS = BASE + 'self_grad_status.json'
OUT = BASE + 'data_warehouse/self_grad.jsonl'
SELF_MCAP5 = BASE + 'data_warehouse/self_mcap5.jsonl'
KEY = (os.environ.get('PTKEY') or '').strip()
HEAD = {'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'}
if KEY:
    HEAD['x-api-key'] = KEY
TZ = datetime.timezone(datetime.timedelta(hours=8))
MAX_EVENTS = 120
TIME_BUDGET_S = 100
SLEEP_S = 0.2


def get(url, timeout=12):
    req = urllib.request.Request(url, headers=HEAD)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8', 'ignore'))


def load_self_mcap5():
    """近24小时自记有效第5分真价：mint -> mcap5_usd（>=1000刀）。"""
    out = {}
    if not os.path.exists(SELF_MCAP5):
        return out
    now = time.time()
    for line in open(SELF_MCAP5, encoding='utf-8'):
        try:
            r = json.loads(line)
        except Exception:
            continue
        if r.get('gate') != 'ok' or now - float(r.get('recorded_at') or 0) > 24 * 3600:
            continue
        v = R.f(r.get('mcap5_usd'))
        if v is not None and v >= 1000.0 and r.get('mint'):
            out[r['mint']] = v
    return out


def load_state(now):
    s = {}
    if os.path.exists(STATE):
        try:
            s = json.load(open(STATE, encoding='utf-8'))
        except Exception:
            pass
    s.setdefault('since', int(now) - 900)
    s.setdefault('done', {})  # mint -> graduated_at，只留近24小时
    s['done'] = {m: t for m, t in s['done'].items() if now - float(t) < 86400}
    return s


def main():
    t0 = time.time()
    now = int(time.time())
    s = load_state(now)
    mcap5 = load_self_mcap5()
    pages = 0
    grad_events = []
    while pages < 10:
        try:
            d = get('https://pumpdata.fun/events/since.json?since=%d' % int(s['since']))
        except Exception as e:
            print('[self_grad] events 失败:', str(e)[:80], flush=True)
            break
        pages += 1
        for e in (d.get('events') or []):
            if e.get('kind') == 'graduation' and e.get('mint'):
                grad_events.append(e)
        ns = int(d.get('next_since') or 0)
        if ns <= int(s['since']):
            break
        s['since'] = ns
        if not d.get('more'):
            break
        time.sleep(0.2)

    todo = [e for e in grad_events if e['mint'] not in s['done']]
    # 按毕业时间从新到旧
    todo.sort(key=lambda e: int(e.get('ts') or 0), reverse=True)
    todo = todo[:MAX_EVENTS]
    ok = 0; err = 0; would_push = 0
    day = datetime.datetime.now(TZ).strftime('%Y-%m-%d')
    for e in todo:
        if time.time() - t0 > TIME_BUDGET_S:
            print('[self_grad] 到达单轮时间预算，剩余留下一轮', flush=True)
            break
        m = e['mint']
        buyers = bundle = None
        created = R.f(e.get('created'))
        grad_s = R.f(e.get('graduated_after_s'))
        same_sec = e.get('same_second')
        grad_ts = int(e.get('ts') or 0)
        try:
            c = get('https://pumpdata.fun/check/%s.json' % m)
            launch = c.get('launch') or {}
            ba = (launch.get('bundle_at_creation') or {})
            buyers = R.f(ba.get('buyers_first_10s'))
            bundle = R.f(ba.get('supply_share'))
            # 少数 graduation 事件缺 created / graduated_after_s / same_second，用 check.launch.created 补齐
            if created is None or grad_s is None or same_sec is None:
                cs = launch.get('created')
                if cs:
                    ct = datetime.datetime.strptime(str(cs), '%Y-%m-%dT%H:%M:%SZ').replace(
                        tzinfo=datetime.timezone.utc).timestamp()
                    if created is None:
                        created = ct
                    if grad_s is None and grad_ts:
                        grad_s = max(0, grad_ts - int(ct))
                    if same_sec is None and grad_s is not None:
                        same_sec = (grad_s <= 1)
        except Exception as ex:
            err += 1
            print('[self_grad] check 失败 %s: %s' % (m[:8], str(ex)[:60]), flush=True)
        price = mcap5.get(m)
        dec, gray, reasons = R.push_decision(price, same_sec, grad_s, bundle, buyers)
        if dec == '推送':
            would_push += 1
        rec = {
            'mint': m,
            'symbol': e.get('symbol'),
            'created': created,
            'graduated_at': grad_ts,
            'graduated_after_s': grad_s,
            'same_second': same_sec,
            'buyers_first_10s': buyers,
            'bundle_supply_share': bundle,
            'mcap5_self': price,
            'rule_dec': dec,
            'gray': gray,
            'reasons': reasons,
            'recorded_at': int(time.time()),
            'day': day,
            'mode': 'live_self_grad',
        }
        os.makedirs(os.path.dirname(OUT), exist_ok=True)
        with open(OUT, 'a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
        s['done'][m] = int(e.get('ts') or now)
        ok += 1
        time.sleep(SLEEP_S)

    json.dump(s, open(STATE, 'w', encoding='utf-8'), ensure_ascii=False)
    st = {
        'checked_at': int(time.time()),
        'checked_cn': datetime.datetime.fromtimestamp(int(time.time()), TZ).strftime('%Y-%m-%d %H:%M:%S'),
        'mode': 'live_self_grad',
        'note': '正式毕业名单：自记实时毕业事件+5字段，不再等数据商小时补表',
        'new_grad_events': len(grad_events),
        'this_run_ok': ok, 'this_run_err': err,
        'would_push_this_run': would_push,
        'mcap5_self_count': len(mcap5),
        'elapsed_s': round(time.time() - t0, 1),
    }
    json.dump(st, open(STATUS, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    print('[self_grad] 毕业事件 %d，本轮记 %d（失败%d），按规则本该推 %d，自记价库 %d 币，耗时 %.1fs'
          % (len(grad_events), ok, err, would_push, len(mcap5), st['elapsed_s']), flush=True)


if __name__ == '__main__':
    main()
