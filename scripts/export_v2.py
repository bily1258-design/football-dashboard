#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""导出看板 v2 前端数据 (docs/data/v2.json)

设计原则 (2026-12-07 定):
  后端算、前端只展示。泊松概率、星级阈值、净值(历史命中率)、来源(样本数)
  全部在这里算完写进 JSON; 前端不做任何概率与阈值计算。

频道:
  bd  = 北单让球胜平负 (ahbd_open_*, 三向 主/走/客)
  hg  = 胜负过关       (ahbd_cur_*, 2way 半球盘, 无走盘)
  jz  = 竞足让球       (亚盘盘口整数化 -> 泊松让球三向; 无盘口退回 prediction_cn)
  tg  = 总进球         (total_goals_top3, 按三档覆盖概率评星)

星级口径 (已验证单调, 北单 3824 场 / 胜负过关 3927 场):
  star = 概率档( <.55→1, <.60→2, <.65→3, <.70→4, ≥.70→5 )
         + LGBM 三向同向 +1 / 反向 -1
         - 深盘(|让球|≥1.5)且买上盘 -1
         clamp 0..5
  实测: 北单 ★0 43.3% → ★5 73.5% (≥★4 71.4%); 胜负过关 ★0 50.5% → ★5 78.7% (≥★4 76.7%)

