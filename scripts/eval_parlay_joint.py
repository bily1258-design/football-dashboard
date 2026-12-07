# -*- coding: utf-8 -*-
"""串关选腿「星级 + 概率」联合条件离线回放 (2026-12-07)

目的: 测几种联合选腿条件, 看哪种票面最好, 且验证集不反向。
  基线 S0 = 现行: (-star, -p) 排序, 每 3 腿成一张
  对照 S1 = 只按 p 排序
  加权   = score = w*star_norm + (1-w)*p_norm (w = .3/.5/.7)
  双门槛 = star>=k 且 p>=q, 再按 -p 排序 (k = 4/5, q = 频道门槛/.65/.70/.75)

口径:
  - 腿池 = 生产 parlay_engine.leg() 全量(含 watch/深盘/概率门槛过滤), 保证与线上同源
  - 分组 = 按销售日(sd) × 频道, 各串各的; N串1 = 排序后每 N 条一组, 余数腿不成票
  - 票中 = 组内全部腿 hit==1; 只看已结算腿, 有未结算腿的票丢弃(不猜)
  - 归一化 p_norm 的频道上界只从训练段取, 避免验证集泄漏
  - 时间切分: 销售日升序, 前 60% 为训练段, 后 40% 为验证段
输出: data/cache/parlay_joint_eval.json + 屏幕紧凑表
"""
import json
import os
import sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import parlay_engine as PE  # noqa: E402

V2 = os.path.join(ROOT, 'docs', 'data', 'v2.json')
OUT = os.path.join(ROOT, 'data', 'cache', 'parlay_joint_eval.json')
CHANS = ('jz', 'bd', 'hg', 'hk')
SIZE = 3


def load_legs():
    """按销售日 × 频道装载生产口径的腿池。"""
    V = json.load(open(V2, encoding='utf-8'))
    rows = V['matches']
    days = defaultdict(lambda: defaultdict(list))
    for r in rows:
        sd = r.get('sd') or r.get('d') or ''
        if not sd:
            continue
        for ch in CHANS:
            L = PE.leg(r, ch)
            if L:
                days[sd][ch].append(L)
    return days


def score_legs(legs, how, w, pmax):
    """返回排序后的腿列表。how: 'star_p' | 'p' | 'w'"""
    if how == 'p':
        return sorted(legs, key=lambda x: -(x['p'] or 0))
    if how == 'star_p':
        return sorted(legs, key=lambda x: (-(x['star'] or 0), -(x['p'] or 0)))
    out = []
    for x in legs:
        ch = x['ch']
        lo = PE.MIN_P.get(ch, 0.5)
        hi = pmax.get(ch, 0.9)
        pn = 0.0 if hi <= lo else max(0.0, min(1.0, ((x['p'] or 0) - lo) / (hi - lo)))
        sn = max(0.0, min(1.0, ((x['star'] or 0) - 1) / 4.0))
        out.append((w * sn + (1 - w) * pn, x))
    return [x for _, x in sorted(out, key=lambda t: -t[0])]


def run(days, strat, dayset=None):
    """回放一个策略, 返回票级/腿级统计。dayset=None 表示全样本。"""
    tickets, legs_used, legs_hit, cover_sum, ret_sum, stake = [], 0, 0, 0.0, 0.0, 0
    for sd in sorted(days):
        if dayset is not None and sd not in dayset:
            continue
        for ch, pool in days[sd].items():
            legs = strat(ch, pool)
            for i in range(0, len(legs) - SIZE + 1, SIZE):
                grp = legs[i:i + SIZE]
                hits = [g.get('hit') for g in grp]
                if any(h is None for h in hits):     # 有未结算腿 -> 该票丢弃
                    continue
                ok = all(h == 1 for h in hits)
                cov = 1.0
                for g in grp:
                    cov *= g['p']
                cover_sum += cov
                tickets.append(1 if ok else 0)
                for g in grp:
                    legs_used += 1
                    legs_hit += 1 if g.get('hit') == 1 else 0
                sps = [g.get('sp') for g in grp]
                if all(sps) and all(s > 0 for s in sps):
                    m = 1.0
                    for s in sps:
                        m *= s
                    rr = PE.RETURN_RATE if ch in ('bd', 'hg') else 1.0
                    stake += 2
                    ret_sum += (m * 2 * rr) if ok else 0.0
    n = len(tickets)
    wins = sum(tickets)
    return {
        'tickets': n, 'wins': wins,
        'win_rate': round(100.0 * wins / n, 1) if n else None,
        'legs': legs_used,
        'leg_rate': round(100.0 * legs_hit / legs_used, 1) if legs_used else None,
        'exp_win_rate': round(100.0 * cover_sum / n, 1) if n else None,
        'roi': round(100.0 * (ret_sum - stake) / stake, 1) if stake else None,
        'stake': stake,
        'wilson': PE.wilson(wins, n) if n else None,
    }


