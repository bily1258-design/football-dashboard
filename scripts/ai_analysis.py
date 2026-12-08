#!/usr/bin/env python3
"""
ai_analysis.py — 足彩智能分析系统 v3.0

功能：
1. 读取data/matches_*.json（从500.com zqdc页面抓取）
2. 读取data/football.db（历史数据）
3. 计算：隐含概率 → 泊松λ → 泊松1X2 → 融合概率 → EV
4. 生成：docs/data/results.json + docs/index.html + 前端文件

用法：
  python3 scripts/ai_analysis.py
  python3 scripts/ai_analysis.py --db data/football.db
  python3 scripts/ai_analysis.py --fetch-only   # 只抓取，不分析
"""
import re, json, os, sys, math, sqlite3, glob, logging, hashlib, time, pickle
import numpy as np
from datetime import datetime, date, timezone, timedelta
from collections import defaultdict
from typing import Dict, List, Any, Tuple, Optional
from scipy.optimize import minimize
from scipy.stats import poisson
from math import log as mlog

# ─── 路径 ──────────────────────────────────────────
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(SCRIPT_DIR)
DATA_DIR = os.path.join(REPO_DIR, "data")
DOCS_DIR = os.path.join(REPO_DIR, "docs")
DB_PATH = os.path.join(DATA_DIR, "football.db")

# ── 旧版看板(index.html + style.css + script.js)撤除进度 ──
#   第1步(当前): 停生成。文件仍留在 docs/ 观察, 老书签靠 index.html 的跳转页转去 v2
#   第2步(待办):   确认无引用后删这3个文件 + 删下面 html/css/js 构造代码(约 250 行)
#   回滚: 改回 True 即恢复旧板生成
V1_EMIT = False

FORM_WINDOW = 5  # 近期战绩窗口


def enrich_rankings_and_form_from_db(matches: List[Dict]) -> None:
    """从DB补填排名和近期战绩
    matches 中 home_rank/away_rank 为0的从DB提取最近排名
    同时计算两队近5场平均积分和净胜球，写入 match['home_form_pts'] 等
    """
    if not matches:
        return
    if not os.path.exists(DB_PATH):
        return
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        
        # 获取所有队伍的最新排名（home/away 合并成一个查询）
        cur = conn.execute("""
            WITH combined AS (
                SELECT home_team AS team, home_ranking AS ranking, date,
                       ROW_NUMBER() OVER (PARTITION BY home_team ORDER BY date DESC) AS rn
                FROM poisson_predictions
                WHERE home_ranking IS NOT NULL
            UNION ALL
                SELECT away_team AS team, away_ranking AS ranking, date,
                       ROW_NUMBER() OVER (PARTITION BY away_team ORDER BY date DESC) AS rn
                FROM poisson_predictions
                WHERE away_ranking IS NOT NULL
            ),
            latest AS (
                SELECT team, ranking
                FROM combined
                WHERE rn = 1
            )
            SELECT team, ranking FROM latest
        """)
        team_rank = {r['team']: r['ranking'] for r in cur.fetchall()}
        
        # 构建近期战绩时间线（所有有比分的场次）
        cur = conn.execute("""
            SELECT date, home_team, away_team, reference_score
            FROM poisson_predictions
            WHERE reference_score IS NOT NULL AND reference_score != ''
            ORDER BY date
        """)
        from collections import defaultdict
        form_timeline = defaultdict(list)
        for r in cur.fetchall():
            score = r['reference_score']
            if '-' not in score:
                continue
            parts = score.split('-')
            try:
                gh, ga = int(parts[0]), int(parts[1])
            except:
                continue
            form_timeline[r['home_team']].append((r['date'], gh, ga))
            form_timeline[r['away_team']].append((r['date'], ga, gh))
        for team in form_timeline:
            form_timeline[team].sort(key=lambda x: x[0])
        
        conn.close()
        
        today = datetime.today().strftime('%Y-%m-%d')
        
        for m in matches:
            ht = m.get('home_team') or m.get('home', '') or ''
            at = m.get('away_team') or m.get('away', '') or ''
            
            # 补排名
            if not m.get('home_rank') and ht in team_rank:
                m['home_rank'] = team_rank[ht]
            if not m.get('away_rank') and at in team_rank:
                m['away_rank'] = team_rank[at]
            
            # 计算近期战绩
            # 修复: 截止日必须取"该场比赛日期", 不能用运行日 today。
            # 用 today 时历史场次会吃到该场之后(含已完赛)的比赛 -> 前视泄漏;
            # 实测: 存储值与本场净胜 r=0.517(比市场 0.465 还强), 按比赛日重算仅 0.210。
            # 口径与 train_lgbm.get_team_form(..., date) 对齐, 顺带消除 train-serving skew。
            _md = str(m.get('date') or m.get('match_date') or '')[:10]
            form_cut = _md if len(_md) == 10 and _md[4] == '-' else today
            h_form = _get_form(form_timeline, ht, form_cut)
            a_form = _get_form(form_timeline, at, form_cut)
            m['home_form_pts'] = h_form[0]
            m['home_form_gd'] = h_form[1]
            m['away_form_pts'] = a_form[0]
            m['away_form_gd'] = a_form[1]
            
    except Exception as e:
        logger.warning(f"排名/近期战绩回填异常: {e}")


def _get_form(timeline, team, today, window=FORM_WINDOW):
    """从时间线提取某队近日场均积分和净胜球"""
    matches = timeline.get(team, [])
    recent = [m for m in matches if m[0] < today][-window:]
    if not recent:
        return (0.0, 0.0)
    pts = 0
    gd = 0
    for m in recent:
        gf, ga = m[1], m[2]
        gd += gf - ga
        if gf > ga:
            pts += 3
        elif gf == ga:
            pts += 1
    n = len(recent)
    return (round(pts / n, 2), round(gd / n, 2))


def enrich_analysis_features_from_cache(matches: List[Dict]) -> None:
    """从 xg_features 表补填xG历史趋势特征"""
    if not matches:
        return
    if not os.path.exists(DB_PATH):
        return
    try:
        conn = sqlite3.connect(DB_PATH)
        xg_cur = conn.execute("""
            SELECT sid, home_goals_3, away_goals_3, home_conceded_3, away_conceded_3,
                   xg_home_3, xg_away_3, xg_home_10, xg_away_10
            FROM xg_features
        """)
        xg_by_sid = {}
        for r in xg_cur.fetchall():
            xg_by_sid[r[0]] = {
                'home_goals_3': r[1], 'away_goals_3': r[2],
                'home_conceded_3': r[3], 'away_conceded_3': r[4],
                'xg_home_3': r[5], 'xg_away_3': r[6],
                'xg_home_10': r[7], 'xg_away_10': r[8],
            }
        conn.close()

        for m in matches:
            sid = m.get('sid') or m.get('fid') or 0
            try:
                sid_int = int(sid)
            except (ValueError, TypeError):
                sid_int = 0
            m['home_goals_3'] = xg_by_sid.get(sid_int, {}).get('home_goals_3', 0.0)
            m['away_goals_3'] = xg_by_sid.get(sid_int, {}).get('away_goals_3', 0.0)
            m['home_conceded_3'] = xg_by_sid.get(sid_int, {}).get('home_conceded_3', 0.0)
            m['away_conceded_3'] = xg_by_sid.get(sid_int, {}).get('away_conceded_3', 0.0)
            m['xg_home_3'] = xg_by_sid.get(sid_int, {}).get('xg_home_3', 0.0)
            m['xg_away_3'] = xg_by_sid.get(sid_int, {}).get('xg_away_3', 0.0)
            m['xg_home_10'] = xg_by_sid.get(sid_int, {}).get('xg_home_10', 0.0)
            m['xg_away_10'] = xg_by_sid.get(sid_int, {}).get('xg_away_10', 0.0)

        filled = sum(1 for m in matches if (m.get('xg_home_3', 0) or 0) > 0)
        if filled > 0:
            logger.info(f"xG特征: {filled}/{len(matches)} 场加载完成")

    except Exception as e:
        logger.warning(f"xG特征回填异常: {e}")


sys.path.insert(0, SCRIPT_DIR)
from fetch_stats import fetch_match_stats

STATS_CACHE_PATH = os.path.join(DATA_DIR, 'cache', 'stats_cache.json')
STATS_CACHE_PKL = os.path.join(DATA_DIR, 'cache', 'stats_cache.pkl')

def _load_stats_cache() -> dict:
    """加载统计缓存（H2H+近期战绩）

    优先读 pickle（220MB 缓存 json.load ≈7s / json.dump ≈30s，pickle 各≈1-2s，
    且不需要在内存里拼一个 220MB 的大字符串）。首次会自动把旧 json 迁移成 pkl
    并删掉旧 json 释放手机磁盘。
    """
    if os.path.exists(STATS_CACHE_PKL):
        try:
            with open(STATS_CACHE_PKL, 'rb') as f:
                return pickle.load(f)
        except Exception as e:
            logger.warning(f"加载统计缓存(pkl)失败: {e}")
    if not os.path.exists(STATS_CACHE_PATH):
        return {}
    try:
        with open(STATS_CACHE_PATH, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if _save_stats_cache(data):
            try:
                os.remove(STATS_CACHE_PATH)  # 迁移完成，删旧 json
            except OSError:
                pass
        return data
    except Exception as e:
        logger.warning(f"加载统计缓存失败: {e}")
        return {}


def _save_stats_cache(cache: dict) -> bool:
    """原子写入 pickle 统计缓存"""
    try:
        os.makedirs(os.path.dirname(STATS_CACHE_PKL), exist_ok=True)
        tmp = STATS_CACHE_PKL + '.tmp'
        with open(tmp, 'wb') as f:
            pickle.dump(cache, f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, STATS_CACHE_PKL)
        return True
    except Exception as e:
        logger.warning(f"保存统计缓存失败: {e}")
        return False

def _format_stats(raw: dict) -> dict:
    """将缓存原始格式转为前端需要的 {home_recent, away_recent, h2h}

    旧缓存中 result 是盘路结果（赢/输），用比分重新计算比赛结果（胜/负/平）。
    """
    def _result(hs, vs):
        if hs > vs: return '胜'
        if hs < vs: return '负'
        return '平'

    out = {}
    for key_in, key_out in [('home_form', 'home_recent'), ('away_form', 'away_recent')]:
        items = raw.get(key_in, [])
        cleaned = []
        for m in items[:10]:   # 最多10场
            hs = int(m.get('home_score', 0) or 0)
            vs = int(m.get('away_score', 0) or 0)
            cleaned.append({
                'result': _result(hs, vs),
                'league': m.get('league', ''),
                'date': m.get('date', ''),
                'home': m.get('home', ''),
                'away': m.get('away', ''),
                'home_score': hs,
                'away_score': vs,
            })
        out[key_out] = cleaned

    h2h = raw.get('h2h', [])
    out['h2h'] = [{
        'result': _result(int(m.get('home_score',0) or 0), int(m.get('away_score',0) or 0)),
        'league': m.get('league', ''),
        'date': m.get('date', ''),
        'home': m.get('home', ''),
        'away': m.get('away', ''),
        'home_score': int(m.get('home_score',0) or 0),
        'away_score': int(m.get('away_score',0) or 0),
    } for m in h2h[:10]]

    return out

# ─── 算法常量 ──────────────────────────────────────
SMOOTH_ALPHA_BASE = 0.02      # 贝叶斯平滑基值（均衡比赛用）
SMOOTH_ALPHA_SKEW = 0.35      # 方差自适应系数：偏离均衡每0.1加权0.035
HOME_ADJ = 0.01               # 主场调整量：加到模型主胜，从平/负各扣0.003
LEAGUE_PRIOR_LAMBDA = 0.15    # 联赛基准率混合权重（0=不使用，0.15=15%基准+85%市场）
LEAGUE_PRIOR_MIN_MATCHES = 10  # 联赛基准最小样本量
MOVEMENT_STRENGTH = 0.5       # 初盘→即时变化调整强度：分歧10% → 概率加权±5%

# ─── 联赛等级映射 (Week 3 权重) ────────────
DEFAULT_TIER = 3.0
LEAGUE_TIER: dict = {
    # Tier 1: 顶级联赛
    '英超': 1.0, '英冠': 2.0, '英甲': 3.0, '英乙': 4.0,
    '西甲': 1.0, '西乙': 2.0,
    '意甲': 1.0, '意乙': 2.0,
    '德甲': 1.0, '德乙': 2.0, '德丙': 3.0,
    '法甲': 1.0, '法乙': 2.0,
    '葡超': 1.5, '葡甲': 3.0,
    '荷甲': 1.5, '荷乙': 2.5,
    '比甲': 2.0, '苏超': 2.0, '土超': 2.0, '俄超': 2.0,
    '奥甲': 2.0, '瑞士超': 2.0, '丹超': 2.5, '瑞典超': 2.5, '挪超': 2.5,
    '希腊超': 2.5, '捷甲': 2.5, '克甲': 3.0, '塞甲': 3.0, '罗甲': 3.0,
    '乌超': 3.0, '保超': 3.5, '匈甲': 3.5, '斯伐超': 3.5,
    '以超': 3.5, '波甲': 3.5,
    'K联赛': 2.5, 'J联赛': 2.5, 'J2联赛': 3.0, '中超': 2.5,
    '澳超': 3.0, '墨超': 2.5, '阿甲': 2.5, '巴甲': 2.0, '智利甲': 3.0,
    '埃及超': 4.0, '摩洛超': 4.0, '南非超': 4.0, '沙特联': 3.0,
    '卡塔尔联': 3.5, '阿联酋超': 3.5,
    '欧冠': 1.0, '欧冠杯': 1.0, '欧冠资格': 1.5, '欧冠联赛': 1.0,
    '欧联': 1.5, '欧罗巴': 2.0, '欧罗巴资格': 2.5,
    '欧协': 2.0, '欧协联': 2.0, '欧协资格': 2.5,
    '世俱杯': 1.5, '解放者': 2.0, '南美杯': 2.5,
    '亚洲杯': 2.5, '亚冠': 2.5, '非冠': 4.0,
    '世界杯': 1.0, '欧洲杯': 1.0, '美洲杯': 1.5,
    '非洲杯': 3.0, '亚洲杯赛': 3.0,
    '世预赛': 1.5, '欧预赛': 1.5, '亚预赛': 3.0, '非预赛': 3.5,
    '南美预': 1.5, '世南美预': 1.5,
    '国际友谊': 4.0, '国际友谊赛': 4.0, '球会友谊': 4.0,
    '韩K联': 2.5, '韩K2联': 3.0, '韩国杯': 3.0, '韩足总杯': 3.0,
    'K联赛': 2.5, 'J联赛': 2.5, 'J2联赛': 3.0,
    '芬超': 3.0, '芬甲': 4.0, '冰岛超': 3.5,
    '墨超': 2.5, '墨西联秋': 2.5,
    '巴西甲': 2.0, '巴西乙': 3.0,
    '美职联': 2.5, '美职业': 2.5, '美职': 2.5, '美冠': 2.5, '美女职': 2.5,
    '苏联杯': 3.0, '苏联赛杯': 3.0,
    '爱超': 3.0, '爱甲': 4.0, '瑞典甲': 3.5,
    '阿根廷杯': 3.0, '澳昆超': 3.5, '澳足杯': 3.5,
    'AUS CUP': 3.5, 'SCO LC': 3.5, 'UEFA CL': 1.0, 'UEFA ECL': 2.0,
    'URU D1': 3.5, 'USL CH': 4.0, 'BRA WCUP': 3.5, 'ARGW D1': 4.0,
}
def _get_tier(league: str) -> float:
    if not league:
        return DEFAULT_TIER
    t = LEAGUE_TIER.get(league)
    if t is not None:
        return t
    for key, val in LEAGUE_TIER.items():
        if key in league:
            return val
    return DEFAULT_TIER


# ─── 日志 ──────────────────────────────────────────
logger = logging.getLogger("ai_analysis")
def setup_logging():
    log_dir = os.path.join(REPO_DIR, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, f"analysis_{datetime.now():%Y%m%d}.log")
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s | %(levelname)-8s | %(message)s',
        handlers=[logging.FileHandler(log_file, encoding='utf-8'), logging.StreamHandler(sys.stdout)])
    return logging.getLogger("ai_analysis")

logger = setup_logging()

# ─── 核心数学 ──────────────────────────────────────

