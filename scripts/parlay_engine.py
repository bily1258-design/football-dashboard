# -*- coding: utf-8 -*-
"""串关组票引擎 —— 视图层组票（真实引擎）, 全部后端算完, 前端只画。

口径（2026-12-06 用户定稿）:
  1) 每场按该频道自己的独立引擎取方向入票; 各串各的, 不跨频道混串
  2) 官方最低 2串1 -> 出 2串1 / 3串1 / 4串1
  3) 按 ★5 选腿, 排序 星级(同级按概率降序)
  4) N串1 = 把该日该频道全部 ★5 腿按 N 条一组动态分组, 有几组出几张, 余数腿不成票
  5) 组合覆盖概率 = 各腿概率连乘（假设独立）, 是乘积不是中奖率
  6) 奖金预估 = 各腿赔率连乘 × 2 × 65%（北单 / 胜负过关含 65% 返奖; 竞足 SP 已含返奖, 不再乘）
"""
import datetime
import json
import os
from math import comb

CHANS = (('jz', '竞足'), ('bd', '北单'), ('hg', '胜负过关'))
SIZES = (3, 4)            # 卡片串法: 3串1 / 4串1
TOP5_SIZE = 3             # Top5 固定出 1 张 5串3 复式 (C(5,3)=10 注)
MIN_P = {'bd': 0.50}   # 每腿须达本频道门槛(北单 50%; 竞足/胜负过关不设门槛, 按概率取顶层)
MIN_STAR = 0          # 不设星级门槛(星级只做排序/展示), 选腿看概率门槛
RETURN_RATE = 0.65
TICKETS_OUT = 3           # 前端每频道最多画 3 张卡, n / legs 仍给全量
MIN_LEGS_DAY = 3          # 当前销售日可投注腿少于此数 → 顺延到下一个销售日
LOCK_HOUR = 16            # 选腿冻结时刻(2026-12-07 用户定稿): 每日 16:00 数据到手后锁定当日选腿,
                          # 锁定后不再重算(同日多次导出幂等), 快照落盘供复盘
SNAP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        'docs', 'data', 'parlay_snap')

SALES_CUTOFF = 12         # 销售日分界小时(2026-12-07 定稿): 开球 < 12:00 归前一销售日,
                          # 即「今晚 20:00 场 + 明晨 03:00 场」同属一个销售日(贴合北单/竞足实际售卖)


def sales_day(dstr, tstr=None):
    """销售日 = (开球时刻 − SALES_CUTOFF 小时) 的自然日; 缺时刻按当日 23:59 处理。"""
    d = str(dstr or '')[:10]
    if not d:
        return ''
    t = str(tstr or '')[-5:]
    try:
        if len(t) == 5 and t[2] == ':':
            dt = datetime.datetime.strptime(d + ' ' + t, '%Y-%m-%d %H:%M')
        else:
            dt = datetime.datetime.strptime(d + ' 23:59', '%Y-%m-%d %H:%M')
    except ValueError:
        return d
    return (dt - datetime.timedelta(hours=SALES_CUTOFF)).strftime('%Y-%m-%d')


def lock_dt(d):
    """该销售日的锁定时刻 = 当日 LOCK_HOUR:00。"""
    try:
        return datetime.datetime.strptime(str(d or '')[:10] + ' %02d:00' % LOCK_HOUR,
                                          '%Y-%m-%d %H:%M')
    except ValueError:
        return None


def snap_path(d):
    return os.path.join(SNAP_DIR, '%s.json' % str(d or '').strip()[:10])


