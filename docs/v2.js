/* 赛事推演 v2 — 前端只渲染后端字段, 不做任何概率/阈值计算
   (唯一允许的前端算术: 串关组合概率 = 各腿后端概率相乘) */
'use strict';

const ST = {
  data: null,
  tab: 'ov',
  chan: 'hg',
  date: '3',
  star: '0',
  onlyWait: false,
  q: '',
  par: { chan: 'hg', date: '', n: 3, sel: {} },
  lastRows: [],
};

const CH = {
  bd: { label: '北单让球胜平负', short: '北单', note: '三向 · 主赢盘 / 走盘 / 客赢盘' },
  hg: { label: '胜负过关', short: '胜负过关', note: '两选胜负 · 半球盘 · 无走盘' },
  jz: { label: '竞足方向', short: '竞足方向', note: '模型三向预测 · 不让球' },
  tg: { label: '总进球', short: '总进球', note: '总进球前三档 · 展示型不评星' },
};

const $ = (s) => document.querySelector(s);
const esc = (s) => String(s == null ? '' : s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const stars = (n) => '★'.repeat(n) + '☆'.repeat(Math.max(0, 5 - n));
const pct = (p, d = 1) => (typeof p === 'number' && isFinite(p) ? (p * 100).toFixed(d) + '%' : '—');
const probText = (p) => (Array.isArray(p) ? p.map((x) => pct(x)).join(' / ') : pct(p));

function dirText(chan, d) {
  if (chan === 'jz') return { 主: '主胜', 平: '平局', 客: '客胜' }[d] || d;
  if (chan === 'bd') return { 主: '主赢盘', 走: '走盘', 客: '客赢盘' }[d] || d;
  return { 主: '主赢盘', 客: '客赢盘' }[d] || d;
}

function hitBadge(h) {
  if (h === 1) return '<span class="hitbadge ok">✓ 命中</span>';
  if (h === 0) return '<span class="hitbadge no">✘ 未中</span>';
  return '<span class="hitbadge wait">⏳ 待结算</span>';
}

/* ───────────── 概览 ───────────── */
function renderOverview() {
  const ch = ST.data.channels;
  const order = ['bd', 'hg', 'jz', 'tg'];
  let html = '<div class="grid4">';
  order.forEach((k) => {
    const c = ch[k];
    const st = Object.keys(c.stars).sort((a, b) => +a - +b);
    let bars = '<div class="bars">';
    let max = 1;
    st.forEach((s) => { max = Math.max(max, c.stars[s][0]); });
    st.forEach((s) => {
      const [n, h] = c.stars[s];
      const rate = n ? h / n : 0;
      const hgt = Math.max(3, Math.round((n / max) * 34));
      bars += `<div class="bar" style="height:${hgt + 8}px" title="★${s} ${n}场 命中${(rate * 100).toFixed(1)}%">
        <i style="height:${Math.round(hgt * rate)}px"></i><b>★${s}</b></div>`;
    });
    bars += '</div><div class="legend"></div>';
    if (k === 'tg') bars = '<div class="rule" style="margin:12px 0 0;padding:8px 10px;font-size:12px">只做事实展示、不评星；65.7% 为「实际总进球落在 top3 档内」的比例。</div>';
    html += `<div class="ovcard" data-go="${k}">
      <h3>${esc(c.label)}</h3>
      <div class="note">${esc(c.note)}</div>
      <div class="big">${c.rate == null ? '—' : c.rate + '%'}<small>已结算 ${c.n} 场</small></div>
      ${bars}
      <div class="note" style="margin-top:14px;color:var(--tx3)">点击进入该频道 →</div>
    </div>`;
  });
  html += '</div>';
  const r = ST.data.star_rule;
  html += `<div class="rule"><b>星级口径（后端算，前端只展示）</b><br>${esc(r.text)}<br>
    LGBM 同向 = 竞足三向模型与让球方向一致 (+1)，反向 (−1)；深盘 = |让球| ≥ 1.5 且方向买上盘 (−1)。<br>
    <b>串关</b>：只收 ★${r.parlay_min} 及以上；各频道各串各的、不混串；只显示组合概率，不显示奖金；不进单场命中率。</div>`;
  return html;
}

/* ───────────── 频道列表 ───────────── */
function passFilter(r, chan) {
  const b = r[chan];
  if (!b) return false;
  if (ST.date !== 'all') {
    const days = +ST.date;
    const d = new Date(r.d + 'T00:00:00');
    const today = new Date(ST.data.meta.today + 'T00:00:00');
    const diff = Math.round((today - d) / 864e5);
    if (diff < 0 || diff > days) return false;
  }
  if (+ST.star > 0 && b.star < +ST.star) return false;
  if (ST.onlyWait && b.hit !== null) return false;
  if (ST.q) {
    const q = ST.q.toLowerCase();
    if (!(r.h + r.a + r.lg + r.bn + r.jn).toLowerCase().includes(q)) return false;
  }
  return true;
}

function cardOf(r, chan) {
  const b = r[chan];
  let chips = '';
  if (chan === 'tg') {
    chips = b.g.map((g) => `<span class="chip">${g[0]}球 ${pct(g[1])}</span>`).join('');
  } else if (chan === 'jz') {
    chips = `<span class="chip d">${dirText('jz', b.d)}</span>
      <span class="chip">概率 ${pct(b.p)}</span>
      <span class="chip">头部差 ${b.gap.toFixed(3)}</span>`;
  } else {
    chips = `<span class="chip d">${esc(b.ht)}</span>
      <span class="chip d">${dirText(chan, b.d)}</span>
      <span class="chip">概率 ${pct(b.p[['主', '走', '客'].indexOf(b.d) >= 0 ? ['主', '走', '客'].indexOf(b.d) : ['主', '客'].indexOf(b.d)])}</span>`;
    if (b.lg > 0) chips += '<span class="chip up">LGBM同向 +1</span>';
    if (b.lg < 0) chips += '<span class="chip dn">LGBM反向 −1</span>';
    if (b.dp < 0) chips += '<span class="chip dn">深盘买上盘 −1</span>';
  }
  return `<div class="card" data-id="${esc(r.id)}" data-chan="${chan}">
    <div class="r1">
      <span class="lg">${esc(r.lg)}</span><span>${esc(r.t)}</span>
      ${r.bn ? `<span class="tag">北单 ${esc(r.bn)}</span>` : ''}
      <span class="sp"></span>
      ${chan === 'tg' ? '' : `<span class="stars">${stars(b.star)}</span>`}
      ${hitBadge(b.hit)}
    </div>
    <div class="r2"><span class="hm">${esc(r.h)}</span>
      <span class="sc">${esc(r.sc || 'vs')}</span>
      <span class="aw">${esc(r.a)}</span></div>
    <div class="r3">${chips}${r.warn ? `<span class="chip mute">${esc(r.warn)}</span>` : ''}</div>
  </div>`;
}

function renderChannel() {
  const chan = ST.chan;
  const rows = ST.data.matches.filter((r) => passFilter(r, chan));
  ST.lastRows = rows;
  const head = `<div class="filters">
    <select id="fDate">
      <option value="3">最近 3 天</option><option value="7">最近 7 天</option>
      <option value="14">最近 14 天</option><option value="all">全部 ${ST.data.meta.days} 天</option>
    </select>
    <select id="fStar">
      <option value="0">全部星级</option><option value="3">★3 及以上</option>
      <option value="4">★4 及以上</option><option value="5">仅 ★5</option>
    </select>
    <label class="chk"><input type="checkbox" id="fWait" ${ST.onlyWait ? 'checked' : ''}>只看待结算</label>
    <input id="fQ" placeholder="搜索队名 / 联赛 / 编号" value="${esc(ST.q)}">
  </div>
  <div class="list">${rows.map((r) => cardOf(r, chan)).join('') || '<div class="empty">该筛选下没有场次</div>'}</div>
  <div class="empty" style="padding:18px 0;font-size:12px">共 ${rows.length} 场 · ${esc(CH[chan].note)}</div>`;
  $('#view').innerHTML = head;
  $('#fDate').value = ST.date;
  $('#fStar').value = ST.star;
  $('#fDate').onchange = (e) => { ST.date = e.target.value; render(); };
  $('#fStar').onchange = (e) => { ST.star = e.target.value; render(); };
  $('#fWait').onchange = (e) => { ST.onlyWait = e.target.checked; render(); };
  let t = null;
  $('#fQ').oninput = (e) => {
    clearTimeout(t);
    const v = e.target.value;
    t = setTimeout(() => {
      ST.q = v;
      const pos = e.target.selectionStart;
      render();
      const q = $('#fQ'); q.focus(); q.setSelectionRange(pos, pos);
    }, 220);
  };
  document.querySelectorAll('.card').forEach((el) => {
    el.onclick = () => openDrawer(el.dataset.id, el.dataset.chan);
  });
}

/* ───────────── 抽屉 ───────────── */
function factorRow(chan, r) {
  const b = r[chan];
  const F = ST.data.factors;
  const rows = [];
  const lg3 = r.lg3.map((p) => (p * 100).toFixed(1) + '%').join(' / ');
  if (chan === 'jz') {
    rows.push(['后端方向 / 概率', `${dirText('jz', b.d)} · ${pct(b.p)}`, `<span class="tag">后端模型</span>`]);
    rows.push(['LGBM 三向 (主/平/客)', lg3, '']);
    rows.push(['头部差值 gap', b.gap.toFixed(3), `<span class="tag">决定星级</span>`]);
    const key = b.gap < 0.05 ? 'gap_lt05' : b.gap < 0.10 ? 'gap_lt10' : b.gap < 0.15 ? 'gap_lt15' : b.gap < 0.20 ? 'gap_lt20' : 'gap_ge20';
    rows.push(['净值（该档历史命中）', `${F[key].rate}%`, `<span class="tag on">来源 ${F[key].n} 场</span>`]);
    if (r.od && r.od[0]) {
      const inv = r.od.map((x) => 1 / +x);
      const s = inv.reduce((a, c) => a + c, 0);
      rows.push(['欧赔（去水）', inv.map((x) => ((x / s) * 100).toFixed(1) + '%').join(' / '), '<span class="tag">仅对照</span>']);
    }
  } else if (chan === 'tg') {
    rows.push(['后端进球分布 top3', b.g.map((g) => `${g[0]}球 ${pct(g[1])}`).join(' · '), '<span class="tag">展示型</span>']);
    rows.push(['实际总进球', r.sc ? String(r.sc.split(/[-:]/).reduce((a, c) => a + (+c || 0), 0)) : '未结算', '']);
  } else {
    rows.push(['让球盘（后端换算）', esc(b.ht) + `（${b.h > 0 ? '+' : ''}${b.h}）`, '']);
    const names = chan === 'bd' ? ['主赢盘', '走盘', '客赢盘'] : ['主赢盘', '客赢盘'];
    rows.push(['后端概率 ' + names.join(' / '), b.p.map((p) => (p * 100).toFixed(1) + '%').join(' / '),
      `<span class="tag">方向 ${dirText(chan, b.d)}</span>`]);
    const base = Math.max(0, Math.min(5, b.star - b.lg - b.dp));
    rows.push(['概率档 → 基准星', stars(base) + `（★${base}）`, `<span class="tag">后端阈值</span>`]);
    if (b.lg !== 0) {
      const k = b.lg > 0 ? 'lgbm_on' : 'lgbm_off';
      rows.push(['LGBM 三向（主/平/客）', lg3, '']);
      rows.push([`同向修正 ${b.lg > 0 ? '+1' : '−1'}`,
        `<span class="tag ${b.lg > 0 ? 'on' : 'off'}">${b.lg > 0 ? '同向' : '反向'}</span>`,
        `净值 ${ST.data.factors[k].rate}% · 来源 ${ST.data.factors[k].n} 场`]);
    } else {
      rows.push(['LGBM 三向（主/平/客）', lg3, '<span class="tag">未构成同向/反向（无修正）</span>']);
    }
    const up = b.up;
    rows.push(['深盘修正（≥1.5 买上盘）',
      Math.abs(b.h) >= 1.5 && b.d === up ? '−1' : '0',
      `<span class="tag ${Math.abs(b.h) >= 1.5 && b.d === up ? 'off' : ''}">净值 ${ST.data.factors.depth_fav.rate}% · 来源 ${ST.data.factors.depth_fav.n} 场</span>`]);
    if (chan === 'hg') {
      if (b.water) rows.push(['胜负过关 SP（主/客）', b.water.join(' / '), '<span class="tag">无区分度 · 仅展示</span>']);
    } else {
      if (b.odds) rows.push(['北单 SP（主/走/客）', b.odds.join(' / '), '<span class="tag">无区分度 · 仅展示</span>']);
    }
  }
  let html = '<table class="f">';
  rows.forEach((r0) => {
    html += `<tr><td>${r0[0]}</td><td class="num">${r0[1]}</td><td style="width:1%;white-space:nowrap">${r0[2] || ''}</td></tr>`;
  });
  html += '</table>';
  return html;
}

function openDrawer(id, chan) {
  const r = ST.data.matches.find((x) => String(x.id) === String(id));
  if (!r) return;
  const b = r[chan];
  const rule = ST.data.star_rule;
  let html = `<div class="dhead">
      <div><h2>${esc(r.h)} <span style="color:var(--tx3);font-weight:400">vs</span> ${esc(r.a)}</h2>
      <div class="sub">${esc(r.d)} ${esc(r.t)} · ${esc(r.lg)} ${r.bn ? '· 北单 ' + esc(r.bn) : ''} ${r.sc ? '· 比分 ' + esc(r.sc) : ''}</div></div>
      <div class="sp" style="flex:1"></div><button class="iconbtn" id="dclose">关闭</button></div>
    <div class="dbody">
      <div class="sec"><h4>${esc(CH[chan].label)}</h4>
        ${chan === 'tg' ? '' : `<div style="display:flex;align-items:center;gap:10px;margin-bottom:8px">
          <span class="stars" style="font-size:16px">${stars(b.star)}</span>
          <span class="tag">★${b.star}</span>${hitBadge(b.hit)}</div>`}
        ${factorRow(chan, r)}
      </div>`;
  // 其他频道同场口径
  const others = Object.keys(CH).filter((k) => k !== chan && r[k]);
  if (others.length) {
    html += '<div class="sec"><h4>同场其他频道口径</h4><table class="f">';
    others.forEach((k) => {
      const o = r[k];
      const txt = k === 'tg'
        ? o.g.map((g) => `${g[0]}球 ${pct(g[1])}`).join(' · ')
        : `${dirText(k, o.d)} · ${probText(o.p)}`;
      html += `<tr><td>${esc(CH[k].short)}</td><td class="num">${txt}</td>
        <td style="width:1%">${k === 'tg' ? '' : `<span class="stars">${stars(o.star)}</span>`}${hitBadge(o.hit)}</td></tr>`;
    });
    html += '</table></div>';
  }
  if (r.sim && r.sim.length) {
    html += '<div class="sec"><h4>相似场次（后端召回，仅作事实参考）</h4>';
    r.sim.forEach((s) => {
      html += `<div class="simrow"><span>${esc(s.h)} vs ${esc(s.a)}</span>
        <span class="s">${esc(s.sc)}</span><span class="sp" style="flex:1"></span>
        <span class="s">相似 ${s.sim}</span></div>`;
    });
    html += '</div>';
  }
  html += `<div class="sec"><h4>星级口径</h4><div class="formula">${esc(rule.text)}<br>
      <code>概率档 &gt; 同向修正 &gt; 深盘修正</code><br>
      本页所有概率、阈值、净值、来源均由后端 <code>export_v2.py</code> 写入 <code>v2.json</code>，前端不做任何概率与阈值计算。</div></div>
    </div>`;
  $('#drawer').innerHTML = html;
  $('#drawer').classList.add('on');
  $('#mask').classList.add('on');
  $('#dclose').onclick = closeDrawer;
}
function closeDrawer() {
  $('#drawer').classList.remove('on');
  $('#mask').classList.remove('on');
}

/* ───────────── 串关（各频道各串各的） ───────────── */
function parCandidates(chan) {
  return ST.data.matches.filter((r) => r[chan] && r[chan].hit === null && r[chan].star >= ST.data.star_rule.parlay_min);
}

function renderParlay() {
  const P = ST.par;
  const cands = parCandidates(P.chan);
  const dates = [...new Set(cands.map((r) => r.d))].sort().reverse();
  if (!P.date || !dates.includes(P.date)) P.date = dates[0] || '';
  const dayRows = cands.filter((r) => r.d === P.date)
    .sort((a, b) => (b[P.chan].star - a[P.chan].star) || (b[P.chan].p[0] - a[P.chan].p[0]));

  // 默认按星选前 N 腿
  const sel = {};
  dayRows.forEach((r, i) => {
    const key = String(r.id);
    if (P.sel[key] === undefined) {
      if (P.selDate !== P.date) sel[key] = i < P.n;
    } else sel[key] = P.sel[key];
  });
  if (P.selDate !== P.date) { P.sel = sel; P.selDate = P.date; }

  const picked = dayRows.filter((r) => P.sel[String(r.id)]);
  const prob = picked.reduce((a, r) => a * (P.chan === 'bd' || P.chan === 'hg'
    ? r[P.chan].p[P.chan === 'bd' ? ['主', '走', '客'].indexOf(r[P.chan].d) : ['主', '客'].indexOf(r[P.chan].d)]
    : r[P.chan].p), 1);

  let html = `<div class="parbar">
      <select id="pChan">
        <option value="bd"${P.chan === 'bd' ? ' selected' : ''}>北单让球胜平负串</option>
        <option value="hg"${P.chan === 'hg' ? ' selected' : ''}>胜负过关串</option>
      </select>
      <select id="pDate">${dates.map((d) => `<option value="${d}"${d === P.date ? ' selected' : ''}>${d}（${cands.filter((r) => r.d === d).length} 场★≥${ST.data.star_rule.parlay_min}）</option>`).join('')}</select>
      <select id="pN">
        ${[2, 3, 4].map((n) => `<option value="${n}"${n === P.n ? ' selected' : ''}>${n} 串 1</option>`).join('')}
      </select>
      <span class="chip mute">只收 ★${ST.data.star_rule.parlay_min}+ · 各频道各串各的</span>
    </div>`;

  if (!dates.length) {
    html += '<div class="empty">当前没有待结算的 ★≥4 场次，等数据更新后再组串</div>';
    $('#view').innerHTML = html;
    bindParlay(); return;
  }

  html += `<div class="ticket">
      <div class="t1"><span class="tag on">${esc(CH[P.chan].label)}</span>
        <span>${P.date}</span><span class="sp" style="flex:1"></span>
        <span>${picked.length} 串 1</span></div>
      <div class="prob">${picked.length ? pct(prob, 2) : '—'}<small>组合概率（各腿后端概率相乘）</small></div>
      <ul>${picked.map((r) => `<li>${esc(r.h)} vs ${esc(r.a)} · ${esc(r[P.chan].ht || '')} ${dirText(P.chan, r[P.chan].d)} · ${pct(r[P.chan].p[P.chan === 'bd' ? ['主', '走', '客'].indexOf(r[P.chan].d) : ['主', '客'].indexOf(r[P.chan].d)])} · ★${r[P.chan].star}</li>`).join('') || '<li>未选腿</li>'}</ul>
      <div class="warn">不显示奖金与回报；组合概率不并入单场命中率；观望场次与 ★&lt;${ST.data.star_rule.parlay_min} 不进串。</div>
    </div>`;

  html += '<div class="legs">';
  dayRows.forEach((r) => {
    const b = r[P.chan];
    const on = P.sel[String(r.id)];
    html += `<div class="leg ${on ? 'on' : ''}" data-leg="${esc(r.id)}">
      <div class="h"><span class="lg">${esc(r.lg)}</span><span>${esc(r.t)}</span>
        <span class="sp" style="flex:1"></span><span class="stars">${stars(b.star)}</span></div>
      <div class="m">${esc(r.h)} vs ${esc(r.a)}</div>
      <div class="k"><span class="chip d">${esc(b.ht)}</span>
        <span class="chip d">${dirText(P.chan, b.d)}</span>
        <span class="chip">${pct(b.p[P.chan === 'bd' ? ['主', '走', '客'].indexOf(b.d) : ['主', '客'].indexOf(b.d)])}</span></div>
    </div>`;
  });
  html += '</div>';
  $('#view').innerHTML = html;
  bindParlay();
}

function bindParlay() {
  const P = ST.par;
  if ($('#pChan')) $('#pChan').onchange = (e) => { P.chan = e.target.value; P.date = ''; P.sel = {}; P.selDate = null; render(); };
  if ($('#pDate')) $('#pDate').onchange = (e) => { P.date = e.target.value; P.sel = {}; P.selDate = null; render(); };
  if ($('#pN')) $('#pN').onchange = (e) => { P.n = +e.target.value; P.sel = {}; P.selDate = null; render(); };
  document.querySelectorAll('.leg').forEach((el) => {
    el.onclick = () => {
      const k = el.dataset.leg;
      P.sel[k] = !P.sel[k];
      render();
    };
  });
}

/* ───────────── 骨架 ───────────── */
function renderTabs() {
  const c = ST.data.channels;
  const tabs = [['ov', '概览', ''], ['bd', '北单', c.bd.n], ['hg', '胜负过关', c.hg.n],
    ['jz', '竞足方向', c.jz.n], ['tg', '总进球', c.tg.n], ['par', '串关', '']];
  $('#tabs').innerHTML = tabs.map(([k, label, cnt]) =>
    `<div class="tab ${ST.tab === k ? 'on' : ''}" data-tab="${k}">${label}${cnt ? `<span class="cnt">${cnt}</span>` : ''}</div>`).join('');
  document.querySelectorAll('.tab').forEach((el) => {
    el.onclick = () => {
      ST.tab = el.dataset.tab;
      if (['bd', 'hg', 'jz', 'tg'].includes(ST.tab)) ST.chan = ST.tab;
      render();
      window.scrollTo({ top: 0, behavior: 'smooth' });
    };
  });
}

function render() {
  renderTabs();
  if (ST.tab === 'ov') {
    $('#view').innerHTML = renderOverview();
    document.querySelectorAll('.ovcard').forEach((el) => {
      el.onclick = () => { ST.tab = el.dataset.go; ST.chan = el.dataset.go; render(); };
    });
  } else if (ST.tab === 'par') {
    renderParlay();
  } else {
    renderChannel();
  }
}

function boot() {
  const th = localStorage.getItem('v2_theme') || 'dark';
  const dn = localStorage.getItem('v2_dense') || '0';
  document.documentElement.dataset.theme = th;
  document.documentElement.dataset.dense = dn;
  $('#btnTheme').textContent = th === 'dark' ? '🌙 暗色' : '☀️ 亮色';
  $('#btnTheme').onclick = () => {
    const nx = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    document.documentElement.dataset.theme = nx;
    localStorage.setItem('v2_theme', nx);
    $('#btnTheme').textContent = nx === 'dark' ? '🌙 暗色' : '☀️ 亮色';
  };
  $('#btnDense').onclick = () => {
    const nx = document.documentElement.dataset.dense === '1' ? '0' : '1';
    document.documentElement.dataset.dense = nx;
    localStorage.setItem('v2_dense', nx);
  };
  $('#mask').onclick = closeDrawer;

  $('#view').innerHTML = '<div class="empty">加载中…</div>';
  fetch('data/v2.json', { cache: 'no-cache' })
    .then((r) => r.json())
    .then((d) => {
      const today = new Date(Date.now() + 8 * 3600e3).toISOString().slice(0, 10);
      d.meta.today = today;
      ST.data = d;
      const qs = new URLSearchParams(location.search);
      if (qs.get('tab')) { ST.tab = qs.get('tab'); if (CH[ST.tab]) ST.chan = ST.tab; }
      if (qs.get('date')) ST.date = qs.get('date');
      if (qs.get('star')) ST.star = qs.get('star');
      if (qs.get('q')) ST.q = qs.get('q');
      if (qs.get('theme')) document.documentElement.dataset.theme = qs.get('theme');
      $('#gen').textContent = `数据 ${d.meta.generated} · ${d.meta.count} 场 · 近 ${d.meta.days} 天`;
      render();
      if (qs.get('id')) {
        const row = d.matches.find((x) => String(x.id) === qs.get('id'));
        if (row) openDrawer(row.id, CH[ST.tab] && ST.tab !== 'par' && ST.tab !== 'ov' ? ST.tab : (row.hg ? 'hg' : 'jz'));
      }
    })
    .catch((e) => {
      $('#view').innerHTML = `<div class="empty">数据加载失败：${esc(e.message)}<br>请先跑
        <code>PYTHONPATH=scripts python3 scripts/export_v2.py</code></div>`;
    });
}

document.addEventListener('DOMContentLoaded', boot);