def main():
    days = load_legs()
    alld = sorted(days)
    cut = alld[int(len(alld) * 0.6) - 1]
    train = [d for d in alld if d <= cut]
    test = [d for d in alld if d > cut]

    # p 归一化上界: 只用训练段
    pmax = {}
    for ch in CHANS:
        vals = [x['p'] for d in train for x in days[d].get(ch, [])]
        pmax[ch] = max(vals) if vals else 0.9

    defs = [('S0 现行 (-star,-p)', lambda ch, pool: score_legs(pool, 'star_p', 0, pmax)),
            ('S1 只按 p', lambda ch, pool: score_legs(pool, 'p', 0, pmax)),
            ('W3 星.3/概.7', lambda ch, pool: score_legs(pool, 'w', 0.3, pmax)),
            ('W5 星.5/概.5', lambda ch, pool: score_legs(pool, 'w', 0.5, pmax)),
            ('W7 星.7/概.3', lambda ch, pool: score_legs(pool, 'w', 0.7, pmax))]
    for k in (4, 5):
        for q in (0.0, 0.65, 0.70, 0.75):
            def mk(k=k, q=q):
                def f(ch, pool):
                    sel = [x for x in pool if (x['star'] or 0) >= k and (x['p'] or 0) >= max(q, PE.MIN_P.get(ch, 0))]
                    return sorted(sel, key=lambda x: -(x['p'] or 0))
                return f
            defs.append((f'D ★>={k} p>={q:.2f}' if q else f'D ★>={k} p>=门槛', mk()))
    for k in (4,):
        for w in (0.3, 0.5):
            def mk(k=k, w=w):
                def f(ch, pool):
                    sel = [x for x in pool if (x['star'] or 0) >= k]
                    return score_legs(sel, 'w', w, pmax)
                return f
            defs.append((f'D+W ★>={k} w={w}', mk()))

    out = {'generated_at': __import__('datetime').datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
           'days': {'all': [alld[0], alld[-1]], 'train': [train[0], train[-1]], 'test': [test[0], test[-1]]},
           'size': SIZE, 'pmax': {k: round(v, 3) for k, v in pmax.items()}, 'rows': []}
    print('训练段 %s ~ %s | 验证段 %s ~ %s | 销售日 %d 个' % (train[0], train[-1], test[0], test[-1], len(alld)))
    hdr = '%-22s %-22s %-22s' % ('策略', '训练段(票/中/命中%%)', '验证段(票/中/命中%%/ROI)')
    print(hdr)
    tr_set, te_set = set(train), set(test)
    for name, f in defs:
        a = run(days, f)
        b = run(days, f, dayset=tr_set)
        c = run(days, f, dayset=te_set)
        row = {'name': name, 'all': a, 'train': b, 'test': c}
        out['rows'].append(row)
        print('%-22s %-22s %-22s' % (
            name,
            '%d/%d/%s%%' % (b['tickets'], b['wins'], b['win_rate'] if b['win_rate'] is not None else '-'),
            '%d/%d/%s%%/ROI%s%%' % (c['tickets'], c['wins'], c['win_rate'] if c['win_rate'] is not None else '-',
                                    c['roi'] if c['roi'] is not None else '-')))
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(out, open(OUT, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    print('\n落盘 %s' % OUT)


if __name__ == '__main__':
    main()