用法: PYTHONPATH=scripts python3 scripts/export_v2.py [--days 40]
只读 results.json, 不写任何生产字段。
"""
import json, os, re, sys, argparse, datetime, glob, logging, math, sqlite3
from parlay_engine import sales_day, SALES_CUTOFF   # 销售日口径(开球-SALES_CUTOFF小时)
from collections import defaultdict

BASE_DIR = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))


def load_hkjc_odds():
    """HKJC 主客和三向赔率索引: fid → (主胜, 平, 客胜)。取自 data/matches_hkjc_*.json。"""
    out = {}
    for p in sorted(glob.glob(os.path.join(BASE_DIR, 'data', 'matches_hkjc_*.json'))):
        try:
            with open(p, encoding='utf-8') as f:
                d = json.load(f)
        except Exception:
            continue
        rows = d if isinstance(d, list) else (d.get('matches') or [])
        for x in rows:
            fid = x.get('fid')
            w, dr, l = x.get('odds_hkjc_win'), x.get('odds_hkjc_draw'), x.get('odds_hkjc_loss')
            try:
                if fid and w and dr and l:
                    out[str(fid)] = (float(w), float(dr), float(l))
            except (TypeError, ValueError):
                continue
    return out


HKJC_ODDS = {}    # 由 main() 装载
sys.path.insert(0, os.path.join(BASE_DIR, 'scripts'))
logging.disable(logging.INFO)

from ai_analysis import compute_ah_probs, build_team_strength_model  # noqa: E402
from engine_alt import alt_call, merge_star, MG_JZ, build_lambdas as alt_lambdas, cover3 as alt_cover3  # noqa: E402

RESULTS = os.path.join(BASE_DIR, 'docs', 'data', 'results.json')
DB = os.path.join(BASE_DIR, 'data', 'football.db')
OUT = os.path.join(BASE_DIR, 'docs', 'data', 'v2.json')

# 因子净值(历史命中率), 由 2026-12-07 全量回验得出, 前端只展示不重算
FACTOR_NET = {
    'lgbm_on':  {'rate': 66.3, 'n': 2085, 'label': 'LGBM 三向同向'},
    'lgbm_off': {'rate': 62.3, 'n': 1504, 'label': 'LGBM 三向反向'},
    'depth_fav': {'rate': 43.3, 'n': 120, 'label': '深盘(≥1.5)买上盘'},
    'p_base':   {'rate': None, 'n': None, 'label': '后端模型概率'},
    # 竞足方向频道专用: LGBM 头部差值(gap)分档净值, 40 天 2878 场实测
    'gap_lt05':  {'rate': 39.7, 'n': 1032, 'label': '头部差 <0.05'},
    'gap_lt10':  {'rate': 53.0, 'n': 683, 'label': '头部差 0.05~0.10'},
    'gap_lt15':  {'rate': 56.3, 'n': 421, 'label': '头部差 0.10~0.15'},
    'gap_lt20':  {'rate': 66.9, 'n': 353, 'label': '头部差 0.15~0.20'},
    'gap_ge20':  {'rate': 80.2, 'n': 389, 'label': '头部差 ≥0.20'},
}
# 北单五档 (2026-12-07 体检三轮): 原通用 STAR_THR(0.55/0.60/0.65/0.70) 是按"通用概率"拍的,
# 没按 bd 自身分布标定, 导致 ★4 59.0% < ★3 68.2% 倒挂(n=78/132)。
# 改按 bd 概率 p 的 isotonic 曲线切档(近40天 1559 注), 档内期望命中率单调, 由构造保证:
#   <.455 → 42.9% | ≥.455 → 55.6% | ≥.522 → 57.6% | ≥.617 → 59.4% | ≥.723 → 66.7%
BD_TH = ((0.760, 5), (0.700, 4), (0.665, 3), (0.620, 2))
STAR_THR = [(0.55, 1), (0.60, 2), (0.65, 3), (0.70, 4)]

# ── 弱联赛降星 (2026-12-07 体检)
# 依据: 用干净的 model_*(不含 form_gd, 无前视) 逐联赛算三向 Brier, 全样本 10223 场, n>=80:
#   葡甲 0.6713(111) / 韓K聯 0.6571(90) / 意乙 0.6545(141) / 墨西乙 0.6475(88) / 英冠 0.6425(211)
#   参考锚: 市场去水 ~0.580, 强联赛 希臘超 0.4761 / 歐國聯 0.4802 / 歐冠杯 0.4827
# 阈值取 0.65 (最保守档): 只在模型明显失灵的联赛降 1 星, 不砍出票、不改方向。
# 注意: 账本按联赛拆 n<=20, ROI 全档为负(强联赛同样为负), 账本侧无法验证本规则 —
#       这里只采信模型质量依据, 故取最小干预(降星而非剔除)且保留开关便于回滚。
LOW_BRIER_DEMOTE = True
LOW_BRIER_LEAGUES = ('葡甲', '韓K聯', '韩K联', '意乙')

# alt(市价第二意见) 是否参与星级加减。见 417 行注释: 干净口径无 alpha, 关闭。
ALT_ADJ_ON = False


def bump_html():
    """按内容哈希刷新 v2.html 里 css/js 的缓存号(与 ai_analysis 的 ?v= 约定一致)"""
    html = os.path.join(BASE_DIR, 'docs', 'v2.html')
    if not os.path.exists(html):
        return
    import hashlib
    def h8(name):
        with open(os.path.join(BASE_DIR, 'docs', name), 'rb') as f:
            return hashlib.md5(f.read()).hexdigest()[:8]
    css, js = h8('v2.css'), h8('v2.js')
    with open(html) as f:
        txt = f.read()
    txt = re.sub(r'v2\.css\?v=[^"\']*', 'v2.css?v=' + css, txt)
    txt = re.sub(r'v2\.js\?v=[^"\']*', 'v2.js?v=' + js, txt)
    with open(html, 'w') as f:
        f.write(txt)


def poisson_dist(lam, kmax=7):
    """总进球八档分布 0..6 + 7+ —— 后端泊松, λ 直接取 DB 里模型自己的
    home_lambda + away_lambda (两个独立泊松之和仍是泊松), 前端只画不算。"""
    try:
        lam = float(lam)
    except (TypeError, ValueError):
        return None
    if lam <= 0:
        return None
    ps = [math.exp(-lam) * lam ** k / math.factorial(k) for k in range(kmax)]
    ps.append(max(0.0, 1.0 - sum(ps)))
    tot = sum(ps) or 1.0
    return [round(p / tot, 4) for p in ps]


def load_lambdas(db_path):
    """match_id -> (home_lambda, away_lambda), 只读"""
    if not os.path.exists(db_path):
        return {}
    try:
        con = sqlite3.connect(db_path)
        cur = con.execute('SELECT match_id, home_lambda, away_lambda FROM poisson_predictions')
        out = {}
        for mid, lh, la in cur:
            if lh and la:
                out[str(mid)] = (float(lh), float(la))
        con.close()
        return out
    except Exception as e:
        print(f'  λ 读取失败: {e}')
        return {}


def rank_int(x):
    try:
        v = int(str(x).strip())
        return v if 1 <= v <= 40 else None
    except (TypeError, ValueError):
        return None


def load_ranks(db_path):
    """match_id -> (主队排名, 客队排名) —— results.json 里只有 46% 场次带排名,
    缺口从 DB 泊松模型表补齐, 仍是只读"""
    if not os.path.exists(db_path):
        return {}
    try:
        con = sqlite3.connect(db_path)
        cur = con.execute('SELECT match_id, home_ranking, away_ranking FROM poisson_predictions')
        out = {}
        for mid, hr, ar in cur:
            h, a = rank_int(hr), rank_int(ar)
            if h and a:
                out[str(mid)] = (h, a)
        con.close()
        print(f'  排名补齐池: {len(out)} 场')
        return out
    except Exception as e:
        print(f'  排名读取失败: {e}')
        return {}


def _sp_ok(x):
    """SP 合理性守门: 只有 1.01~99 的十进赔率才允许进前端, 其余一律丢弃。"""
    return isinstance(x, (int, float)) and 1.01 <= float(x) <= 99.0


def _sp3(a, b, c):
    return [a, b, c] if all(_sp_ok(x) for x in (a, b, c)) else None


def _sp2(a, b):
    return [a, b] if all(_sp_ok(x) for x in (a, b)) else None


def score_of(s):
    m = re.match(r'\s*(\d+)\s*[-:]\s*(\d+)', str(s or ''))
    return (int(m.group(1)), int(m.group(2))) if m else None


# ── 概率温度校准 (体检项3/5): 各频道「推荐方向概率」与实测命中系统性偏差, 用校准后口径统一展示与评星
#   近40天拟合温度 T (最小化推荐方向 logloss):  hg 1.50 (原低估 +1~+11pt) / jz 0.75 (原高估 -3~-8pt)
#   hk 1.75 (原低估 +2~+25pt) / tg 1.25。  bd 分桶偏差仅 +9pt 且 ★4+ 已 76.4%, 不校准。
CAL_T = {'hg': 1.50, 'jz': 0.75, 'hk': 1.75, 'tg': 1.25}


def cal2(p, ch):
    """二向温度校准: p -> p^T / (p^T + (1-p)^T), T 来自 CAL_T; 无校准频道原样返回"""
    t = CAL_T.get(ch)
    if p is None or not t:
        return p
    p = min(max(float(p), 1e-6), 1 - 1e-6)
    q, r = p ** t, (1 - p) ** t
    return q / (q + r)


def cal3(ps, ch):
    """三向温度校准(归一保和): 各分量 p^T / Σp^T; 无校准频道原样返回"""
    t = CAL_T.get(ch)
    if not t:
        return list(ps)
    q = [max(float(x), 1e-6) ** t for x in ps]
    s = sum(q)
    return [x / s for x in q]


# HKJC 五档阈值已换算到校准后(T=1.75)口径, 分位与旧口径一致
HK_TH = ((0.845, 5), (0.775, 4), (0.719, 3), (0.633, 2))


def hk_star_of(p):
    """HKJC 主客和五档。阈值按 HKJC 自身概率分布标定(近40天 2283 场实测单调):
    <0.4861 → ★1(38.8%) / → ★2(50.4%) / → ★3(61.4%) / → ★4(74.8%) / ≥0.7953 → ★5(90.6%)"""
    for lo, s in HK_TH:
        if p >= lo:
            return s
    return 1


# 总进球五档: 按「前三档覆盖概率(cov)」标定, 不用 top1 单档(单档全库仅 24.2%, 分档无区分度)。
# 项7 重标定(修 ★5<★4 倒挂), 阈值已换算到校准后(T=1.25)口径, 近 2954 场实测严格单调:
#   ★1 60.0% / ≥0.642 → ★2 63.2% / ≥0.672 → ★3 70.6% / ≥0.718 → ★4 73.8% / ≥0.750 → ★5 76.3%
TG_TH = ((0.790, 5), (0.755, 4), (0.718, 3), (0.672, 2))


def tg_star_of(cov):
    for lo, s in TG_TH:
        if cov >= lo:
            return s
    return 1


# 竞足/北单 星级 = 「选中方向自身的概率」分档\uff082026-12-14 重标定\uff09
#   ≥0.70 → 5★ · 0.60\u20130.70 → 4★ · 0.53\u20130.60 → 3★ · 0.47\u20130.53 → 2★ · <0.47 → 1★
# 与 audit4 校准桶\uff08≥0.70/0.60-0.70/0.53-0.60/0.47-0.53/<0.47\uff09完全对齐
PROB_STAR_TH = ((0.70, 5), (0.60, 4), (0.53, 3), (0.47, 2))

def prob_to_star(p):
    """按选中方向概率直接定星级\uff0c单谰递增。p 为 0~1 之间的\u6d6e\u70b9\u6570\u3002"""
    if p is None:
        return 1
    for lo, s in PROB_STAR_TH:
        if p >= lo:
            return s
    return 1

# 旧竞足让球胜球胜干\uff08保留供回滚/对照\uff09
#   <.50 -> 35.8% | .50 -> 39.4% | .60 -> 51.5% | .70 -> 62.1% | >=.80 -> 74.3%
HCP_TH = ((0.726, 5), (0.679, 4), (0.648, 3), (0.613, 2))

def hcp_star_of(p):
    for lo, s in HCP_TH:
        if p >= lo:
            return s
    return 1



# 胜负过关五档: 阈值已换算到校准后(T=1.50)口径 (等价于旧 0.55/0.60/0.65/0.70)
HG_STAR_THR = ((0.613, 1), (0.680, 2), (0.720, 3), (0.760, 4))


def hg_star(p):
    for thr, st in HG_STAR_THR:
        if p < thr:
            return st
    return 5


def base_star(p):
    for thr, st in BD_TH:
        if p >= thr:
            return st
    return 1


def norm_dir(cn):
    """把模型方向文本归一成 主/平/客"""
    s = str(cn or '').strip()
    if s == '让胜':          # 让球盘方向(竞足频道) 归一
        return '主'
    if s == '让负':
        return '客'
    if s == '让平':
        return '平'
    if s.startswith('主') or '主胜' in s:
        return '主'
    if s.startswith('客') or '客胜' in s:
        return '客'
    if s.startswith('平') or s.startswith('和') or '平局' in s:
        return '平'
    return ''


def hcap_text(h):
    """让球文字: 正数=主队受让, 负数=主队让球"""
    if h is None:
        return ''
    a = abs(h)
    unit = {0.0: '平手', 0.25: '平/半', 0.5: '半球', 0.75: '半/一', 1.0: '一球',
            1.25: '一/球半', 1.5: '球半', 1.75: '球半/两', 2.0: '两球', 2.25: '两/两半',
            2.5: '两球半', 2.75: '两半/三', 3.0: '三球'}.get(round(a * 4) / 4)
    if unit is None:
        return f'{h:+.2f}'
    if a == 0:
        return '平手'
    return ('受让' if h > 0 else '让') + unit


def main():
    global HKJC_ODDS
    HKJC_ODDS = load_hkjc_odds()
    ap = argparse.ArgumentParser()
    ap.add_argument('--days', type=int, default=40)
    args = ap.parse_args()

    with open(RESULTS) as f:
        data = json.load(f)
    matches = data['matches']

    today = datetime.date.today()
    since = (today - datetime.timedelta(days=args.days)).isoformat()
    win = [m for m in matches if str(m.get('date'))[:10] >= since]
    print(f'窗口 {since} ~ {today} : {len(win)} 场')

    need_bd = [m for m in win if m.get('ahbd_open_handicap') is not None]
    print(f'  北单(ahbd_open): {len(need_bd)}   胜负过关(ahbd_cur): '
          f'{sum(1 for m in win if m.get("ahbd_cur_handicap") is not None)}')

    tm = build_team_strength_model(DB)
    print(f'  球队实力模型: {len(tm.get('strengths') or {})} 队')

    # 八档总进球分布用的 λ: 直接复用 DB 里模型自己的 λ, 不在导出脚本里另立标准
    lam_map = load_lambdas(DB)
    print(f'  λ 覆盖: {len(lam_map)} 场')
    rank_map = load_ranks(DB)

    # 北单三向概率: 用生产同一函数 compute_ah_probs, 换用 ahbd_open 盘口
    bd_probs = {}
    for m in need_bd:
        h = float(m['ahbd_open_handicap'])
        r = compute_ah_probs(
            tm, m.get('home_team', ''), m.get('away_team', ''),
            home_form_pts=m.get('home_form_pts') or 0, away_form_pts=m.get('away_form_pts') or 0,
            home_rank=m.get('home_rank') or 0, away_rank=m.get('away_rank') or 0,
            handicap_value=h, h2h_stats=(m.get('stats') or {}).get('h2h'))
        if r:
            bd_probs[m['fid']] = (h, float(r[0]), float(r[1]), float(r[2]))
    print(f'  北单三向概率: {len(bd_probs)}/{len(need_bd)}')

    # ── 北单星级自适应切点 (2026-12-13 拍板: 方案 3 分位自适应)
    #   北单是三向让球盘, 平局分走概率 → max(p) 分布天生比两向 hg 窄 14pp
    #   (中位 0.512 vs 0.653)。固定绝对切点 BD_TH(★2=0.620) 落在 86 分位,
    #   120 天实测 ★1 占 93.7%、★4+ 只有 61 场(0.7 场/天), ★2>★3 还倒挂。
    #   改为按窗口内北单自身 p 分布取分位: ★5 前10% / ★4 前25% / ★3 前45% / ★2 前65%。
    #   120 天 3,662 场回测: 39.1/45.2/51.4/57.9/63.4 五档严格单调,
    #   ★4+ 731 场 59.8%(8.9 场/天), ★4+ vs ★1–3 差 +16.5pp(现状 +17.6pp)。
    #   池只收非深盘(深盘一律观望不评级), 只用模型概率不用赛果 → 无前视。
    BD_Q = (0.90, 0.75, 0.55, 0.35)
    BD_Q_FALLBACK = (0.601, 0.533, 0.478, 0.436)
    _bd_pool = sorted(max([_r[1], _r[2], _r[3]]) for _r in bd_probs.values()
                      if abs(_r[0]) < 1.5)
    if len(_bd_pool) >= 200:
        _bn = len(_bd_pool)
        BD_CUTS = tuple(_bd_pool[min(_bn - 1, int(_q * _bn))] for _q in BD_Q)
    else:
        BD_CUTS = BD_Q_FALLBACK
    BD_TH_DYN = tuple(zip(BD_CUTS, (5, 4, 3, 2)))
    print('  北单自适应切点: ★5≥%.3f ★4≥%.3f ★3≥%.3f ★2≥%.3f (池 %d 场)'
          % (BD_CUTS[0], BD_CUTS[1], BD_CUTS[2], BD_CUTS[3], len(_bd_pool)))

    def bd_star(p):
        for _c, _s in zip(BD_CUTS, (5, 4, 3, 2)):
            if p >= _c:
                return _s
        return 1

    stat = {k: {'n': 0, 'hit': 0, 'stars': defaultdict(lambda: [0, 0])}
            for k in ('bd', 'hg', 'jz', 'tg', 'hk')}
    rows = []

    for m in win:
        sc = score_of(m.get('score'))
        row = {
            'id': m.get('fid'),
            'd': str(m.get('date'))[:10],
            't': str(m.get('match_time') or '')[-5:],
            'sd': sales_day(m.get('date'), m.get('match_time')),   # 销售日(cutoff 12:00)
            'lg': m.get('league') or '',
            'h': m.get('home_team') or '',
            'a': m.get('away_team') or '',
            'sc': m.get('score') or '',
            'bn': m.get('beidan_no') or '',
            'jn': m.get('jingcai_no') or '',
            'pred': m.get('prediction_cn') or '',
            'pp': round(float(m.get('prediction_prob') or 0), 3),
            # 2026-12-08 瘦身: 去掉前端从未使用的 lg3 / alt / sim 三个字段
            'od': [m.get('odds_win'), m.get('odds_draw'), m.get('odds_loss')],
            'warn': m.get('warning') or '',
        }

        # ── 卡片用的匹配级事实 (全部后端算好, 前端只画)
        hr, ar = rank_int(m.get('home_rank')), rank_int(m.get('away_rank'))
        if not (hr and ar):
            dr = rank_map.get(str(m.get('fid') or m.get('id') or ''))
            if dr:
                hr, ar = hr or dr[0], ar or dr[1]
        if hr:
            row['hr'] = hr
        if ar:
            row['ar'] = ar
        if m.get('source'):
            row['src'] = m['source']
        iw = m.get('importance_weight')
        if iw is not None:
            row['imp'] = round(float(iw), 2)
        aht = (m.get('ah_handicap_text') or m.get('ahbd_open_handicap_text')
               or m.get('ahbd_cur_handicap_text') or '')
        if aht:
            ahw = m.get('ah_home')
            ok = isinstance(ahw, (int, float)) and 0 < float(ahw) < 5
            row['ah'] = {'t': str(aht), 'w': round(float(ahw), 2) if ok else None}
        lam = lam_map.get(str(m.get('fid')))
        if lam:
            dist = poisson_dist(lam[0] + lam[1])
            if dist:
                row['lam'] = round(lam[0] + lam[1], 2)
                row['dist'] = dist

        # ── 市价第二意见 (engine_alt: 欧赔去水→λ→泊松→阈值判向)
        #    只给「不让球」方向当第二意见; 带盘口频道影子输 3.7pt, 不参与
        alt = alt_call(m, MG_JZ)
        # 不再写进 row: 前端从不读 alt(仅内部调星用), 省 179KB

        # ── 北单让球胜平负 (三向)
        if m.get('fid') in bd_probs:
            h, ph, pp, pa = bd_probs[m['fid']]
            cand = [('主', ph), ('走', pp), ('客', pa)]
            D, p = max(cand, key=lambda x: x[1])
            up = '主' if h < 0 else ('客' if h > 0 else None)
            md = norm_dir(m.get('prediction_cn'))
            lg = 0
            if md in ('主', '客'):
                lg = 1 if md == D else -1
            dp = -1 if (abs(h) >= 1.5 and D == up) else 0
            deep = abs(h) >= 1.5
            p_sel = p                    # 选中方向自身的概率，落盘给前端（新分档用）
            star = prob_to_star(p_sel)  # 2026-12-14: 新分档 ≥0.70/0.60-0.70/0.53-0.60/0.47-0.53/<0.47
            star = max(0, min(5, star + min(0, lg) + dp))
            # 市价第二意见: 同向 +1 星 / 分歧 -1 星 (不提示、不加权)
            # 2026-12-07 体检: 关闭。alt 的历史 alpha 是 form_gd 前视泄漏造的假象 —
            #   含污染口径 ROI +9.3%±2.1(n=6922) vs 按比赛日重算干净口径 −3.3%±2.1(n=6726)
            #   干净口径下 star5 −1.9%、star3 −5.1%, 无 alpha。留着只会把星级推向噪音。
            alt_adj = 0
            if alt and ALT_ADJ_ON:
                star, alt_adj = merge_star(star, alt.get('d'), D, lo=0)
            if deep:
                star = 0          # 深盘一律观望: 命中 49.0%(n=157), 不进串
            hit = None
            if sc:
                adj = (sc[0] - sc[1]) + h
                actual = '主' if adj > 0 else ('走' if adj == 0 else '客')
                hit = 1 if actual == D else 0
                stat['bd']['stars'][star][0] += 1
                stat['bd']['stars'][star][1] += hit
                stat['bd']['n'] += 1
                stat['bd']['hit'] += hit
            row['bd'] = {
                'h': h, 'ht': m.get('ahbd_open_handicap_text') or hcap_text(h),
                'p': [round(ph, 3), round(pp, 3), round(pa, 3)], 'd': D,
                'p_': round(p_sel, 3),          # 选中方向自身的概率（新分档用）
                'star': star, 'lg': lg, 'dp': dp, 'alt_adj': alt_adj, 'hit': hit,
                'odds': _sp3(m.get('ahbd_open_home'), m.get('ahbd_open_push'), m.get('ahbd_open_away')),
                'up': up,
            }

        # ── 胜负过关 (2way 半球盘)
        if m.get('ahbd_cur_handicap') is not None and m.get('ahbd_home_covers_prob') is not None:
            h = float(m['ahbd_cur_handicap'])
            ph = float(m['ahbd_home_covers_prob']); pa = float(m['ahbd_away_covers_prob'])
            D, p = ('主', ph) if ph >= pa else ('客', pa)
            p = cal2(p, 'hg')          # 项5: hg 概率系统性低估 ~8pt, 温度校准后与实测同口径
            up = '主' if h < 0 else ('客' if h > 0 else None)
            md = norm_dir(m.get('prediction_cn'))
            lg = 0
            if md in ('主', '客'):
                lg = 1 if md == D else -1
            dp = -1 if (abs(h) >= 1.5 and D == up) else 0
            deep = abs(h) >= 1.5
            star = max(0, min(5, hg_star(p) + min(0, lg) + dp))   # 只降不升, 与北单 L425 同口径
            # 带盘口频道不接市价方向: 影子 59.5% vs 后端 63.2%(输 3.7pt), up 口径下分离度大降
            alt_adj = 0
            if deep:
                star = 0          # 深盘一律观望: 命中 63.1%(<1.0 盘 67.4%), 不进串
            hit = None
            if sc:
                adj = (sc[0] - sc[1]) + h
                actual = '主' if adj > 0 else ('客' if adj < 0 else '走')
                if actual != '走':
                    hit = 1 if actual == D else 0
                    stat['hg']['stars'][star][0] += 1
                    stat['hg']['stars'][star][1] += hit
                    stat['hg']['n'] += 1
                    stat['hg']['hit'] += hit
            row['hg'] = {
                'h': h, 'ht': m.get('ahbd_cur_handicap_text') or hcap_text(h),
                'p': [round(ph, 3), round(pa, 3)], 'd': D,
                'star': star, 'lg': lg, 'dp': dp, 'alt_adj': alt_adj, 'hit': hit,
                'water': _sp2(m.get('ahbd_cur_home'), m.get('ahbd_cur_away')),
                # 原始水位(可 <1, 不能过赔率校验), 串关奖金按 1+水位 折十进制赔率
                'wraw': [m.get('ahbd_cur_home'), m.get('ahbd_cur_away')],
                'up': up,
            }

        # ── HKJC 独立频道: 只用 HKJC 自己的主客和三项赔率(odds_hkjc_*)跑泊松, 不混竞彩/北单
        hk_od = HKJC_ODDS.get(str(m.get('fid')))
        if hk_od:
            bl = alt_lambdas({'odds_win': hk_od[0], 'odds_draw': hk_od[1], 'odds_loss': hk_od[2],
                              'home_form_gd': m.get('home_form_gd'),
                              'away_form_gd': m.get('away_form_gd')})
            if bl:
                ph, pp, pa = alt_cover3(bl[0], bl[1], 0.0)      # 1x2 三向: 主胜/平/客胜
                ph, pp, pa = cal3((ph, pp, pa), 'hk')          # 项5: hk 概率重度低估(0.65~0.75桶 +25pt), 校准后再评星
                if ph >= pp and ph >= pa:
                    hk_d, hk_p = '主', ph
                elif pa >= pp:
                    hk_d, hk_p = '客', pa
                else:
                    hk_d, hk_p = '平', pp
                hk_star = hk_star_of(hk_p)
                hk_hit = hk_act = None
                if sc and hk_d in ('主', '客'):
                    dg = sc[0] - sc[1]
                    hk_act = '主' if dg > 0 else ('客' if dg < 0 else '平')
                    hk_hit = 1 if hk_act == hk_d else 0
                    stat['hk']['n'] += 1
                    stat['hk']['hit'] += hk_hit
                    stat['hk']['stars'][hk_star][0] += 1
                    stat['hk']['stars'][hk_star][1] += hk_hit
                row['hk'] = {
                    'h': None, 'ht': 'HKJC 主客和',
                    'p': [round(ph, 3), round(pp, 3), round(pa, 3)],
                    'd': hk_d, 'act': hk_act, 'star': hk_star,
                    'lg': 0, 'dp': 0, 'alt_adj': 0, 'hit': hk_hit,
                    'engine': 'hkjc-1x2',
                    'odds': [hk_od[0], hk_od[1], hk_od[2]],
                }

        # ── 竞足方向: 改推「让球胜平负」(亚盘盘口整数化 -> 泊松三向)
        #    盘口取整: 半球盘(0.5)按让球方向补到 1 球, 只有整球盘才存在让平(走盘)
        #    亚盘数值盘口覆盖率 16%, 补胜负过关盘口后 75%
        md = norm_dir(m.get('prediction_cn'))
        # 竞足频道准入(2026-12-10): 只有竞足/北单池内场次才生成 jz 块
        # HKJC 独有场次(源=hkjc, 无竞足编号/北单编号)不属于竞足, 否则会混进竞足频道
        _in_jz_pool = bool(m.get('jingcai_no')) or bool(m.get('beidan_no')) \
            or (m.get('source') or '') != 'hkjc'
        if not _in_jz_pool:
            md = None
        hr = m.get('ah_handicap')
        if hr is None:
            hr = m.get('ahbd_cur_handicap')
        if not _in_jz_pool:
            hr = None
        hp = None
        if hr is not None:
            hr = float(hr)
            mag = int(round(abs(hr))) or 1
            hh = -mag if hr < 0 else mag
            lb = lam if lam else alt_lambdas(m)
            if lb:
                jh, ja = (lb[0], lb[1]) if isinstance(lb, (tuple, list)) else (lb, lb)
                cw, cp, cl = alt_cover3(jh, ja, hh)
                D, p2 = max([('让胜', cw), ('让平', cp), ('让负', cl)], key=lambda x: x[1])
                p = round(cal2(p2, 'jz'), 3)   # 项3: jz 概率系统性高估 5~8pt, 校准后与实测同口径
                star = prob_to_star(p)          # 2026-12-14: 新分档 ≥0.70/0.60-0.70/0.53-0.60/0.47-0.53/<0.47
                hit = None
                if sc:
                    adj2 = (sc[0] - sc[1]) + hh
                    act = '让胜' if adj2 > 0 else ('让平' if adj2 == 0 else '让负')
                    hit = 1 if act == D else 0
                    stat['jz']['stars'][star][0] += 1
                    stat['jz']['stars'][star][1] += hit
                    stat['jz']['n'] += 1
                    stat['jz']['hit'] += hit
                # 原胜平负方向: 只作对照展示, 不进票
                o1 = None
                if md:
                    hit0 = None
                    if sc:
                        a0 = '主' if sc[0] > sc[1] else ('客' if sc[0] < sc[1] else '平')
                        hit0 = 1 if a0 == md else 0
                    o1 = {'d': md, 'p': round(float(m.get('prediction_prob') or 0), 3), 'hit': hit0}
                mw = [float(m.get('model_win') or 0), float(m.get('model_draw') or 0),
                      float(m.get('model_loss') or 0)]
                p3 = [round(x, 3) for x in mw] if sum(mw) > 0 else None
                srt = sorted([cw, cp, cl])
                hp = {'h': hh, 'ht': hcap_text(hh), 'p': [round(cw, 3), round(cp, 3), round(cl, 3)],
                      'd': D, 'p_': p, 'hit': hit, 'o': o1, 'p3': p3}
                row['jz'] = {'d': D, 'p': p, 'gap': round(srt[-1] - srt[-2], 3), 'star': star,
                             'h': hh, 'alt_adj': 0, 'hit': hit, 'p3': p3,
                             'd3': ['让胜', '让平', '让负'], 'hcp': hp, 'o': o1}
        elif md:
            # 无盘口场次: 退回原胜平负方向, 星级按旧口径
            p = float(m.get('prediction_prob') or 0)
            g3 = sorted([float(m.get('lgbm_win') or 0), float(m.get('lgbm_draw') or 0),
                         float(m.get('lgbm_loss') or 0)])
            gap = g3[-1] - g3[-2]
            ad = (alt or {}).get('d')
            adj = 0
            if ad in ('主', '客') and md in ('主', '客'):
                if ad == md:
                    adj = 1
                    star = 5 if (p >= .50 and (p >= .46 or gap >= .18)) else (4 if (p >= .46 or gap >= .18) else 3)
                else:
                    adj = -1
                    star = 1
            else:
                star = 2
            if alt:
                alt['adj'] = adj
            hit = None
            if sc:
                actual = '主' if sc[0] > sc[1] else ('客' if sc[0] < sc[1] else '平')
                hit = 1 if actual == md else 0
                stat['jz']['stars'][star][0] += 1
                stat['jz']['stars'][star][1] += hit
                stat['jz']['n'] += 1
                stat['jz']['hit'] += hit
            mw = [float(m.get('model_win') or 0), float(m.get('model_draw') or 0),
                  float(m.get('model_loss') or 0)]
            p3 = [round(x, 3) for x in mw] if sum(mw) > 0 else None
            row['jz'] = {'d': md, 'p': round(p, 3), 'gap': round(gap, 3), 'star': star,
                         'alt_adj': adj, 'hit': hit, 'p3': p3, 'd3': ['主', '平', '客']}

        # ── 总进球 top3
        tg = m.get('total_goals_top3') or []
        if tg:
            arr = [[int(x.get('total_goals')), round(float(x.get('prob') or 0), 3)] for x in tg[:3]]
            cov = round(cal2(sum(x[1] for x in arr), 'tg'), 3)   # 项7: cov 校准后再分档(修 ★5<★4 倒挂)
            tstar = tg_star_of(cov)
            top = max(arr, key=lambda x: x[1])
            hit = None
            hit1 = None
            if sc:
                tot = sc[0] + sc[1]
                hit = 1 if any(x[0] == tot for x in arr) else 0
                hit1 = 1 if top[0] == tot else 0
                stat['tg']['n'] += 1
                stat['tg']['hit'] += hit
                stat['tg']['stars'][tstar][0] += 1
                stat['tg']['stars'][tstar][1] += hit
            row['tg'] = {'g': arr, 'hit': hit, 'hit1': hit1, 'star': tstar, 'cov': cov,
                         'pick': top[0], 'd': '%d球' % top[0]}

        # 2026-12-08 瘦身: 相似历史场次块前端已下线(见 v2.js detailHTML 注释), sim 字段不再导出, 省 492KB

        # 弱联赛降星 (依据见文件头 LOW_BRIER_LEAGUES 注释): 各频道星数 -1, 方向与出票不变
        if LOW_BRIER_DEMOTE:
            _lgx = str(row.get('lg') or '') + '|' + str(m.get('league_cn') or '')
            if any(k in _lgx for k in LOW_BRIER_LEAGUES):
                for _ch in ('bd', 'hg', 'jz', 'hk', 'tg'):
                    _b = row.get(_ch)
                    if isinstance(_b, dict) and (_b.get('star') or 0) > 0:
                        _b['star'] = _b['star'] - 1
                        _b['lgd'] = 1

        rows.append(row)

    rows.sort(key=lambda r: (r['d'], r['t']), reverse=True)

    # ── 观望过滤: 各频道胜负方向互相矛盾 -> 该场方向不可靠, 该频道观望(不推荐/不计战绩)
    #    体检项1/4: 门槛按频道分开 —— 同一 cns 值在不同频道判据不同, 一刀切 0.6 让 2:1 分裂档(0.67)全部漏进来
    #      bd 一致 64.2 vs 冲突 54.6 (+9.5)  → 0.60 最优(保留 0.67 档), 再抬 ★4+ 反而降
    #      hg 一致 76.8 vs 冲突 57.9 (+19.0) → 0.75 剔除分裂档, ★4+ 80.9→81.5%, 日均 10.4 腿
    #      jz 一致 66.4 vs 冲突 55.4 (+11.0) → 0.80 只留 4:0 全一致, ★4+ 75.8→82.5%, 日均 7.0 腿
    #      hk (+2.0 弱) / tg (反向 -6.7, 总进球与胜负方向无关) 不设观望
    CNS_TH = {'bd': 0.60, 'hg': 0.75, 'jz': 0.80}
    WATCH_CH = tuple(CNS_TH)
    from collections import Counter as _Ctr
    for r_ in rows:
        ds = [norm_dir((r_.get(c) or {}).get('d')) for c in ('bd', 'hg', 'jz', 'hk')]
        ds = [x for x in ds if x]
        c_ = (_Ctr(ds).most_common(1)[0][1] / len(ds)) if len(ds) >= 2 else None
        r_['cns'] = round(c_, 2) if c_ is not None else None
        if c_ is not None:
            for ch in WATCH_CH:
                if r_.get(ch) and c_ < CNS_TH[ch]:
                    r_[ch]['watch'] = 1     # 频道级: 只砍该频道
                    r_['watch'] = 1         # 场级: 仅用于前端沉底/黄标提示

    # ── 新观望规则 (2026-12-14 重标定): 三向最高概率 <0.45 → 观望，星级锁 1
    # 适用 bd/jz/hk，hg 维持 form 状态差评星不动
    for r_ in rows:
        for ch in ('bd', 'jz', 'hk'):
            b = r_.get(ch) or {}
            if b.get('watch'):
                continue
            pv = b.get('p')
            if not pv or isinstance(pv, (int, float)):
                continue
            if max(pv) < 0.45:
                b['watch'] = 1
                b['star'] = 1
                r_['watch'] = 1

    # ── 概率地板护栏 (2026-12-07 体检三轮: 取代上一轮的 gap 硬切 0.05)
    #    为什么撤掉 gap 硬阈值: 在 p 之外, gap 几乎不带增量信息 ——
    #      全样本 AUC: score=p 时 bd .6309 / hg .7462 / hk .6045 / jz .6820;
    #                  加 gap 网格搜最优权重后 bd .6334(+0.0025) / hg / hk / jz 全部 +0.000
    #      等量对比: 砍"gap<0.05"(223注) 后 bd 52.5%; 砍"p 最低同量 223 注" 后 52.7% —— 效果相同
    #      -> gap 只是 p 的粗糙代理, 硬切它等于用低精度指标砍一遍高精度指标
    #    所以改为直接按 p 设地板, 且阈值分频道标定(等量替换上一轮 gap 拦截量):
    #      bd p≤0.401 (拦 ~223 注) / hg p≤0.524 (~90 注) / hk p≤0.411 (~138 注)
    #    连续信息由星级承担: 五档阈值本身就是 p 的连续分档(bd/jz 已按各自 isotonic 曲线重标)
    import os as _os
    P_FLOOR = {} if _os.environ.get('GAP_WATCH_OFF') == '1' else {'bd': 0.401, 'hg': 0.524, 'hk': 0.411}
    for r_ in rows:
        for ch, fl in P_FLOOR.items():
            b = r_.get(ch) or {}
            pv = b.get('p')
            if b.get('watch') or not pv or isinstance(pv, (int, float)) or len(pv) < 2:
                continue
            if max(pv) <= fl:
                b['watch'] = 1
                r_['watch'] = 1

    # ── 星级地板 (2026-12-12 拍板): 竞足 ★1–★3 无区分度, 只发 ★4+
    #    120天窗口(9270场)实测: ★1 52.7(n539) / ★2 48.4(n721) / ★3 54.2(n1029)
    #      → 三档合并 52.0% (n2289), 两两检验 p 全不显著(★2 甚至低于 ★1)
    #      → ★4 74.0(n289) / ★5 84.7(n131), 合并 77.4% (n420); ★3→★4 跳 +19.8pp p<0.0001
    #    40天窗口看不出这条: 该窗口 ★4+ 仅 44 场, 低档占比偏高, 整体 64.2% 是运气
    #    关掉: STAR_FLOOR_OFF=1
    STAR_FLOOR = {} if _os.environ.get('STAR_FLOOR_OFF') == '1' else {'jz': 4}
    for r_ in rows:
        for ch, sf in STAR_FLOOR.items():
            b = r_.get(ch)
            if not b:
                continue
            if (b.get('star') or 0) < sf:
                b['watch'] = 1
                r_['watch'] = 1

    # 统计重建(扣观望): 观望场次不推荐不计战绩, 单列 wn/wh 留"若推"命中率供核对
    stat = {k: {'n': 0, 'hit': 0, 'wn': 0, 'wh': 0, 'stars': defaultdict(lambda: [0, 0])}
            for k in ('bd', 'hg', 'jz', 'tg', 'hk')}
    for r_ in rows:
        for ch in ('bd', 'hg', 'jz', 'tg', 'hk'):
            b = r_.get(ch) or {}
            st_, h_ = b.get('star'), b.get('hit')
            if h_ not in (0, 1):
                continue
            if (r_.get(ch) or {}).get('watch'):
                stat[ch]['wn'] += 1
                stat[ch]['wh'] += h_
                continue
            stat[ch]['stars'][st_ or 1][0] += 1
            stat[ch]['stars'][st_ or 1][1] += h_
            stat[ch]['n'] += 1
            stat[ch]['hit'] += h_

    chans = {}
    for k, label, note in (
            ('bd', '北单让球胜平负', '北单三向盘 · 主赢盘 / 走盘 / 客赢盘（后端换算）'),
            ('hg', '胜负过关', '胜负过关半球盘 · 两选无走盘（后端换算）'),
            ('jz', '竞足让球', '让球胜平负 · 亚盘盘口整数化后泊松三向(让平=走盘)'),
            ('hk', 'HKJC 主客和', 'HKJC 固定赔率三向 · 主胜 / 平 / 客胜（自身赔率跑泊松）'),
            ('tg', '总进球', '总进球前三档 · 按三档覆盖概率评星（判定=实际总进球落在前三档）')):
        s = stat[k]
        stars = {str(st): {'n': v[0], 'hit': v[1],
                           'rate': round(100.0 * v[1] / v[0], 1) if v[0] else None}
                 for st, v in sorted(s['stars'].items())}
        chans[k] = {'label': label, 'note': note, 'n': s['n'], 'hit': s['hit'],
                    'rate': round(100.0 * s['hit'] / s['n'], 1) if s['n'] else None,
                    'stars': stars,
                    'cns_th': CNS_TH.get(k),
                    'watch': {'n': s['wn'], 'hit': s['wh'],
                              'rate': round(100.0 * s['wh'] / s['wn'], 1) if s['wn'] else None}}

    # ── 串关腿级命中统计 (后端算, 前端只展示): 各源频道 ★parlay_min 以上已结算腿
    PL_MIN = 4
    parlay = {}
    for ch in ('bd', 'hg', 'jz', 'hk', 'tg'):
        n = h = 0
        for r_ in rows:
            b = r_.get(ch)
            if not b or b.get('hit') is None:
                continue
            if b.get('watch'):          # 观望场次不进串关
                continue
            if ch != 'tg' and (b.get('star') or 0) < PL_MIN:
                continue
            n += 1
            h += b['hit']
        parlay[ch] = {'min_star': PL_MIN, 'n': n, 'hit': h,
                      'rate': round(100.0 * h / n, 1) if n else None}

    # ── 今日概览: 场次/已完场/今日命中·判定 + 今日重点(后端挑, 前端只渲染)
    TODAY = datetime.date.today().strftime('%Y-%m-%d')
    trows = [r_ for r_ in rows if r_.get('d') == TODAY]
    t_done = [r_ for r_ in trows if str(r_.get('sc') or '').strip()]
    t_ch = {}
    for ch in ('bd', 'hg', 'jz', 'hk', 'tg'):
        n = h = 0
        for r_ in trows:
            b = r_.get(ch)
            if not b or b.get('hit') is None:
                continue
            n += 1
            h += b['hit']
        t_ch[ch] = {'n': n, 'hit': h, 'rate': round(100.0 * h / n, 1) if n else None}
    top = []
    for r_ in trows:
        best = None
        for ch in ('hg', 'bd', 'jz'):
            b = r_.get(ch)
            if not b or not b.get('d') or (b.get('star') or 0) < 4 or b.get('watch'):
                continue
            if best is None or (b.get('star') or 0) > (best[1].get('star') or 0):
                best = (ch, b)
        if not best:
            continue
        ch, b = best
        top.append({'id': r_.get('id'), 'ch': ch, 'star': b.get('star'), 'dir': b.get('d'),
                    'ht': b.get('ht'), 'p': b.get('p'), 't': r_.get('t'),
                    'h': r_.get('h'), 'a': r_.get('a'), 'lg': r_.get('lg'),
                    'sc': r_.get('sc') or '', 'pend': 1 if b.get('hit') is None else 0})
    # 优先待结算场次(未开赛/未完赛), 再按星级、开赛时间
    top.sort(key=lambda x: (0 if x['pend'] else 1, -(x['star'] or 0), str(x['t'] or '')))
    top = top[:5]
    tday = {'date': TODAY, 'matches': len(trows), 'done': len(t_done),
            'by_ch': t_ch, 'top': top}

    # ── 串关组票（视图层真实引擎）: 后端算完, 前端只画
    try:
        from parlay_engine import build as build_parlay, HIST_DAYS, save_hist

        pview = build_parlay(rows)

        # ── 历史销售日: 近 HIST_DAYS 个销售日各按当前引擎重算一遍并留存(可查、可对照)
        try:
            sds = sorted({r.get('sd') or r.get('d') for r in rows if (r.get('sd') or r.get('d'))},
                         reverse=True)[:HIST_DAYS]
            now_ = datetime.datetime.now()
            for d in sds:
                hv = build_parlay(rows, today=d, force_day=d)
                save_hist(d, hv, now_)
            from parlay_engine import hist_index
            pview['hist'] = hist_index()
            print('[hist] %s' % ', '.join(sds), flush=True)
        except Exception as exc:
            print('[hist] FAIL %s: %s' % (type(exc).__name__, exc), flush=True)
    except Exception as exc:  # 不让组票失败拖垮整页导出
        pview = {'error': '%s: %s' % (type(exc).__name__, exc)}

    # ── 星级口径说明: 阈值取常量、实测取当期统计, 全部动态生成 —— 防止页面文案与验收打印不一致
    def _thr_txt(th):
        parts = ['<%.3f ★1' % min(t for t, _ in th)]
        for t, s in reversed(th):
            parts.append('≥%.3f ★%d' % (t, s))
        return ' / '.join(parts)

    def _star_rate_txt(ch):
        st = (chans.get(ch) or {}).get('stars') or {}
        vals = []
        for i in range(1, 6):
            r = (st.get(str(i)) or {}).get('rate')
            vals.append('—' if r is None else '%.1f' % r)
        return ' / '.join(vals)

    _fl_txt = ' / '.join('%s ≤%.3f' % (k, v) for k, v in P_FLOOR.items()) if P_FLOOR else '已关闭(GAP_WATCH_OFF=1)'
    _win_txt = '近%d天' % args.days
    _jzs = (chans.get('jz') or {}).get('stars') or {}

    def _jzagg(ks):
        k = sum((_jzs.get(i) or {}).get('hit') or 0 for i in ks)
        n = sum((_jzs.get(i) or {}).get('n') or 0 for i in ks)
        return '%d/%d = %.1f%%' % (k, n, 100.0 * k / n) if n else '—'

    _hg5 = ((chans.get('hg') or {}).get('stars') or {}).get('5') or {}
    _hg5_txt = '—' if _hg5.get('rate') is None else '%.1f' % _hg5['rate']

    out = {
        'meta': {'generated': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
                 'today': datetime.date.today().strftime('%Y-%m-%d'),
                 'days': args.days, 'since': since,
                 'count': len(rows), 'src': 'results.json (只读)'},
        'channels': chans,
        'factors': FACTOR_NET,
        'star_rule': {
            'text': '北单/竞足/HKJC 星级 = \u201c选中方向自身的概率\u201d分档（2026-12-14 重标定）：\u226570%% \u2192 5\u2605 \u00b7 60\u201370%% \u2192 4\u2605 \u00b7 53\u201360%% \u2192 3\u2605 \u00b7 47\u201353%% \u2192 2\u2605 \u00b7 <47%% \u2192 1\u2605；观望规则：三向最高概率 <45%% \u2192 观望，星级锁 1\u2605；胜负过关维持 form 状态差评星不动。实测命中 \u26051\u2192\u26055: %s%%' % _star_rate_txt('bd'),
            'text_jz': '竞足让球: 亚盘盘口整数化(|盘口|不足1球按1球)后跑泊松三向; 星级 = 选中方向概率分档（同北单：\u22650.70/0.60-0.70/0.53-0.60/0.47-0.53/<0.47 \u2192 5/4/3/2/1\u2605）。观望：三向最高概率 <0.45 锁 1\u2605。%s实测 \u26054+ 合并 %s' % (_win_txt, _jzagg('45')),
            'text_floor': '观望(不推荐不计战绩): 三向最高概率 <0.45 锁 1\u2605（bd/jz/hk）; 概率地板 bd\u22640.401/hg\u22640.524/hk\u22640.411; 另含各频道自身观望条件(方向冲突 CNS、平局观望等)。gap(前二之差)不再作为独立阈值。原地板 %s' % _fl_txt,
            'text_alt': '星级修正只降不升: LGBM 方向分歧 \u22121 星、深盘买上盘 \u22121 星、深盘(|盘口|\u22651.5)一律观望; 同向不再加星。胜负过关维持 form 状态差评星（原本单调），不动。',
            'text_hk': 'HKJC 频道: 只用 HKJC 自己的主客和赔率 \u2192 \u03bb \u2192 泊松三向, 平局观望; 星级 = 选中方向概率分档（同北单/竞足）。观望：三向最高概率 <0.45 锁 1\u2605。%s实测 \u26051\u2192\u26055: %s%%' % (_win_txt, _star_rate_txt('hk')),
            'thr': [0.70, 0.60, 0.53, 0.47],
            'thr_note': '\u26055\u22650.70 / \u26054\u22650.60 / \u26053\u22650.53 / \u26052\u22650.47 / \u26051<0.47 (观望<0.45 锁1\u2605)',
            'parlay_min': 4,
            'parlay_note': '串关只收 \u26054 及以上; 各频道各串各的, 不混串; 不显示奖金',
        },
        'parlay': parlay,
        'parlay_view': pview,
        'today': tday,
        'matches': rows,
    }
    with open(OUT, 'w') as f:
        json.dump(out, f, ensure_ascii=False, separators=(',', ':'))

    # 内容指纹：前端先取这个 40 字节小文件，未变则直接吃浏览器缓存里的 v2.json（4MB），
    # 变了才带新 ?v= 重下。取代原来每次 ?v=Date.now() 强制全量重下。
    # 首屏小包 v2_boot.json：全量 v2.json 里近 2 日以外的历史场次前端首屏用不到，
    # 拆出来让首屏只下一个 100~200KB 的小包先画，全量大包随后静默补齐。
    BOOT = os.path.join(BASE_DIR, 'docs', 'data', 'v2_boot.json')
    _keep = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    boot = {k: v for k, v in out.items() if k != 'matches'}
    boot['partial'] = True
    boot['matches'] = [r for r in rows if str(r.get('d') or '')[:10] >= _keep]
    with open(BOOT, 'w') as f:
        json.dump(boot, f, ensure_ascii=False, separators=(',', ':'))

    import hashlib
    _h = hashlib.sha1(open(OUT, 'rb').read()).hexdigest()[:12]
    with open(os.path.join(BASE_DIR, 'docs', 'data', 'v2_stamp.json'), 'w') as f:
        json.dump({'v': _h}, f)

    bump_html()

    size = os.path.getsize(OUT)
    print(f'\n写出 {OUT}  {size/1024/1024:.2f}MB  {len(rows)} 场')
    for k, c in chans.items():
        print(f"  {c['label']:10s} 已结算 {c['n']:5d}  命中 {c['rate']}%   ★分布 "
              + ' '.join(f"★{st}:{v['n']}/{v['rate']}" for st, v in c['stars'].items()))
    return 0


if __name__ == '__main__':
    sys.exit(main())