def load_snap(d):
    """读该销售日已落盘的选腿快照; 无则 None。"""
    p = snap_path(d)
    if not os.path.isfile(p):
        return None
    try:
        with open(p, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


def _is_locked(d):
    return (load_snap(d) or {}).get('state') == 'locked'


def save_snap(d, ch_nodes, total, pending, locked, now):
    """落盘当日快照; locked=True 后本文件即成定稿, 同日不再重算选腿。"""
    if not d or not ch_nodes:
        return None
    os.makedirs(SNAP_DIR, exist_ok=True)
    old = load_snap(d) or {}
    data = {
        'date': d, 'sales_cutoff': SALES_CUTOFF, 'lock_hour': LOCK_HOUR,
        'state': 'locked' if locked else 'draft',
        'generated_at': now.strftime('%Y-%m-%d %H:%M:%S'),
        'locked_at': (now.strftime('%Y-%m-%d %H:%M:%S') if locked
                      else old.get('locked_at')),
        'base_total': total, 'base_pending': pending, 'ch': ch_nodes,
    }
    with open(snap_path(d), 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return data


def snap_index():
    """历史销售日快照索引(供前端「历史可查」): 只列清单+摘要, 明细按需读单日快照文件。"""
    out = []
    try:
        names = sorted(os.listdir(SNAP_DIR))
    except OSError:
        return out
    for fn in names:
        if not fn.endswith('.json'):
            continue
        d = fn[:-5]
        sn = load_snap(d)
        if not sn:
            continue
        ch = sn.get('ch') or {}
        out.append({
            'date': sn.get('date') or d,
            'state': sn.get('state') or 'draft',
            'locked_at': sn.get('locked_at') or '',
            'legs': {k: (v or {}).get('legs') or 0 for k, v in ch.items()},
            'n': {k: (((v or {}).get('sizes') or {}).get('4') or {}).get('n') or 0
                  for k, v in ch.items()},
            'file': 'data/parlay_snap/%s.json' % d,
        })
    return out


def unlock_day(d):
    """撤销冻结(仅人工兜底: 数据/口径出错时重开该销售日)。"""
    p = snap_path(d)
    if os.path.isfile(p):
        os.remove(p)
        return True
    return False


def refresh_frozen(node, rows_by_id):
    """冻结节点: 选腿/星级/概率/赔率/票型一律不动, 只把结算(hit/比分/票态)回填。"""
    def fl(g):
        g = dict(g)
        r = rows_by_id.get(str(g.get('id')))
        if r is None:
            g['hit'] = None
            return g
        g['hit'] = (r.get(g.get('ch')) or {}).get('hit')
        g['sc'] = r.get('sc') or ''
        return g

    t5 = node.get('top5') or {}
    legs = [fl(g) for g in (t5.get('legs') or [])]
    if legs:
        t5['legs'] = legs
        k5 = t5.get('size') or TOP5_SIZE
        bets5 = t5.get('bets') or 0
        n_hit = sum(1 for x in legs if x['hit'] == 1)
        n_los = sum(1 for x in legs if x['hit'] == 0)
        hits5 = comb(n_hit, k5) if n_hit >= k5 else 0
        loss5 = bets5 - (comb(len(legs) - n_los, k5) if len(legs) - n_los >= k5 else 0)
        t5['win'] = hits5
        t5['loss'] = loss5
        t5['pend'] = bets5 - hits5 - loss5
        t5['hits'] = hits5 if not t5['pend'] else None
        t5['ok'] = True if hits5 == bets5 else (False if t5['pend'] == 0 else None)
        node['top5'] = t5

    for key, sz in (node.get('sizes') or {}).items():
        tks = []
        for t in (sz.get('tickets') or []):
            t = dict(t)
            tl = [fl(g) for g in (t.get('legs') or [])]
            t['legs'] = tl
            hits = [g['hit'] for g in tl]
            if any(h == 0 for h in hits):
                t['ok'], t['status'] = False, 'lost'
            elif hits and all(h == 1 for h in hits):
                t['ok'], t['status'] = True, 'won'
            else:
                t['ok'], t['status'] = None, 'pend'
            t['hit_legs'] = sum(1 for h in hits if h == 1)
            t['decided'] = bool(hits) and all(h is not None for h in hits)
            tks.append(t)
        sz['tickets'] = tks
        sz['win'] = sum(1 for t in tks if t['ok'] is True)
        sz['loss'] = sum(1 for t in tks if t['ok'] is False)
        sz['pend'] = sum(1 for t in tks if t['ok'] is None)
    return node


def _kick_dt(r):
    """行内开球时刻(datetime); 缺时刻返回 None。"""
    d = str(r.get('d') or '')[:10]
    t = str(r.get('t') or '')[-5:]
    if not d:
        return None
    try:
        if len(t) == 5 and t[2] == ':':
            return datetime.datetime.strptime(d + ' ' + t, '%Y-%m-%d %H:%M')
    except ValueError:
        return None
    return None


def _upcoming(r, now):
    """尚未开球(缺开球时刻的不剔除, 宁放勿漏)。"""
    kt = _kick_dt(r)
    return True if kt is None else kt > now



def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _sp_ok(x):
    v = _f(x)
    return v is not None and 1.01 <= v <= 99.0


def _pick_p(b, d):
    p = b.get('p')
    if isinstance(p, (list, tuple)):
        if len(p) == 3:
            i = {'主': 0, '走': 1, '客': 2}.get(d)
        else:
            i = {'主': 0, '客': 1}.get(d)
        return _f(p[i]) if i is not None else None
    return _f(p)


def _pick_sp(r, ch, b, d):
    if ch == 'jz':
        od = r.get('od') or []
        i = {'主': 0, '平': 1, '和': 1, '客': 2}.get(d)
        v = _f(od[i]) if i is not None and i < len(od) else None
        return v if _sp_ok(v) else None
    if ch == 'bd':
        od = b.get('odds') or []
        i = {'主': 0, '走': 1, '客': 2}.get(d)
        v = _f(od[i]) if i is not None and i < len(od) else None
        return v if _sp_ok(v) else None
    # 胜负过关: ahbd_cur_* 是水位, 十进制赔率 = 1 + 水位
    w = b.get('wraw') or b.get('water') or []
    i = {'主': 0, '客': 1}.get(d)
    v = _f(w[i]) if i is not None and i < len(w) else None
    if v is None:
        return None
    v = round(1.0 + v, 2)
    return v if _sp_ok(v) else None


def leg(r, ch, min_star=None):
    """一场该频道的可入票腿; 观望 / 不足星级 / 无概率 一律不返回。"""
    min_star = MIN_STAR if min_star is None else min_star
    b = r.get(ch)
    if not b:
        return None
    d = b.get('d')
    if d not in ('主', '客', '走', '平', '和'):
        return None
    if (b.get('star') or 0) < min_star:
        return None
    p = _pick_p(b, d)
    if not p or p <= 0:
        return None
    if p < MIN_P.get(ch, 0.0):      # 本频道门槛(北单 50%)
        return None
    hv = _f(b.get('h'))
    if ch == 'bd' and hv is not None and abs(hv) < 1e-9:   # 北单让0平手盘已排除
        return None
    if ch in ('bd', 'hg') and hv is not None and abs(hv) >= 1.5 - 1e-9:
        return None                                        # 深盘一律观望, 不进串
    return {
        'ch': ch, 'id': r.get('id'), 'date': r.get('d'), 't': r.get('t'),
        'lg': r.get('lg'), 'h': r.get('h'), 'a': r.get('a'),
        'no': (r.get('bn') if ch == 'bd' else r.get('jn')) or '',
        'ht': b.get('ht'), 'dir': '平' if d == '和' else d,
        'p': round(p, 3), 'star': b.get('star'),
        'sp': _pick_sp(r, ch, b, d),
        'hit': b.get('hit'), 'sc': r.get('sc') or '',
        'cover': round(100.0 * p, 1),
    }


def ticket(grp):
    cover = 1.0
    for g in grp:
        cover *= g['p']
    sps = [g['sp'] for g in grp]
    bonus = None
    if all(sps):
        m = 1.0
        for s in sps:
            m *= s
        bonus = round(m * 2 * (RETURN_RATE if grp[0]['ch'] in ('bd', 'hg') else 1.0), 2)
    hits = [g['hit'] for g in grp]
    # 任一条已判死 -> 整串必不中（不必等全部结算）; 全部命中才算中; 其余待结算
    if any(h == 0 for h in hits):
        ok, status = False, 'lost'
    elif all(h == 1 for h in hits):
        ok, status = True, 'won'
    else:
        ok, status = None, 'pend'
    return {
        'size': len(grp), 'date': grp[0]['date'], 'legs': grp,
        'cover': round(100.0 * cover, 1), 'bonus': bonus,
        'decided': all(h is not None for h in hits),
        'ok': ok, 'status': status,
        'hit_legs': sum(1 for h in hits if h == 1),
    }


def sort_legs(legs):
    return sorted(legs, key=lambda x: (-(x['star'] or 0), -(x['p'] or 0)))


def tickets_for(legs, size):
    legs = sort_legs(legs)
    out = []
    for i in range(0, len(legs) - size + 1, size):
        out.append(ticket(legs[i:i + size]))
    return out


def wilson(h, n):
    if not n:
        return None
    z = 1.96
    p = float(h) / n
    den = 1 + z * z / n
    c = (p + z * z / (2 * n)) / den
    half = z * ((p * (1 - p) / n + z * z / (4.0 * n * n)) ** 0.5) / den
    return [int(round(100 * max(0.0, c - half))), int(round(100 * min(1.0, c + half)))]


def day_legs(rows, ch):
    """当日入票腿(过本频道概率门槛); 返回 (legs0, ★5+腿数, tier)。"""
    l0 = [x for x in (leg(r, ch) for r in rows) if x]
    return l0, [x for x in l0 if (x.get('star') or 0) >= 5], None


def _all_legs(rows, ch):
    """该频道当日全部有方向的腿（复盘口径: 不限星级, 只要引擎给了方向）。"""
    out = []
    for r in rows:
        b = r.get(ch)
        if not b:
            continue
        d = b.get('d')
        if d not in ('主', '客', '走', '平', '和'):
            continue
        p = _pick_p(b, d)
        if not p:
            continue
        out.append({'hit': b.get('hit'), 'p': p})
    return out


def day_review(rows, ch, d, size):
    day = [r for r in rows if (r.get('sd') or r.get('d')) == d]   # 按销售日复盘
    legs = _all_legs(day, ch)
    dec = [x for x in legs if x['hit'] is not None]
    n, h = len(dec), sum(x['hit'] for x in dec)
    l0, l5, tier = day_legs(day, ch)
    tks = tickets_for(l0, size)
    done = sum(1 for r in day if str(r.get('sc') or '').strip())
    return {
        'date': d, 'size': size,
        'decided': n, 'hit': h,
        'rate': round(100.0 * h / n, 1) if n else None,
        'ci': wilson(h, n),
        'wait': len(day) - len(legs), 'done': done,
        't_n': len(tks), 't_win': sum(1 for t in tks if t['ok'] is True),
        't_pend': sum(1 for t in tks if t['ok'] is None),
        'tickets': [{'no': i + 1, 'size': t['size'], 'cover': t['cover'],
                     'ok': t['ok'], 'hit_legs': t['hit_legs']}
                    for i, t in enumerate(tks)],
    }


def build(rows, today=None, now=None):
    """按销售日组票: 只收「尚未开球」的腿, 当前销售日无未开赛腿则顺延到下一个有腿的销售日。"""
    now = now or datetime.datetime.now()
    cur = sales_day(now.strftime('%Y-%m-%d'), now.strftime('%H:%M'))
    today = today or cur
    by_day = {}
    for r in rows:
        by_day.setdefault(r.get('sd') or r.get('d'), []).append(r)
    dates = sorted(by_day.keys(), reverse=True)
    def _ndir(k):                            # 该销售日「尚未开赛且引擎给了方向」的场数
        return sum(1 for r in by_day.get(k, []) if _upcoming(r, now) and any(
            (r.get(c) or {}).get('d') in ('主', '客') for c in ('bd', 'hg', 'jz')))

    up_days = sorted({k for k, v in by_day.items() if k and any(_upcoming(r, now) for r in v)})
    if _ndir(today) >= MIN_LEGS_DAY or _is_locked(today):   # 已锁定的销售日不再换日
        base = today
    else:                                    # 本销售日可投注腿不足 → 顺延到下一个够腿的销售日
        nxt = [x for x in up_days if x >= cur]
        enough = [x for x in nxt if _ndir(x) >= MIN_LEGS_DAY]
        base = enough[0] if enough else (nxt[0] if nxt else (dates[0] if dates else today))
    live = base in up_days                  # False = 该日已全部开赛(仅作回填展示)

    out = {'min_star': MIN_STAR, 'sizes': list(SIZES), 'return_rate': RETURN_RATE,
           'base_date': base, 'today': today, 'ch': {},
           'sales_cutoff': SALES_CUTOFF, 'cur_day': cur,
           'now': now.strftime('%Y-%m-%d %H:%M'), 'live': live}
    day_rows = by_day.get(base, [])
    pool = [r for r in day_rows if _upcoming(r, now)] if live else day_rows
    out['base_total'] = len(day_rows)
    out['base_pending'] = len(pool)

    # ── 选腿冻结: 该销售日已有 locked 快照 → 选腿/星级/概率/赔率/票型全部照抄, 只回填结算
    snap = load_snap(base)
    frozen = bool(snap and snap.get('state') == 'locked')
    rid = {str(r.get('id')): r for r in rows}      # 结算回填用: id → 最新行
    if frozen:
        out['ch'] = snap.get('ch') or {}
        for ch, _lb in CHANS:
            if out['ch'].get(ch):
                refresh_frozen(out['ch'][ch], rid)

    for ch, label in CHANS:
        if frozen:
            continue
        legs0, legs5, tier = day_legs(pool, ch)
        gate = MIN_P.get(ch, 0.0)
        gate_n = len(legs0)
        relaxed = False
        if gate and len(legs0) < 3:      # 当日达门槛的腿不足 3 条 → 放开门槛取前几腿, 否则本频道永远空仓
            MIN_P[ch] = 0.0
            legs0, legs5, tier = day_legs(pool, ch)
            MIN_P[ch] = gate
            relaxed = True
        node = {'label': label, 'date': base, 'legs5': len(legs5), 'legs': len(legs0), 'tier': tier,
                'gate_p': round(100 * gate), 'gate_n': gate_n, 'relaxed': relaxed,
                'min_p': 0 if relaxed else round(100 * gate), 'sizes': {}, 'top5': {},
                'live': live, 'pending': len(pool)}
        # 各频道 Top5 固定出 1 张 5串3 复式 (C(5,3)=10 注)
        top5 = sort_legs(sorted(legs0, key=lambda x: -(x['p'] or 0))[:5])
        rest = legs0
        if len(top5) == 5:
            k5 = TOP5_SIZE
            bets5 = comb(5, k5)
            n_hit = sum(1 for x in top5 if x['hit'] == 1)
            n_los = sum(1 for x in top5 if x['hit'] == 0)
            hits5 = comb(n_hit, k5)                    # 全部命中的注数
            loss5 = bets5 - comb(5 - n_los, k5)        # 含至少一条未中腿 → 该注已废
            pend5 = bets5 - hits5 - loss5
            node['top5'] = {'size': k5, 'legs': top5, 'bets': bets5,
                            'hits': None if pend5 else hits5, 'win': hits5, 'loss': loss5, 'pend': pend5,
                            'ok': (True if hits5 == bets5 else (False if pend5 == 0 else None))}
            used = set(x['id'] for x in top5)
            rest = [x for x in legs0 if x['id'] not in used]     # 其余入场腿另按串法成票
        node['rest'] = len(rest)
        for size in SIZES:
            # 每频道最多出 TICKETS_OUT 张卡, 取前 TICKETS_OUT*size 条腿, 余腿不参与该串法
            grp = rest[:TICKETS_OUT * size]
            tks = tickets_for(grp, size)
            node['sizes'][str(size)] = {
                'size': size, 'n': len(tks),
                'legs': sum(t['size'] for t in tks),
                'first_cover': tks[0]['cover'] if tks else None,
                'one_shot': bool(tks) and len(tks) == 1 and len(rest) == size,
                'first_bonus': tks[0]['bonus'] if tks else None,
                'win': sum(1 for t in tks if t['ok'] is True),
                'loss': sum(1 for t in tks if t['ok'] is False),
                'pend': sum(1 for t in tks if t['ok'] is None),
                'tickets': tks[:TICKETS_OUT],
            }
        out['ch'][ch] = node

    # ── 快照落盘: 16:00 前是 draft(可重算), 到点即 lock, 之后同日导出幂等不再变腿
    locked_at = snap.get('locked_at') if frozen else None
    if not frozen:
        ldt = lock_dt(base)
        locked_now = bool(ldt and now >= ldt)
        s2 = save_snap(base, out['ch'], out.get('base_total'), out.get('base_pending'),
                       locked_now, now)
        locked_at = (s2 or {}).get('locked_at')
        frozen = locked_now
    out['frozen'] = frozen
    out['state'] = 'locked' if frozen else 'draft'
    out['lock_hour'] = LOCK_HOUR
    out['locked_at'] = locked_at
    out['snaps'] = snap_index()      # 历史销售日快照清单 → 前端「历史可查」下拉

    # ── 昨日复盘 (逐频道: 判定/命中 + 95%CI + 观望 + 完场) + 该日逐张重放
    idx = dates.index(base) if base in dates else 0
    prev = dates[idx + 1] if idx + 1 < len(dates) else None
    if prev:
        rev = {'date': prev, 'ch': {}}
        for ch, label in CHANS:
            rev['ch'][ch] = dict(label=label, **day_review(rows, ch, prev, 4))
        out['review'] = rev

    # ── 近 7 天模型重放（按当日规则重算, 非实际票面）
    win7 = dates[idx:idx + 7]
    replay = []
    for d in win7:
        node = {'date': d, 'pend': d == today, 'ch': {}}
        sn = load_snap(d)
        for ch, label in CHANS:
            sch = ((sn or {}).get('ch') or {}).get(ch)
            if sch:                          # 有快照 → 复盘按当日定稿票面结算, 不重算
                sc = refresh_frozen(json.loads(json.dumps(sch)), rid) if rid else sch
                sz = (sc.get('sizes') or {}).get('4') or {}
                node['ch'][ch] = {'n': sz.get('n') or 0, 'win': sz.get('win') or 0,
                                  'pend': sz.get('pend') or 0,
                                  'legs5': sc.get('legs5') or 0, 'legs': sc.get('legs') or 0,
                                  'frozen': True, 'locked_at': (sn or {}).get('locked_at')}
                continue
            l0, l5, tier = day_legs(by_day.get(d, []), ch)
            rest = l0
            if len(l0) >= 5:
                used = set(x['id'] for x in sort_legs(sorted(l0, key=lambda x: -(x['p'] or 0))[:5]))
                rest = [x for x in l0 if x['id'] not in used] or l0
            tks = tickets_for(rest, 4)
            node['ch'][ch] = {'n': len(tks), 'win': sum(1 for t in tks if t['ok'] is True),
                              'pend': sum(1 for t in tks if t['ok'] is None),
                              'legs5': len(l5), 'legs': len(l0)}
        replay.append(node)
    out['replay'] = replay
    return out