def implied_from_odds(odds_w: float, odds_d: float, odds_l: float) -> Tuple[Optional[float], ...]:
    """从赔率反推隐含概率（去抽水归一化）"""
    if odds_w <= 0 or odds_d <= 0 or odds_l <= 0:
        return None, None, None, 0.0
    iw, id_, il = 1.0 / odds_w, 1.0 / odds_d, 1.0 / odds_l
    total = iw + id_ + il
    margin = total - 1.0
    return iw / total, id_ / total, il / total, margin

def calc_model_probs(ow: float, od: float, ol: float,
                     league_priors: Dict = None,
                     lambda_: float = LEAGUE_PRIOR_LAMBDA,
                     league: str = '') -> Tuple[float, float, float, Optional[Tuple[float, float, float]]]:
    """模型概率：隐含 → 方差自适应平滑+主场修正 → 联赛基准率混合

    训练端(train_lgbm)与推理端(analyze_matches)共用，保证 LGBM final_* 特征同源。
    返回 (model_w, model_d, model_l, league_baseline_or_None)
    """
    if ow <= 0 or od <= 0 or ol <= 0:
        return 1/3, 1/3, 1/3, None
    imp_w, imp_d, imp_l, _ = implied_from_odds(ow, od, ol)
    if imp_w is None:
        return 1/3, 1/3, 1/3, None
    # 2a. 方差自适应贝叶斯平滑 + 主场修正
    skew = max(imp_w, imp_d, imp_l) - 1/3
    alpha = min(SMOOTH_ALPHA_BASE + skew * SMOOTH_ALPHA_SKEW, 0.40)
    sw = imp_w * (1 - alpha) + alpha / 3 + HOME_ADJ
    sd = imp_d * (1 - alpha) + alpha / 3 - HOME_ADJ * 0.3
    sl = imp_l * (1 - alpha) + alpha / 3 - HOME_ADJ * 0.3
    st = sw + sd + sl
    model_w, model_d, model_l = sw/st, sd/st, sl/st
    # 2b. 联赛基准率混合（贝叶斯先验校正）
    league_baseline = None
    if lambda_ > 0 and league:
        priors = league_priors or {}
        prior = priors.get(league, GLOBAL_PRIOR)
        pw, pd_, pl = prior
        fw = model_w * (1 - lambda_) + pw * lambda_
        fd = model_d * (1 - lambda_) + pd_ * lambda_
        fl = model_l * (1 - lambda_) + pl * lambda_
        ft = fw + fd + fl
        model_w, model_d, model_l = ft and (fw/ft, fd/ft, fl/ft) or (1/3, 1/3, 1/3)
        league_baseline = prior
    return model_w, model_d, model_l, league_baseline

def middle_direction(mw: float, md: float, ml: float) -> Tuple[str, str, float]:
    """取中间概率方向"""
    items = [('主胜', mw, 'home'), ('平局', md, 'draw'), ('客胜', ml, 'away')]
    sorted_items = sorted(items, key=lambda x: x[1])
    dir_cn, prob, dir_en = sorted_items[1]
    return dir_cn, dir_en, round(prob, 4)

def max_direction(mw: float, md: float, ml: float) -> Tuple[str, str, float]:
    """取最大概率方向（供LGBM使用）"""
    items = [('主胜', mw, 'home'), ('平局', md, 'draw'), ('客胜', ml, 'away')]
    dir_cn, prob, dir_en = max(items, key=lambda x: x[1])
    return dir_cn, dir_en, round(prob, 4)

# ─── 数据加载 ──────────────────────────────────────

def load_raw_matches() -> List[Dict]:
    """从 data/matches_*.json 加载原始比赛数据"""
    all_ms = []
    # 屏蔽名单: 比分源不覆盖、永远空比分的场次 → 组装结果库时直接跳过
    # (名单见 data/excluded_fids.json, 由 scripts/exclude_scoreless_matches.py 生成; 文件缺失则不过滤)
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from fid_blocklist import load_excluded_fids
        _blocked = load_excluded_fids()
    except Exception:
        _blocked = set()
    files = sorted(glob.glob(os.path.join(DATA_DIR, "matches_*.json")))
    if not files:
        logger.warning("未找到 data/matches_*.json 文件")
        return []
    for fp in files:
        try:
            with open(fp, 'r', encoding='utf-8') as f:
                data = json.load(f)
            ms = data.get('matches', data if isinstance(data, list) else [])
            if isinstance(ms, list):
                all_ms.extend(ms)
                logger.debug(f"  {os.path.basename(fp)}: {len(ms)} 场")
        except Exception as e:
            logger.warning(f"读取 {fp} 失败: {e}")
    if _blocked:
        _before = len(all_ms)
        all_ms = [m for m in all_ms if str(m.get('fid') or m.get('id') or '') not in _blocked]
        if _before != len(all_ms):
            logger.info(f"屏蔽名单剔除 {_before - len(all_ms)} 场(比分源无覆盖)")
    # 去重 (按 fid 优先, 保留数据更全的)
    seen = {}
    deduped = []
    for m in all_ms:
        fid = m.get('fid') or m.get('id')
        if fid:
            key = str(fid)
        else:
            key = f"{m.get('home_team','')}|{m.get('away_team','')}|{m.get('date','')}"
        if key not in seen:
            seen[key] = len(deduped)
            deduped.append(m)
        else:
            existing = deduped[seen[key]]
            new_source = m.get('source', '')
            old_source = existing.get('source', '')
            # 优先保留含jingcai/beidan标记的source
            new_has_jingcai = 'jingcai' in new_source or 'beidan_jingcai' in new_source
            old_has_jingcai = 'jingcai' in old_source or 'beidan_jingcai' in old_source
            if new_has_jingcai and not old_has_jingcai:
                deduped[seen[key]] = m
            elif len(m) > len(existing):
                # 保留字段更多的那个
                # 并保留原match_time（原赛事有合理时间且新时间已跨日时）
                keep_mt = (existing.get('match_time','') or '')
                if keep_mt and ' 00:00' not in keep_mt:
                    orig_mt = m.get('match_time','')
                    if orig_mt and keep_mt[:10] != orig_mt[:10]:
                        m['match_time'] = keep_mt
                        m['date'] = keep_mt[:10]
                deduped[seen[key]] = m
                if old_source and not new_has_jingcai and ('beidan' in old_source or 'jingcai' in old_source):
                    m['source'] = old_source
            elif len(m) == len(existing):
                # 相同字段数：合并比分（新有条旧无时补上），保留原时间
                new_score = (m.get('score') or '').strip()
                old_score = (existing.get('score') or '').strip()
                if new_score and not old_score:
                    existing['score'] = new_score
                    logger.debug(f"  合并比分 fid={key}: {old_score} → {new_score}")
            elif len(m) < len(existing):
                # 新记录字段少(如hkjc侧)但可能带比分: 补比分, 保留字段多的原记录
                new_score = (m.get('score') or '').strip()
                old_score = (existing.get('score') or '').strip()
                if new_score and not old_score:
                    existing['score'] = new_score
                    logger.debug(f"  补比分 fid={key}: {old_score} → {new_score}")
    logger.info(f"原始数据 {len(all_ms)} 场 → 去重后 {len(deduped)} 场")

    # 第二道去重: 按(主队,客队)去重 — 同一场比赛在不同日期文件里出现(不同fid)
    # 对所有比赛跟踪队名, 只要有比分记录的无分幽灵条目就跳过
    # ⚠️ 必须加日期窗口: 同一对主客组合相隔多天 = 赛季不同回合(如蔚山HDvs江原FC 08-16 与 11-01),
    # 不能当重复条目丢掉, 否则次回合一进 results.json 就被抹掉。
    PAIR_DEDUP_DAY_SPAN = 1  # 相隔≥2天=不同场次(如10-29英聯杯/10-31英超 同为曼城vs白禮頓, 曾被当重复吞掉)

    def _parse_dt(s):
        try:
            return datetime.strptime(str(s)[:10], '%Y-%m-%d')
        except Exception:
            return None

    seen_pair = {}
    pair_deduped = []
    for m in deduped:
        home = m.get('home_team', '').strip()
        away = m.get('away_team', '').strip()
        if not home or not away:
            pair_deduped.append(m)
            continue
        key = f'{home}|{away}'
        m_date = _parse_dt(m.get('match_time') or m.get('date') or '')
        idx = None
        for cand in seen_pair.get(key, []):
            ex = pair_deduped[cand]
            ex_date = _parse_dt(ex.get('match_time') or ex.get('date') or '')
            if m_date and ex_date and abs((m_date - ex_date).days) > PAIR_DEDUP_DAY_SPAN:
                continue  # 不同回合, 视为另一场
            idx = cand
            break
        if idx is None:
            seen_pair.setdefault(key, []).append(len(pair_deduped))
            pair_deduped.append(m)
            continue
        else:
            # 同一队名组合再次出现
            existing = pair_deduped[idx]
            old_score = (existing.get('score') or '').strip()
            old_mt = existing.get('match_time', '')
            new_score = (m.get('score') or '').strip()
            new_mt = m.get('match_time', '')
            # 已有比分记录 → 新条目无分则为幽灵, 跳过
            if old_score and not new_score:
                continue
            # 新条目有分现有无分 → 替换
            if new_score and not old_score:
                pair_deduped[idx] = m
                continue
            # 都无分: 优先保留有合理开赛时间的
            old_is_ghost = bool(old_mt and ' 00:00' in old_mt)
            new_is_ghost = bool(new_mt and ' 00:00' in new_mt)
            if old_is_ghost and not new_is_ghost:
                pair_deduped[idx] = m
            # 都合理或都是幽灵, 保留已有

    if len(pair_deduped) < len(deduped):
        logger.info(f"交叉文件去重: {len(deduped)} → {len(pair_deduped)} 场")
    return pair_deduped

def load_db_matches(db_path: str = DB_PATH, days: int = 14) -> List[Dict]:
    """从数据库加载已有预测（用于合并）"""
    if not os.path.exists(db_path):
        logger.warning(f"数据库不存在: {db_path}")
        return []
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        c.execute("""
            SELECT date, home_team, away_team, kickoff_time, league,
                   odds_win, odds_draw, odds_loss,
                   poisson_win, poisson_draw, poisson_loss,
                   final_win, final_draw, final_loss,
                   ev_win, ev_draw, ev_loss,
                   prediction, prediction_prob,
                   home_lambda, away_lambda,
                   source, match_id
            FROM poisson_predictions
            WHERE date >= date('now', ?)
            ORDER BY date, kickoff_time
        """, (f'-{days} days',))
        rows = [dict(r) for r in c.fetchall()]
        conn.close()
        logger.info(f"数据库加载 {len(rows)} 条历史预测")
        return rows
    except Exception as e:
        logger.warning(f"数据库读取失败: {e}")
        return []

# ─── 联赛基准率 ────────────────────────────────────
GLOBAL_PRIOR = (0.45, 0.24, 0.31)  # 全局默认（主/平/客）

def load_league_priors(db_path: str = DB_PATH) -> Dict[str, Tuple[float, float, float]]:
    """从历史数据库统计各联赛胜平负率作为贝叶斯先验"""
    priors = {}
    if not os.path.exists(db_path):
        logger.warning(f"联赛基准：DB不存在 {db_path}，使用全局默认")
        return priors
    try:
        conn = sqlite3.connect(db_path)
        cur = conn.execute("""
            SELECT league,
                   COUNT(*) as total,
                   SUM(CASE WHEN CAST(SUBSTR(reference_score, 1, INSTR(reference_score, '-')-1) AS INTEGER) >
                                  CAST(SUBSTR(reference_score, INSTR(reference_score, '-')+1) AS INTEGER)
                             THEN 1 ELSE 0 END) as home_wins,
                   SUM(CASE WHEN CAST(SUBSTR(reference_score, 1, INSTR(reference_score, '-')-1) AS INTEGER) =
                                  CAST(SUBSTR(reference_score, INSTR(reference_score, '-')+1) AS INTEGER)
                             THEN 1 ELSE 0 END) as draws,
                   SUM(CASE WHEN CAST(SUBSTR(reference_score, 1, INSTR(reference_score, '-')-1) AS INTEGER) <
                                  CAST(SUBSTR(reference_score, INSTR(reference_score, '-')+1) AS INTEGER)
                             THEN 1 ELSE 0 END) as away_wins
            FROM poisson_predictions
            WHERE reference_score IS NOT NULL AND reference_score != ''
            GROUP BY league
        """)
        for row in cur.fetchall():
            league, total, hw, d, aw = row
            if total < LEAGUE_PRIOR_MIN_MATCHES:
                continue
            priors[league] = (round(hw/total, 4), round(d/total, 4), round(aw/total, 4))
        conn.close()
        logger.info(f"联赛基准率: 加载 {len(priors)} 个联赛 (最少{LEAGUE_PRIOR_MIN_MATCHES}场)")
        if priors:
            for k, v in sorted(priors.items(), key=lambda x: -x[1][0]):
                logger.debug(f"  {k}: W{v[0]:.1%} D{v[1]:.1%} L{v[2]:.1%}")
        return priors
    except Exception as e:
        logger.warning(f"联赛基准率加载失败: {e}")
        return priors

# ─── LGBM 方案C ─────────────────────────────────────
LGBM_MODEL_PATH = os.path.join(DATA_DIR, 'cache', 'lgbm_model.json')
_lgbm_model = None  # 全局缓存

FEATURE_NAMES = [
    # 0-2  poisson模型概率（DB poisson_* 列；训练端覆盖率低，重训后逐步启用）
    'poisson_w','poisson_d','poisson_l',
    # 3-5  平滑+联赛混合最终概率（train/serve 同源，主特征）
    'final_w','final_d','final_l',
    # 6-8  市场隐含概率
    'implied_w','implied_d','implied_l',
    # 9-11 开盘隐含概率
    'pin_open_w','pin_open_d','pin_open_l',
    # 12-14 收盘隐含概率
    'pin_close_w','pin_close_d','pin_close_l',
    # 15-17 收盘-开盘概率差
    'pin_diff_w','pin_diff_d','pin_diff_l',
    # 18   收盘去水margin
    'pin_margin',
    # 19-20 模型vs市场分歧
    'poisson_market_margin','poisson_market_draw_diff',
    # 21-22 赔率级别/平局溢价
    'odds_level','draw_premium',
    # 23-26 排名/积分
    'home_rank','away_rank','home_pts','away_pts',
    # 27-30 近期战绩（场均积分/净胜球）
    'home_form_pts','away_form_pts','home_form_gd','away_form_gd',
    # 31-38 xG特征（v11新增）
    'home_goals_3','away_goals_3','home_conceded_3','away_conceded_3',
    'xg_home_3','xg_away_3','xg_home_10','xg_away_10',
]
assert len(FEATURE_NAMES) == 39, f"FEATURE_NAMES长度{len(FEATURE_NAMES)}≠39"

def _implied_from_odds(ow, od, ol):
    """赔率 → 去水隐含概率"""
    if ow <= 0 or od <= 0 or ol <= 0:
        return (0,)*4
    inv = (1.0/ow, 1.0/od, 1.0/ol)
    t = sum(inv)
    return (inv[0]/t, inv[1]/t, inv[2]/t, t-1.0)

