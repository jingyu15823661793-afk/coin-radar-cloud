# -*- coding: utf-8 -*-
"""v6 退出纪律 · 峰值口径测算（30 个严格规则候选）
只用两个真实数：入场市值 mcap5（毕业后第5分钟）、首日峰值 peak_day1。
可执行的退出：入场即挂限价卖单，价格摸到档位就成交 -> 是否成交只取决于 peak>=档位。
没摸到档位的尾仓，24 小时按市价清 -> 真实值未知，分别按 0（最坏）和 1.0x（保本）给区间。
"""
import json, statistics

rows = [json.loads(l) for l in open('coin_peaks.jsonl', encoding='utf-8') if l.strip()]
rule = [r for r in rows if not r.get('same_second') and r.get('grad_after_s') is not None
        and r['grad_after_s'] >= 300 and (r.get('mcap5') or 0) >= 200000]
rule.sort(key=lambda r: r['created'])
R = [r['peak'] / r['mcap5'] for r in rule]
n = len(R)

def hit(th):
    return sum(1 for x in R if x >= th)

def ev(ladder, rest, data=None):
    data = R if data is None else data
    tot = 0.0
    for x in data:
        v = 0.0
        for w, m in ladder:
            if x >= m:
                v += w * m
            else:
                v += w * rest
        tot += v
    return tot / len(data)

ladders = [
    ('100% @2x', [(1.0, 2)]),
    ('50% @2x + 50% @5x', [(0.5, 2), (0.5, 5)]),
    ('50% @2x + 25% @5x + 25% @10x', [(0.5, 2), (0.25, 5), (0.25, 10)]),
    ('1/3 @1.5x + 1/3 @3x + 1/3 @10x', [(1/3, 1.5), (1/3, 3), (1/3, 10)]),
    ('50% @3x + 50% @10x', [(0.5, 3), (0.5, 10)]),
    ('30% @2x + 30% @3x + 20% @5x + 20% @10x', [(0.3, 2), (0.3, 3), (0.2, 5), (0.2, 10)]),
]

def main():
    print('样本 %d 个；峰值/入场 中位 %.2f，均值 %.2f，最小 %.2f，最大 %.1f' % (
        n, statistics.median(R), statistics.mean(R), min(R), max(R)))
    for th in (1.2, 1.5, 2, 2.5, 3, 4, 5, 7, 10, 15):
        print('  摸到 %.1fx: %d/%d = %.0f%%' % (th, hit(th), n, 100 * hit(th) / n))
    print('\n%-40s %9s %9s %9s' % ('分批挂单', '尾仓0(最坏)', '尾仓1.0x', '尾仓0.5x'))
    for name, lad in ladders:
        print('%-40s %8.2fx %8.2fx %8.2fx' % (name, ev(lad, 0), ev(lad, 1.0), ev(lad, 0.5)))
    # 去极值：去掉最高的 2 个（46x/22x）
    trimmed = sorted(R)[:-2]
    print('\n去掉最高 2 个后（n=%d）:' % len(trimmed))
    for name, lad in ladders:
        print('%-40s %8.2fx %8.2fx' % (name, ev(lad, 0, trimmed), ev(lad, 1.0, trimmed)))
    # 逐币
    out = []
    for r in rule:
        out.append({'day': r['day'], 'sym': r.get('symbol'), 'mcap5': round(r['mcap5']),
                    'peak': round(r['peak']), 'x': round(r['peak'] / r['mcap5'], 2)})
    json.dump(out, open('v6_exit_peak_study.json', 'w', encoding='utf-8'), ensure_ascii=False, indent=1)

if __name__ == '__main__':
    main()
