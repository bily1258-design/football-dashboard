/* 赛事推演 v2 — 前端只渲染后端字段，不做概率/阈值/净值计算
   骨架: .app(grid) = aside.rail + .stage > header.topbar + .wrap(overview/channels/dates/toolbar/main.grid)
   浮层: scrim / drawer / modal(导入) / toast
   唯一允许的前端算术: 串关组合概率 = 各腿后端概率相乘；图表仅做像素缩放 */
'use strict';

const $ = (s, r) => (r || document).querySelector(s);
const $$ = (s, r) => Array.from((r || document).querySelectorAll(s));
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const pct = v => (v == null || isNaN(v)) ? '—' : (v * 100).toFixed(1) + '%';
/* 后端已按百分数给的命中率（53.7 表示 53.7%） */
const pf = v => (v == null || isNaN(v)) ? '—' : Number(v).toFixed(1) + '%';
const num = v => (v == null || isNaN(v)) ? '—' : Number(v).toFixed(2);
const WD = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
const STAR = n => '★'.repeat(Math.max(0, Math.min(5, n || 0))) || '☆';

const CH = {
  bd: { label: '北单让球胜平负', short: '北单', dirs: ['主', '走', '客'] },
  hg: { label: '胜负过关', short: '胜负过关', dirs: ['主', '客'] },
  jz: { label: '竞足方向', short: '竞足方向', dirs: ['主', '平', '客'] },
  tg: { label: '总进球', short: '总进球', dirs: [] }
};
const TABS = ['ov', 'bd', 'hg', 'jz', 'tg', 'par'];
const PAGE = 48;

const LS = {
  get(k, d) { try { const v = localStorage.getItem(k); return v == null ? d : JSON.parse(v); } catch (e) { return d; } },
  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) { } }
};

const ST = {
  data: null, tab: 'bd', chan: 'bd', date: 'today', star: '0', sort: 'star',
  showRank: false, onlyWatch: false, limit: PAGE, q: '',
  watch: new Set(LS.get('v2_watch', [])),
  par: { chan: 'hg', date: 'today', n: 4, sel: [], scope: 'pending' },
  openId: null
};

/* ───────── 数据工具 ───────── */
function dates() {
  const m = new Map();
  (ST.data.matches || []).forEach(r => { if (r.d) m.set(r.d, (m.get(r.d) || 0) + 1); });
  return Array.from(m.entries()).sort((a, b) => a[0] < b[0] ? -1 : 1).map(([d, n]) => ({ d, n }));
}
const todayStr = () => ST.data.meta.today || new Date().toISOString().slice(0, 10);
function shiftDate(s, k) {
  /* 用本地日历日计算，避免 toISOString 的 UTC 偏移把日期挪一天 */
  const t = new Date(s + 'T12:00:00');
  t.setDate(t.getDate() + k);
  const p = n => String(n).padStart(2, '0');
  return t.getFullYear() + '-' + p(t.getMonth() + 1) + '-' + p(t.getDate());
}
function dateOf(key) {
  const t = todayStr();
  if (key === 'today') return t;
  if (key === 'tomorrow') return shiftDate(t, 1);
  if (key === 'yesterday') return shiftDate(t, -1);
  return key; // 'all' 或具体日期
}
const chOf = (r, ch) => r[ch] || null;
/* 该频道被推荐腿的后端概率（原样取，不计算） */
function probOf(ch, b) {
  if (!b) return null;
  if (ch === 'jz') return b.p;
  if (ch === 'tg') return b.g && b.g[0] ? b.g[0][1] : null;
  if (!b.p) return null;
  const i = (CH[ch].dirs || []).indexOf(b.d);
  return i >= 0 ? b.p[i] : null;
}
function oddOf(ch, b) {
  if (!b) return null;
  if (ch === 'bd') { const i = (CH.bd.dirs).indexOf(b.d); return b.odds && b.odds[i] > 1 ? b.odds[i] : null; }
  if (ch === 'hg') return null; /* 胜负过关源里只有水位，无赔率，不臆造 */
  return null;
}
function hitBadge(h) {
  if (h === true) return '<span class="hitbadge ok">✓</span>';
  if (h === false) return '<span class="hitbadge no">✘</span>';
  return '<span class="hitbadge wait">·</span>';
}
const scoreTxt = r => (typeof r.sc === 'string' ? r.sc : (Array.isArray(r.sc) ? r.sc.join('-') : ''));

function pass(r) {
  if (ST.onlyWatch && !ST.watch.has(r.id)) return false;
  const want = dateOf(ST.date);
  if (want !== 'all' && r.d !== want) return false;
  if (ST.tab === 'par') return true;
  const ch = ST.tab;
  const b = chOf(r, ch);
  if (!b) return false;
  if (ch !== 'tg') {
    const need = +ST.star;
    if (need > 0 && (b.star || 0) < need) return false;
  }
  return true;
}
function sorted(rows) {
  const ch = ST.tab === 'par' ? ST.par.chan : ST.tab;
  const out = rows.slice();
  if (ST.sort === 'time') {
    out.sort((a, b) => (a.d + ' ' + a.t).localeCompare(b.d + ' ' + b.t));
  } else if (ST.sort === 'prob') {
    out.sort((a, b) => (probOf(ch, chOf(b, ch)) || 0) - (probOf(ch, chOf(a, ch)) || 0));
  } else {
    out.sort((a, b) => {
      const sa = chOf(a, ch) ? (chOf(a, ch).star || 0) : 0, sb = chOf(b, ch) ? (chOf(b, ch).star || 0) : 0;
      if (sb !== sa) return sb - sa;
      return (probOf(ch, chOf(b, ch)) || 0) - (probOf(ch, chOf(a, ch)) || 0);
    });
  }
  return out;
}
const rowsFor = ch => (ST.data.matches || []).filter(r => chOf(r, ch));