def extract_lgbm_features(ow, od, ol, model_w, model_d, model_l, margin,
                           open_w=None, open_d=None, open_l=None,
                           poisson_w=None, poisson_d=None, poisson_l=None,
                           implied_w=None, implied_d=None, implied_l=None,
                           home_rank=None, away_rank=None,
                           home_pts=None, away_pts=None,
                           home_form_pts=None, away_form_pts=None,
                           home_form_gd=None, away_form_gd=None,
                           home_goals_3=None, away_goals_3=None,
                           home_conceded_3=None, away_conceded_3=None,
                           xg_home_3=None, xg_away_3=None,
                           xg_home_10=None, xg_away_10=None):
    """从当前比赛数据提取39维特征（v11: 31维基础 + 8维xG）"""
    # xG特征 (v10)
    h_g3 = float(home_goals_3) if home_goals_3 else 0.0
    a_g3 = float(away_goals_3) if away_goals_3 else 0.0
    h_c3 = float(home_conceded_3) if home_conceded_3 else 0.0
    a_c3 = float(away_conceded_3) if away_conceded_3 else 0.0
    xg_h3 = float(xg_home_3) if xg_home_3 else 0.0
    xg_a3 = float(xg_away_3) if xg_away_3 else 0.0
    xg_h10 = float(xg_home_10) if xg_home_10 else 0.0
    xg_a10 = float(xg_away_10) if xg_away_10 else 0.0
    cw, cd, cl, _ = _implied_from_odds(ow, od, ol)

    # 开盘隐含概率
    if open_w and open_w > 1 and open_d and open_d > 1 and open_l and open_l > 1:
        pw, pd_, pl, pin_margin = _implied_from_odds(open_w, open_d, open_l)
    else:
        pw = pd_ = pl = pin_margin = 0.0

    # 赔率变动幅度 = 收盘 - 开盘 (pin_diff)
    diff_w = cw - pw if pw > 0 else 0.0
    diff_d = cd - pd_ if pd_ > 0 else 0.0
    diff_l = cl - pl if pl > 0 else 0.0

    # 泊松概率
    p_w = float(poisson_w) if poisson_w and float(poisson_w) > 0 else 0.0
    p_d = float(poisson_d) if poisson_d and float(poisson_d) > 0 else 0.0
    p_l = float(poisson_l) if poisson_l and float(poisson_l) > 0 else 0.0

    # 隐含概率
    iw = float(implied_w) if implied_w and float(implied_w) > 0 else cw
    id_ = float(implied_d) if implied_d and float(implied_d) > 0 else cd
    il = float(implied_l) if implied_l and float(implied_l) > 0 else cl

    # 泊松 vs 市场差异
    poisson_market_margin = abs(p_w - iw) + abs(p_d - id_) + abs(p_l - il) if p_w > 0 else 0.0
    poisson_market_draw_diff = p_d - id_ if p_d > 0 else 0.0

    # 赔率级别
    odds_level = 1.0 / max(ow, 1.01)

    # 平局溢价
    draw_premium = ((od - (ow + ol)/2) / max((ow + ol)/2, 0.01)) if ow > 1.01 and ol > 1.01 else 0.0

    # 排名/积分
    hr = float(home_rank) if home_rank and float(home_rank) > 0 else 0.0
    ar = float(away_rank) if away_rank and float(away_rank) > 0 else 0.0
    hp = float(home_pts) if home_pts and float(home_pts) > 0 else 0.0
    ap = float(away_pts) if away_pts and float(away_pts) > 0 else 0.0
    
    # 近期战绩
    hfp = float(home_form_pts) if home_form_pts else 0.0
    afp = float(away_form_pts) if away_form_pts else 0.0
    hfg = float(home_form_gd) if home_form_gd else 0.0
    afg = float(away_form_gd) if away_form_gd else 0.0

    return [
        p_w, p_d, p_l,                    # poisson_w/d/l
        model_w, model_d, model_l,         # final_w/d/l
        iw, id_, il,                       # implied_w/d/l
        pw, pd_, pl,                       # pin_open_w/d/l
        cw, cd, cl,                        # pin_close_w/d/l
        diff_w, diff_d, diff_l,            # pin_diff_w/d/l
        pin_margin,                        # pin_margin
        poisson_market_margin, poisson_market_draw_diff,
        odds_level, draw_premium,
        hr, ar, hp, ap,                    # home/away_rank, home/away_pts
        hfp, afp, hfg, afg,               # home/away_form_pts, home/away_form_gd
        # xG特征 8维 (v11)
        h_g3, a_g3, h_c3, a_c3,
        xg_h3, xg_a3, xg_h10, xg_a10,
    ]

def load_lgbm_model():
    """加载LGBM模型（线程安全缓存）"""
    global _lgbm_model
    if _lgbm_model is not None:
        return _lgbm_model
    if not os.path.exists(LGBM_MODEL_PATH):
        logger.warning(f"LGBM模型不存在: {LGBM_MODEL_PATH}，方案C不可用")
        return None
    try:
        with open(LGBM_MODEL_PATH) as f:
            d = json.load(f)
        model = object.__new__(object)  # 简化反序列化
        # 直接用dict
        logger.info(f"LGBM模型已加载: {d.get('n_estimators',0)}棵树, "
                     f"测试准确率 {d.get('test_accuracy',0):.1%}")
        _lgbm_model = d
        return d
    except Exception as e:
        logger.warning(f"LGBM模型加载失败: {e}")
        return None

def predict_lgbm(model_dict, features):
    """用已训练的SimpleLGBM做预测（纯Python推理）"""
    if not model_dict:
        return None
    trees = model_dict.get('trees', [])
    init_pred = model_dict.get('init_pred', [1/3]*3)
    lr = model_dict.get('learning_rate', 0.1)
    if not trees:
        return None

    x = np.array(features, dtype=float)
    x = np.nan_to_num(x, nan=0.0, posinf=0.0, neginf=0.0)

    raw = np.array([float(init_pred[0]), float(init_pred[1]), float(init_pred[2])])

    for cls in range(3):
        if cls >= len(trees):
            continue
        for tree_dict in trees[cls]:
            raw[cls] += lr * _predict_tree_iter(x, tree_dict)

    # Softmax
    exp_raw = np.exp(raw - np.max(raw))
    proba = exp_raw / np.sum(exp_raw)
    return proba.tolist()


def predict_lgbm_batch(model_dict, features_list):
    """批量LGBM预测，一次性处理所有样本，避免每场的Python叠加开销"""
    if not model_dict:
        return None
    trees = model_dict.get('trees', [])
    init_pred = model_dict.get('init_pred', [1/3]*3)
    lr = model_dict.get('learning_rate', 0.1)
    if not trees:
        return None

    x_batch = np.array(features_list, dtype=float)
    x_batch = np.nan_to_num(x_batch, nan=0.0, posinf=0.0, neginf=0.0)
    n = len(x_batch)

    # ⚠️ 修复(2026-08-19): 原为 np.full((n,3), init_pred[0])，三列共用主胜初始值，
    # 导致 draw/away 的 raw 初始值错误抬高（init_pred 实际 [0.433, 0.243, 0.324]），
    # 实测前200场27.5%方向翻转。逐列使用各自初始值。
    raw = np.tile(np.array([float(init_pred[0]), float(init_pred[1]), float(init_pred[2])]), (n, 1))
    for cls in range(3):
        if cls >= len(trees):
            continue
        for tree_dict in trees[cls]:
            for i in range(n):
                raw[i, cls] += lr * _predict_tree_iter(x_batch[i], tree_dict)

    # 每行独立softmax
    raw_max = raw.max(axis=1, keepdims=True)
    exp_raw = np.exp(raw - raw_max)
    proba = exp_raw / exp_raw.sum(axis=1, keepdims=True)
    return proba.tolist()


def _predict_tree_iter(x, node):
    """迭代式树预测（无递归开销）"""
    while isinstance(node, dict) and 'feature' in node:
        feat = node['feature']
        if feat < len(x) and x[feat] <= node['threshold']:
            node = node.get('left', 0.0)
        else:
            node = node.get('right', 0.0)
    if not isinstance(node, dict):
        return float(node)
    return float(node.get('value', 0.0))


def _predict_tree(x, node):
    """递归树预测（保留供兼容）"""
    if not isinstance(node, dict) or 'feature' not in node:
        return float(node) if not isinstance(node, dict) else float(node.get('value', 0.0))
    feat = node['feature']
    if feat < len(x) and x[feat] <= node['threshold']:
        return _predict_tree(x, node.get('left', 0.0))
    else:
        return _predict_tree(x, node.get('right', 0.0))


# ─── 实时排名获取 ──────────────────────────────────

def fetch_live_rankings(matches: List[Dict]) -> None:
    """获取联赛排名（500.com已封，此项已废弃）
    
    排名特征在模型训练中已固定为0，不影响预测结果。
    保留函数签名以兼容调用代码。
    """
    from_data = sum(1 for m in matches if m.get('home_rank') and m.get('away_rank'))
    if from_data:
        logger.info(f"排名: {from_data}/{len(matches)} 场已有排名（来自历史数据）")


# ======================================================
# 模块A：不确定性量化
# ======================================================

def prediction_entropy(probs: list, normalize: bool = True) -> Tuple[float, float]:
    """计算预测熵和置信度"""
    p = np.clip(probs, 1e-15, 1.0)
    ent = -float(np.sum(p * np.log(p)))
    if normalize:
        max_ent = np.log(len(probs))
        conf = 1.0 - ent / max_ent if max_ent > 0 else 0.0
    else:
        conf = 0.0
    return round(ent, 4), round(conf, 4)


# ======================================================
# 模块A2：价值投注检测器
# ======================================================

# ── 真 edge 口径 (2026-09-24 用户拍板方案②): 市场融合 + 去水 ──
# 融合权重由样本 logit 回归估计 (训练窗 06-26~08-26):
#   logit(p_true) = B0 + BM*logit(p_model) + BP*logit(p_fair)
# 市场权重(0.873)≈模型权重(0.459)的 1.9 倍 —— 模型单体 Brier 0.2070 劣于市场 0.1975,
# 故任何"模型概率 − 含水赔率倒数"的 edge 都是虚的 (宣称均值 9.3pp, 实兑 ROI −3.7%)。
# 样本外(08-26~09-23)验证: 真edge>=0.03 且 TS 同向 → n=144, 命中 68.8%, 均赔 2.11, ROI +42.4%;
# 同门槛 TS 反向 −31.6%; 真edge<0(即模型看反) 全档为负。
TRUE_EDGE_B0 = 0.224
TRUE_EDGE_BM = 0.459
TRUE_EDGE_BP = 0.873
TRUE_EDGE_MIN = 0.03


def _logit(p: float) -> float:
    p = min(max(float(p), 1e-6), 1 - 1e-6)
    return math.log(p / (1 - p))


def _sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


def _fair_probs(odds_arr: list) -> list:
    """赔率三元组 → 去水隐含概率 (overround 归一化); 单项无效返回 None 占位"""
    inv = [(1.0 / float(o) if o and float(o) > 1 else None) for o in list(odds_arr)[:3]]
    s = sum(x for x in inv if x)
    if s <= 0:
        return [None] * 3
    return [(x / s if x else None) for x in inv]


def _true_edge_of(prob: float, fair: float) -> float:
    """真 edge = 融合概率 − 去水隐含概率"""
    p_true = _sigmoid(TRUE_EDGE_B0 + TRUE_EDGE_BM * _logit(prob) + TRUE_EDGE_BP * _logit(fair))
    return round(p_true - fair, 4)


def _compute_value_bets(probs: list, comparison: dict = None, pin_comparison: dict = None) -> list:
    """计算三向价值投注（EV + Kelly + Edge + 真edge）

    Args:
        probs: [主胜, 平局, 客胜] 概率
        comparison: 主赔率源字典 {source, current: [h,d,a]}
        pin_comparison: 备查赔率源字典

    Returns: [{outcome, odds, prob, ev, edge, kelly, fair, true_edge, source}]
        edge = 模型概率 - 含水赔率隐含概率（2026-08-12 新增，双门槛过滤用）
        fair/true_edge = 去水隐含概率 / 市场融合真edge（2026-09-24 新增）
    """
    LABELS = ['home', 'draw', 'away']
    results = []

    # 收集所有可用赔率源
    sources = []
    if comparison and comparison.get('current'):
        sources.append((comparison.get('source', 'pinnacle'), comparison['current']))
    if pin_comparison and pin_comparison.get('current'):
        sources.append((pin_comparison.get('source', 'hkjc'), pin_comparison['current']))

    for src_name, odds_arr in sources:
        if not odds_arr or len(odds_arr) < 3:
            continue
        fair_arr = _fair_probs(odds_arr)
        for i, label in enumerate(LABELS):
            odds = odds_arr[i]
            prob = probs[i]
            if odds <= 1 or prob <= 0:
                continue
            ev = round(prob * odds - 1, 4)
            # Edge = 模型概率 - 赔率隐含概率（过滤低概率高赔的虚假价值）
            edge = round(prob - 1 / odds, 4)
            fair = fair_arr[i] if i < len(fair_arr) else None
            true_edge = _true_edge_of(prob, fair) if fair else None
            kelly_raw = ev / (odds - 1) if ev > 0 else 0.0
            # Kelly上限25%（全Kelly太激进，用1/4 Kelly安全线）
            kelly = round(min(kelly_raw, 0.25), 4)
            results.append({
                'outcome': label,
                'odds': round(odds, 2),
                'prob': round(prob, 4),
                'ev': ev,
                'edge': edge,
                'fair': round(fair, 4) if fair else None,
                'true_edge': true_edge,
                'kelly': kelly,
                'source': src_name,
            })

    # 按EV降序
    results.sort(key=lambda x: x['ev'], reverse=True)
    return results


def _get_best_value(probs: list, comparison: dict = None, pin_comparison: dict = None) -> dict:
    """返回最佳价值投注摘要（供前端展示）

    Returns: {outcome, ev, edge, kelly, odds, prob, source} or None
    """
    vbs = _compute_value_bets(probs, comparison, pin_comparison)
    for vb in vbs:
        # 双门槛: EV>5% 且 Edge>2%（edge过滤低概率高赔的虚假价值, 2026-08-12）
        if vb['ev'] > 0.05 and vb['edge'] > 0.02:
            return {
                'outcome': vb['outcome'],
                'ev': vb['ev'],
                'edge': vb['edge'],
                'kelly': vb['kelly'],
                'odds': vb['odds'],
                'prob': vb['prob'],
                'source': vb['source'],
            }
    return None


def _get_true_value(probs: list, comparison: dict = None, pin_comparison: dict = None,
                    ts_probs: list = None) -> dict:
    """真 edge 选号 (2026-09-24 方案②): 真edge≥TRUE_EDGE_MIN 且方向与 TS 一致, 取真edge最大者

    样本外基准: n=144 命中 68.8% 均赔 2.11 ROI +42.4% (无 TS 约束 +22.2%; TS 反向 −31.6%)
    Returns: {outcome, odds, prob, fair, true_edge, ev, edge, kelly, source, ts_dir} or None
    """
    if not probs or not ts_probs:
        return None
    ts_dir = ['home', 'draw', 'away'][int(np.argmax(ts_probs))]
    best = None
    for vb in _compute_value_bets(probs, comparison, pin_comparison):
        if vb.get('true_edge') is None or vb['outcome'] != ts_dir:
            continue
        if vb['true_edge'] < TRUE_EDGE_MIN:
            continue
        if best is None or vb['true_edge'] > best['true_edge']:
            best = vb
    if not best:
        return None
    return {
        'outcome': best['outcome'],
        'odds': best['odds'],
        'prob': best['prob'],
        'fair': best['fair'],
        'true_edge': best['true_edge'],
        'ev': best['ev'],
        'edge': best['edge'],
        'kelly': best['kelly'],
        'source': best['source'],
        'ts_dir': ts_dir,
    }


# ======================================================
# 模块B：概率校准器（Platt缩放，纯scipy实现）
# ======================================================

def _platt_nll(params: list, logits: np.ndarray, actual: np.ndarray) -> float:
    """Platt缩放负对数似然"""
    a, b = params
    cal = 1.0 / (1.0 + np.exp(-np.clip(a * logits + b, -50, 50)))
    eps = 1e-15
    return -np.sum(actual * np.log(np.clip(cal, eps, 1)) +
                   (1 - actual) * np.log(np.clip(1 - cal, eps, 1)))


def _fit_platt(predicted: np.ndarray, actual: np.ndarray) -> Tuple[float, float]:
    """拟合一维Platt缩放"""
    logits = np.log(np.clip(predicted / (1 - predicted), 1e-15, 1e15))
    result = minimize(_platt_nll, [1.0, 0.0], args=(logits, actual.astype(float)),
                      method='L-BFGS-B', options={'maxiter': 200})
    return tuple(result.x) if result.success else (1.0, 0.0)


