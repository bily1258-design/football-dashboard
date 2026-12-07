#!/data/data/com.termux/files/usr/bin/bash
# fetch_and_push.sh — Termux定时任务：抓取zqdc数据 → 分析 → 推送GitHub
# 用法：./scripts/fetch_and_push.sh           # 抓取+分析今天
#       ./scripts/fetch_and_push.sh 2026-07-11 # 指定日期

# 2026-12-07: 去掉 errexit(set -e)。以前的后果: 中间任何一步失败整轮立即退出, 而 push 排在最后,
# 于是已完成的抓取/分析产物一个都推不上去(源站抖一下就白跑一轮)。现在改为每步失败累计到 FAILED,
# 末尾无论如何都 commit+push, 最后按 FAILED 是否为空决定退出码并推一条微信告警。
set -o pipefail
cd "$(dirname "$0")/.." || exit 1

# ── 并发锁(2026-12-07): 12:10 那轮若拖到 16:10 之后, 两个 export_v2 会同时写 v2.json ──
exec 9>"$HOME/.fetch_and_push.lock"
if ! flock -n 9; then
    echo "[$(date '+%H:%M:%S')] ⚠️ 上一轮 fetch_and_push 仍在运行, 本轮跳过(未抢到锁)"
    exit 0
fi

FAILED=""
STEP_FAIL() {
    echo "  ⚠️ [步骤失败] $1"
    FAILED="${FAILED}- $1"$'\n'
}

DATE="${1:-$(date +%Y-%m-%d)}"
FILE="data/matches_${DATE//-/}.json"

echo "[$(date '+%H:%M:%S')] 抓取 $DATE (24h窗口: 12:00~次日11:59)..."
# 北单: fetch_all_matches 已自动包含今天+明天
python3 scripts/fetch_zqdc.py --date "$DATE" --parallel 8 --delay 0.5
# 额外抓明天文件, 覆盖旧数据(让load_raw_matches拿到正确日期)
TOMORROW=$(date -d "$DATE +1 day" '+%Y-%m-%d')
echo "[$(date '+%H:%M:%S')] 抓取 $TOMORROW (凌晨场/次日午前)..."
python3 scripts/fetch_zqdc.py --date "$TOMORROW" --parallel 8 --delay 0.5

if [ ! -f "$FILE" ]; then
    echo "[$(date '+%H:%M:%S')] 无比赛数据，跳过"
    exit 0
fi

