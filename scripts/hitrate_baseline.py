#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""命中率冻结基线 + 双口径对照（可证伪性基础设施）

为什么需要它：
  docs/data/v2.json 里的 channels 命中率是**滚动值**——库每天增长，分母就变。
  没有冻结基线时，「命中率从 50.2% 涨到 52.1%」既可能是模型变化，也可能只是
  新入库样本结构不同（低赔热门多了/某频道停售了）。两种原因分不开 = 结论不可证伪。

用法：
  python3 scripts/hitrate_baseline.py --freeze          # 冻结当前库为新基线（已存在需 --force）
  python3 scripts/hitrate_baseline.py                   # 当前库 vs 冻结基线，双列对照
  python3 scripts/hitrate_baseline.py --json            # 只打印 JSON 摘要

硬规则：
  1. 报告里 Δpp 只有在**指纹一致**时才可解读；指纹不一致（星级规则/模型/口径改了）
     必须先重冻，否则涨跌一律标「不可比」。
  2. 每次重冻前，先把旧基线的对照结果留档；重冻等于放弃上一段可比性。
  3. 双口径必须同列同屏：基线列 + 当前列，不允许只报当前列。
"""
import argparse
import hashlib
import json
import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
V2 = os.path.join(ROOT, 'docs', 'data', 'v2.json')
BASE = os.path.join(ROOT, 'data', 'baseline_frozen.json')  # 入库版控（data/cache 被 gitignore）
MODEL = os.path.join(ROOT, 'data', 'cache', 'lgbm_model.json')
OUT_MD = os.path.join(ROOT, '命中率·当前库vs基线.md')

NOISE_PP = 1.0  # |Δpp| 在此以内按噪声处理，不得写成「提升/下降」


def _md5(path):
    if not os.path.exists(path):
        return None
    h = hashlib.md5()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()[:12]


def load_v2():
    with open(V2, 'r', encoding='utf-8') as f:
        return json.load(f)


def fingerprint(d):
    """口径指纹：星级规则 / 频道集合 / 模型文件 / 数据源，任一变化都不可跨段比较。"""
    raw = {
        'star_rule': d.get('star_rule') or {},
        'channels': sorted((d.get('channels') or {}).keys()),
        'model_md5': _md5(MODEL),
        'src': (d.get('meta') or {}).get('src'),
    }
    s = json.dumps(raw, ensure_ascii=False, sort_keys=True)
    return hashlib.md5(s.encode('utf-8')).hexdigest()[:12]


def snapshot(d):
    meta = d.get('meta') or {}
    chs = d.get('channels') or {}
    return {
        'frozen_at': datetime.now().strftime('%Y-%m-%d %H:%M'),
        'fingerprint': fingerprint(d),
        'meta': {k: meta.get(k) for k in ('generated', 'since', 'days', 'count', 'src')},
        'channels': chs,
    }


def do_freeze(force=False):
    if os.path.exists(BASE) and not force:
        old = json.load(open(BASE, 'r', encoding='utf-8'))
        print('基线已存在：%s（指纹 %s，冻结于 %s）' % (BASE, old.get('fingerprint'), old.get('frozen_at')))
        print('重冻会放弃上一段可比性；确认要覆盖请加 --force')
        return 1
    snap = snapshot(load_v2())
    os.makedirs(os.path.dirname(BASE), exist_ok=True)
    with open(BASE, 'w', encoding='utf-8') as f:
        json.dump(snap, f, ensure_ascii=False, indent=1)
    print('已冻结基线 → %s' % BASE)
    print('  指纹 %s · 冻结于 %s · 库 %s 场（%s 起 %s 天）'
          % (snap['fingerprint'], snap['frozen_at'], snap['meta'].get('count'),
             snap['meta'].get('since'), snap['meta'].get('days')))
    for ch, v in snap['channels'].items():
        print('  %-4s %-10s n=%-5s hit=%-5s %s%%' % (ch, v.get('label', ''), v.get('n'), v.get('hit'), v.get('rate')))
    return 0


def _fmt(v):
    return '—' if v is None else str(v)


def _pp(v):
    return '—' if v is None else ('%+.1f' % v)


def compare():
    cur_d = load_v2()
    cur = snapshot(cur_d)
    if not os.path.exists(BASE):
        print('还没有冻结基线，先跑：python3 scripts/hitrate_baseline.py --freeze')
        return 2
    base = json.load(open(BASE, 'r', encoding='utf-8'))
    same_fp = base.get('fingerprint') == cur['fingerprint']

    lines = []
    A = lines.append
    A('# 命中率 · 当前库 vs 冻结基线')
    A('')
    A('| | 基线 | 当前 |')
    A('|---|---|---|')
    A('| 提交时点 | %s | %s |' % (base.get('frozen_at'), cur['frozen_at']))
    A('| 口径指纹 | `%s` | `%s` |' % (base.get('fingerprint'), cur['fingerprint']))
    A('| 库场次 | %s | %s |' % (base['meta'].get('count'), cur['meta'].get('count')))
    A('| 窗口 | %s 起 %s 天 | %s 起 %s 天 |' % (base['meta'].get('since'), base['meta'].get('days'),
                                              cur['meta'].get('since'), cur['meta'].get('days')))
    A('')
    if same_fp:
        A('✅ 指纹一致 → Δpp 可解读（噪声带 ±%.1fpp）' % NOISE_PP)
    else:
        A('⚠️ **指纹不一致 → 两列不可比**：星级规则/模型/口径已变，Δpp 一律按「不可比」处理，')
        A('需先 `--freeze --force` 重冻再接新段，不得把本表数字写成模型涨跌。')
    A('')

    A('## 频道级')
    A('')
    A('| 频道 | 基线 n | 基线命中率 | 当前 n | 当前命中率 | Δpp | 新增场次 | 判读 |')
    A('|---|---|---|---|---|---|---|---|')
    cur_ch = cur['channels']
    base_ch = base['channels']
    rows = []
    for ch in sorted(set(list(base_ch.keys()) + list(cur_ch.keys()))):
        b, c = base_ch.get(ch) or {}, cur_ch.get(ch) or {}
        bn, cn = b.get('n'), c.get('n')
        br, cr = b.get('rate'), c.get('rate')
        d = (cr - br) if (cr is not None and br is not None) else None
        add = (cn - bn) if (cn is not None and bn is not None) else None
        if not same_fp:
            verdict = '不可比（指纹变）'
        elif d is None:
            verdict = '缺数据'
        elif abs(d) <= NOISE_PP:
            verdict = '噪声内'
        elif d > 0:
            verdict = '↑ 需再验（≥2 段同向才算）'
        else:
            verdict = '↓ 需查因'
        A('| %s %s | %s | %s%% | %s | %s%% | %s | %s | %s |'
          % (ch, c.get('label') or b.get('label') or '', _fmt(bn), _fmt(br), _fmt(cn), _fmt(cr),
             _pp(d), _pp(add), verdict))
        rows.append({'ch': ch, 'base_n': bn, 'base_rate': br, 'cur_n': cn, 'cur_rate': cr,
                     'd_pp': d, 'add_n': add, 'verdict': verdict})
    A('')

    # 星级档：样本结构漂移最常出在这里，必须同列
    stars = sorted({s for ch in cur_ch for s in (cur_ch[ch].get('stars') or {}).keys()} |
                   {s for ch in base_ch for s in (base_ch[ch].get('stars') or {}).keys()}, key=lambda x: str(x))
    A('## 星级档（样本结构漂移检查：档位占比变了，频道级 Δpp 就不能算模型贡献）')
    A('')
    A('| 频道 | 星 | 基线 n | 基线 % | 当前 n | 当前 % | Δpp | 占比变化(pp) |')
    A('|---|---|---|---|---|---|---|---|')
    for ch in sorted(cur_ch.keys()):
        for s in stars:
            b = (base_ch.get(ch) or {}).get('stars', {}).get(s) or {}
            c = (cur_ch.get(ch) or {}).get('stars', {}).get(s) or {}
            if not b and not c:
                continue
            br, cr = b.get('rate'), c.get('rate')
            d = (cr - br) if (br is not None and cr is not None) else None
            bshare = (100.0 * b.get('n', 0) / base_ch[ch]['n']) if base_ch.get(ch, {}).get('n') else None
            cshare = (100.0 * c.get('n', 0) / cur_ch[ch]['n']) if cur_ch[ch].get('n') else None
            dsh = (cshare - bshare) if (bshare is not None and cshare is not None) else None
            A('| %s | ★%s | %s | %s%% | %s | %s%% | %s | %s |'
              % (ch, s, _fmt(b.get('n')), _fmt(br), _fmt(c.get('n')), _fmt(cr), _pp(d), _pp(dsh)))
    A('')
    A('## 观望组（不计命中率，但要一起看：观望变多会抬高推荐组命中率）')
    A('')
    A('| 频道 | 基线 n | 基线 % | 当前 n | 当前 % | Δpp |')
    A('|---|---|---|---|---|---|')
    for ch in sorted(cur_ch.keys()):
        b = (base_ch.get(ch) or {}).get('watch') or {}
        c = (cur_ch.get(ch) or {}).get('watch') or {}
        br, cr = b.get('rate'), c.get('rate')
        d = (cr - br) if (br is not None and cr is not None) else None
        A('| %s | %s | %s%% | %s | %s%% | %s |' % (ch, _fmt(b.get('n')), _fmt(br),
                                                   _fmt(c.get('n')), _fmt(cr), _pp(d)))
    A('')
    A('> 判读纪律：Δpp 在 ±%.1fpp 内 = 噪声；指纹不一致 = 不可比；两段同向才允许写「变化」。' % NOISE_PP)
    text = '\n'.join(lines) + '\n'
    with open(OUT_MD, 'w', encoding='utf-8') as f:
        f.write(text)
    print(text)
    print('已写入 %s' % OUT_MD)
    return 0 if same_fp else 3


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--freeze', action='store_true', help='冻结当前库为新基线')
    ap.add_argument('--force', action='store_true', help='允许覆盖已有基线（会放弃旧段可比性）')
    ap.add_argument('--json', action='store_true', help='只打印 JSON 摘要')
    a = ap.parse_args()
    if a.freeze:
        return do_freeze(a.force)
    if a.json:
        cur = snapshot(load_v2())
        base = json.load(open(BASE, 'r', encoding='utf-8')) if os.path.exists(BASE) else None
        print(json.dumps({'current': cur, 'baseline': base,
                          'same_fingerprint': bool(base) and base.get('fingerprint') == cur['fingerprint']},
                         ensure_ascii=False)[:4000])
        return 0
    return compare()


if __name__ == '__main__':
    sys.exit(main())