def fit_calibrator(db_path: str = DB_PATH) -> Optional[Dict]:
    """从DB历史数据拟合Per-outcome Platt校准器"""
    if not os.path.exists(db_path):
        return None
    try:
        conn = sqlite3.connect(db_path)
        rows = conn.execute("""
            SELECT lgbm_win, lgbm_draw, lgbm_loss, reference_score
            FROM poisson_predictions
            WHERE reference_score IS NOT NULL AND reference_score != ''
              AND lgbm_win > 0.01 AND lgbm_loss > 0.01
        """).fetchall()
        conn.close()
        if len(rows) < 100:
            logger.info(f"校准器: DB仅{len(rows)}场，跳过")
            return None

        probs = np.array([(r[0], r[1], r[2]) for r in rows])
        actuals = []
        for r in rows:
            parts = r[3].split('-')
            if len(parts) == 2:
                try:
                    h, a_ = int(parts[0]), int(parts[1])
                    actuals.append(0 if h > a_ else 1 if h == a_ else 2)
                except ValueError:
                    continue
        if len(actuals) < 50:
            return None
        actuals = np.array(actuals)

        calibrator = {}
        for idx, name in [(0, 'win'), (1, 'draw'), (2, 'loss')]:
            binary = (actuals == idx).astype(float)
            a, b = _fit_platt(probs[:, idx], binary)
            calibrator[name] = (round(a, 4), round(b, 4))

        logger.info(f"校准器: DB{len(rows)}场 → win({calibrator['win'][0]:.2f},{calibrator['win'][1]:.2f}) "
                    f"draw({calibrator['draw'][0]:.2f},{calibrator['draw'][1]:.2f}) "
                    f"loss({calibrator['loss'][0]:.2f},{calibrator['loss'][1]:.2f})")
        return calibrator
    except Exception as e:
        logger.warning(f"校准器加载失败: {e}")
        return None


def calibrate_probs(probs: list, calibrator: Optional[Dict]) -> Optional[list]:
    """应用Platt校准，重归一化"""
    if calibrator is None:
        return None
    cal = []
    for idx, name in [(0, 'win'), (1, 'draw'), (2, 'loss')]:
        a, b = calibrator[name]
        p = np.clip(probs[idx], 1e-15, 1 - 1e-15)
        logit = np.log(p / (1 - p))
        c = float(1.0 / (1.0 + np.exp(-(a * logit + b))))
        cal.append(c)
    total = sum(cal)
    return [round(c / total, 4) for c in cal] if total > 0 else None


# ======================================================
# 模块C：球队攻防实力模型（经验贝叶斯 Poisson）
# ======================================================

def _poisson_1x2(lambda_h: float, lambda_a: float, max_g: int = 10) -> list:
    """Poisson进球分布 → [主胜, 平, 客胜] 概率"""
    if lambda_h <= 0 or lambda_a <= 0:
        return None
    w = d = l_ = 0.0
    for hg in range(max_g + 1):
        ph = poisson.pmf(hg, lambda_h)
        for ag in range(max_g + 1):
            pa = poisson.pmf(ag, lambda_a)
            prob = ph * pa
            if hg > ag:
                w += prob
            elif hg == ag:
                d += prob
            else:
                l_ += prob
    total = w + d + l_
    return [round(w / total, 4), round(d / total, 4), round(l_ / total, 4)]


def build_team_strength_model(db_path: str = DB_PATH, before_date: str = None) -> Optional[Dict]:
    """从DB已完赛场次计算每队攻防实力（经验贝叶斯 + James-Stein收缩）

    before_date: 赛前口径截止日 YYYY-MM-DD — 只统计 date < before_date 的场次。
    不加此参数=全库口径(含该场自身结果), 会造成 TS 结果泄漏, 见 references/ts-source-leak.md
    """
    if not os.path.exists(db_path):
        return None
    try:
        conn = sqlite3.connect(db_path)
        if before_date:
            rows = conn.execute("""
                SELECT home_team, away_team, reference_score
                FROM poisson_predictions
                WHERE reference_score IS NOT NULL AND reference_score != ''
                  AND date < ?
            """, (str(before_date)[:10],)).fetchall()
        else:
            rows = conn.execute("""
                SELECT home_team, away_team, reference_score
                FROM poisson_predictions
                WHERE reference_score IS NOT NULL AND reference_score != ''
            """).fetchall()
        conn.close()
        if len(rows) < 30:
            return None

        home_goals, away_goals = [], []
        team_scored: Dict[str, list] = {}
        team_conceded: Dict[str, list] = {}

        for r in rows:
            parts = r[2].split('-')
            if len(parts) != 2:
                continue
            try:
                hg, ag = int(parts[0]), int(parts[1])
            except ValueError:
                continue
            home, away = r[0], r[1]
            home_goals.append(hg)
            away_goals.append(ag)
            team_scored.setdefault(home, []).append(hg)
            team_conceded.setdefault(home, []).append(ag)
            team_scored.setdefault(away, []).append(ag)
            team_conceded.setdefault(away, []).append(hg)

        if not team_scored:
            return None

        league_avg_h = float(np.mean(home_goals))
        league_avg_a = float(np.mean(away_goals))
        league_avg = (league_avg_h + league_avg_a) / 2.0

        strengths = {}
        for team in team_scored:
            n_s = len(team_scored[team])
            n_c = len(team_conceded[team])
            avg_s = float(np.mean(team_scored[team]))
            avg_c = float(np.mean(team_conceded[team]))
            # James-Stein收缩: 少赛球队向联赛均值收缩
            lam_s = min(n_s / (n_s + 10), 0.9)
            lam_c = min(n_c / (n_c + 10), 0.9)
            attack = 1.0 + lam_s * (avg_s - league_avg) / max(league_avg, 0.1)
            defense = 1.0 + lam_c * (avg_c - league_avg) / max(league_avg, 0.1)
            strengths[team] = {
                'attack': max(round(attack, 4), 0.2),
                'defense': max(round(defense, 4), 0.2),
                'n': n_s,
                'avg_scored': round(avg_s, 3),
                'avg_conceded': round(avg_c, 3),
            }

        logger.info(f"球队实力: {len(strengths)}队 (联赛场均{league_avg:.2f}球, 主{league_avg_h:.2f}/客{league_avg_a:.2f})")
        return {'strengths': strengths, 'league_avg': round(league_avg, 4),
                'league_avg_h': round(league_avg_h, 4), 'league_avg_a': round(league_avg_a, 4)}
    except Exception as e:
        logger.warning(f"球队实力模型失败: {e}")
        return None


def team_strength_prediction(model: Optional[Dict], home_team: str, away_team: str,
                             home_adv: float = 1.08) -> Optional[list]:
    """用攻防实力模型预测单场比赛 1X2"""
    if not model or not model.get('strengths'):
        return None
    s = model['strengths']
    league_avg = model.get('league_avg', 1.5)
    ha = s.get(home_team, {'attack': 1.0, 'defense': 1.0})
    aa = s.get(away_team, {'attack': 1.0, 'defense': 1.0})

    # 2026-09-25 修: 主/客各自基准 (旧写法用混合均值, 客队λ被抬高 ~10%, 主场优势被压缩 40%)
    lv_h = model.get('league_avg_h') or league_avg * home_adv
    lv_a = model.get('league_avg_a') or league_avg
    exp_h = ha['attack'] * aa['defense'] * lv_h
    exp_a = aa['attack'] * ha['defense'] * lv_a
    return _poisson_1x2(exp_h, exp_a)


# ── TS 赛前口径 (2026-09-24): 每场只用其开赛日之前的数据建模, 防结果泄漏 ──
_TS_EXANTE_CACHE: Dict[str, Optional[Dict]] = {}


def ts_model_exante(match_date: str = '', db_path: str = DB_PATH) -> Optional[Dict]:
    """按比赛日期取「赛前」实力模型: 仅用 date < match_date 的已完赛场次

    旧实现用全库(含该场自身结果)建模 → results.json 里 ts_* 是事后值, 相关回测被系统性高估。
    这里按日期切分, 同日期共享缓存。
    """
    cutoff = str(match_date or '')[:10]
    if len(cutoff) != 10:
        cutoff = datetime.now().strftime('%Y-%m-%d')
    if cutoff not in _TS_EXANTE_CACHE:
        _TS_EXANTE_CACHE[cutoff] = build_team_strength_model(db_path, before_date=cutoff)
    return _TS_EXANTE_CACHE[cutoff]


# ── 对赛(H2H)方向折算 (2026-11-17 修) ───────────────────────────────
# 旧写法 sum(home_score - away_score) 直接把对赛记录的「当时主队」比分当成
# 「当前主队」比分用。titan007 对赛列表按当时主客排列, 实测当前主队有 52.6%
# 的场次当时是作客 → 方向整段反掉, 等于往 λ 里注入反向噪声。
# 回测(n=1397): 错方向命中 41.2% (低于随机), 折算到当前主队视角后 49.1%。
_H2H_TEAM_CACHE: Dict[str, str] = {}
_H2H_ALIAS: Optional[Dict[str, str]] = None
_H2H_NO = re.compile(r'\d+')
_H2H_NEUTRAL = re.compile(r'[（(]中[）)]')


def _canon_h2h_team(name):
    """队名规范化: 去序号标记('1塞雷那'/'天主教大學1')、去中立场标记、跨译名归一。"""
    key = str(name or '')
    hit = _H2H_TEAM_CACHE.get(key)
    if hit is not None:
        return hit
    s = _H2H_NO.sub('', re.sub(r'\s+', '', key))
    s = _H2H_NEUTRAL.sub('', s)      # '(中)' 只是场地标记, 不是队名的一部分
    try:
        from titan007_utils import canon_team_name
        s = canon_team_name(s)
    except Exception:
        pass
    s = _load_h2h_alias().get(s, s)  # 跨译名体系归一 (飛燕諾/費耶諾德、小保加/博卡青年)
    _H2H_TEAM_CACHE[key] = s
    return s


def _load_h2h_alias():
    """加载数据驱动的对赛队名映射表 data/team_alias_h2h.json; 缺失则退化为空表。"""
    global _H2H_ALIAS
    if _H2H_ALIAS is None:
        _H2H_ALIAS = {}
        try:
            p = os.path.join(DATA_DIR, '..', 'data', 'team_alias_h2h.json')
            with open(os.path.normpath(p), encoding='utf-8') as f:
                _H2H_ALIAS = json.load(f).get('alias', {}) or {}
        except Exception:
            _H2H_ALIAS = {}
    return _H2H_ALIAS


def _h2h_gd_home_view(h2h_stats, home_team, away_team, limit=6):
    """对赛记录 → 当前主队视角的净胜球明细; 认不出当前主客队的记录直接丢弃。

    方向判定只需「一支」队对上: 对赛记录里只有当前主客两队, 认出任意一支就能
    反推另一支与主客位置, 因此四个角都要认 —— 只认「当前主队」那一角会漏掉
    1/5 的场次。两支都认不出才跳过: 猜错方向的代价(往 lambda 里注入反向噪声)
    大于少用几条样本。
    """
    ht = _canon_h2h_team(home_team)
    at = _canon_h2h_team(away_team)
    if not ht or not at or ht == at:
        return []
    gds = []
    for m in (h2h_stats or [])[:limit]:
        hh, ha = _canon_h2h_team(m.get('home')), _canon_h2h_team(m.get('away'))
        hs = m.get('home_score', 0) or 0
        asc = m.get('away_score', 0) or 0
        if hh == ht and ha != ht:
            gds.append(hs - asc)      # 当前主队当时作主
        elif ha == ht and hh != ht:
            gds.append(asc - hs)      # 当前主队当时作客
        elif hh == at and ha != at:
            gds.append(asc - hs)      # 当前客队当时作主 → 主队视角度反
        elif ha == at and hh != at:
            gds.append(hs - asc)      # 当前客队当时作客 → 主队视角为正
    return gds


def _h2h_consistency_tag(rec):
    """H2H 一致性影子标记 (2026-11-17)。

    LGBM 方向 vs 对赛净胜球方向(当前主队视角):
      同向主/同向客 = 两者一致; 反向主/反向客 = 两者相反(LGBM 方向为准)。
    仅展示层字段, 不进星级、不过滤、不改账本口径; 跟踪 1-2 周再评估。
    历史基准: 同向 58.8% (n=922) / 反向 44.0% (n=475), 差 14.8pp。
    """
    try:
        stats = rec.get('stats') or {}
        gds = _h2h_gd_home_view(stats.get('h2h') or [],
                               rec.get('home_team', ''), rec.get('away_team', ''))
        if not gds:
            return None
        gd_r = sum(gds) / len(gds)
        if gd_r == 0:
            return None
        lgbm_dir = rec.get('lgbm_prediction') or ''
        if lgbm_dir not in ('home', 'away'):
            return None
        h2h_dir = 'home' if gd_r > 0 else 'away'
        side = '主' if lgbm_dir == 'home' else '客'
        return ('同向' if h2h_dir == lgbm_dir else '反向') + side
    except Exception:
        return None


def compute_ah_probs(team_model, home_team, away_team,
                      home_form_pts=0, away_form_pts=0,
                      home_rank=0, away_rank=0,
                      handicap_value=None, h2h_stats=None, home_adv=1.10):
    """
    泊松+战绩+排名+对赛 → 亚盘覆盖率概率

    Args:
        team_model: 球队实力模型 {'strengths': {...}, 'league_avg': float}
        handicap_value: 让球数（主队视角，负=主让球）
        h2h_stats: 可选，对赛记录 [{home_score, away_score, ...}]

    Returns:
        (home_covers, push_prob, away_covers, desc) 或 None
    """
    if not team_model or not team_model.get('strengths') or handicap_value is None:
        return None
    s = team_model['strengths']
    league_avg = team_model.get('league_avg', 1.35)
    ha = s.get(home_team, {'attack': 1.0, 'defense': 1.0, 'n': 0, 'avg_scored': 1.5, 'avg_conceded': 1.5})
    aa = s.get(away_team, {'attack': 1.0, 'defense': 1.0, 'n': 0, 'avg_scored': 1.5, 'avg_conceded': 1.5})

    # 1. Base 入球期望 λ  (2026-09-25 修: 主/客各自基准, 同 team_strength_prediction)
    lv_h = team_model.get('league_avg_h') or league_avg * home_adv
    lv_a = team_model.get('league_avg_a') or league_avg
    exp_h = ha['attack'] * aa['defense'] * lv_h
    exp_a = aa['attack'] * ha['defense'] * lv_a
    if exp_h <= 0 or exp_a <= 0:
        return None

    # 2. 近期战绩调整 (form_pts 场均积分 0~3)
    fd = (home_form_pts or 0) - (away_form_pts or 0)
    ff_h = math.exp(0.08 * fd)
    ff_a = math.exp(-0.08 * fd)

    # 3. 排名调整
    rf_h, rf_a = 1.0, 1.0
    try:
        hr = int(home_rank) if home_rank else 0
    except (ValueError, TypeError):
        hr = 0
    try:
        ar = int(away_rank) if away_rank else 0
    except (ValueError, TypeError):
        ar = 0
    if hr > 0 and ar > 0 and hr != ar:
        rr = math.log(ar) / math.log(hr) if hr > 1 else (ar / 3.0)
        rf_h = 1.0 + 0.05 * (rr - 1.0)
        rf_a = 1.0 + 0.05 * (1.0 / rr - 1.0) if rr > 0 else 1.0

    # 4. 对赛调整 (最近6场, 已折算到当前主队视角; 队名对不上则跳过该项)
    h2f_h, h2f_a = 1.0, 1.0
    if h2h_stats and len(h2h_stats) > 0:
        gds = _h2h_gd_home_view(h2h_stats, home_team, away_team)
        if gds:
            gd_r = sum(gds) / (len(gds) * max(league_avg, 0.5))
            h2f_h = math.exp(0.12 * gd_r)
            h2f_a = math.exp(-0.12 * gd_r)

    adj_h = max(0.1, min(5.0, exp_h * ff_h * rf_h * h2f_h))
    adj_a = max(0.1, min(5.0, exp_a * ff_a * rf_a * h2f_a))

    # 5. Poisson 比分分布
    # 性能: 原来逐点 scipy.pmf(22 次) + _cov 里 121 次双层循环, 单场 ~8ms;
    # 导出时 2094 场累计 16.9s(占整个导出的 35%)。改成 pmf 一次算整条分布 +
    # numpy 外积一次出 11x11 联合分布, 数学与原实现逐位相同(过滤 1e-14 的规则照搬)。
    max_g = 10
    _k = np.arange(max_g + 1)
    hp = np.where(poisson.pmf(_k, adj_h) < 1e-14, 0.0, poisson.pmf(_k, adj_h))
    ap = np.where(poisson.pmf(_k, adj_a) < 1e-14, 0.0, poisson.pmf(_k, adj_a))
    _joint = np.where(np.outer(hp, ap) < 1e-14, 0.0, np.outer(hp, ap))
    _net = (_k[:, None] - _k[None, :]).astype(float)

    def _cov(h):
        net = _net + h  # 让球后净胜 (h=主队视角让球数: 正=主受让, 负=主让球)
        hc = float(_joint[net > 1e-9].sum())
        pc = float(_joint[np.abs(net) <= 1e-9].sum())
        ac = float(_joint[net < -1e-9].sum())
        total = hc + pc + ac
        return (hc / total, pc / total, ac / total) if total > 0 else None

    h = handicap_value
    if h is None:
        return None

    is_q = abs((h * 2) % 1) > 0.001  # 1/4球盘
    if is_q:
        lo = math.floor(h * 2) / 2
        hi = lo + 0.5
        w = (h - lo) / 0.5
        rl = _cov(lo)
        rh = _cov(hi)
        if rl is None or rh is None:
            return None
        hc = rl[0] * (1 - w) + rh[0] * w
        pc = rl[1] * (1 - w) + rh[1] * w
        ac = rl[2] * (1 - w) + rh[2] * w
    else:
        r = _cov(h)
        if r is None:
            return None
        hc, pc, ac = r

    max_p = max(hc, ac)
    side = '上' if hc >= ac else '下'
    desc = f"亚P:{side}{max_p*100:.0f}% 走{pc*100:.0f}%"
    return (round(hc, 4), round(pc, 4), round(ac, 4), desc)