# ========== 昨日清单存档 + 赛果回填复盘（每日12:30/16:10任务自动执行） ==========
# 存档: today_picks.md 在 fetch 前仍是「昨日清单」→ 存 picks_YYYYMMDD.md 留底
# 复盘: 用存档清单 + 已回填的 results.json 生成「推荐清单·赛果回填复盘.md」(固定名, Pages可看)
YDAY=$(date -d "$DATE -1 day" '+%Y-%m-%d')
YDAY_C=${YDAY//-/}
if [ -f "docs/today_picks.md" ] && [ ! -f "docs/picks_${YDAY_C}.md" ]; then
    echo "[$(date '+%H:%M:%S')] 存档昨日清单 → docs/picks_${YDAY_C}.md"
    cp docs/today_picks.md "docs/picks_${YDAY_C}.md"
fi

# ========== 比分回填：重新抓取今天+前3天，更新已完赛比分 ==========
# 2026-11-17 并行化: 原来是 8 次串行(4天×北单/HKJC)共 5.9 分钟, 各任务写各自的
# matches_*.json、互不依赖也不写 DB, 改为最多 4 个并发, 实测降到 ~2.5 分钟。
BACK_PIDS=()
BACK_MAX=4
backfill_one() {  # $1=日期 $2=single|hkjc
    if [ "$2" = "hkjc" ]; then
        python3 scripts/fetch_hkjc_all.py --date "$1" --backfill
    else
        python3 scripts/fetch_zqdc.py --date "$1" --backfill
    fi
}
for i in 0 1 2 3; do
    BACK_DATE=$(date -d "$DATE -$i day" '+%Y-%m-%d')
    BACK_FILE="data/matches_${BACK_DATE//-/}.json"
    HKJC_FILE="data/matches_hkjc_${BACK_DATE//-/}.json"
    if [ -f "$BACK_FILE" ]; then
        echo "[$(date '+%H:%M:%S')] 回填 $BACK_DATE 比分(北单)..."
        backfill_one "$BACK_DATE" single >> "$HOME/backfill_${DATE//-/}.log" 2>&1 &
        BACK_PIDS+=($!)
    fi
    if [ -f "$HKJC_FILE" ]; then
        echo "[$(date '+%H:%M:%S')] 回填 $BACK_DATE 比分(HKJC)..."
        backfill_one "$BACK_DATE" hkjc >> "$HOME/backfill_${DATE//-/}.log" 2>&1 &
        BACK_PIDS+=($!)
    fi
    # 并发上限: 超过则等最早的一个结束
    while [ "$(jobs -rp | wc -l)" -ge "$BACK_MAX" ]; do sleep 1; done
done
# 等全部回填结束(必须在 sync_results_to_db 之前完成, 它要读这些文件的最新比分)
wait
echo "[$(date '+%H:%M:%S')] 比分回填完成 (${#BACK_PIDS[@]} 个并发任务)"

# ========== 同步 results.json → poisson_predictions（含比分补写，必须在 λ 重算之前） ==========
echo "[$(date '+%H:%M:%S')] 同步AI分析结果到数据库..."
python3 scripts/sync_results_to_db.py || STEP_FAIL "sync_results_to_db: results.json→DB 同步失败"

# ========== 同步比分到 reference_score，重算 λ（在分析之前） ==========
echo "[$(date '+%H:%M:%S')] 同步比分到 reference_score，重算 λ..."
python3 scripts/sync_scores_and_lambdas.py || STEP_FAIL "sync_scores_and_lambdas: 比分同步/λ 重算失败"

# ========== 香港马会赔率全量抓取（今天） ==========
echo "[$(date '+%H:%M:%S')] 抓取 $DATE 香港马会比赛..."
# HKJC 是次要数据源(DNS 抽风时解析失败), 不能因它把今日清单/看板推送整条带崩
python3 scripts/fetch_hkjc_all.py --date "$DATE" --parallel 8 --delay 0.15 || STEP_FAIL "HKJC 抓取失败(沿用上一轮数据, 赔率非当日)"

echo "[$(date '+%H:%M:%S')] 分析 $DATE ..."
python3 scripts/ai_analysis.py || STEP_FAIL "ai_analysis: 主分析失败(results.json 未更新)"

echo "[$(date '+%H:%M:%S')] 补抓亚盘..."
python3 scripts/backfill_ah.py || STEP_FAIL "backfill_ah: 亚盘补抓失败"
python3 scripts/backfill_ah_probs.py || STEP_FAIL "backfill_ah_probs: 亚盘概率补算失败"

# 500.com 北单双玩法: 让球胜平负→亚初行, 胜负过关→亚即行 (写 ahbd_* 字段, 不参与规则)
# 放在 backfill_ah_probs 之后: 真亚盘概率只由 titan007 计算, 免得 500.com 数据污染
echo "[$(date '+%H:%M:%S')] 补 500.com 北单让球 (亚初/亚即兜底)..."
# 非致命: 500.com 是次要数据源(DNS 抽风时解析失败), 不能因它把今日清单/看板推送整条带崩
python3 scripts/fetch_500_bjdc.py --write || STEP_FAIL "北单(500.com)抓取失败(沿用上一份 ahbd_* 数据)"

# 北单「胜负过关」盘口赢盘概率 (命中列 上/下 方向 + ahbd_pred_desc)
# 必须跑在 fetch_500_bjdc.py 之后: 让球数 ahbd_cur_handicap 那时才写进 results.json
# 口径: 正=主队受让, 主队过关 ⟺ 净胜+让球>0; 纯看板显示层, 不参与清单规则
echo "[$(date '+%H:%M:%S')] 补算北单「过」盘口赢盘概率 (ahbd_*)..."
python3 scripts/backfill_bd_probs.py || STEP_FAIL "backfill_bd_probs: 北单盘口概率补算失败"

# 500.com 北单全池表 (docs/bjdc.html 的数据源, 含我方清单未收录的场次; 纯展示, 不参与规则)
echo "[$(date '+%H:%M:%S')] 生成北单全池表 (bjdc_pool.json)..."
python3 scripts/gen_bjdc_pool.py || STEP_FAIL "gen_bjdc_pool: 北单全池表生成失败"

# 生成看板精简版 JSON — 2026-12-07 停用: 旧版看板已下线(V1_EMIT=False, index.html 跳转 v2),
# 前端现在只读 docs/data/v2.json, results_light.json 无任何消费者。需要回滚时取消下面两行注释。
# echo "[$(date '+%H:%M:%S')] 生成看板精简数据 (results_light.json)..."
# python3 scripts/gen_light_results.py

# ========== 增量抓取首发阵容/阵型/主教练 (近3天; 只读参考段用, 不参与选号) ==========
# 必须排在「生成清单」之前, 否则当天新场次的阵容赶不上当天清单
echo "[$(date '+%H:%M:%S')] 增量抓取阵容(近3天)..."
python3 scripts/fetch_lineups.py --days 3 --limit 200 --sleep 0.8 >> "$HOME/lineup_daily.log" 2>&1 || STEP_FAIL "fetch_lineups: 阵容抓取失败(只影响参考段)"

# 今日推荐清单 (①高置信方向投注=model/LGBM同向且>44.9% / ②客客客 / ③胜胜胜 / 📐低熵核心区 / 📋战术阵容参考)
# 注: 老注释「客胜价值投注清单 = 客胜+EV>0.5+HKJC赔率3-6」已过时 —— 该口径现在只由 yesterday_review.py 复盘统计, 不在清单里选号
# --md: 完整清单写入 docs/today_picks.md, GitHub Pages 渲染成网页, 微信只推摘要+链接(省限流)
echo "[$(date '+%H:%M:%S')] 生成今日推荐清单(+今日推荐文档)..."
python3 scripts/away_value_picks.py --md docs/today_picks.md || STEP_FAIL "away_value_picks: 今日清单生成失败"

# ========== 昨日清单赛果回填复盘（固定文件名, Pages 可看） ==========
# 2026-09-02 防空壳覆盖: picks_*.md 不含场次(<10场)则跳过复盘生成, 防止凌晨空壳清单覆盖真实复盘
REVIEW_LOG="$HOME/review_shell_guard.log"
PICKS_FILE="docs/picks_${YDAY_C}.md"
if [ -f "$PICKS_FILE" ]; then
    PICKS_N=$(grep -cE '^[0-9]{2}-[0-9]{2}[[:space:]]+[0-9]{2}:[0-9]{2}[[:space:]].* vs ' "$PICKS_FILE" 2>/dev/null)
    [ -z "$PICKS_N" ] && PICKS_N=0
    if [ "$PICKS_N" -lt 10 ]; then
        echo "[$(date '+%H:%M:%S')] ⚠️ 跳过复盘: $PICKS_FILE 仅 $PICKS_N 场(疑似空壳), 不覆盖真实复盘" | tee -a "$REVIEW_LOG"
    else
        echo "[$(date '+%H:%M:%S')] 生成昨日清单赛果回填复盘...($PICKS_FILE $PICKS_N 场)"
        python3 scripts/gen_daily_review.py --date "$YDAY" --picks "$PICKS_FILE" >> "$REVIEW_LOG" 2>&1 || STEP_FAIL "gen_daily_review: 复盘md生成失败"
        # 备份真实复盘到仓库外(防再被空壳覆盖, 不进git避免仓库膨胀)
        mkdir -p "$HOME/football-review-backups"
        cp "$PICKS_FILE" "$HOME/football-review-backups/picks_${YDAY_C}.md" >> "$REVIEW_LOG" 2>&1
        cp "docs/推荐清单·赛果回填复盘.md" "$HOME/football-review-backups/review_${YDAY_C}.md" >> "$REVIEW_LOG" 2>&1
        echo "[$(date '+%H:%M:%S')] 复盘md已备份 → ~/football-review-backups/review_${YDAY_C}.md" >> "$REVIEW_LOG"
        # Excel 版复盘 (复盘.xlsx, ~/storage/shared/Documents/, 每日覆盖)
        echo "[$(date '+%H:%M:%S')] 生成 Excel 版复盘 (复盘.xlsx)..."
        python3 scripts/gen_review_xlsx.py >> "$REVIEW_LOG" 2>&1 || STEP_FAIL "gen_review_xlsx: 复盘xlsx生成失败"
        # 校准报表 (Brier/LogLoss/校准曲线 + 众数基线, 只读零影响)
        echo "[$(date '+%H:%M:%S')] 生成校准报表 (校准报表.md)..." >> "$REVIEW_LOG"
        python3 scripts/calibration_report.py >> "$REVIEW_LOG" 2>&1 || STEP_FAIL "calibration_report: 校准报表生成失败"
        # Shin 去水影子落盘 (只读影子, 与 proportional 对跑)
        python3 scripts/shin_shadow_dump.py --days 3 >> "$REVIEW_LOG" 2>&1
    fi
fi

# ⚡高权重场次追踪 (⚡>=1.14 临场窗口记录, 验证顶级1.2 vs 次级1.14 开出规律; 逐轮攒样本)
echo "[$(date '+%H:%M:%S')] 追踪⚡高权重场次..."
python3 scripts/high_weight_tracker.py || STEP_FAIL "high_weight_tracker: ⚡权重追踪失败"

# ========== 抓取xG特征数据（历史趋势表） ==========
python3 scripts/fetch_daily_xg.py || STEP_FAIL "fetch_daily_xg: xG 特征抓取失败"

echo "[$(date '+%H:%M:%S')] 推送至GitHub..."
# 2026-11-17 推送瘦身: docs/data/results.json 约 74MB, 每天整份重写+整份上传要用
# 4 分钟以上(远端还会告警 "results.json is 70.23 MB"), 而且几乎每轮都会被
# "Connection to ssh.github.com closed by remote host" 掐断, 是 push 9.6 分钟的主因。
# 前端看板只读 docs/data/v2.json(约 4MB, 2026-12-07 起; results_light.json 已停用),
# 各种 Python 脚本直读工作树里的 results.json,
# 所以远端这份历史数据不需要每天刷新 → 改为每 7 天提交推送一次, 其余日期只推其它文件。
# 需要立刻同步时: PUSH_FULL_RESULTS=1 运行本脚本。
# ========== 组票视图 v2 导出（销售日选腿 + 近7日历史重算留存, 不冻结） ==========
# 每次导出都按当前引擎重算当日选腿, 并把近 HIST_DAYS 个销售日重算结果写入 docs/data/parlay_hist/
echo "[$(date '+%H:%M:%S')] 导出 v2 看板 + 历史销售日重算..."
TZ='Asia/Shanghai' python3 scripts/export_v2.py --days 40 >> "$HOME/export_v2.log" 2>&1 \
    && LOCKLINE=$(python3 -c "import json;p=json.load(open('docs/data/v2.json'))['parlay_view'];print('销售日',p.get('base_date'),'历史',len(p.get('hist') or []),'日')" 2>/dev/null) \
    && echo "[$(date '+%H:%M:%S')] v2 完成: ${LOCKLINE:-ok}" \
    || STEP_FAIL "export_v2: 组票视图导出失败(看板数据未刷新, 见 ~/export_v2.log)"

# ── 2026-12-07 体检: results.json 已完全移出 git (写进 .gitignore)。
#   理由: 35MB/次, 前端只读 v2.json + parlay_hist, 从没有人从仓库读 results.json;
#   .git 已 800MB 全是它的历史版本。本地文件照常每轮更新, DB 历史明细不动。
#   注: 原先「每 7 天入库一次」的 NEED_RES 逻辑一并删除 —— 加了 .gitignore 之后
#   `git add -A -- . ":(exclude)docs/data/results.json"` 会直接报
#   "paths are ignored by .gitignore" 并中止提交, 必须去掉 exclude 写法。
BIG_RES="docs/data/results.json"
git add -A
echo "[$(date '+%H:%M:%S')] results.json 保持本地(已 gitignore), v2.json/parlay_hist 照常入库"
git commit -m "数据+分析 $DATE" || echo "无新数据"

# 2026-10-08 加护: 手机网络/ssh 抖动会让单次 push 以 rc=128 中断 (10-07、10-08 连续两次同因:
# "Connection to ssh.github.com closed by remote host"), 而此前 30 分钟的抓取/分析产物已全部生成完毕,
# 白白让整轮报 failed 且清单没上 Pages。此处只重试推送(不重跑抓取), 三次仍失败才置非零退出码告警。
PUSH_OK=0
for i in 1 2 3; do
    if git push origin main; then PUSH_OK=1; break; fi
    if [ "$i" -lt 3 ]; then
        echo "[$(date '+%H:%M:%S')] ⚠️ push 第 $i 次失败(多为 ssh.github.com 连接被远端断开), 20s 后重试..."
        sleep 20
    else
        echo "[$(date '+%H:%M:%S')] ⚠️ push 第 $i 次失败"
    fi
done
if [ "$PUSH_OK" -ne 1 ]; then
    echo "[$(date '+%H:%M:%S')] ❌ push 3 次均失败: 产物已本地 commit, 未推远端; 下次运行会自动补推(不需重跑抓取)"
    FAILED="${FAILED}- push 3 次均失败(产物已本地 commit, 未推远端, 下轮自动补推)"$'\n'
fi

# ── 失败汇总 + 微信告警(2026-12-07) ──
# 以前 cron 是 deliver=local, 失败了只写本机日志, 不主动看就不知道; 次要源(HKJC/500)降级沿用
# 旧数据时也照样打「✅ 完成」, 赔率其实不是当日的。现在有失败就推一条微信。
if [ -n "$FAILED" ]; then
    echo "[$(date '+%H:%M:%S')] ❌ 本轮有步骤失败(其余产物已生成并尝试推送):"
    printf '%s' "$FAILED"
    LOG_NOW=$(ls -t "$HOME"/fetch_push_*.log 2>/dev/null | head -1)
    printf '足彩管道 %s 部分步骤失败, 其余产物已生成并尝试推送:\n%s日志: %s\n'         "$DATE" "$FAILED" "${LOG_NOW:-无}" \
        | hermes send --to weixin -q >/dev/null 2>&1 \
        || echo "  ⚠️ 微信告警发送失败(不影响产物)"
    exit 1
fi

echo "[$(date '+%H:%M:%S')] ✅ 完成"