/* ───────── toast / 浮层 ───────── */
let toastT = null;
function toast(msg) {
  const t = $('#toast');
  t.textContent = msg; t.classList.add('on');
  clearTimeout(toastT);
  toastT = setTimeout(() => t.classList.remove('on'), 2200);
}
function closeAll() {
  $('#scrim').classList.remove('on');
  $('#drawer').classList.remove('on');
  $('#modal').classList.remove('on');
  ST.openId = null;
}
function openDrawer(id) {
  ST.openId = id;
  const r = (ST.data.matches || []).find(x => x.id === id);
  if (!r) return;
  $('#drawer').innerHTML = drawerHTML(r);
  $('#scrim').classList.add('on');
  $('#drawer').classList.add('on');
  history.replaceState(null, '', `?tab=${ST.tab}&chan=${ST.chan}&date=${encodeURIComponent(ST.date)}&star=${ST.star}&id=${encodeURIComponent(id)}`);
}

/* ───────── 概览 ───────── */
function ovSummary() {
  const t = dateOf('today');
  const todayRows = (ST.data.matches || []).filter(r => r.d === t);
  const chs = Object.keys(ST.data.channels).filter(k => ST.data.channels[k].rate != null);
  const best = chs.slice().sort((a, b) => ST.data.channels[b].rate - ST.data.channels[a].rate)[0];
  const bits = [`今日 ${todayRows.length} 场`];
  if (best) bits.push(`${CH[best] ? CH[best].short : best} ${pf(ST.data.channels[best].rate)}`);
  bits.push(ST.watch.size ? `关注 ${ST.watch.size}` : '未关注');
  return bits.join(' · ');
}
function ovChartHTML() {
  const ks = Object.keys(ST.data.channels).filter(k => ST.data.channels[k].rate != null);
  if (!ks.length) return '';
  const rowH = 26, W = 340, L = 74, R = 46, H = ks.length * rowH + 8;
  const max = Math.max.apply(null, ks.map(k => ST.data.channels[k].rate)) || 1;
  let s = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="各频道历史命中率">`;
  ks.forEach((k, i) => {
    const c = ST.data.channels[k], y = 4 + i * rowH;
    const w = Math.max(2, (c.rate / max) * (W - L - R));
    s += `<text class="lab" x="0" y="${y + 14}">${esc(CH[k] ? CH[k].short : k)}</text>`;
    s += `<rect x="${L}" y="${y + 4}" width="${W - L - R}" height="13" rx="4" fill="var(--card2)"/>`;
    s += `<rect x="${L}" y="${y + 4}" width="${w}" height="13" rx="4" fill="var(--acc)" opacity=".78"/>`;
    s += `<text x="${W - R + 4}" y="${y + 14}">${pf(c.rate)}</text>`;
  });
  return s + '</svg>';
}
function renderOv() {
  const chs = ST.data.channels;
  $('#ovSum').textContent = ovSummary();
  if ($('#overview').dataset.open !== '1') return;
  /* 今日概览: 场次/已完场/各频道今日命中·判定 + 今日重点(后端 today 块, 前端零计算) */
  const td = ST.data.today;
  if (td) {
    const st = td.by_ch || {};
    const cells = Object.keys(CH).filter(k => k !== 'par' && k !== 'tg').map(k => {
      const c = st[k];
      if (!c || !c.n) return `<div class="st"><b>—</b><span>${esc(CH[k].short)} 今日无判定</span></div>`;
      return `<div class="st"><b>${c.hit}/${c.n}</b><span>${esc(CH[k].short)} 命中·判定 ${c.rate === null ? '—' : pf(c.rate)}</span></div>`;
    }).join('');
    const oSt = $('#ovStat');
    if (oSt) oSt.innerHTML = `<div class="st"><b>${td.matches}</b><span>当日场次 ${esc(td.date)}</span></div>`
      + `<div class="st"><b>${td.done}</b><span>已完场</span></div>` + cells;
    const oTop = $('#ovTop');
    if (oTop) oTop.innerHTML = (td.top && td.top.length)
      ? `<div class="tophd"><b>今日重点</b><span class="note">★ 最高的前 ${td.top.length} 场 · 后端挑选，前端只展示</span></div><ol class="toplist">`
        + td.top.map(x => `<li data-id="${esc(x.id)}"><span class="tt">${esc(x.t || '')}</span>`
          + `<b>${esc(x.h)} vs ${esc(x.a)}</b>`
          + `<span class="tag on">${esc((CH[x.ch] || {}).short || x.ch)} ${esc(x.dir || '')}${x.ht ? ' ' + esc(x.ht) : ''}</span>`
          + `<span class="sp"></span><span>${STAR(x.star)}</span>`
          + (x.pend ? '<span class="tag">待结算</span>' : `<span class="sc2">${esc(x.sc || '—')}</span>`)
          + `<span class="note">${esc(x.lg || '')}</span></li>`).join('') + '</ol>'
      : '';
  }
  $('#ovChart').innerHTML = ovChartHTML();
  $('#ovCards').innerHTML = Object.keys(CH).map(k => {
    const c = chs[k]; if (!c) return '';
    const st = c.stars || {};
    const ks = Object.keys(st).sort();
    const maxn = Math.max.apply(null, ks.map(x => st[x].n).concat([1]));
    const bars = (k === 'tg' || ks.length < 2) ? '<span class="note">展示型 · 不评星</span>' : ks.map(x => {
      const h = Math.max(3, (st[x].n / maxn) * 38);
      return `<span class="bar" title="★${esc(x)} ${esc(st[x].n)} 场 · ${pf(st[x].rate)}"><i style="height:${h}px"></i><b>${esc(x)}</b></span>`;
    }).join('');
    return `<div class="ovcard" data-go="${k}">
      <h3>${esc(CH[k].short)}</h3>
      <div class="note">${esc(c.note || '')}</div>
      <div class="big">${pf(c.rate)}<small>${c.n} 场</small></div>
      <div class="bars">${bars}</div>
      <div class="note" style="margin-top:20px">★ 分布（柱高 = 场次）</div>
    </div>`;
  }).join('');
  const r = ST.data.star_rule;
  $('#ovRule').innerHTML = `<b>星级口径</b><br>${esc(r.text)}<br>${esc(r.text_jz || '')}
    <br>串关：只收 ${esc(r.parlay_min)}★ 及以上，${esc(r.parlay_note || '')}
    <br><b>全部由后端算好写入 JSON，前端只做展示。</b>`;
}

/* ───────── rail / tab ───────── */
const tabCount = k => {
  const s = new Set();
  (ST.data.matches || []).forEach(r => { if (r[k]) s.add(r.id); });
  return s.size;
};
function renderNav() {
  const items = TABS.map(k => {
    const lab = k === 'ov' ? '今日概览' : k === 'par' ? '串关' : CH[k].short;
    const cnt = k === 'ov' || k === 'par' ? '' : `<span class="cnt">${tabCount(k)}</span>`;
    return `<button class="ritem ${ST.tab === k ? 'on' : ''}" data-tab="${k}" role="tab" aria-selected="${ST.tab === k}">${lab}${cnt}</button>`;
  }).join('');
  $('#rail').innerHTML = `<div class="brand">赛事推演 <small>v2</small></div>
    <div class="rlabel">频道</div>${items}
    <div class="rsp"></div>
    <div class="rfoot">
      <button class="iconbtn" data-theme>🌙 主题</button>
      <button class="iconbtn" data-import>导入</button>
    </div>`;
  $('#channels').innerHTML = TABS.map(k => {
    const lab = k === 'ov' ? '概览' : k === 'par' ? '串关' : CH[k].short;
    return `<button class="tab ${ST.tab === k ? 'on' : ''}" data-tab="${k}" role="tab" aria-selected="${ST.tab === k}">${lab}</button>`;
  }).join('');
}

/* ───────── 日期条 ───────── */
function renderDates() {
  const bar = $('#dates');
  if (ST.tab === 'ov') { bar.innerHTML = ''; bar.style.display = 'none'; return; }
  bar.style.display = 'flex';
  const list = dates();
  const t = todayStr();
  const map = { today: '今天', tomorrow: '明天', yesterday: '昨天' };
  const quick = ['today', 'tomorrow', 'yesterday'].map(k => {
    const d = dateOf(k), rec = list.find(x => x.d === d);
    return `<button class="dchip ${ST.date === k ? 'on' : ''} ${d === t ? 'today' : ''}" data-date="${k}">
      <b>${map[k]}</b><small>${d.slice(5)}${rec ? ' · ' + rec.n : ' · 0'}</small></button>`;
  }).join('');
  const all = `<button class="dchip ${ST.date === 'all' ? 'on' : ''}" data-date="all"><b>全部</b><small>${ST.data.meta.count} 场</small></button>`;
  const rest = list.slice().reverse().map(x => {
    const wd = WD[new Date(x.d + 'T00:00:00').getDay()];
    const isOn = ST.date === x.d;
    return `<button class="dchip ${isOn ? 'on' : ''} ${x.d === t ? 'today' : ''}" data-date="${x.d}">
      <b>${x.d.slice(5)}</b><small>${wd} · ${x.n}</small></button>`;
  }).join('');
  bar.innerHTML = quick + all + rest;
  const on = bar.querySelector('.dchip.on');
  if (on && on.scrollIntoView) on.scrollIntoView({ block: 'nearest', inline: 'center' });
}

/* ───────── 工具条 ───────── */
function renderToolbar(shown, total) {
  const tb = $('#toolbar');
  if (ST.tab === 'ov') { tb.innerHTML = ''; tb.style.display = 'none'; return; }
  tb.style.display = 'flex';
  const starOpts = ['0', '1', '2', '3', '4', '5'];
  const starSel = ST.tab === 'tg' ? '' :
    `<select class="pill" id="selStar">${starOpts.map(s => `<option value="${s}" ${ST.star === s ? 'selected' : ''}>${s === '0' ? '星级全部' : '≥★' + s}</option>`).join('')}</select>`;
  const sorts = [['star', '星级'], ['prob', '概率'], ['time', '时间']];
  tb.innerHTML = `
    <button class="tgl ${ST.showRank ? 'on' : ''}" data-toggle="showRank">显示排名</button>
    <button class="tgl ${ST.onlyWatch ? 'on' : ''}" data-toggle="onlyWatch">仅看关注${ST.watch.size ? ' ' + ST.watch.size : ''}</button>
    <button class="tgl ${document.documentElement.dataset.dense === '1' ? 'on' : ''}" data-toggle="dense">紧凑</button>
    ${starSel}
    <span class="pill">${shown} / ${total} 场</span>
    <div class="seg">${sorts.map(([k, l]) => `<button data-sort="${k}" class="${ST.sort === k ? 'on' : ''}">${l}</button>`).join('')}</div>`;
}

/* ───────── 卡片 ─────────
   信息架构(定稿):
     card-top  联赛 · 编号 · ★★★ · 状态
     fixture   [排名] 主队 比分 客队 [排名]   (grid 20px 1fr auto 1fr 20px)
     metaline  亚盘 / 大小(期望总进球λ) / 来源 / 战意    ← 热度、阵容暂无数据源, 不渲染
     prob      三档概率条(pbar) + 八档总进球分布(dist) + 图例
     ai row    方向 chip · 覆盖概率 · [AI 推演]
     footer    关注 · 来源 · 编号
   全部数值取自后端 v2.json, 前端只画不算。 */
function chipOdd(ch, b) {
  const o = oddOf(ch, b);
  if (o == null) return '';
  return `<span class="chip">@${num(o)}</span>`;
}
const SRC_TXT = { beidan: '北单', jingcai: '竞彩', ahbd: '亚盘' };
/* 源字段是下划线拼接, 如 beidan_jingcai → 北单·竞彩 */
const srcTxt = s => !s ? '—'
  : String(s).split(/[_+,]/).map(x => SRC_TXT[x] || x).filter(Boolean).join('·') || '—';
const dirLab = (ch, d) => {
  if (!d) return '—';
  if (ch === 'bd') return d === '走' ? '走盘' : d + '赢盘';
  if (ch === 'hg') return d + '赢盘';
  if (ch === 'jz') return d === '平' ? '平局' : d + '胜';
  return d;
};
const SG = { '主': 'h', '客': 'a', '走': 'p', '平': 'm' };
const noTxt = r => (r.bn ? '北单' + r.bn : (r.jn ? '竞彩' + r.jn : '#' + r.id));

/* 金属行: 有源才渲染, 缺数据的位不臆造 */
function metaLine(r) {
  const it = [];
  if (r.ah && r.ah.t) {
    it.push(`<span class="mt"><i>亚盘</i>${esc(r.ah.t)}${r.ah.w != null ? ' <b>' + num(r.ah.w) + '</b>' : ''}</span>`);
  }
  if (r.lam) it.push(`<span class="mt"><i>大小</i>${num(r.lam)}球<i>期望</i></span>`);
  if (r.src) it.push(`<span class="mt"><i>来源</i>${esc(srcTxt(r.src))}</span>`);
  if (r.imp != null) it.push(`<span class="mt"><i>战意</i>${num(r.imp)}</span>`);
  return it.length ? `<div class="ml">${it.join('')}</div>` : '';
}

/* 概率区: 三档概率条 + 八档总进球分布 + 图例 */
function probBlock(r, ch, b) {
  if (!b) return '';
  let pb = '';
  const dirs = ch === 'jz' ? (b.d3 || CH.jz.dirs) : (CH[ch].dirs || []);
  const ps = ch === 'jz' ? b.p3 : b.p;
  if (ps && dirs && ps.length === dirs.length && ps.some(x => x > 0)) {
    const segs = dirs.map((d, i) =>
      `<span class="sg ${SG[d] || 'p'}${d === b.d ? ' on' : ''}" style="flex:${Math.max(0.02, ps[i] || 0)}"></span>`).join('');
    const legend = dirs.map((d, i) =>
      `<span class="lgi${d === b.d ? ' on' : ''}">${esc(dirLab(ch, d))} ${pct(ps[i])}</span>`).join('');
    pb = `<div class="pbar">${segs}</div><div class="plegend">${legend}</div>`;
  } else if (ch === 'tg' && b.g) {
    pb = `<div class="plegend">${b.g.map((g, k) =>
      `<span class="lgi${k === 0 ? ' on' : ''}">${esc(g[0])}球 ${pct(g[1])}</span>`).join('')}</div>`;
  }
  /* 八档分布: 后端泊松; 前端只按最大档做像素归一 */
  let dist = '';
  if (r.dist && r.dist.length) {
    const mx = Math.max.apply(null, r.dist) || 1;
    const bars = r.dist.map((p, i) =>
      `<span class="db${p === mx ? ' top' : ''}" style="height:${Math.max(3, Math.round(96 * p / mx))}%" title="${i < 7 ? i + '球' : '7球以上'} ${pct(p)}"></span>`).join('');
    const labs = r.dist.map((p, i) => `<span>${i < 7 ? i : '7+'}</span>`).join('');
    dist = `<div class="dist"><div class="dbars">${bars}</div><div class="dnum">${labs}</div></div>`;
  }
  if (!pb && !dist) return '';
  const note = (pb && dist) ? `<div class="pnote">八档总进球 · 后端泊松 λ ${num(r.lam)}</div>` : '';
  return `<div class="pb">${pb}${dist}${note}</div>`;
}

function cardHTML(r, i) {
  const ch = ST.tab;
  const b = chOf(r, ch);
  const watched = ST.watch.has(r.id);
  const sc = scoreTxt(r);
  const top = `<div class="ct">
      <span class="lg">${esc(r.lg || '')}</span>
      <span class="no">${esc(noTxt(r))}</span>
      <span class="ctstar">${ch !== 'tg' && b ? STAR(b.star) : ''}</span>
      <span class="sp"></span>
      ${r.warn ? `<span class="wn" title="避雷标记">${esc(r.warn)}</span>` : ''}
      <span class="stt">${sc ? '已完赛' : '待结算'}</span>
    </div>`;
  const fx = `<div class="fx">
      <span class="rk">${r.hr || '–'}</span>
      <span class="hm">${esc(r.h)}</span>
      <span class="sc">${esc(sc || 'vs')}</span>
      <span class="aw">${esc(r.a)}</span>
      <span class="rk">${r.ar || '–'}</span>
    </div>`;
  const pv = probOf(ch, b);
  const ai = `<div class="ai">
      ${b && b.d ? `<span class="chip d">${esc(dirLab(ch, b.d))}</span>` : ''}
      ${pv != null ? `<span class="cov">覆盖概率 <b>${pct(pv)}</b></span>` : ''}
      ${chipOdd(ch, b)}
      ${b && b.water != null && b.water > 0 ? `<span class="chip ${b.water < 1 ? 'up' : 'mute'}">水 ${num(b.water)}</span>` : ''}
      ${b && b.lg ? `<span class="chip up">模型同向</span>` : ''}
      <span class="sp"></span>
      <button class="aibtn" data-open="${esc(r.id)}">AI 推演</button>
    </div>`;
  const ft = `<div class="ft">
      <button class="wbtn ${watched ? 'on' : ''}" data-watch="${esc(r.id)}" aria-label="关注">${watched ? '★ 已关注' : '☆ 关注'}</button>
      <span class="sp"></span>
      <span class="fti">来源 ${esc(srcTxt(r.src))}</span>
      <span class="fti">编号 ${esc(r.bn || r.jn || r.id)}</span>
      ${b ? hitBadge(b.hit === 1 ? true : b.hit === 0 ? false : null) : ''}
    </div>`;
  return `<div class="card${b && b.hit === 1 ? ' won' : ''}${b && b.hit === 0 ? ' lost' : ''}" data-id="${esc(r.id)}">${top}${fx}${metaLine(r)}${probBlock(r, ch, b)}${ai}${ft}</div>`;
}

function renderGrid() {
  const g = $('#grid');
  if (ST.tab === 'ov') { g.innerHTML = ''; g.style.display = 'none'; return; }
  g.style.display = 'grid';
  if (ST.tab === 'par') return renderParlay();

  const total = rowsFor(ST.tab).filter(pass).length;
  const list = sorted(rowsFor(ST.tab).filter(pass));
  renderToolbar(Math.min(list.length, ST.limit), total);
  const slice = list.slice(0, ST.limit);
  const more = list.length > slice.length
    ? `<div class="morewrap"><button class="more" id="btnMore">加载更多（还有 ${list.length - slice.length} 场）</button></div>` : '';
  if (!list.length) {
    g.innerHTML = `<div class="empty">该条件下没有场次<br><span style="font-size:12px">换个日期 / 降低星级 / 关掉「仅看关注」</span></div>`;
    return;
  }
  g.innerHTML = slice.map((r, i) => cardHTML(r, i)).join('') + more;
}

/* ───────── 串关（各频道各自成串） ───────── */
function renderParlay() {
  const g = $('#grid');
  const P = ST.par;
  const PV = ST.data.parlay_view || {};
  const CHN = { jz: '竞足', bd: '北单', hg: '胜负过关' };
  const ch = CHN[P.chan] ? P.chan : 'hg';
  const size = [3, 4].indexOf(+P.n) >= 0 ? +P.n : 4;
  $('#toolbar').style.display = 'none';

  const node = (PV.ch || {})[ch] || {};
  const S = (node.sizes || {})[String(size)] || {};
  const T5 = (node.top5 && node.top5.legs) ? node.top5 : null;
  const R = ((PV.review || {}).ch || {})[ch] || null;
  const revDate = (PV.review || {}).date || '';
  const today = PV.today || '';
  const dayLab = node.date && node.date === today ? '今天' : (node.date || '');
  /* 北单 = 让球胜平负三向：主/客 写「让胜/让负」，与票面口径一致 */
  const dirTxt = L => {
    const d = L.dir || '';
    if (ch !== 'bd') return d;
    return '让' + (d === '主' ? '胜' : d === '客' ? '负' : d);
  };

  const bar = `<div class="parbar">
      <select class="pill" id="parChan">${['jz', 'bd', 'hg'].map(k => `<option value="${k}" ${k === ch ? 'selected' : ''}>组票频道 · ${CHN[k]}</option>`).join('')}</select>
      <select class="pill" id="parN">${[3, 4].map(n => `<option value="${n}" ${n === size ? 'selected' : ''}>${n} 串 1</option>`).join('')}</select>
      <span class="pill">${node.relaxed ? `门槛 ≥${node.gate_p}% · 今日达门槛不足3腿，已放开取前几腿`
        : (node.min_p ? `每腿 ≥${node.min_p}% · 星级→概率 · Top5 出 5串3` : `不设概率门槛 · 按概率取顶层 · Top5 出 5串3`)}</span>
      <span class="pill">${CHN[ch]} 各自成串 · 不跨频道${node.date && node.date !== today ? ' · 数据日 ' + node.date : ''}</span>
      <span class="pill">组合概率 = 各腿相乘 · 非中奖率</span>
    </div>`;

  if (PV.error) { g.innerHTML = bar + `<div class="empty">组票引擎异常：${esc(PV.error)}</div>`; return; }
  const hdr = [];

  /* ① 摘要：其余入场腿按所选串法能出几张 */
  if (S.n) {
    const tail = `${S.win ? ` · 已全中 ${S.win} 张` : ''}${S.loss ? ` · 已不中 ${S.loss} 张` : ''}${S.pend ? ` · 待结算 ${S.pend} 张` : ''}`;
    hdr.push(`<div class="pvline ok">✅ ${esc(dayLab)}【${CHN[ch]}】其余 <b>${node.rest}</b> 腿，取前 <b>${S.legs}</b> 条 → <b>${S.n} 张 ${size}串1</b>
      ${node.min_p ? `（每腿 ≥${node.min_p}%）` : ''}，首张联合 ≈ <b>${pf(S.first_cover)}</b>${tail}</div>`);
  } else if (node.rest) {
    hdr.push(`<div class="pvline">${esc(dayLab)}【${CHN[ch]}】其余 ${node.rest} 腿凑不出 ${size}串1</div>`);
  } else {
    const n5 = (node.legs5 != null) ? node.legs5 : 0;
    hdr.push(`<div class="pvline">${esc(dayLab)}【${CHN[ch]}】过门槛腿只有 ${node.legs || n5} 条，凑不出 ${size}串1</div>`);
  }

  /* ①b 门槛放开提示: 当日达门槛腿不足 3 条 */
  if (node.relaxed) {
    hdr.push(`<div class="pvline warn">⚠️ ${esc(dayLab)}【${CHN[ch]}】达 ${node.gate_p}% 门槛的腿只有 ${node.gate_n != null ? node.gate_n : 0} 条，已放开门槛取前 ${node.legs} 条成票（门槛外补位，非达标票）</div>`);
  }
  /* ② 昨日复盘（腿级判定 + 95%CI + 观望 + 完场） */
  if (R) {
    hdr.push(`<div class="pvline">昨日(${esc(revDate)})复盘 ${R.hit}/${R.decided} 判定
      （${pf(R.rate)}${R.ci ? ` · 95%CI ${R.ci[0]}~${R.ci[1]}%` : ''}）
      · 观望 ${R.wait} · 完场 ${R.done}</div>`);
    const marks = (R.tickets || []).map(t => t.ok === true ? '✓'
      : t.ok === false ? `✗${t.hit_legs}/${t.size}` : '⏳').join(' ');
    hdr.push(`<div class="pvline">该日(${esc(revDate)})模型重放：${R.t_n} 张 ${R.size}串1 · 全中 ${R.t_win}/${R.t_n}
      ${marks ? '· ' + esc(marks) : ''}——按当日规则重算，非实际票面</div>`);
  }

  /* ③ 近 7 天模型重放 */
  const rp = (PV.replay || []).map(x => {
    const v = (x.ch || {})[ch] || {};
    const lab = x.date === today ? '今天' : x.date.slice(5);
    if (!v.n) return v.legs5 ? `${lab} 空仓(${v.legs5}腿)` : `${lab} —`;
    if (x.pend || v.n === v.pend) return `${lab} ⏳${v.win}/${v.n}`;
    return `${lab} ${v.win === v.n ? '✓' : '✗'}${v.win}/${v.n}`;
  }).join(' · ');
  if (rp) hdr.push(`<div class="pvline">近 7 天模型重放（按规则重算，非票面）：${esc(rp)}</div>`);

  /* ④ 本频道 Top5：固定 1 张 5串3 复式（C(5,3)=10 注） */
  if (T5) {
    const t5cnt = [`命中 ${T5.win || 0}`, `已废 ${T5.loss || 0}`, `待结算 ${T5.pend || 0}`].join(' · ');
    hdr.push(`<div class="pvline">本频道 Top5 · 5串3 复式 1 张 · ${T5.bets} 注 · ${t5cnt}
      ${T5.ok === true ? ' ✓ 全中' : T5.ok === false ? ' ✘ 未中' : ''}</div>`);
  }

  /* ⑤ 腿行 */
  const legLi = L => {
    const hb = (L.hit === null || L.hit === undefined) ? '<span class="pill">待结算</span>'
      : (+L.hit === 1 ? '<span class="hitbadge ok">✓ 命中</span>' : '<span class="hitbadge no">✘ 未中</span>');
    return `<li data-parleg="${esc(L.id)}">
        <div class="m"><b>${esc(L.h)} vs ${esc(L.a)}</b></div>
        <div class="k"><span class="sub">${esc(L.lg || '')}${L.no ? ' · ' + esc(L.no) : ''}${L.ht ? ' · 让球 ' + esc(L.ht) : ''}</span></div>
        <div class="k"><span class="tag on">${esc(dirTxt(L))} ${pf(L.cover)}</span>
          ${L.sp ? `<span class="tag">@${L.sp}</span>` : ''}${hb}
          ${L.sc ? `<span class="tag sc2">${esc(L.sc)}</span>` : ''}
          <span class="tag">AI ›</span></div>
      </li>`;
  };

  /* ⑥ Top5 复式票面（5串3） */
  let t5html = '';
  if (T5) {
    const res5 = T5.ok === true ? '<span class="hitbadge ok">✓ 全中</span>'
      : T5.ok === false ? '<span class="hitbadge no">✗ 未中</span>'
        : '<span class="pill">待结算</span>';
    t5html = `<div class="ticket pv">
        <div class="t1"><b style="color:var(--tx);font-size:13.5px">【${CHN[ch]}】5 串 ${T5.size}</b>
          <span class="pill">本频道 Top5 · 复式 ${T5.bets} 注</span>${res5}</div>
        <ul>${T5.legs.map(legLi).join('')}</ul>
        <div class="warn">命中 ${T5.win || 0}/${T5.bets} 注 · 已废 ${T5.loss || 0} 注 · 待结算 ${T5.pend || 0} 注 · 每注 2 元，共 ${T5.bets * 2} 元；组合为各注命中腿概率相乘，非中奖率。</div>
      </div>`;
  }

  /* ⑦ 其余入场腿：按所选串法逐张票面 */
  const tickets = (S.tickets || []).map((t, i) => {
    const res = t.ok === true ? '<span class="hitbadge ok">整串命中 ✓</span>'
      : t.ok === false ? '<span class="hitbadge no">整串未中 ✘</span>'
        : '<span class="pill">待结算</span>';
    const legs = (t.legs || []).map(legLi).join('');
    return `<div class="ticket pv">
        <div class="t1"><b style="color:var(--tx);font-size:13.5px">【${CHN[ch]}】${t.size} 串 1${S.n > 1 ? ` · 第 ${i + 1}/${S.n} 张` : ''}</b>
          <span class="pill">${esc(t.date || '')} · ${t.size} 腿</span>${res}</div>
        <ul>${legs}</ul>
        <div class="prob">${pf(t.cover)}<small>组合覆盖概率 = 各腿概率相乘；假设各场独立，这是乘积不是中奖率。</small></div>
        <div class="warn">奖金预估 ≈ ${t.bonus != null ? '¥' + t.bonus : '—（有腿缺 SP，暂不估）'}
          = 各腿赔率相乘 × 2${ch === 'jz' ? '（竞足 SP 已含返奖）' : ' × 65%'}。按当前参考赔率预估（16:00 快照同源），终赔以开奖为准；${ch === 'jz' ? '竞足奖金=2×SP' : '北单奖金=2×SP×65%'}，不含派奖细则。</div>
      </div>`;
  }).join('');

  const body = (t5html + tickets) || `<div class="empty">${esc(dayLab)}【${CHN[ch]}】没有够格的腿可组票；可换组票频道或串法</div>`;
  g.innerHTML = bar + `<div class="pvhdr">${hdr.join('')}</div>` + body;
}

/* ───────── 抽屉 ───────── */
function drawerHTML(r) {
  const rowsCh = Object.keys(CH).filter(k => r[k]);
  const cur = rowsCh.includes(ST.tab) ? ST.tab : rowsCh[0];
  const b = r[cur];
  const F = ST.data.factors;
  const factorRow = (lab, f, note) => {
    const rate = f && f.rate != null ? pf(f.rate) : '—';
    const n = f && f.n != null ? f.n + ' 场' : '无样本';
    return `<tr><td>${esc(lab)}${note ? `<br><span style="color:var(--tx3);font-size:11px">${esc(note)}</span>` : ''}</td>
      <td class="num">${rate}</td><td style="color:var(--tx3);font-size:11.5px">${n}</td></tr>`;
  };
  const others = rowsCh.filter(k => k !== cur).map(k => {
    const ob = r[k];
    const p = probOf(k, ob);
    let extra = '';
    if (k === 'tg' && ob.g) extra = ob.g.map(g => `${g[0]}球 ${pct(g[1])}`).join(' / ');
    else extra = `${ob.d || ''} ${p != null ? pct(p) : ''}`;
    return `<tr><td>${esc(CH[k].short)}</td><td class="num">${esc(extra)}</td>
      <td style="color:var(--tx3);font-size:11.5px">${k === 'tg' ? '' : STAR(ob.star)}</td></tr>`;
  }).join('');

  const sim = (r.sim || []).slice(0, 5).map(s =>
    `<div class="simrow"><span>${esc(s.h)}</span><span class="s">vs</span><span>${esc(s.a)}</span>
      <span style="flex:1"></span><span class="s">${esc(s.sc || '')}</span>
      ${s.sim != null ? `<span class="s">相似 ${(s.sim * 100).toFixed(0)}%</span>` : ''}</div>`).join('');

  const star = b && b.star != null ? STAR(b.star) : '☆';
  return `<div class="dhead">
      <div><h2>${esc(r.h)} vs ${esc(r.a)}</h2>
        <div class="sub">${esc(r.lg || '')} · ${esc(r.d)} ${esc(r.t)} · ${esc(r.lg3 || '')}
        ${r.sc ? ' · 比分 ' + esc(scoreTxt(r)) : ''}</div></div>
      <span class="sp" style="margin-left:auto"></span>
      <button class="iconbtn" data-import>导入</button>
      <button class="iconbtn" id="dClose">关闭</button>
    </div>
    <div class="dbody">
      <div class="sec"><h4>${esc(CH[cur].short)} 口径</h4>
        <table class="f">
          <tr><td>方向 / 概率</td><td class="num">${esc(b.d || (b.g ? '进球分布' : '—'))} ${pct(probOf(cur, b))}</td>
              <td>${cur === 'tg' ? '' : star}</td></tr>
          ${b.ht ? `<tr><td>让球盘口</td><td class="num">${esc(b.ht)}</td><td></td></tr>` : ''}
          ${b.g ? `<tr><td>进球概率</td><td class="num">${b.g.map(g => esc(g[0]) + '球 ' + pct(g[1])).join(' / ')}</td><td></td></tr>` : ''}
          ${b.odds ? `<tr><td>赔率</td><td class="num">${b.d && CH.bd.dirs.includes(b.d) && b.odds[CH.bd.dirs.indexOf(b.d)] > 1 ? '@' + num(b.odds[CH.bd.dirs.indexOf(b.d)]) : (b.odds > 1 ? '@' + num(b.odds) : '—')}</td><td style="color:var(--tx3);font-size:11.5px">仅展示有效值</td></tr>` : ''}
          ${b.water != null && b.water > 0 ? `<tr><td>水位</td><td class="num">${num(b.water)}</td><td style="color:var(--tx3);font-size:11.5px">非赔率</td></tr>` : ''}
          <tr><td>赛果</td><td class="num">${hitBadge(b.hit)} ${b.hit === true ? '命中' : b.hit === false ? '未中' : '待结算'}</td><td></td></tr>
        </table>
      </div>
      <div class="sec"><h4>因子历史命中率（后端净值）</h4>
        <table class="f">
          ${factorRow('后端模型概率档', F.p_base, ST.data.star_rule.text)}
          <tr><td>模型三向同向</td><td class="num">${pf(F.lgbm_on.rate)}</td><td style="color:var(--tx3);font-size:11.5px">${F.lgbm_on.n} 场（反向 ${pf(F.lgbm_off.rate)}）</td></tr>
          ${factorRow('深盘买上盘（≥球半）', F.depth_fav, '半球基准偏高，深盘需降级')}
        </table>
        <div class="formula" style="margin-top:9px">星级和「值 / 净值 / 来源」全部由后端算好写进 JSON，前端不重算泊松、不设阈值。</div>
      </div>
      ${others ? `<div class="sec"><h4>同场其他频道口径</h4><table class="f">${others}</table></div>` : ''}
      ${sim ? `<div class="sec"><h4>相似历史场次</h4>${sim}</div>` : ''}
      ${r.warn ? `<div class="sec"><h4>提示</h4><div class="formula">${esc(r.warn)}</div></div>` : ''}
      <div class="sec"><h4>操作</h4>
        <button class="iconbtn ${ST.watch.has(r.id) ? 'on' : ''}" data-watch="${esc(r.id)}">
          ${ST.watch.has(r.id) ? '★ 已关注' : '☆ 关注这场'}</button>
      </div>
    </div>`;
}

/* ───────── 导入 / 导出 ───────── */
function openModal() {
  const dump = JSON.stringify({
    v: 2, exported: new Date().toISOString().slice(0, 10),
    watch: Array.from(ST.watch),
    filters: { tab: ST.tab, date: ST.date, star: ST.star, sort: ST.sort, showRank: ST.showRank, onlyWatch: ST.onlyWatch }
  }, null, 1);
  $('#modal').innerHTML = `<div class="mhead"><h3>导入 / 导出</h3>
      <span class="sp" style="flex:1"></span><button class="iconbtn" id="mClose">关闭</button></div>
    <div class="mbody">
      <textarea id="impText" placeholder="粘贴之前导出的 JSON">${esc(dump)}</textarea>
      <div class="row">
        <button class="iconbtn on" id="impApply">应用导入</button>
        <button class="iconbtn" id="impCopy">复制当前</button>
        <button class="iconbtn" id="impReset">清空关注</button>
      </div>
      <div class="hint">导入内容只影响「关注列表」和筛选条件，不改任何模型数据。关注列表存在本机浏览器里。</div>
    </div>`;
  $('#scrim').classList.add('on');
  $('#modal').classList.add('on');
}
function applyImport(txt) {
  let o;
  try { o = JSON.parse(txt); } catch (e) { toast('JSON 解析失败，检查格式'); return; }
  const ids = Array.isArray(o) ? o : (o.watch || []);
  ST.watch = new Set(ids.map(String));
  LS.set('v2_watch', Array.from(ST.watch));
  const f = o.filters || {};
  if (f.tab) ST.tab = f.tab;
  if (f.date) ST.date = f.date;
  if (f.star) ST.star = String(f.star);
  if (f.sort) ST.sort = f.sort;
  if (f.showRank != null) ST.showRank = !!f.showRank;
  if (f.onlyWatch != null) ST.onlyWatch = !!f.onlyWatch;
  ST.limit = PAGE;
  toast(`已导入：关注 ${ST.watch.size} 场`);
  closeAll();
  render();
  if (ST.tab === 'ov' && ST.openId) openDrawer(ST.openId);
}

/* ───────── 渲染总入口 ───────── */
function render() {
  renderNav();
  renderOv();
  renderDates();
  renderGrid();
  const m = ST.data.meta;
  $('#gen').textContent = `数据 ${m.generated || ''} · 近 ${m.days} 天 ${m.count} 场 · 后端算前端只展示`;
}

/* ───────── 事件 ───────── */
function bind() {
  document.addEventListener('click', e => {
    const t = e.target, cl = n => t.closest(n);
    /* 必须限定 button[data-theme]: 只写 [data-theme] 会向上命中 <html data-theme>,
       导致页面上任何一次点击都触发主题切换 */
    if (cl('button[data-theme]') || t.id === 'btnTheme') return toggleTheme();
    if (cl('[data-import]') || t.id === 'btnImport') return openModal();
    if (t.id === 'scrim' || t.id === 'dClose' || t.id === 'mClose') return closeAll();
    const tab = cl('[data-tab]');
    if (tab) {
      ST.tab = tab.dataset.tab;
      ST.limit = PAGE; ST.openId = null;
      if (ST.tab !== 'ov') ST.chan = ST.tab === 'par' ? ST.par.chan : ST.tab;
      render();
      history.replaceState(null, '', `?tab=${ST.tab}&date=${encodeURIComponent(ST.date)}&star=${ST.star}`);
      return;
    }
    if (t.id === 'ovHead') {
      const ov = $('#overview');
      const open = ov.dataset.open === '1' ? '0' : '1';
      ov.dataset.open = open;
      $('#ovHead').setAttribute('aria-expanded', open === '1');
      LS.set('v2_ov', open);
      renderOv();
      return;
    }
    const tli = cl('.toplist li[data-id]');
    if (tli) return openDrawer(tli.dataset.id);
    const go = cl('[data-go]');
    if (go) { ST.tab = go.dataset.go; ST.chan = ST.tab; ST.limit = PAGE; render(); return; }
    const dbtn = cl('[data-date]');
    if (dbtn) {
      ST.date = dbtn.dataset.date; ST.limit = PAGE;
      render();
      history.replaceState(null, '', `?tab=${ST.tab}&date=${encodeURIComponent(ST.date)}&star=${ST.star}`);
      return;
    }
    const tg = cl('[data-toggle]');
    if (tg) {
      const k = tg.dataset.toggle;
      if (k === 'dense') {
        const d = document.documentElement.dataset.dense === '1' ? '0' : '1';
        document.documentElement.dataset.dense = d;
        LS.set('v2_dense', d);
      } else {
        ST[k] = !ST[k];
        if (k === 'onlyWatch') ST.limit = PAGE;
      }
      render();
      return;
    }
    const srt = cl('[data-sort]');
    if (srt) { ST.sort = srt.dataset.sort; render(); return; }
    const wb = cl('[data-watch]');
    if (wb) {
      e.stopPropagation();
      const id = wb.dataset.watch;
      if (ST.watch.has(id)) { ST.watch.delete(id); toast('已取消关注'); }
      else { ST.watch.add(id); toast('已关注'); }
      LS.set('v2_watch', Array.from(ST.watch));
      render();
      if (ST.openId) { const r = ST.data.matches.find(x => x.id === ST.openId); if (r) $('#drawer').innerHTML = drawerHTML(r); }
      return;
    }
    if (t.id === 'btnMore') { ST.limit += PAGE; renderGrid(); return; }
    const pleg = cl('[data-parleg]');
    if (pleg) return openDrawer(pleg.dataset.parleg);
    const leg = cl('[data-leg]');
    if (leg) {
      const id = leg.dataset.leg;
      const i = ST.par.sel.indexOf(id);
      if (i >= 0) ST.par.sel.splice(i, 1);
      else {
        if (ST.par.sel.length >= ST.par.n) ST.par.sel.shift();
        ST.par.sel.push(id);
      }
      renderParlay();
      return;
    }
    if (t.id === 'impApply') return applyImport($('#impText').value);
    if (t.id === 'impCopy') {
      const tx = $('#impText');
      tx.select();
      try { document.execCommand('copy'); toast('已复制，可粘贴到别处'); }
      catch (err) { toast('长按文本框手动复制'); }
      return;
    }
    if (t.id === 'impReset') {
      ST.watch = new Set();
      LS.set('v2_watch', []);
      toast('已清空关注');
      closeAll(); render();
      return;
    }
    const card = cl('.card');
    if (card) return openDrawer(card.dataset.id);
  });

  document.addEventListener('change', e => {
    const id = e.target.id;
    if (id === 'selStar') { ST.star = e.target.value; ST.limit = PAGE; render(); }
    if (id === 'parChan') { ST.par.chan = e.target.value; ST.par.sel = []; renderParlay(); }
    if (id === 'parDate') { ST.par.date = e.target.value; ST.par.sel = []; renderParlay(); }
    if (id === 'parN') { ST.par.n = +e.target.value; ST.par.sel = []; renderParlay(); }
    if (id === 'parScope') { ST.par.scope = e.target.value; ST.par.sel = []; renderParlay(); }
  });

  document.addEventListener('keydown', e => {
    if (e.key === 'Escape') closeAll();
    if (e.key === '/' && !/INPUT|TEXTAREA/.test(document.activeElement.tagName)) {
      e.preventDefault(); toast('快捷键搜索已移除，用日期条 + 星级筛选');
    }
  });
}

function toggleTheme() {
  const cur = document.documentElement.dataset.theme === 'light' ? 'dark' : 'light';
  document.documentElement.dataset.theme = cur;
  LS.set('v2_theme', cur);
  toast(cur === 'light' ? '亮色主题' : '暗色主题');
}

/* ───────── 启动 ───────── */
function qs(k) { return new URLSearchParams(location.search).get(k); }

async function boot() {
  document.documentElement.dataset.theme = LS.get('v2_theme', 'dark');
  const dense = LS.get('v2_dense', '0');
  document.documentElement.dataset.dense = dense;
  $('#overview').dataset.open = LS.get('v2_ov', '0');

  const res = await fetch('data/v2.json?v=' + Date.now());
  if (!res.ok) {
    $('#grid').innerHTML = `<div class="empty">数据加载失败 ${res.status}<br>稍后重试</div>`;
    return;
  }
  ST.data = await res.json();

  const t = qs('tab');
  if (t && TABS.includes(t)) ST.tab = t;
  const d = qs('date'); if (d) ST.date = d;
  const ovq = qs('ov'); if (ovq === '1' || ovq === '0') { $('#overview').dataset.open = ovq; $('#ovHead').setAttribute('aria-expanded', ovq === '1'); }
  const s = qs('star'); if (s != null) ST.star = s;
  /* 串关深链: ?tab=par&pchan=bd&pdate=all&pn=3&scope=hist|pending|all */
  const psc = qs('scope'); if (psc && ['pending', 'hist', 'all'].includes(psc)) ST.par.scope = psc;
  const pch = qs('pchan'); if (pch && ['bd', 'hg', 'jz'].includes(pch)) ST.par.chan = pch;
  const pn = qs('pn'); if (pn != null && [2, 3, 4].includes(+pn)) ST.par.n = +pn;
  const pd = qs('pdate'); if (pd) ST.par.date = pd;
  if (ST.tab === 'par') ST.chan = ST.par.chan; else if (ST.tab !== 'ov') ST.chan = ST.tab;

  bind();
  render();

  const id = qs('id');
  if (id) openDrawer(id);
}

boot();