def init_bayesian_modules(db_path: str = DB_PATH) -> Tuple[Optional[Dict], Optional[Dict]]:
    """初始化球队实力模型和概率校准器"""
    team_model = build_team_strength_model(db_path)
    calibrator = fit_calibrator(db_path)
    return team_model, calibrator


# ─── 分析引擎 ──────────────────────────────────────

def analyze_matches(matches: List[Dict], league_priors: Dict[str, Tuple[float, float, float]] = None) -> List[Dict]:
    """对比赛列表执行EV/泊松分析"""
    results = []
    skipped = 0
    if league_priors is None:
        league_priors = {}
    lambda_ = LEAGUE_PRIOR_LAMBDA
    stats_cache = _load_stats_cache()
    stats_hit = [0, 0]  # [total, cache_hit]

    # 预取排名（GA上跳过）
    in_gha = os.environ.get('GITHUB_ACTIONS') == 'true'
    if not in_gha:
        try:
            fetch_live_rankings(matches)
            logger.debug(f"排名预取完成 ({len(matches)}场)")
        except Exception as e:
            logger.warning(f"排名预取失败: {e}，将使用默认值")
    
    # 从DB补填排名和近期战绩（覆盖fetch_live_rankings的默认值）
    enrich_rankings_and_form_from_db(matches)
    # 从DB补填盘路/技术统计特征
    enrich_analysis_features_from_cache(matches)

    # ─── 亚盘数据（跳过实时获取，由 backfill_ah.py 补抓仅3天窗口）──
    # 复用上一轮 results.json 里已有的亚盘/北单兜底值: ai_analysis 每次全量重写这个文件,
    # 不carry-over就会把 backfill_ah.py / fetch_500_bjdc.py 补出来的历史值清成 None
    ah_data_map = {}
    _ahbd_carry = {}
    try:
        _prev_rp = os.path.join(DOCS_DIR, 'data', 'results.json')
        if os.path.exists(_prev_rp):
            with open(_prev_rp, encoding='utf-8') as _pf:
                _prev_data = json.load(_pf)
            for _pm in _prev_data.get('matches', []) or []:
                _pfid = str(_pm.get('fid') or '').strip()
                if not _pfid or _pfid == '0':
                    continue
                if _pm.get('ah_home') is not None:
                    ah_data_map[_pfid] = {
                        'open_home_odds': _pm.get('ah_open_home'),
                        'open_handicap': _pm.get('ah_open_handicap'),
                        'open_away_odds': _pm.get('ah_open_away'),
                        'open_handicap_text': _pm.get('ah_open_handicap_text'),
                        'home_odds': _pm.get('ah_home'),
                        'handicap': _pm.get('ah_handicap'),
                        'away_odds': _pm.get('ah_away'),
                        'handicap_text': _pm.get('ah_handicap_text'),
                        'company_id': _pm.get('ah_company_id'),
                    }
                _ac = {k: v for k, v in _pm.items() if k.startswith('ahbd_') and v is not None}
                _bp = str(_pm.get('beidan_period') or '').strip()
                if _bp:
                    # 北单期号: 由 scripts/fetch_500_bjdc.py 命中 500 行时核定(期号+编号+队名三方一致),
                    # 全量重写时必须原样接班, 否则每次 ai_analysis 都会被抹掉。
                    _ac['beidan_period'] = _bp
                if _ac:
                    _ahbd_carry[_pfid] = _ac
        logger.info(f"亚盘历史值复用: {len(ah_data_map)} 场, 北单兜底值复用: {len(_ahbd_carry)} 场")
    except Exception as _e:
        logger.warning(f"亚盘/北单历史值载入失败(不影响主流程): {_e}")

    # 新增：初始化贝叶斯模块（球队攻防实力模型 + 概率校准器）
    team_model, calibrator = init_bayesian_modules(DB_PATH)

    for m in matches:
        # 赔率源：优先平博，fallback到马会
        ow = float(m.get('odds_pinnacle_win', 0) or 0)
        od = float(m.get('odds_pinnacle_draw', 0) or 0)
        ol = float(m.get('odds_pinnacle_loss', 0) or 0)
        odds_source = 'pinnacle'

        if not (ow > 1 and od > 1 and ol > 1):
            # 尝试用马会赔率
            ow = float(m.get('odds_hkjc_win', 0) or 0)
            od = float(m.get('odds_hkjc_draw', 0) or 0)
            ol = float(m.get('odds_hkjc_loss', 0) or 0)
            if ow > 1 and od > 1 and ol > 1:
                odds_source = 'hkjc'
            else:
                skipped += 1
                continue

        # 1. 隐含概率（去抽水）
        imp_w, imp_d, imp_l, margin = implied_from_odds(ow, od, ol)
        if imp_w is None:
            skipped += 1
            continue

        # 2. 方差自适应贝叶斯平滑 + 主场修正
        # 2. 方差自适应贝叶斯平滑 + 主场修正 + 联赛基准混合
        #    (与 train_lgbm 共用 calc_model_probs，保证 LGBM final_* 特征同源)
        league = m.get('event', '') or m.get('league', '')
        model_w, model_d, model_l, league_baseline = calc_model_probs(
            ow, od, ol, league_priors, lambda_, league)

        # 2c. 初盘→即时变化直接调整
        #     ⚠️ 存一份调整前的概率给LGBM用（LGBM训练时没吃过调整特征）
        lgbm_feat_w, lgbm_feat_d, lgbm_feat_l = model_w, model_d, model_l

        # 3. LGBM 方案C预测（先于分歧调整，以便获取分歧信号）
        lgbm_model = load_lgbm_model()
        lgbm_w, lgbm_d, lgbm_l = lgbm_feat_w, lgbm_feat_d, lgbm_feat_l  # 默认fallback
        if lgbm_model:
            if odds_source == 'hkjc':
                open_w_lgbm = m.get('odds_hkjc_open_win') or m.get('odds_hkjc_win')
                open_d_lgbm = m.get('odds_hkjc_open_draw') or m.get('odds_hkjc_draw')
                open_l_lgbm = m.get('odds_hkjc_open_loss') or m.get('odds_hkjc_loss')
            else:
                open_w_lgbm = m.get('odds_pinnacle_open_win') or m.get('odds_pinnacle_win')
                open_d_lgbm = m.get('odds_pinnacle_open_draw') or m.get('odds_pinnacle_draw')
                open_l_lgbm = m.get('odds_pinnacle_open_loss') or m.get('odds_pinnacle_loss')
            feat = extract_lgbm_features(ow, od, ol, lgbm_feat_w, lgbm_feat_d, lgbm_feat_l, margin,
                                          open_w=open_w_lgbm, open_d=open_d_lgbm, open_l=open_l_lgbm,
                                          poisson_w=m.get('poisson_win'), poisson_d=m.get('poisson_draw'), poisson_l=m.get('poisson_loss'),
                                          implied_w=m.get('implied_prob_w'), implied_d=m.get('implied_prob_d'), implied_l=m.get('implied_prob_l'),
                                          home_rank=m.get('home_rank'), away_rank=m.get('away_rank'),
                                          home_pts=m.get('home_points'), away_pts=m.get('away_points'),
                                          home_form_pts=m.get('home_form_pts'), away_form_pts=m.get('away_form_pts'),
                                          home_form_gd=m.get('home_form_gd'), away_form_gd=m.get('away_form_gd'),
                                          home_goals_3=m.get('home_goals_3'), away_goals_3=m.get('away_goals_3'),
                                          home_conceded_3=m.get('home_conceded_3'), away_conceded_3=m.get('away_conceded_3'),
                                          xg_home_3=m.get('xg_home_3'), xg_away_3=m.get('xg_away_3'),
                                          xg_home_10=m.get('xg_home_10'), xg_away_10=m.get('xg_away_10'))
            proba = predict_lgbm(lgbm_model, feat)
            if proba:
                    lgbm_w, lgbm_d, lgbm_l = proba

        # 新增：球队攻防实力Poisson预测
        # 赛前口径: 只用该场开赛日之前的数据建模 (防结果泄漏)
        ts_probs = team_strength_prediction(ts_model_exante(m.get('date','')), m.get('home_team',''), m.get('away_team',''))
        # 新增：不确定性量化 — 改用最大概率做置信度（熵公式对3分类过于严格）
        lgbm_confidence = max(lgbm_w, lgbm_d, lgbm_l)
        r_entropy, r_confidence = prediction_entropy([lgbm_feat_w, lgbm_feat_d, lgbm_feat_l])
        # lgbm_entropy 保留供分歧检测使用
        lgbm_entropy, _ = prediction_entropy([lgbm_w, lgbm_d, lgbm_l])
        # 新增：LGBM概率校准
        cal_probs = calibrate_probs([lgbm_w, lgbm_d, lgbm_l], calibrator)

        # LGBM主推方向（分歧信号用）
        lgbm_final = [lgbm_w, lgbm_d, lgbm_l]
        lgbm_dir_idx = lgbm_final.index(max(lgbm_final))
        dir_names = ['home', 'draw', 'away']
        lgbm_max_dir = dir_names[lgbm_dir_idx]

        # 模型最大值方向（分歧信号用，用调整前的原始概率）
        raw_model_probs = [lgbm_feat_w, lgbm_feat_d, lgbm_feat_l]
        model_max_dir = dir_names[raw_model_probs.index(max(raw_model_probs))]
        lgbm_disagree = (lgbm_max_dir != model_max_dir)

        #     用户经验（优化后v2）：
        #       · 升大必死99%（大幅回升 → 市场失真）
        #       · 小幅降水必死80%（公众噪音，不真实）
        #       · 大降水 → 市场真方向，不惩罚
        #       · 7倍以上 → 升降都很难开出
        #     核心：赔率大幅波动（尤其回升）说明市场不可信
        if odds_source == 'hkjc':
            open_w = float(m.get('odds_hkjc_open_win', 0) or 0)
            open_d = float(m.get('odds_hkjc_open_draw', 0) or 0)
            open_l = float(m.get('odds_hkjc_open_loss', 0) or 0)
        else:
            open_w = float(m.get('odds_pinnacle_open_win', 0) or 0)
            open_d = float(m.get('odds_pinnacle_open_draw', 0) or 0)
            open_l = float(m.get('odds_pinnacle_open_loss', 0) or 0)

        if open_w > 1 and open_d > 1 and open_l > 1:
            div_w = (ow - open_w) / open_w  # 正=回升，负=下降
            div_d = (od - open_d) / open_d
            div_l = (ol - open_l) / open_l
            cur_odds = [ow, od, ol]
            probs = [model_w, model_d, model_l]
            divs = [div_w, div_d, div_l]
            for i in range(3):
                # Rule 1: 7倍以上 → 升降都很难开出，直接70%不信任
                if cur_odds[i] >= 7.0:
                    distrust = 0.70
                else:
                    d = max(-1, min(1, divs[i]))
                    if d > 0.15:                     # 大幅回升 >15%
                        distrust = 0.40               # 高度不信任（2026-08-07调低: 0.60→0.40）
                    elif d > 0.08:                   # 中幅回升 8~15%
                        distrust = 0.22               # 中度不信任（调低: 0.30→0.22）
                    elif d > 0.04:                   # 小幅回升 4~8%
                        distrust = 0.08               # 轻度不信任（调低: 0.10→0.08）
                    elif d < -0.10:                  # 大幅降水 ≥10% → 市场真方向，不惩罚
                        distrust = 0
                    elif d < 0:                      # 小幅降水 0~-10%
                        distrust = abs(d) / 0.10 * 0.35  # 最大35%惩罚（调低: 0.50→0.35）
                    else:                            # 无变化
                        distrust = 0
                # 分歧惩罚：LGBM主推≠模型最大值方向，额外+20%
                if distrust > 0 and lgbm_disagree and d > 0:
                    distrust = min(0.95, distrust + 0.20)
                probs[i] *= max(0.05, 1 - distrust)
            # 重归一化
            t = sum(probs)
            model_w, model_d, model_l = probs[0]/t, probs[1]/t, probs[2]/t

        # ─── 硬编码概率封顶分配 ──────────────────────────
        # 2026-08-10 验证后移除: 封顶40%对未开赛清单无影响(概率均<阈值),
        # 历史场次命中率略升(50.1→50.8%), 客客客/★规则命中完全不变,
        # 方向翻转仅24/1229且全部为 平→主/客 (封顶把主客方向拉平成平)。
        # 保留代码便于追溯, 条件恒为 False 即永不执行。
        draw_boosted = False
        prob_list = [model_w, model_d, model_l]  # [H=0, D=1, A=2]
        max_val = max(prob_list)
        max_idx = prob_list.index(max_val)
        max_side = ['home', 'draw', 'away'][max_idx]
        excess = max_val - 0.40

        if False and os.environ.get('NO_CAP') != '1' and excess > 0 and lgbm_d >= 0.05:
            draw_boosted = True
            prob_list[max_idx] = 0.40  # 封顶

            if lgbm_d >= 0.40:
                # LGB平≥40%: 多余量全给平局
                prob_list[1] += excess
            elif lgbm_d >= 0.30:
                # LGB平30-39%: 多余量主要给平局
                if max_side == 'home':
                    prob_list[1] += excess * 0.60   # D得60%
                    prob_list[2] += excess * 0.40   # A得40%
                elif max_side == 'away':
                    prob_list[1] += excess * 0.50   # D得50%
                    prob_list[0] += excess * 0.50   # H得50%
                else:  # draw
                    prob_list[0] += excess * 0.70   # H得70%
                    prob_list[2] += excess * 0.30   # A得30%
            else:
                # LGB平24-29%: 多余量主要给对面（最小值方）
                if max_side == 'home':
                    prob_list[1] += excess * 0.20   # D得20%
                    prob_list[2] += excess * 0.80   # A得80%
                elif max_side == 'away':
                    prob_list[1] += excess * 0.02   # D得2%
                    prob_list[0] += excess * 0.98   # H得98%
                else:  # draw
                    prob_list[0] += excess * 0.80   # H得80%
                    prob_list[2] += excess * 0.20   # A得20%

            # 各自不超过39%检查
            for i in range(3):
                if i != max_idx and prob_list[i] > 0.39:
                    overflow = prob_list[i] - 0.39
                    prob_list[i] = 0.39
                    other = [j for j in range(3) if j != max_idx and j != i][0]
                    prob_list[other] += overflow

            t = sum(prob_list)
            model_w, model_d, model_l = prob_list[0]/t, prob_list[1]/t, prob_list[2]/t

        # ─── 硬编码平局衡量（Draw Confidence）───────────────
        # 基于1512场训练数据统计规律:
        #   · LGB draw≥34% → 71%平局率 / ≥36% → 84%
        #   · LGB-Poisson分歧≥6% → 50%平局率 / ≥10% → 57%
        #   · LGB推平(draw为最大值) → 70%平局率
        #   · 组合: d≥32%+分歧≥6% → 63% | d≥34%+分歧≥4% → 73%
        #   · Pin draw↓ + d≥32%+分歧≥6% → 66%
        draw_conf = {'score': 0, 'signal': 'none', 'diff_lgb_poisson': 0}

        # 1) LGB draw概率评分（最强单一信号）
        if lgbm_d >= 0.36:
            draw_conf['score'] += 30
        elif lgbm_d >= 0.34:
            draw_conf['score'] += 25
        elif lgbm_d >= 0.32:
            draw_conf['score'] += 20
        elif lgbm_d >= 0.30:
            draw_conf['score'] += 10
        elif lgbm_d < 0.28:
            draw_conf['score'] -= 5

        # 2) LGB-Poisson分歧评分（次强信号）
        diff_lgb_poisson = lgbm_d - model_d
        draw_conf['diff_lgb_poisson'] = diff_lgb_poisson
        if diff_lgb_poisson >= 0.10:
            draw_conf['score'] += 25
        elif diff_lgb_poisson >= 0.08:
            draw_conf['score'] += 18
        elif diff_lgb_poisson >= 0.06:
            draw_conf['score'] += 12
        elif diff_lgb_poisson >= 0.04:
            draw_conf['score'] += 8
        elif diff_lgb_poisson >= 0.02:
            draw_conf['score'] += 3

        # 3) Pinnacle draw赔率变化
        if open_d > 1 and od > 1:
            draw_chg = (od - open_d) / open_d
            if draw_chg < 0:           # 赔率下降→市场看好平局
                draw_conf['score'] += 10
            elif draw_chg > 0.08:      # 大幅回升→市场不看好
                draw_conf['score'] -= 5

        # ─── LGB推平时三向再分配 ────────────────────
        # 当LGB认为平局最可能时，模型三向趋于均值分布
        # 将优势方的多余置信度转移给弱势方（和少量draw）
        if lgbm_max_dir == 'draw':
            h_vs_a_diff = abs(model_w - model_l)
            if h_vs_a_diff >= 0.06:  # 主客明显不平衡
                transfer = min(0.04, h_vs_a_diff * 0.3)
                to_underdog = transfer * 0.75  # 75%→弱势方
                to_draw = transfer * 0.25      # 25%→draw
                if model_w > model_l:
                    model_w -= transfer
                    model_l += to_underdog
                else:
                    model_l -= transfer
                    model_w += to_underdog
                model_d += to_draw

        # 4. LGBM 推荐方向（主推，取最大值）
        # 只有当LGB认为平局≥模型时（分歧≥0）才向LGB靠拢
        # 如果分歧为负，说明模型已给出更高平局概率，维持原值
        if draw_conf['score'] >= 50 and diff_lgb_poisson > 0:
            draw_conf['signal'] = 'strong'
            blend = 0.50  # 强信号：大幅向LGB靠拢
            boosted_d = model_d * (1 - blend) + lgbm_d * blend
            # 不设上限，让draw有机会从第三→第二
            remaining = 1 - boosted_d
            other_total = model_w + model_l
            if other_total > 0:
                model_w = model_w / other_total * remaining
                model_l = model_l / other_total * remaining
            model_d = boosted_d
        elif draw_conf['score'] >= 35 and diff_lgb_poisson > 0:
            draw_conf['signal'] = 'moderate'
            blend = 0.35
            boosted_d = model_d * (1 - blend) + lgbm_d * blend
            remaining = 1 - boosted_d
            other_total = model_w + model_l
            if other_total > 0:
                model_w = model_w / other_total * remaining
                model_l = model_l / other_total * remaining
            model_d = boosted_d
        elif draw_conf['score'] >= 50:
            # 高分但负分歧：不调整概率，仅标记strong信号
            draw_conf['signal'] = 'strong'
        elif draw_conf['score'] >= 35:
            draw_conf['signal'] = 'moderate'

        # 4. LGBM 推荐方向（主推，取最大值）
        lgbm_dir_cn, lgbm_dir_en, lgbm_dir_prob = max_direction(lgbm_w, lgbm_d, lgbm_l)
        # 模型概率方向（取最大值，2026-08-15 从中间值改为最大值）
        model_dir_cn, model_dir_en, model_dir_prob = max_direction(model_w, model_d, model_l)

        # 4. 最大概率值
        max_prob_val = max(model_w, model_d, model_l)

        # 比分 → 实际结果方向
        score_raw = m.get('score', '')
        score_parts = score_raw.split('-')
        if len(score_parts) == 2 and score_parts[0].strip().isdigit() and score_parts[1].strip().isdigit():
            sh, sa = int(score_parts[0]), int(score_parts[1])
            actual = 'home' if sh > sa else ('draw' if sh == sa else 'away')
        else:
            actual = ''
        hit_which = ''
        if actual and actual == model_dir_en and actual == lgbm_dir_en:
            hit_which = 'LM'
        elif actual and actual == model_dir_en:
            hit_which = 'M'
        elif actual and actual == lgbm_dir_en:
            hit_which = 'L'
        actual_cn = ''
        if actual == 'home': actual_cn = '胜'
        elif actual == 'draw': actual_cn = '和'
        elif actual == 'away': actual_cn = '负'
        hit = f'{hit_which}·{actual_cn}✓' if hit_which else ('✘' if actual else '')

        # 8. 赔率对比数据（开盘 vs 即时）
        comparison = {}
        if ow > 1 and od > 1 and ol > 1:
            if odds_source == 'hkjc':
                op_w = float(m.get('odds_hkjc_open_win', 0) or 0)
                op_d = float(m.get('odds_hkjc_open_draw', 0) or 0)
                op_l = float(m.get('odds_hkjc_open_loss', 0) or 0)
            else:
                op_w = float(m.get('odds_pinnacle_open_win', 0) or 0)
                op_d = float(m.get('odds_pinnacle_open_draw', 0) or 0)
                op_l = float(m.get('odds_pinnacle_open_loss', 0) or 0)
            if op_w > 1 and op_d > 1 and op_l > 1:
                pct_w = (ow - op_w) / op_w * 100
                pct_d = (od - op_d) / op_d * 100
                pct_l = (ol - op_l) / ol * 100
                comparison = {
                    'open': [round(op_w,2), round(op_d,2), round(op_l,2)],
                    'current': [round(ow,2), round(od,2), round(ol,2)],
                    'div_pct': [round(pct_w,1), round(pct_d,1), round(pct_l,1)],
                    'source': odds_source,
                }

        # 8b. 备查列：读另一家公司的赔率（双向对比）
        pin_comparison = {}
        if odds_source == 'pinnacle':
            # 主源平博，备查阅马会
            pw = float(m.get('odds_hkjc_win', 0) or 0)
            pd = float(m.get('odds_hkjc_draw', 0) or 0)
            pl = float(m.get('odds_hkjc_loss', 0) or 0)
            p_label = 'hkjc'
        else:
            # 主源马会，备查阅平博
            pw = float(m.get('odds_pinnacle_win', 0) or 0)
            pd = float(m.get('odds_pinnacle_draw', 0) or 0)
            pl = float(m.get('odds_pinnacle_loss', 0) or 0)
            p_label = 'pinnacle'
        if pw > 1 and pd > 1 and pl > 1:
            if p_label == 'hkjc':
                hop_w = float(m.get('odds_hkjc_open_win', 0) or 0)
                hop_d = float(m.get('odds_hkjc_open_draw', 0) or 0)
                hop_l = float(m.get('odds_hkjc_open_loss', 0) or 0)
            else:
                hop_w = float(m.get('odds_pinnacle_open_win', 0) or 0)
                hop_d = float(m.get('odds_pinnacle_open_draw', 0) or 0)
                hop_l = float(m.get('odds_pinnacle_open_loss', 0) or 0)
            if hop_w > 1 and hop_d > 1 and hop_l > 1:
                pct_w = (pw - hop_w) / hop_w * 100
                pct_d = (pd - hop_d) / hop_d * 100
                pct_l = (pl - hop_l) / pl * 100
                pin_comparison = {
                    'open': [round(hop_w,2), round(hop_d,2), round(hop_l,2)],
                    'current': [round(pw,2), round(pd,2), round(pl,2)],
                    'div_pct': [round(pct_w,1), round(pct_d,1), round(pct_l,1)],
                    'source': p_label,
                }

        # ─── 统一信号 (2026-09-24: 原 ⚡权重 / ⚠️低置信 / 🚩高置信 三记号合并为 1 个信号) ──
        # 实测 n=4764 完赛(2026-09-24), 命中=主推方向正确:
        #   🟢强跟 = LGBM最大值≥45% 且 模型同向≥40%   → 命中 73.4% (n=919)
        #                                                            (原门槛 53% 时 🟢 仅 63 场, 样本过少; 0.45~0.53 段实测仍为正 edge)
        #   🟡中性 = 0.40 ≤ LGBM最大值 < 0.45         → 命中 53.9% (n=1250, ROI 略负)
        #   🔴避雷 = LGBM最大值 < 0.40                → 命中 41.8% (n=2592)
        #            其中 主推方向赔率<1.5 是硬雷: 52.4% vs 隐含69.4% (-17.1pp, n=21)
        # 旧 ⚡(weight≥1.14 且 模型=TS 同向): 1108 场 48.3% / ROI -7.0% ≈ 价格, 无独立信息 → 并入本信号
        warning = ''
        try:
            lmax = max(lgbm_w, lgbm_d, lgbm_l)
            ldir_idx = [lgbm_w, lgbm_d, lgbm_l].index(lmax)
            raw_vals = sorted([lgbm_feat_w, lgbm_feat_d, lgbm_feat_l], reverse=True)
            gap = raw_vals[0] - raw_vals[1]

            model_val = [model_w, model_d, model_l][ldir_idx]
            if lmax >= 0.45 and model_val >= 0.40:
                warning = '🟢'
            elif lmax >= 0.40:
                warning = '🟡'
            else:
                warning = '🔴'
        except Exception:
            pass

        # 统一时间格式: 北单 "07-15 02:45" → "2026-07-15 02:45"
        raw_date = m.get('date', '')
        raw_time = m.get('match_time', '')
        if raw_time and re.match(r'^\d{4}-\d{2}-\d{2}\s', raw_time):
            # HKJC: "2026-07-15 03:00" 直接用
            norm_time = raw_time
        elif raw_time and raw_date and len(raw_date) >= 4:
            # 北单: "07-15 02:45" → prepend year from date
            parts = raw_time.split(' ', 1)
            if len(parts) == 2:
                if re.match(r'^\d{4}-\d{2}-\d{2}$', raw_date):
                    norm_time = raw_date[:4] + '-' + raw_time
                else:
                    # raw_date 可能是 "07-12"（无年份），用当年
                    norm_time = datetime.now().strftime('%Y') + '-' + raw_time
            else:
                norm_time = raw_time
        else:
            norm_time = raw_time or raw_date

        # 亚盘数据查找
        fid_str = str(m.get('fid', ''))
        ah = ah_data_map.get(fid_str, {}) if ah_data_map else {}

        results.append({
            'fid': m.get('fid', ''),
            'date': raw_date,
            'match_time': norm_time,
            'event': m.get('event', ''),
            'home_team': m.get('home_team', ''),
            'away_team': m.get('away_team', ''),
            'score': score_raw,
            'hit': hit,
            'source': m.get('source', 'beidan'),
            'beidan_no': m.get('beidan_no', ''),
            'jingcai_no': m.get('jingcai_no', ''),
            'odds_source': odds_source,
            'odds_win': round(ow, 2),
            'odds_draw': round(od, 2),
            'odds_loss': round(ol, 2),
            'margin': round(margin, 4),
            'model_win': round(model_w, 4),
            'model_draw': round(model_d, 4),
            'model_loss': round(model_l, 4),
            'raw_model_win': round(lgbm_feat_w, 4),
            'raw_model_draw': round(lgbm_feat_d, 4),
            'raw_model_loss': round(lgbm_feat_l, 4),
            'open_win_pin': round(open_w, 2) if open_w > 1 else 0,
            'open_draw_pin': round(open_d, 2) if open_d > 1 else 0,
            'open_loss_pin': round(open_l, 2) if open_l > 1 else 0,
            'lgbm_prediction': lgbm_dir_en,      # LGBM方向（主推）
            'lgbm_prediction_cn': lgbm_dir_cn,
            'lgbm_prediction_prob': round(lgbm_dir_prob, 4),
            'prediction': lgbm_dir_en,           # 兼容别名（同lgbm_prediction）
            'prediction_cn': lgbm_dir_cn,
            'prediction_prob': round(lgbm_dir_prob, 4),
            'model_prediction': model_dir_en,    # 模型最大概率方向（2026-08-15 从中间值改最大）
            'model_prediction_cn': model_dir_cn,
            'model_prediction_prob': round(model_dir_prob, 4),
            'draw_boosted': draw_boosted,
            'draw_confidence': round(draw_conf['score']),
            'draw_signal': draw_conf['signal'],
            'diff_lgb_poisson': round(draw_conf['diff_lgb_poisson'], 4),
            'lgbm_win': round(lgbm_w, 4),
            'lgbm_draw': round(lgbm_d, 4),
            'lgbm_loss': round(lgbm_l, 4),
            'comparison': comparison,
            'pin_comparison': pin_comparison,
            'league_baseline': league_baseline,
            'league': m.get('league') or m.get('event', ''),   # 2026-09-24: 源数据只有 event(联赛名), league 全空 → event 兜底
            'home_rank': m.get('home_rank', 0),
            'away_rank': m.get('away_rank', 0),
            'home_pts': m.get('home_pts', 0),
            'away_pts': m.get('away_pts', 0),
            'home_form_pts': m.get('home_form_pts', 0),
            'away_form_pts': m.get('away_form_pts', 0),
            'home_form_gd': m.get('home_form_gd', 0),
            'away_form_gd': m.get('away_form_gd', 0),
            'warning': warning,
            'ts_win': ts_probs[0] if ts_probs else None,
            'ts_draw': ts_probs[1] if ts_probs else None,
            'ts_loss': ts_probs[2] if ts_probs else None,
            'ts_cutoff': str(m.get('date', ''))[:10] if ts_probs else None,
            'lgbm_entropy': lgbm_entropy,
            'lgbm_confidence': lgbm_confidence,
            'raw_entropy': r_entropy,
            'raw_confidence': r_confidence,
            'cal_win': cal_probs[0] if cal_probs else None,
            'cal_draw': cal_probs[1] if cal_probs else None,
            'cal_loss': cal_probs[2] if cal_probs else None,
            # 价值投注检测
            'value_bets': _compute_value_bets(cal_probs if cal_probs else [lgbm_w, lgbm_d, lgbm_l], comparison, pin_comparison),
            'best_value': _get_best_value(cal_probs if cal_probs else [lgbm_w, lgbm_d, lgbm_l], comparison, pin_comparison),
            # 真edge 选号 (2026-09-24 方案②): 去水+市场融合, 真edge≥0.03 ∧ TS同向
            'true_value': _get_true_value(cal_probs if cal_probs else [lgbm_w, lgbm_d, lgbm_l], comparison, pin_comparison, ts_probs),
            # 亚盘
            'ah_open_home': ah.get('open_home_odds'),
            'ah_open_handicap': ah.get('open_handicap'),
            'ah_open_away': ah.get('open_away_odds'),
            'ah_open_handicap_text': ah.get('open_handicap_text'),
            'ah_home': ah.get('home_odds'),
            'ah_handicap': ah.get('handicap'),
            'ah_away': ah.get('away_odds'),
            'ah_handicap_text': ah.get('handicap_text'),
            'ah_company_id': ah.get('company_id'),
            # 北单兜底（500.com 让球胜平负/胜负过关，独立字段不参与规则）— 从上一轮结果 carry-over
            **(_ahbd_carry.get(fid_str, {})),
            # 近期战绩
            'stats': None,
        })

    logger.info(f"分析完成: {len(results)} 场 (跳过 {skipped} 场无赔率)")

    # ─── 赛后统计获取（并行优化） ──────────────────────
    if results and not os.environ.get('GITHUB_ACTIONS'):
        from concurrent.futures import ThreadPoolExecutor, as_completed
        miss_fids = []
        for r in results:
            fid_str = str(r.get('fid', ''))
            raw = stats_cache.get(fid_str)
            if raw:
                r['stats'] = _format_stats(raw)
                stats_hit[0] += 1
                stats_hit[1] += 1
            else:
                stats_hit[0] += 1
                miss_fids.append((r, fid_str))
        
        if miss_fids:
            logger.info(f"  即时抓取 {len(miss_fids)}/{stats_hit[0]} 场H2H/战绩...")
            def _fetch_one(r, fid_str):
                try:
                    stats = fetch_match_stats(fid_str)
                    if stats and (stats.get('h2h') or stats.get('home_form') or stats.get('away_form')):
                        r['stats'] = _format_stats(stats)
                        stats_cache[fid_str] = stats
                        return True
                except:
                    pass
                r['stats'] = None
                stats_cache[fid_str] = None
                return False
            
            with ThreadPoolExecutor(max_workers=15) as pool:  # 5→15 提速3x
                futs = {pool.submit(_fetch_one, r, fid_str): fid_str for r, fid_str in miss_fids}
                done_ok = 0
                for fut in as_completed(futs):
                    if fut.result():
                        done_ok += 1
                logger.info(f"  即时抓取完成: {done_ok}/{len(miss_fids)} 场成功, 缓存已更新")
            
            # 保存回缓存文件
            _save_stats_cache(stats_cache)
        
        if stats_hit[0] > 0:
            logger.info(f"近期战绩: {stats_hit[1]}/{stats_hit[0]} 场来自缓存 ({stats_hit[1]*100//stats_hit[0]}%)")
    else:
        # 无数据，全部设为 None
        for r in (results or []):
            r['stats'] = None
    
    # ─── 亚盘预测第二遍（需要 stats 中的对赛数据） ──
    ah_predicted = 0
    h2h_used = 0
    for r in results:
        if r.get('ah_handicap') is None and r.get('ah_open_handicap') is not None:
            h_v = r.get('ah_open_handicap')
        else:
            h_v = r.get('ah_handicap')
        if h_v is None:
            continue
        h2h = None
        if r.get('stats') and r['stats'].get('h2h'):
            h2h = r['stats']['h2h']
            h2h_used += 1
        ah_r = compute_ah_probs(
            team_model,
            r.get('home_team', ''), r.get('away_team', ''),
            home_form_pts=r.get('home_form_pts', 0) or 0,
            away_form_pts=r.get('away_form_pts', 0) or 0,
            home_rank=r.get('home_rank', 0) or 0,
            away_rank=r.get('away_rank', 0) or 0,
            handicap_value=h_v,
            h2h_stats=h2h,
        )
        if ah_r:
            r['ah_home_covers_prob'] = ah_r[0]
            r['ah_push_prob'] = ah_r[1]
            r['ah_away_covers_prob'] = ah_r[2]
            r['ah_pred_desc'] = ah_r[3]
            ah_predicted += 1
    if ah_predicted:
        extra = '+对赛' if h2h_used else ''
        logger.info(f"亚盘预测: {ah_predicted} 场 (泊松+战绩+排名{extra})")
    
    return results

# ─── 前端生成 ──────────────────────────────────────

def generate_frontend(results: List[Dict]):
    """生成docs/目录下的前端文件"""
    os.makedirs(DOCS_DIR, exist_ok=True)
    os.makedirs(os.path.join(DOCS_DIR, 'data'), exist_ok=True)

    # 按实际比赛日期分组（从match_time提取，而非文件日期）
    by_date = defaultdict(list)
    today_str = datetime.now().strftime('%Y-%m-%d')
    for r in results:
        mt = r.get('match_time', '')
        if mt and len(mt) >= 10:
            base_date = mt[:10]
            # 凌晨比赛(00:00-12:00): 仅当match_time日期<今天时才推下一天
            # 即源站将21日凌晨归到20号页面(20<21)才推，已正确标注21号的不动
            # 已完赛(score非空)场次绝不推后 — 开球时间已定，推后会误入复盘窗口
            sc = (r.get('score') or '').strip()
            if len(mt) >= 16 and base_date < today_str and not sc:
                try:
                    h = int(mt[11:13])
                    if h < 7:
                        new_date = (datetime.strptime(base_date, '%Y-%m-%d') + timedelta(days=1)).strftime('%Y-%m-%d')
                        # 同步更新match_time日期字段，让前端时间显示与分组一致
                        r['match_time'] = mt.replace(base_date, new_date, 1)
                        base_date = new_date
                except:
                    pass
            r['date'] = base_date
        by_date[r['date']].append(r)

    dates = sorted(by_date.keys(), reverse=True)
    all_counts = sum(len(v) for v in by_date.values())

    # 构建输出JSON
    # 统计命中率
    hit_count = sum(1 for r in results if r.get('hit', '').find('✓') > -1)
    total_scored = hit_count + sum(1 for r in results if r.get('hit') == '✘')
    hit_rate = round(hit_count / total_scored, 3) if total_scored > 0 else 0.0

    output = {
        'generated_at': datetime.now(timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S'),
        'total_matches': all_counts,
        'date_range': f"{min(dates)} ~ {max(dates)}" if dates else '无数据',
        'hit_count': hit_count,
        'total_scored': total_scored,
        'hit_rate': hit_rate,
        'daily_stats': [],
        'matches': results,
    }
    for d in dates:
        ms = by_date[d]
        output['daily_stats'].append({
            'date': d,
            'count': len(ms),
        })

    # 写入 results.json
    # H2H 一致性影子标记 (2026-11-17): LGBM 方向 vs 对赛净胜球方向
    #   仅展示层字段, 不进星级/不过滤/不改账本口径; 跟踪 1-2 周后再评估
    #   历史基准: 同向 58.8% (n=922) / 反向 44.0% (n=475), 差 14.8pp
    _tag_n = {'同向主': 0, '同向客': 0, '反向主': 0, '反向客': 0}
    for match in results:
        tag = _h2h_consistency_tag(match)
        match['h2h_consistency'] = tag
        if tag:
            _tag_n[tag] += 1
    logger.info(f"H2H 一致性影子标记: {sum(_tag_n.values())} 场 {_tag_n}")

    rp = os.path.join(DOCS_DIR, 'data', 'results.json')
    with open(rp, 'w', encoding='utf-8') as f:
        json.dump(_slim_for_export(output), f, ensure_ascii=False, separators=(',', ':'))
    logger.info(f"结果 → {rp} ({all_counts} 场)")

    # 5. 比赛重要性权重 (Week 3)
    now = datetime.now()
    for match in results:
        weight = 1.0

        # 5a. 联赛等级系数
        league = match.get('event', '') or match.get('league', '')
        tier = _get_tier(league)
        if tier >= 4.5:
            tier_coef = 0.80
        elif tier >= 4.0:
            tier_coef = 0.85
        elif tier >= 3.0:
            tier_coef = 0.90
        elif tier >= 2.0:
            tier_coef = 0.95
        else:
            tier_coef = 1.00
        weight *= tier_coef

        # 5b. 赛程紧迫系数
        mt = match.get('match_time', '')
        days_until = 999
        try:
            mt_dt = datetime.strptime(mt[:10], '%Y-%m-%d')
            days_until = (mt_dt - now.replace(hour=0, minute=0, second=0, microsecond=0)).days
        except (ValueError, IndexError):
            pass
        if days_until >= 999:  # 无法解析 → 低频
            urg_coef = 0.90
        elif days_until < 0:  # 已完结 → 低频（不上紧迫加成）
            urg_coef = 0.90
        elif days_until <= 1:  # 今天/明天
            urg_coef = 1.20
        elif days_until <= 3:
            urg_coef = 1.15
        elif days_until <= 7:
            urg_coef = 1.00
        elif days_until <= 14:
            urg_coef = 0.95
        else:  # >14天
            urg_coef = 0.90
        weight *= urg_coef

        # 取整到 .00
        weight = round(weight, 2)
        match['importance_weight'] = weight
        match['low_priority'] = weight < 0.80

        # 应用到Kelly
        bv = match.get('best_value')
        if bv and bv.get('kelly'):
            bv['kelly_weighted'] = round(bv['kelly'] * weight, 4)

    # 回写 results.json（权重字段）
    with open(os.path.join(DOCS_DIR, 'data', 'results.json'), 'w', encoding='utf-8') as f:
        json.dump(_slim_for_export(output), f, ensure_ascii=False, separators=(',', ':'))

    # 回写 lgbm_win/draw/loss（模型概率独立列，2026-08-19 与 poisson_* 语义分离）
    # poisson_* 列保留给真正的泊松模型输出；LGBM 模型概率写入 lgbm_*，避免列名误导
    try:
        import sqlite3 as _sq
        _conn = _sq.connect(DB_PATH)
        # 性能: match_id 只有部分索引(idx_pp_match_id 带 WHERE), 逐条 UPDATE 会全表扫
        # 10230 场 → 53s; 补普通索引后同一段 0.1s。
        _conn.execute('CREATE INDEX IF NOT EXISTS idx_pp_mid ON poisson_predictions(match_id)')
        _n = 0
        for _m in results:
            _fid = _m.get('fid')
            _mw = _m.get('model_win')
            _md = _m.get('model_draw')
            _ml = _m.get('model_loss')
            if _fid is None or not all(isinstance(x, (int, float)) for x in (_mw, _md, _ml)):
                continue
            _cur = _conn.execute(
                'UPDATE poisson_predictions SET lgbm_win=?, lgbm_draw=?, lgbm_loss=? '
                'WHERE match_id=? AND lgbm_win IS NULL',
                (round(float(_mw), 6), round(float(_md), 6), round(float(_ml), 6), str(_fid)),
            )
            _n += _cur.rowcount
        _conn.commit()
        _conn.close()
        if _n:
            logger.info(f"校准数据回写: 新增 {_n} 场 model 概率 → lgbm_win/draw/loss")
    except Exception as _e:
        logger.warning(f"校准数据回写失败: {_e}")

    # 4. 球队相似度匹配 (Week 2) — 在最终写回后跑，不被覆盖
    try:
        import team_similarity
        team_similarity.run()
    except Exception as e:
        import traceback
        logger.warning("球队相似度匹配失败: %s\n%s", e, traceback.format_exc())

    # ─── index.html ──────────────────────────
    html = '''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta http-equiv="Cache-Control" content="no-cache, no-store, must-revalidate">
<meta http-equiv="Pragma" content="no-cache">
<meta http-equiv="Expires" content="0">
<title>足彩价值看板</title>
<link rel="stylesheet" href="style.css?v=20261008c">
<script src="script.js?v=20261008c"></script>
</head>
<body>
<div class="container">
  <header>
    <h1>⚽ 足彩价值看板</h1>
    <div class="meta">
      <span id="updateTime">加载中...</span>
      <span id="matchCount">—</span>
    </div>
    <div class="controls">
      <select id="dateFilter" onchange="applyFilters()">
        <option value="all">全部日期</option>
      </select>
      <select id="sourceFilter" onchange="applyFilters()">
        <option value="all">全部来源</option>

        <option value="jingcai">竞彩</option>
        <option value="beidan">北单</option>
      </select>
      <select id="dirFilter" onchange="applyFilters()">
        <option value="all">全部方向组合</option>
        <option value="home-home">主主</option>
        <option value="home-draw">主和</option>
        <option value="home-away">主客</option>
        <option value="draw-home">和主</option>
        <option value="draw-draw">和和</option>
        <option value="draw-away">和客</option>
        <option value="away-home">客主</option>
        <option value="away-draw">客和</option>
        <option value="away-away">客客</option>
      </select>
      <select id="sortBy" onchange="applyFilters()">
        <option value="time">按时间</option>
        <option value="odds">按赔率</option>
      </select>
      <button id="refreshBtn" onclick="location.reload()">🔄 刷新</button>
      <span id="warnToggle" class="warn-filter-btn" onclick="toggleWarnFilter()" title="仅显示 LGBM 低置信(⚠️) 场次">⚠️ 全部</span>
      <span id="valueToggle" class="warn-filter-btn" onclick="toggleValueFilter()" title="仅显示有价值投注的比赛">💰 全部</span>
      <span id="impToggle" class="warn-filter-btn" onclick="toggleImportantFilter()" title="仅显示高重要性比赛">⚡ 全部</span>
      <span id="hitRate" class="meta-hit"></span>
      <span id="valueStats"></span>
    </div>
  </header>
  <div id="loading">加载中...</div>
  <div id="table-wrap" style="display:none">
    <table id="matchTable">
      <thead>
        <tr>
          <th data-sort="time">时间</th>
          <th data-sort="league">赛事</th>
          <th>编号</th>
          <th>主队</th>
          <th>比分</th>
          <th>客队</th>
          <th>相似历史</th>
          <th>方向</th>
          <th>命中</th>
          <th>赔率(欧/亚)</th>
          <th>模型/LGBM</th>
        </tr>
      </thead>
      <tbody id="matchBody"></tbody>
    </table>
  </div>
  <!-- 投注追踪器 -->
  <div id="betTracker" style="display:none">
    <h3>📋 投注记录</h3>
    <div id="betSummary"></div>
    <table id="betTable">
      <thead><tr><th>时间</th><th>比赛</th><th>方向</th><th>赔率</th><th>注额</th><th>结果</th><th>盈亏</th><th></th></tr></thead>
      <tbody id="betTableBody"></tbody>
    </table>
  </div>

  <!-- 投注弹窗 -->
  <div id="betModal">
    <div class="modal-content">
      <span class="modal-close" onclick="closeBetModal()">&times;</span>
      <h3>💰 确认投注</h3>
      <p><label>比赛:</label> <span id="bmMatch"></span></p>
      <p><label>方向:</label> <span id="bmOutcome"></span></p>
      <p><label>赔率:</label> <span id="bmOdds"></span></p>
      <p><label>Kelly建议:</label> <span id="bmKelly" style="color:#2563eb;font-weight:600"></span></p>
      <p><label>注额:</label> <input type="number" id="bmStake" step="0.1" min="0" style="width:80px;padding:4px 8px;border:1px solid #ccc;border-radius:4px"></p>
      <div class="modal-actions">
        <button onclick="confirmBet()" style="background:#2563eb;color:#fff;border:none;padding:8px 20px;border-radius:6px;cursor:pointer;font-weight:600">确认投注</button>
        <button onclick="closeBetModal()" style="background:#e5e7eb;color:#333;border:none;padding:8px 20px;border-radius:6px;cursor:pointer;margin-left:8px">取消</button>
      </div>
    </div>
  </div>
</div>
</body>
</html>'''
    # 缓存号动态化: 按 script.js/style.css 内容哈希生成 → 只有内容变化才换号, 避免
    # 生成器每次用硬编码旧值覆盖 index.html 导致手机一直吃旧 script.js 缓存
    try:
        _h = hashlib.md5()
        for _p in (os.path.join(SCRIPT_DIR, 'script.js'),
                   os.path.join(DOCS_DIR, 'style.css')):
            if os.path.exists(_p):
                with open(_p, 'rb') as _f:
                    _h.update(_f.read())
        _fv = _h.hexdigest()[:8]
    except Exception as _e:
        logger.warning(f"缓存号生成失败, 沿用默认: {_e}")
        _fv = '20261008c'
    html = html.replace('20261008c', _fv)
    if V1_EMIT:  # 旧版看板撤除第1步: 停生成
        with open(os.path.join(DOCS_DIR, 'index.html'), 'w', encoding='utf-8') as f:
            f.write(html)

    # ─── style.css ──────────────────────────
    css = '''*{margin:0;padding:0;box-sizing:border-box}
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;background:#f0f2f5;color:#1a2332;min-height:100vh}
.container{max-width:1400px;margin:0 auto;padding:16px}
header{background:linear-gradient(135deg,#2563eb,#1d4ed8);border-radius:12px;padding:20px 24px;margin-bottom:16px;color:#fff}
h1{font-size:22px;color:#fff;margin-bottom:8px}
.meta{display:flex;gap:20px;font-size:13px;color:#d0d8ff;flex-wrap:wrap}
.meta span{background:rgba(255,255,255,0.15);padding:4px 12px;border-radius:6px;color:#fff}
.controls{display:flex;gap:10px;margin-top:10px;flex-wrap:wrap}
.controls select,.controls button{background:#fff;color:#1a2332;border:1px solid #d0d4dc;border-radius:6px;padding:6px 12px;font-size:13px;cursor:pointer}
.controls button{background:#2563eb;border-color:#2563eb;color:#fff;font-weight:600}
.controls button:hover{background:#1d4ed8}
.meta-hit{background:#fff;border:1px solid #d0d4dc;border-radius:6px;padding:6px 12px;font-size:13px;color:#2563eb;font-weight:600}
#loading{text-align:center;padding:40px;color:#667788;font-size:16px}
#table-wrap{overflow-x:auto;-webkit-overflow-scrolling:touch}
#table-wrap::before{content:'← 左右滑动查看更多 →';display:block;text-align:center;font-size:11px;color:#8899aa;padding:4px 0}
table{width:100%;border-collapse:collapse;font-size:13px}
th{background:#f8f9fb;padding:8px 10px;text-align:left;font-weight:600;color:#556677;border-bottom:2px solid #d0d4dc;cursor:pointer;white-space:nowrap;user-select:none}
th:hover{color:#2563eb}
td{padding:8px 10px;border-bottom:1px solid #e8ecf0;white-space:nowrap}
tr:hover{background:#f0f6ff}
.team-name{font-weight:600;color:#1a2332}
.vs{color:#8899aa;padding:0 4px}
.odds-cell{font-variant-numeric:tabular-nums}
.lgbm-cell{font-variant-numeric:tabular-nums}
.lgbm-prob{margin-top:4px;padding-top:3px;border-top:1px solid #e0e4e8;font-size:11px;color:#2563eb;text-align:center}
.lgbm-sub{margin-top:4px;padding-top:3px;border-top:1px solid #e0e4e8;font-size:11px;color:#d97706;text-align:center}
.odds-val{display:inline-block;min-width:48px;text-align:center;padding:1px 4px;border-radius:3px;font-size:12px}
.odds-w{color:#16a34a}
.odds-d{color:#d97706}
.odds-l{color:#dc2626}
.dir-home{color:#16a34a;font-weight:700}
.dir-draw{color:#d97706;font-weight:700}
.dir-away{color:#dc2626;font-weight:700}
.dir-wait{color:#8899aa}
.tag{display:inline-block;padding:1px 6px;border-radius:3px;font-size:11px;background:#e8ecf0;color:#556677}
.tag-beidan{background:#dbeafe;color:#2563eb}
.tag-jingcai{background:#fef3c7;color:#d97706}
.tag-beidan_jingcai{background:linear-gradient(135deg,#dbeafe 50%,#fef3c7 50%);color:#2563eb;border:1px solid #d97706}
.hit-yes{color:#16a34a;font-weight:700;font-size:1.1em;text-align:center}
.hit-no{color:#dc2626;font-weight:700;font-size:1.1em;text-align:center}
.score-cell{text-align:center}
.score-cell span{display:inline-block;padding:1px 8px;border-radius:3px;font-size:12px;background:#dbeafe;color:#2563eb;font-weight:600}
.form-cell{font-size:0;padding:8px 6px;text-align:center;line-height:1.2}
.form-icons{font-size:13px;letter-spacing:1px;white-space:nowrap}
/* 合并赔率列 */
.odds-combined{font-size:11px;line-height:1.7;white-space:nowrap}
.odds-combined .oc-line{display:flex;gap:4px;align-items:center}
.odds-combined .oc-label{display:inline-block;width:14px;color:#8899aa;font-size:10px;text-align:right}
.odds-combined .oc-bd-rang{color:#c2410c;font-weight:700}
.odds-combined .oc-bd-guo{color:#0e7490;font-weight:700}
.odds-combined .oc-open{color:#8899aa}
.odds-combined .oc-cur{color:#1a2332;font-weight:500}
.odds-combined .oc-div{font-size:10px}
.odds-combined .oc-pct-down{color:#dc2626;font-weight:600}
.odds-combined .oc-pct-up{color:#16a34a;font-weight:600}
.odds-combined .oc-pct-flat{color:#8899aa}
.odds-combined .oc-sep{color:#c0c4cc;margin:0 1px}
.oc-source{font-size:10px;color:#667788;margin:2px 0 1px;font-weight:600}
.oc-source-hkjc{color:#92400e}
.oc-sep-line{height:1px;background:#e0e4e8;margin:4px 0}
.odds-combined .oc-pred{color:#2563eb;font-size:10px;font-weight:600}
.ah-pred-inline{color:#2563eb;font-size:10px;font-weight:600}
.ah-hit-dir{color:#7c3aed;font-size:10px;font-weight:600;margin-left:2px}
.warn-badge{display:inline-block;margin-left:3px;vertical-align:middle}
.warn-badge .sig-strong{cursor:help;font-size:12px;color:#16a34a}
.warn-badge .sig-mid{cursor:help;font-size:12px;margin-left:1px;color:#ca8a04}
.warn-badge .sig-weak{cursor:help;font-size:12px;margin-left:1px;color:#dc2626}
.warn-filter-btn{cursor:pointer;padding:3px 8px;border-radius:4px;color:#666;font-size:12px}
.warn-filter-btn.active{background:#fff3cd;color:#856404;font-weight:bold}
@media(max-width:768px){
  .container{padding:8px}
  table{font-size:11px}
  th,td{padding:5px 4px}
  .meta{flex-direction:column;gap:6px}
}
/* 价值投注徽章 */
.vb-badge{cursor:pointer;display:inline-block;padding:1px 6px;border-radius:3px;font-size:11px;font-weight:600;margin-top:2px}
.vb-hot{background:#dcfce7;color:#166534}
.vb-warm{background:#fef3c7;color:#92400e}
.vb-cool{background:#dbeafe;color:#1e40af}
.vb-none{font-size:10px;color:#99aabb}
.vb-neg{color:#dc2626}
/* 投注弹窗 */
#betModal{display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,0.5);z-index:1000}
#betModal .modal-content{background:#fff;border-radius:12px;padding:24px;max-width:400px;margin:15% auto;box-shadow:0 8px 32px rgba(0,0,0,0.2);position:relative}
#betModal .modal-close{position:absolute;top:12px;right:16px;font-size:22px;cursor:pointer;color:#999}
#betModal h3{margin-bottom:16px;color:#1a2332}
#betModal p{margin:8px 0;font-size:14px}
#betModal label{display:inline-block;width:80px;color:#667788}
.modal-actions{margin-top:16px;text-align:right}
/* 投注追踪器 */
#betTracker{background:#fff;border-radius:8px;padding:16px;margin-bottom:16px;border:1px solid #d0d4dc}
#betTracker h3{font-size:16px;margin-bottom:12px;color:#1a2332}
#betSummary{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:12px;padding:10px;background:#f8f9fb;border-radius:6px}
.bs-row{display:flex;flex-direction:column;align-items:center;min-width:70px}
.bs-label{font-size:11px;color:#667788}
.bs-val{font-size:16px;font-weight:700;color:#1a2332}
.bs-profit{color:#16a34a}
.bs-loss{color:#dc2626}
.bs-empty{color:#99aabb;font-size:13px;padding:10px;text-align:center;width:100%}
#betTable{width:100%;border-collapse:collapse;font-size:12px;margin-top:8px}
#betTable th{background:#f0f2f5;padding:6px 8px;font-size:11px;color:#667788}
#betTable td{padding:6px 8px;border-bottom:1px solid #e5e7eb}
.bt-pending{color:#f59e0b;font-weight:600}
.bt-win{color:#16a34a;font-weight:600}
.bt-loss{color:#dc2626;font-weight:600}
.bt-del{cursor:pointer;background:none;border:none;color:#dc2626;font-size:14px;padding:2px 6px}
.bt-del:hover{background:#fee2e2;border-radius:4px}
.sim-cell{font-size:11px;max-width:280px;min-width:160px}
.sim-list{display:flex;flex-direction:column;gap:2px}
.sim-item{display:flex;gap:2px;align-items:center;white-space:nowrap}
.sim-teams{color:#3a4a5c;overflow:hidden;text-overflow:ellipsis;max-width:130px}
.sim-score{color:#667788;font-size:10px}
.sim-pct{color:#2563eb;font-weight:600;font-size:10px;margin-left:auto}
.sim-goals{font-size:11px;color:#e67e22;margin-top:3px;padding-top:2px;border-top:1px dashed #e0e4e8}
.weight-badge{display:inline-block;font-size:10px;color:#888;margin-left:3px;cursor:help;vertical-align:middle}
.lp-row{opacity:0.55}
.lp-row:hover{opacity:0.85}
.no-cell{font-size:12px;color:#888;white-space:nowrap;text-align:center}'''
    if V1_EMIT:  # 旧版看板撤除第1步: 停生成
        with open(os.path.join(DOCS_DIR, 'style.css'), 'w', encoding='utf-8') as f:
            f.write(css)

    # ─── script.js ──────────────────────────
    script_path = os.path.join(SCRIPT_DIR, 'script.js')
    if os.path.exists(script_path):
        with open(script_path, 'r', encoding='utf-8') as sf:
            js = sf.read()
    else:
        current_dir = os.path.dirname(os.path.abspath(__file__))
        fallback = os.path.join(current_dir, 'script.js')
        if os.path.exists(fallback):
            with open(fallback, 'r', encoding='utf-8') as sf:
                js = sf.read()
        else:
            js = '// script.js placeholder'
    if V1_EMIT:  # 旧版看板撤除第1步: 停生成
        with open(os.path.join(DOCS_DIR, 'script.js'), 'w', encoding='utf-8') as f:
            f.write(js)

    logger.info(f"前端文件 → {DOCS_DIR}/")


# ─── 主流程 ──────────────────────────────────────

def _load_prev_results_map() -> Dict[str, Dict]:
    """上一轮 results.json 的 fid -> 分析结果（增量分析时供老场次直接复用）"""
    out = {}
    try:
        rp = os.path.join(DOCS_DIR, 'data', 'results.json')
        if not os.path.exists(rp):
            return out
        with open(rp, encoding='utf-8') as f:
            data = json.load(f)
        for m in (data.get('matches') or []):
            fid = str(m.get('fid') or '').strip()
            if fid and fid != '0':
                out[fid] = m
    except Exception as e:
        logger.warning(f"上一轮结果载入失败(将全量重算): {e}")
    return out


# ── results.json 瘦身 (2026-12-07: 82MB 触发 GitHub 50MB 警告, 裁掉无下游引用的明细) ──
#   原则: 只裁「生成端明细」, 复盘/前端/回填真正读的字段一律保留; 明细本体在 football.db 里可重建
#     stats.home_recent / away_recent  零引用(下游只读 stats.h2h)          → 删 (约 23MB)
#     value_bets                       仅旧版 script.js 读, 旧板已撤        → 删 (约 8MB)
#     similar_matches                  只留前 3 条 x export_v2 用到的 4 键  → 约 18MB 降到 1MB
#   保留 stats.h2h: export_v2 / backfill_ah_probs / backfill_bd_probs / lineup_ref 都读它
_SLIM_VERSION = 2
_SIM_KEEP = ('home_team', 'away_team', 'score', 'similarity')


def _slim_match_for_export(m: Dict) -> Dict:
    out = dict(m)
    st = out.get('stats')
    if isinstance(st, dict):
        out['stats'] = {k: v for k, v in st.items() if k not in ('home_recent', 'away_recent')}
    sm = out.get('similar_matches')
    if isinstance(sm, list):
        out['similar_matches'] = [{k: s.get(k) for k in _SIM_KEEP if k in s}
                                  for s in sm[:3] if isinstance(s, dict)]
    out.pop('value_bets', None)
    return out


def _slim_for_export(output: Dict) -> Dict:
    """瘦身副本 —— 不就地改 results, 否则第二处写盘看不到后续回写的权重字段"""
    o = dict(output)
    o['matches'] = [_slim_match_for_export(m) for m in (output.get('matches') or [])]
    o['slim_version'] = _SLIM_VERSION
    return o


def _match_day(m: Dict) -> str:
    """比赛日期(YYYY-MM-DD)"""
    d = (m.get('date') or '')[:10]
    if not d:
        d = (m.get('match_time') or '')[:10]
    return d


def main():
    logger.info("=" * 60)
    logger.info("🏟️  足彩智能分析系统 v3.0")
    logger.info(f"⏰  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    logger.info("=" * 60)

    # 1. 加载原始数据
    logger.info("\n📥 [1/3] 加载原始数据...")
    matches = load_raw_matches()
    if not matches:
        logger.error("无原始数据，退出")
        return

    # 2. 分析 —— 增量模式: 只重算近 N 天(含未来场次) + 新增场次,
    #    更老的场次直接沿用上一轮 results.json 的分析结果。
    #    依据: load_raw_matches() 返回的是全部历史 ~8870 场, 每场边际约 0.12s → 18 分钟里
    #    99% 花在为历史场次重复计算; 而比分回填只回看 3 天, 更老场次的赔率/赛果不再变动,
    #    实测沿用 vs 重算 的概率中位差 0%、均值 1.1%。
    #    AI_INC_DAYS=0 → 全量重算(应急开关)。
    try:
        inc_days = int(os.environ.get('AI_INC_DAYS', '3'))
    except ValueError:
        inc_days = 3
    prev_map = _load_prev_results_map() if inc_days > 0 else {}
    cutoff = (datetime.now() - timedelta(days=inc_days)).strftime('%Y-%m-%d') if inc_days > 0 else ''
    if inc_days > 0 and prev_map:
        # 2026-12-08 修复: 沿用历史行有个致命前提——"老场次的比分不会再变"。实际会变:
        # ① 上一轮还没回填到比分(空串/'推迟')、这一轮源档已有比分 → 沿用就把该场永久冻结在
        #    未结算状态, 前端永远显示「待开赛」, 且日期也停在上一轮的错值上(实测有 11-20 的
        #    丹麦甲、11-22 的罗甲被冻结成 12-08 02:00/02:30, 与同日已完场场次并排出现)。
        # ② 需要人工指定重算的场次 → AI_FORCE_FIDS=fid1,fid2。
        # 因此: 上轮无比分而源档有比分的场次一律强制重算, 不再沿用。
        _FORCE_FIDS = {x.strip() for x in (os.environ.get('AI_FORCE_FIDS') or '').split(',') if x.strip()}
        _SC_RE = re.compile(r'^\d+\s*[-:]\s*\d+$')
        recent, old, _forced = [], [], 0
        for m in matches:
            md = _match_day(m)
            _f = str(m.get('fid') or m.get('id') or '').strip()
            _pv = prev_map.get(_f) or {}
            _src_sc = str(m.get('score') or '').strip()
            _pv_sc = str(_pv.get('score') or '').strip()
            _stale = bool(_pv) and not _SC_RE.match(_pv_sc) and bool(_SC_RE.match(_src_sc))
            if _stale or _f in _FORCE_FIDS or not md or md >= cutoff:
                if _stale or _f in _FORCE_FIDS:
                    _forced += 1
                recent.append(m)
            else:
                old.append(m)
        if _forced:
            logger.info(f"   强制重算 {_forced} 场(上轮无比分但源档有比分 / AI_FORCE_FIDS)")
        logger.info(f"\n🔬 [2/3] 增量分析: 近{inc_days}天+新增 {len(recent)} 场, 沿用历史 {len(old)} 场")
        league_priors = load_league_priors()
        fresh = analyze_matches(recent, league_priors)
        if not fresh and old:
            logger.error("增量分析本轮无结果，退出(保留上一轮 results.json)")
            return
        fresh_map = {}
        for r in fresh:
            f = str(r.get('fid') or '').strip()
            if f:
                fresh_map[f] = r
        results, reused, missing = [], 0, 0
        for m in matches:
            f = str(m.get('fid') or m.get('id') or '').strip()
            if f in fresh_map:
                results.append(fresh_map[f])
            elif f in prev_map:
                # 2026-12-08: 沿用上轮行时, 必须用源档刷新「结果态」。
                # 超出 inc_days 窗口的老场次若源档无赔率, analyze_matches 会跳过它(见 L1562),
                # 只能沿用上轮行 —— 但上轮行可能把 date/score 冻结在错误值上
                # (实测 4 例: 真实 11-20/11-22 的比赛被写成 12-08 02:00 且无比分, 前端永远「待开赛」)。
                # 赔率/概率仍沿用上轮(源档无赔率), 只覆盖比分与开赛时间。
                _row = dict(prev_map[f])
                _src_sc = str(m.get('score') or '').strip()
                _pv_sc = str(_row.get('score') or '').strip()
                if _SC_RE.match(_src_sc) and _src_sc != _pv_sc:
                    _row['score'] = _src_sc
                    for _k in ('date', 'match_time'):
                        if m.get(_k):
                            _row[_k] = m[_k]
                    if m.get('status'):
                        _row['status'] = m['status']
                results.append(_row)
                reused += 1
            else:
                missing += 1
        logger.info(f"   本轮重算 {len(fresh_map)} 场, 沿用上轮 {reused} 场, 无可用结果 {missing} 场")
    else:
        logger.info(f"\n🔬 [2/3] 分析 ({len(matches)} 场)...")
        league_priors = load_league_priors()
        results = analyze_matches(matches, league_priors)

    if not results:
        logger.warning("分析后无有效结果!")
        return

    # 3. 生成前端
    logger.info(f"\n📄 [3/3] 生成前端 ({len(results)} 场)...")
    generate_frontend(results)

    # 统计
    logger.info(f"\n✅ 完成! {len(results)} 场")
    logger.info(f"   结果: docs/data/results.json")
    logger.info(f"   看板: docs/index.html")

if __name__ == '__main__':
    main()

