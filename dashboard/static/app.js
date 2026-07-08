// ══════════════════════════════════════════════════════════════
// CHART.JS DEFAULTS
// ══════════════════════════════════════════════════════════════
Chart.defaults.color = '#3a5068';
Chart.defaults.borderColor = '#1a2540';
Chart.defaults.font.family = "'JetBrains Mono', monospace";
Chart.defaults.font.size = 10;

// ══════════════════════════════════════════════════════════════
// NAVIGATION
// ══════════════════════════════════════════════════════════════
let _activePage = 'dashboard';   // suivi de la page active (pour le refresh temps réel ciblé)
function showPage(name, el) {
  _activePage = name;
  document.querySelectorAll('.page').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.nav-item').forEach(n => n.classList.remove('active'));
  const page = document.getElementById('page-' + name);
  if (page) page.classList.add('active');
  if (el) el.classList.add('active');
  const loaders = {
    alertes: loadAlertes, ml: loadML, trading: loadTrading,
    watchlist: loadWatchlist, monitoring: loadMonitoring,
    config: loadConfig, charts: loadQuickTickers, whales: loadWhales,
    news: loadNews, ia: ()=>{},
  };
  if (loaders[name]) loaders[name]();
}

// ══════════════════════════════════════════════════════════════
// FICHE TITRE (modal) — clic sur n'importe quel ticker
// ══════════════════════════════════════════════════════════════
// Helper : rend un ticker cliquable partout dans l'interface
function symHtml(t, cls = 'sym') {
  if (!t) return '';
  return `<span class="${cls} sym-link" onclick="openTicker('${t}')" title="Fiche ${t}">${t}</span>`;
}

let tkmChartInst = null;
async function openTicker(ticker) {
  const modal = new bootstrap.Modal(document.getElementById('tickerModal'));
  document.getElementById('tkm-symbol').textContent = ticker;
  document.getElementById('tkm-name').textContent = '';
  document.getElementById('tkm-price').textContent = '…';
  document.getElementById('tkm-fundamentals').innerHTML = '<div class="empty-state">Chargement…</div>';
  document.getElementById('tkm-description').textContent = '';
  document.getElementById('tkm-news').innerHTML = '<div class="empty-state">Chargement…</div>';
  document.getElementById('tkm-chart-btn').onclick = () => {
    bootstrap.Modal.getInstance(document.getElementById('tickerModal'))?.hide();
    quickChart(ticker);
  };
  modal.show();

  // Graphe 1 mois + fondamentaux/news en parallèle
  const [priceRes, fundRes] = await Promise.allSettled([
    fetch(`/api/price/${encodeURIComponent(ticker)}?period=1mo&interval=1d`).then(r=>r.json()),
    fetch(`/api/fundamentals/${encodeURIComponent(ticker)}`).then(r=>r.json()),
  ]);

  // ── Graphe ──
  if (priceRes.status === 'fulfilled' && priceRes.value.candles?.length) {
    const d = priceRes.value;
    const color = d.pct >= 0 ? '#00e676' : '#ff4560';
    document.getElementById('tkm-price').innerHTML =
      `<span style="color:${color}">$${d.current} (${d.pct>=0?'+':''}${d.pct}%)</span>`;
    const ctx = document.getElementById('tkmChart').getContext('2d');
    if (tkmChartInst) tkmChartInst.destroy();
    tkmChartInst = new Chart(ctx, {
      type:'line',
      data:{ labels:d.candles.map(c=>new Date(c.t)), datasets:[{ data:d.candles.map(c=>c.c),
        borderColor:color, backgroundColor:color+'10', fill:true, tension:.3, pointRadius:0, borderWidth:1.5 }] },
      options:{ responsive:true, maintainAspectRatio:false, plugins:{legend:{display:false}},
        scales:{ x:{type:'time',time:{unit:'week'},grid:{display:false},ticks:{maxTicksLimit:5}},
                 y:{position:'right',grid:{color:'#1a2540'},ticks:{maxTicksLimit:4,callback:v=>'$'+v}} } }
    });
  } else {
    document.getElementById('tkm-price').textContent = '';
    if (tkmChartInst) { tkmChartInst.destroy(); tkmChartInst = null; }
  }

  // ── Fondamentaux + news ──
  const f = fundRes.status === 'fulfilled' ? fundRes.value : {};
  document.getElementById('tkm-name').textContent = f.name || '';
  const cells = [];
  const add = (k, v) => { if (v !== undefined && v !== null && v !== '' && v !== 0) cells.push([k, v]); };
  if (f.available) {
    add('Secteur', f.sector); add('Industrie', f.industry); add('Bourse', f.exchange);
    add('Cap. marché', f.market_cap ? fmtUsd(f.market_cap) : null);
    add('P/E', f.pe ? f.pe.toFixed(1) : null);
    add('BPA (EPS)', f.eps ? f.eps.toFixed(2) : null);
    add('Beta', f.beta ? f.beta.toFixed(2) : null);
    add('Volume', f.volume ? Number(f.volume).toLocaleString('fr-FR') : null);
    add('52 sem. bas', f.year_low ? '$'+f.year_low : null);
    add('52 sem. haut', f.year_high ? '$'+f.year_high : null);
    add('Dividende', f.dividend ? '$'+f.dividend : null);
    add('CEO', f.ceo); add('Employés', f.employees ? Number(f.employees).toLocaleString('fr-FR') : null);
  }
  document.getElementById('tkm-fundamentals').innerHTML = cells.length
    ? cells.map(([k,v])=>`<div class="tkm-cell"><div class="k">${k}</div><div class="v">${v}</div></div>`).join('')
    : '<div class="txt-mono txt-sm" style="color:var(--text-3)">Pas de fondamentaux pour ce symbole (indice/forex/EU)</div>';
  document.getElementById('tkm-description').textContent = f.description || '';

  const news = f.news || [];
  document.getElementById('tkm-news').innerHTML = news.length
    ? news.map(a => {
        const date = a.date ? new Date(a.date).toLocaleString('fr-FR',{day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'}) : '';
        return `<div class="tkm-news-item">
          <a href="${a.link}" target="_blank" rel="noopener">${a.title}</a>
          <div class="tkm-news-meta">${a.publisher||''} · ${date}</div>
        </div>`;
      }).join('')
    : '<div class="empty-state">Aucune actualité</div>';
}

// ══════════════════════════════════════════════════════════════
// BANDEAU MACRO (FRED)
// ══════════════════════════════════════════════════════════════
async function loadMacroBand() {
  try {
    const d = await fetch('/api/macro').then(r=>r.json());
    const band = document.getElementById('macro-band');
    if (!d.available || !d.indicators?.length) { band.style.display = 'none'; return; }
    band.innerHTML = d.indicators.map(i => {
      const up = i.delta > 0, flat = i.delta === 0;
      const col = flat ? 'var(--text-3)' : up ? 'var(--green)' : 'var(--red)';
      const arrow = flat ? '·' : up ? '▲' : '▼';
      return `<div class="macro-chip" title="${i.id} — ${i.date}">
        <span class="m-lbl">${i.label}</span>
        <span class="m-val">${i.value}${i.unit === '%' ? '%' : ''}</span>
        <span class="m-dlt" style="color:${col}">${arrow} ${Math.abs(i.delta).toFixed(2)}</span>
      </div>`;
    }).join('');
    band.style.display = 'flex';
  } catch {}
}

// ══════════════════════════════════════════════════════════════
// WHALES 13F
// ══════════════════════════════════════════════════════════════
function fmtUsd(d) {
  if (d >= 1e9) return '$' + (d/1e9).toFixed(1) + 'Md';
  if (d >= 1e6) return '$' + (d/1e6).toFixed(0) + 'M';
  if (d >= 1e3) return '$' + (d/1e3).toFixed(0) + 'k';
  return '$' + Math.round(d);
}
async function loadWhales() {
  const grid = document.getElementById('whales-grid');
  try {
    const d = await fetch('/api/whales').then(r=>r.json());
    const whales = d.whales || [];
    document.getElementById('whales-summary').textContent = `${d.with_data||0}/${d.count||0} fonds · 13F SEC`;
    if (!whales.length) { grid.innerHTML = '<div class="empty-state">Aucune donnée. Cliquez sur "Scanner".</div>'; return; }
    grid.innerHTML = whales.map(w => {
      const hasData = w.n_positions > 0;
      const top = (w.top||[]).slice(0,8);
      const rows = top.map(h => `
        <div class="whale-pos">
          <span class="whale-pos-name" title="${h.issuer}">${h.issuer}</span>
          <div class="whale-pos-bar"><div class="whale-pos-fill" style="width:${Math.min(100,h.weight_pct)}%"></div></div>
          <span class="whale-pos-w">${h.weight_pct}%</span>
          <span class="whale-pos-v">${fmtUsd(h.value)}</span>
        </div>`).join('');
      return `<div class="card-t whale-card">
        <div class="whale-head">
          <div>
            <div class="whale-name">${w.name}</div>
            <div class="whale-mgr">${w.manager}</div>
          </div>
          <div class="whale-meta">
            ${hasData ? `<div class="whale-total">${fmtUsd(w.total_value)}</div>
            <div class="whale-sub">${w.n_positions} positions · ${w.filing_date||''}</div>`
            : '<div class="whale-sub txt-muted">Pas de données 13F</div>'}
          </div>
        </div>
        ${hasData ? `<div class="whale-positions">${rows}</div>` : ''}
      </div>`;
    }).join('');
  } catch(e) {
    grid.innerHTML = '<div class="empty-state" style="color:var(--red)">Erreur de chargement</div>';
  }
}
async function scanWhales() {
  const btn = document.getElementById('whale-scan-btn');
  const orig = btn.innerHTML;
  btn.innerHTML = '<i class="bi bi-hourglass-split"></i> Scan en cours…'; btn.disabled = true;
  try {
    const r = await fetch('/api/whales/scan', {method:'POST'}).then(r=>r.json());
    if (r.ok) { btn.innerHTML = `<i class="bi bi-check"></i> ${r.alerts||0} alerte(s)`; await loadWhales(); }
    else btn.innerHTML = '<i class="bi bi-x"></i> Erreur';
  } catch { btn.innerHTML = '<i class="bi bi-x"></i> Erreur'; }
  setTimeout(()=>{ btn.innerHTML = orig; btn.disabled = false; }, 3000);
}

// ══════════════════════════════════════════════════════════════
// CLOCK
// ══════════════════════════════════════════════════════════════
function updateClock() {
  const el = document.getElementById('sidebar-clock');
  if (el) el.textContent = new Date().toLocaleTimeString('fr-FR', { hour12: false });
}
setInterval(updateClock, 1000); updateClock();

// ══════════════════════════════════════════════════════════════
// TICKER BAR
// ══════════════════════════════════════════════════════════════
let _tapeTickers = '';   // signature de la dernière construction (liste de tickers)
async function refreshTickerBar(pre = null) {
  try {
    const d = pre || await fetch('/api/ticker-bar').then(r => r.json());
    if (!d.tickers?.length) return;
    const tape = document.getElementById('ticker-tape');
    const sig = d.tickers.map(t => t.ticker).join(',');
    if (sig !== _tapeTickers) {
      // Liste changée (ou 1er chargement) → reconstruction complète
      tape.innerHTML = d.tickers.map(t =>
        `<div class="tick-item" data-t="${t.ticker}">${symHtml(t.ticker, 'tick-sym')}<span class="tick-price"></span><span class="tick-chg"></span></div>`
      ).join('');
      _tapeTickers = sig;
    }
    // Mise à jour SUR PLACE (ne pas reconstruire le DOM : ça redémarrait
    // l'animation de défilement toutes les 8 s → saccades)
    const items = tape.querySelectorAll('.tick-item');
    d.tickers.forEach((t, i) => {
      const item = items[i]; if (!item) return;
      const chg = t.change_pct;
      item.querySelector('.tick-price').textContent = t.price != null ? '$' + t.price.toFixed(2) : '—';
      const chgEl = item.querySelector('.tick-chg');
      chgEl.textContent = chg != null ? (chg >= 0 ? '+' : '') + chg.toFixed(2) + '%' : '';
      chgEl.className = 'tick-chg ' + (chg >= 0 ? 'tick-up' : 'tick-dn');
    });
    const vix = d.tickers.find(t => t.ticker === '^VIX');
    if (vix) {
      document.getElementById('vix-badge').textContent = 'VIX ' + (vix.price ? vix.price.toFixed(1) : '—');
      document.getElementById('kpi-vix-val').textContent = vix.price ? vix.price.toFixed(1) : '—';
    }
  } catch {}
}

// ══════════════════════════════════════════════════════════════
// DASHBOARD
// ══════════════════════════════════════════════════════════════
async function refreshDashboard() {
  await Promise.all([loadDashboardStats(), loadPortfolioMetrics(), loadTopMovers('up'), loadRecentAlerts()]);
}

async function loadAlertStats(pre = null) {
  try {
    const d = pre || await fetch('/api/alerts/stats').then(r => r.json());
    const tot = d.total_today ?? '—'; const crit = d.critical_today ?? '—';
    document.getElementById('kpi-alerts-count').textContent = tot;
    document.getElementById('kpi-alerts-critical').textContent = crit;
    document.getElementById('alert-count').textContent = tot;
    document.getElementById('nav-alert-badge').textContent = tot;
    const lbl = document.getElementById('alert-total-label');
    if (lbl) lbl.textContent = `${tot} alertes aujourd'hui`;
    if (d.vix_regime) {
      const rb = document.getElementById('regime-badge'); rb.textContent = d.vix_regime;
      const cols = { CALME:'var(--green)', NORMAL:'var(--cyan)', STRESS:'var(--yellow)', CRISE:'var(--red)' };
      rb.style.color = cols[d.vix_regime] || 'var(--text-2)';
      document.getElementById('kpi-vix-regime').textContent = d.vix_regime;
    }
  } catch {}
}

async function loadDashboardStats(preSummary = null, preStats = null) {
  await loadAlertStats(preStats);
  try {
    const d = preSummary || await fetch('/api/portfolio/summary').then(r => r.json());
    const val = d.portfolio_value;
    document.getElementById('kpi-portfolio').textContent = val != null ? '$' + val.toLocaleString('fr-FR', { maximumFractionDigits: 0 }) : '—';
    // Détail par broker (Alpaca + IBKR)
    const subEl = document.getElementById('kpi-portfolio-sub');
    if (d.brokers) {
      const fmtK = v => v >= 1e6 ? '$' + (v/1e6).toFixed(2) + 'M' : '$' + (v/1e3).toFixed(0) + 'k';
      const a = d.brokers.alpaca, ib = d.brokers.ibkr;
      const parts = [];
      if (a?.connected) parts.push(`Alpaca ${fmtK(a.equity)}`);
      if (ib?.connected) parts.push(`IBKR ${fmtK(ib.equity)}`);
      else parts.push(`<span style="color:var(--text-3)">IBKR hors-ligne</span>`);
      subEl.innerHTML = parts.join(' · ');
    } else {
      subEl.textContent = '';
    }
    const pnl = d.total_pnl; const pnlPct = d.pnl_pct;
    const pnlEl = document.getElementById('kpi-pnl');
    if (pnl != null) {
      pnlEl.textContent = (pnl >= 0 ? '+$' : '-$') + Math.abs(pnl).toLocaleString('fr-FR', { maximumFractionDigits: 0 });
      pnlEl.className = 'kpi-value ' + (pnl >= 0 ? 'up' : 'dn');
      // % sur la base de la veille des comptes comparables ; détail par
      // broker quand le P&L IBKR est disponible (Gateway connecté hier aussi)
      let sub = pnlPct != null ? (pnlPct >= 0 ? '+' : '') + pnlPct.toFixed(2) + '%' : '';
      if (d.pnl_ibkr != null) {
        const f = v => (v >= 0 ? '+$' : '-$') + Math.abs(v).toLocaleString('fr-FR', { maximumFractionDigits: 0 });
        sub += ` · Alpaca ${f(d.pnl_alpaca || 0)} · IBKR ${f(d.pnl_ibkr)}`;
      }
      document.getElementById('kpi-pnl-sub').textContent = sub;
    }
    document.getElementById('kpi-positions').textContent = d.open_positions ?? '—';
    const cash = d.cash;
    document.getElementById('kpi-cash').textContent = cash != null ? '$' + cash.toLocaleString('fr-FR', { maximumFractionDigits: 0 }) : '—';
    if (d.positions?.length) {
      const rows = d.positions.map(p => {
        const pnlPct = p.unrealized_plpc ? parseFloat(p.unrealized_plpc) * 100 : null;
        const cls = pnlPct >= 0 ? 'num-up' : 'num-dn';
        return `<tr><td>${symHtml(p.symbol)}</td><td>${p.qty}</td><td>$${parseFloat(p.current_price||0).toFixed(2)}</td><td class="${cls}">${pnlPct != null ? (pnlPct>=0?'+':'')+pnlPct.toFixed(2)+'%' : '—'}</td><td>$${parseFloat(p.market_value||0).toFixed(0)}</td></tr>`;
      }).join('');
      document.getElementById('positions-table').innerHTML = `<table class="t-table"><thead><tr><th>Sym</th><th>Qty</th><th>Prix</th><th>P&L</th><th>Val</th></tr></thead><tbody>${rows}</tbody></table>`;
    } else {
      document.getElementById('positions-table').innerHTML = '<div class="empty-state">Aucune position</div>';
    }
  } catch {}
}

async function loadPortfolioMetrics(pre = null) {
  try {
    const d = pre || await fetch('/api/portfolio/metrics').then(r => r.json());
    const alloc = d.allocation || {};
    const allocColors = { passive_etf:'var(--cyan)', active_stocks:'var(--amber)', forex_options:'var(--purple)', cash_reserve:'var(--text-3)' };
    const allocLabels = { passive_etf:'ETF Passif', active_stocks:'Actions Actives', forex_options:'Forex / Options', cash_reserve:'Cash Réserve' };
    let allocHtml = '';
    for (const [k, target] of Object.entries({ passive_etf:50, active_stocks:25, forex_options:15, cash_reserve:10 })) {
      const actual = alloc[k] ?? 0; const color = allocColors[k];
      allocHtml += `<div style="margin-bottom:10px"><div style="display:flex;justify-content:space-between;margin-bottom:3px"><span class="txt-mono txt-xs" style="color:var(--text-2)">${allocLabels[k]}</span><span class="txt-mono txt-xs" style="color:${color}">${actual.toFixed(1)}% <span style="color:var(--text-3)">/ ${target}%</span></span></div><div class="alloc-bar"><div class="alloc-fill" style="width:${Math.min(actual,100)}%;background:${color}"></div></div></div>`;
    }
    document.getElementById('allocation-content').innerHTML = allocHtml;
    // ── P&L par période calendaire (jour / semaine / mois / année) ──
    const per = d.periods || {};
    const periodDefs = [['Jour', per.day], ['Semaine', per.week], ['Mois', per.month], ['Année', per.year]];
    const fmtPnl = v => (v >= 0 ? '+$' : '-$') + Math.abs(v).toLocaleString('fr-FR', { maximumFractionDigits: 0 });
    const periodHtml = periodDefs.filter(([, p]) => p).map(([lbl, p]) => {
      const cls = p.pnl >= 0 ? 'num-up' : 'num-dn';
      // Benchmark : SPY sur la même fenêtre calendaire + alpha (bot − SPY)
      let bench = '';
      if (p.spy_pct != null) {
        const aCls = p.alpha >= 0 ? 'num-up' : 'num-dn';
        bench = `<span class="txt-mono" style="font-size:9px;color:var(--text-3)">SPY ${p.spy_pct >= 0 ? '+' : ''}${p.spy_pct.toFixed(2)}%</span>
          <span class="txt-mono txt-xs bold ${aCls}" title="Alpha : bot − SPY (points de %)">α ${p.alpha >= 0 ? '+' : ''}${p.alpha.toFixed(2)}</span>`;
      }
      return `<div style="display:flex;justify-content:space-between;align-items:baseline;padding:5px 0;border-bottom:1px solid var(--border)">
        <span class="txt-mono txt-xs txt-2">P&L ${lbl}</span>
        <span style="display:flex;gap:10px;align-items:baseline">${bench}
          <span class="txt-mono txt-sm bold ${cls}">${fmtPnl(p.pnl)} <span style="font-weight:400;font-size:10px">(${p.pct >= 0 ? '+' : ''}${p.pct.toFixed(2)}%)</span></span>
        </span>
      </div>`;
    }).join('');

    const risk = d.risk || {};
    const metrics = [
      ['Sharpe Ratio', risk.sharpe != null ? risk.sharpe.toFixed(3) : '—', risk.sharpe >= 1 ? 'num-up' : risk.sharpe >= 0 ? '' : 'num-dn'],
      ['Max Drawdown', risk.max_drawdown != null ? risk.max_drawdown.toFixed(2)+'%' : '—', 'num-dn'],
      ['Win Rate', risk.win_rate != null ? risk.win_rate.toFixed(1)+'%' : '—', (risk.win_rate||0) >= 50 ? 'num-up' : 'num-dn'],
      ['Avg Trade', risk.avg_trade != null ? ((risk.avg_trade>=0?'+':'')+risk.avg_trade.toFixed(2)+'%') : '—', (risk.avg_trade||0) >= 0 ? 'num-up' : 'num-dn'],
      ['Beta', risk.beta != null ? risk.beta.toFixed(2) : '—', ''],
      ['Volatilité', risk.volatility != null ? risk.volatility.toFixed(2)+'%' : '—', ''],
    ];
    const riskHtml = metrics.map(([lbl,val,cls]) =>
      `<div style="display:flex;justify-content:space-between;padding:5px 0;border-bottom:1px solid var(--border)"><span class="txt-mono txt-xs txt-2">${lbl}</span><span class="txt-mono txt-sm bold ${cls}">${val}</span></div>`
    ).join('');
    const sep = periodHtml ? '<div style="height:8px"></div>' : '';
    document.getElementById('risk-metrics-content').innerHTML = periodHtml + sep + riskHtml;
  } catch {}
}

async function loadAllocation(pre = null) {
  try {
    const d = pre || await fetch('/api/allocation').then(r => r.json());
    if (!d || d.error) return;
    const regColor = { NORMAL:'var(--green)', STRESS:'var(--amber)', CRISIS:'var(--red)' }[d.regime] || 'var(--text-2)';
    document.getElementById('alloc-regime').innerHTML =
      `<span style="color:${regColor};font-weight:700">● ${d.regime}</span>`
      + ` <span style="color:var(--text-3)">· VIX ${d.vix ?? '—'} · expo ${d.exposure_pct}%</span>`;
    let html = '';
    for (const a of (d.assets || [])) {
      const dColor = Math.abs(a.current_pct - a.target_pct) < 1 ? 'var(--green)' : 'var(--amber)';
      html += `<div style="margin-bottom:8px"><div style="display:flex;justify-content:space-between;margin-bottom:3px">`
        + `<span class="txt-mono txt-xs" style="color:var(--text-2)">${a.ticker} <span style="color:var(--text-3)">cible ${a.weight}%</span></span>`
        + `<span class="txt-mono txt-xs" style="color:${dColor}">${a.current_pct.toFixed(1)}% <span style="color:var(--text-3)">/ ${a.target_pct.toFixed(1)}%</span></span></div>`
        + `<div class="alloc-bar"><div class="alloc-fill" style="width:${Math.min(a.current_pct,100)}%;background:var(--cyan)"></div></div></div>`;
    }
    if (d.off_target && d.off_target.length)
      html += `<div class="txt-mono txt-xs" style="color:var(--text-3);margin-top:6px">Hors poche allocateur (bot ML / DCA) : ${d.off_target.map(o => o.ticker).join(', ')}</div>`;
    html += `<div class="txt-mono txt-xs" style="color:var(--text-3);margin-top:8px;border-top:1px solid var(--border);padding-top:6px">`
      + `Dernier rééquilibrage : ${d.last_rebalance || '—'} · equity ${Math.round(d.equity || 0).toLocaleString('fr-FR')} $</div>`;
    document.getElementById('allocator-content').innerHTML = html;
  } catch {}
}

async function loadTopMovers(direction = 'up', pre = null) {
  try {
    const d = pre || await fetch(`/api/top-movers?direction=${direction}`).then(r => r.json());
    const movers = d.movers || [];
    if (!movers.length) { document.getElementById('top-movers-list').innerHTML = '<div class="empty-state">Chargement…</div>'; return; }
    const maxAbs = Math.max(...movers.map(m => Math.abs(m.change_pct||0)), 1);
    document.getElementById('top-movers-list').innerHTML = movers.slice(0,8).map(m => {
      const pct = m.change_pct||0; const cls = pct>=0?'num-up':'num-dn';
      const fillColor = pct>=0?'var(--green)':'var(--red)'; const w = (Math.abs(pct)/maxAbs*100).toFixed(0);
      return `<div class="mover-row">${symHtml(m.ticker, 'mover-sym')}<span class="mover-price">$${(m.price||0).toFixed(2)}</span><span class="mover-chg ${cls}">${pct>=0?'+':''}${pct.toFixed(2)}%</span><div class="mover-bar"><div class="mover-fill" style="width:${w}%;background:${fillColor}"></div></div></div>`;
    }).join('');
  } catch {}
}

async function loadRecentAlerts() {
  try {
    const d = await fetch('/api/alerts?limit=8').then(r => r.json());
    const alerts = d.alerts || [];
    if (!alerts.length) { document.getElementById('dash-recent-alerts').innerHTML = '<div class="empty-state">Aucune alerte</div>'; return; }
    document.getElementById('dash-recent-alerts').innerHTML = alerts.map(a => {
      const tagCls = getTagClass(a.type);
      // La base renvoie le champ "ts" (pas "timestamp") — c'était la cause des "—"
      const t = fmtTs(a.ts);
      return `<div class="alert-row"><span class="alert-time">${t}</span><span class="tag ${tagCls}">${a.type||'—'}</span><span class="alert-msg">${a.message||'—'}</span><span class="txt-mono txt-sm bold" style="text-align:right">${a.ticker?symHtml(a.ticker,''):''}</span></div>`;
    }).join('');
  } catch {}
}

let dashChartSPYInstance = null;
async function loadDashChartSPY() {
  try {
    const d = await fetch('/api/price/SPY?period=1mo&interval=1d').then(r => r.json());
    if (!d.candles?.length) return;
    const pct = d.pct||0; const color = pct>=0?'#00e676':'#ff4560';
    document.getElementById('spy-price-label').innerHTML = `<span style="color:${color}">SPY $${d.current} (${pct>=0?'+':''}${pct}%)</span>`;
    const ctx = document.getElementById('dashChartSPY').getContext('2d');
    if (dashChartSPYInstance) dashChartSPYInstance.destroy();
    dashChartSPYInstance = new Chart(ctx, {
      type:'line', data:{ labels:d.candles.map(c=>new Date(c.t)), datasets:[{ data:d.candles.map(c=>c.c), borderColor:color, backgroundColor:color+'10', fill:true, tension:0.3, pointRadius:0, borderWidth:1.5 }] },
      options:{ responsive:true, maintainAspectRatio:false, plugins:{legend:{display:false}},
        scales:{ x:{type:'time',time:{unit:'week'},grid:{display:false},ticks:{maxTicksLimit:5}}, y:{position:'right',grid:{color:'#1a2540'},ticks:{maxTicksLimit:4,callback:v=>'$'+v}} } }
    });
  } catch {}
}

function getTagClass(type) {
  return { PRIX:'tag-amber', VOLUME:'tag-cyan', INSIDER:'tag-purple', CLUSTER:'tag-purple', TECHNIQUE:'tag-cyan', VIX:'tag-red', ML:'tag-green', MARCHE:'tag-gray', ORDRE:'tag-green', STOP:'tag-red', SIGNAL:'tag-green', SYSTEME:'tag-red', DERIVE:'tag-amber' }[type] || 'tag-gray';
}

// Formatte un timestamp (ISO local, ISO UTC ou legacy "YYYY-MM-DD HH:MM UTC")
// en heure locale fr-FR. Retourne la chaîne brute si non parsable.
function fmtTs(ts, withDate = false) {
  if (!ts) return '—';
  const d = new Date(ts);
  if (isNaN(d)) return ts;
  const opts = withDate ? {day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'}
                        : {hour:'2-digit',minute:'2-digit'};
  return d.toLocaleString('fr-FR', opts);
}

// ══════════════════════════════════════════════════════════════
// ALERTES PAGE
// ══════════════════════════════════════════════════════════════
let _allAlerts = [];
async function loadAlertes() {
  const type  = document.getElementById('alert-type-filter')?.value || '';
  const limit = document.getElementById('alert-limit-filter')?.value || 50;
  try {
    const d = await fetch(`/api/alerts?type=${type}&limit=${limit}`).then(r => r.json());
    _allAlerts = d.alerts || [];
    renderAlerts(_allAlerts);
    const lbl = document.getElementById('alert-total-label');
    if (lbl) lbl.textContent = `${_allAlerts.length} alertes`;
  } catch {}
}
function renderAlerts(alerts) {
  const el = document.getElementById('alertes-list');
  if (!alerts.length) { el.innerHTML = '<div class="empty-state">Aucune alerte</div>'; return; }
  el.innerHTML = alerts.map(a => {
    const tagCls = getTagClass(a.type);
    const t = fmtTs(a.ts, true);
    return `<div class="alert-row"><span class="alert-time">${t}</span><span class="tag ${tagCls}">${a.type||'—'}</span><span class="alert-msg">${a.message||'—'}</span><span class="txt-mono txt-sm bold" style="text-align:right">${a.ticker?symHtml(a.ticker,''):''}</span></div>`;
  }).join('');
}
function filterAlerts(type) {
  document.querySelectorAll('#alert-filter-chips .btn-t').forEach(b => { b.className='btn-t btn-ghost'; });
  event.target.className='btn-t btn-amber';
  if (type==='all') { renderAlerts(_allAlerts); return; }
  renderAlerts(_allAlerts.filter(a => (a.type||'').includes(type)));
}

// ══════════════════════════════════════════════════════════════
// ML PAGE
// ══════════════════════════════════════════════════════════════
let _mlData = {groups:{us:[],eu:[],forex:[]}, signals:[]};
let _mlTab = 'all';

async function loadML() {
  try {
    const d = await fetch('/api/ml/signals').then(r => r.json());
    _mlData = d;
    const total = d.total || 0;
    document.getElementById('ml-signals-count').textContent = total;
    document.getElementById('ml-last-scan').textContent = new Date().toLocaleTimeString('fr-FR');
    document.getElementById('ml-avg-prob').textContent = d.avg_prob ? (d.avg_prob*100).toFixed(1)+'%' : '—';
    document.getElementById('ml-notional').textContent = d.notional ? '$'+Number(d.notional).toLocaleString('fr-FR',{maximumFractionDigits:0}) : '—';
    const c = d.counts || {};
    document.getElementById('ml-cnt-all').textContent   = total;
    document.getElementById('ml-cnt-us').textContent    = c.us || 0;
    document.getElementById('ml-cnt-eu').textContent    = c.eu || 0;
    document.getElementById('ml-cnt-forex').textContent = c.forex || 0;
    document.getElementById('ml-signals-sub').textContent = `${c.us||0} US · ${(c.eu||0)+(c.forex||0)} IBKR`;
    renderMLSignals();
  } catch {}
  loadCalibration();
}

async function loadCalibration() {
  // Calibration : les prob annoncées par le modèle tiennent-elles leurs promesses ?
  try {
    const d = await fetch('/api/ml/calibration').then(r => r.json());
    const sum = document.getElementById('calib-summary');
    if (sum) sum.textContent = `${d.n_evaluated||0} évalués · ${d.n_pending||0} en attente`;
    const el = document.getElementById('calib-content');
    if (!d.n_evaluated) {
      el.innerHTML = '<div class="empty-state">Pas encore de signaux évalués (il faut ~7 jours de recul)</div>';
      return;
    }
    const rows = (d.buckets || []).filter(b => b.n > 0).map(b => {
      const hr = b.hit_rate != null ? (b.hit_rate * 100) : 0;
      const cls = hr >= 50 ? 'num-up' : 'num-dn';
      return `<div style="display:flex;justify-content:space-between;align-items:center;gap:10px;padding:5px 0;border-bottom:1px solid var(--border)">
        <span class="txt-mono txt-xs txt-2" style="width:70px">prob ${b.range}</span>
        <span class="txt-mono txt-xs" style="color:var(--text-3);width:80px">${b.n} signal${b.n>1?'aux':''}</span>
        <span class="ml-prob" style="flex:1"><span class="ml-prob-bar"><span class="ml-prob-fill" style="width:${Math.min(100,hr)}%;background:${hr>=50?'var(--green)':'var(--red)'}"></span></span></span>
        <span class="txt-mono txt-sm bold ${cls}" style="width:90px;text-align:right">${hr.toFixed(0)}% gagnants</span>
        <span class="txt-mono txt-xs ${b.avg_ret>=0?'num-up':'num-dn'}" style="width:80px;text-align:right">${b.avg_ret>=0?'+':''}${(b.avg_ret*100).toFixed(2)}% moy</span>
      </div>`;
    }).join('');
    const gap = d.avg_prob != null && d.hit_rate != null ? (d.hit_rate - d.avg_prob) * 100 : null;
    const global_ = `<div style="display:flex;justify-content:space-between;padding:6px 0;font-family:var(--mono);font-size:10px;color:var(--text-3)">
      <span>Global : prob moyenne ${(d.avg_prob*100).toFixed(0)}% → ${(d.hit_rate*100).toFixed(0)}% réellement gagnants${gap!=null?` (écart ${gap>=0?'+':''}${gap.toFixed(0)} pt)`:''}</span>
      <span>rendement moyen ${d.avg_ret>=0?'+':''}${(d.avg_ret*100).toFixed(2)}%</span>
    </div>`;
    el.innerHTML = rows + global_;
  } catch {}
}

function switchMLTab(mkt, el) {
  _mlTab = mkt;
  document.querySelectorAll('.seg-tab').forEach(t => t.classList.remove('active'));
  if (el) el.classList.add('active');
  renderMLSignals();   // filtrage local, aucun refetch → instantané
}

function renderMLSignals() {
  const list = document.getElementById('ml-signals-list');
  let sigs;
  if (_mlTab === 'all') sigs = _mlData.signals || [];
  else sigs = (_mlData.groups && _mlData.groups[_mlTab]) || [];
  if (!sigs.length) {
    const label = _mlTab==='us'?'US (Alpaca)':_mlTab==='eu'?'actions EU (IBKR)':_mlTab==='forex'?'forex (IBKR)':'';
    list.innerHTML = `<div class="empty-state">Aucun signal ${label}</div>`;
    return;
  }
  list.innerHTML = sigs.map(s => {
    const prob = (s.prob||0)*100;
    const probCls = prob>=70?'num-up':prob>=60?'num-amb':'num-dn';
    const sideUp = (s.side||'').toUpperCase();
    const sideTag = sideUp==='BUY'?'tag-green':sideUp==='SELL'?'tag-red':'tag-gray';
    const brokerCls = s.broker==='IBKR'?'brk-ibkr':'brk-alpaca';
    const notional = s.notional>0 ? '$'+Number(s.notional).toLocaleString('fr-FR',{maximumFractionDigits:0}) : '—';
    const kelly = s.kelly_f>0 ? (s.kelly_f*100).toFixed(1)+'%' : '—';
    // STATUT = vrai statut du signal (avant : le modèle s'affichait ici) ;
    // HEURE = horodatage du signal en heure locale.
    const statut = s.status || '—';
    return `<div class="ml-sig-row" title="Modèle : ${s.model||'?'}">
      ${symHtml(s.ticker)}
      <span><span class="brk-badge ${brokerCls}">${s.broker||'—'}</span></span>
      <span><span class="tag ${sideTag}">${sideUp||'—'}</span></span>
      <span class="ml-prob"><span class="ml-prob-bar"><span class="ml-prob-fill" style="width:${Math.min(100,prob)}%;background:${prob>=70?'var(--green)':prob>=60?'var(--amber)':'var(--red)'}"></span></span><b class="${probCls}">${prob.toFixed(1)}%</b></span>
      <span class="txt-amber">${kelly}</span>
      <span class="txt-2">${notional}</span>
      <span class="txt-2 txt-xs">${statut}</span>
      <span class="txt-2 txt-xs">${fmtTs(s.ts, true)}</span>
    </div>`;
  }).join('');
}

// ══════════════════════════════════════════════════════════════
// TRADING PAGE
// ══════════════════════════════════════════════════════════════
async function loadTrading() {
  try {
    // Système à règles retiré : seul le bot ML trade. Si l'ancien flag
    // auto_trade.json est encore actif, on l'affiche en alerte.
    const d = await fetch('/api/trading/status').then(r => r.json());
    const sta = document.getElementById('auto-trade-status');
    if (sta && d.auto_trade_enabled) { sta.textContent = '⚠ RÈGLES ACTIVES (à désactiver)'; sta.style.color = 'var(--red)'; }
  } catch {}
  try {
    const d = await fetch('/api/portfolio/summary').then(r => r.json());
    if (d.positions?.length) {
      const rows = d.positions.map(p => {
        const pnlPct = p.unrealized_plpc ? parseFloat(p.unrealized_plpc)*100 : null; const cls = pnlPct>=0?'num-up':'num-dn';
        return `<tr><td>${symHtml(p.symbol)}</td><td>${p.qty}</td><td>$${parseFloat(p.current_price||0).toFixed(2)}</td><td>$${parseFloat(p.avg_entry_price||0).toFixed(2)}</td><td class="${cls}">${pnlPct!=null?(pnlPct>=0?'+':'')+pnlPct.toFixed(2)+'%':'—'}</td><td>$${parseFloat(p.market_value||0).toFixed(0)}</td></tr>`;
      }).join('');
      document.getElementById('trading-positions').innerHTML = `<table class="t-table"><thead><tr><th>Sym</th><th>Qty</th><th>Cours</th><th>PRU</th><th>P&L</th><th>Val.</th></tr></thead><tbody>${rows}</tbody></table>`;
    } else { document.getElementById('trading-positions').innerHTML='<div class="empty-state">Aucune position Alpaca</div>'; }
    // ── Positions IBKR (forex / EU) ──
    const ibkrEl = document.getElementById('ibkr-positions');
    const statusEl = document.getElementById('ibkr-pos-status');
    const ibkrConnected = d.brokers?.ibkr?.connected;
    if (statusEl) { statusEl.textContent = ibkrConnected ? 'CONNECTÉ' : 'HORS-LIGNE';
                    statusEl.className = 'brk-badge ' + (ibkrConnected ? 'brk-ibkr' : ''); }
    const ibkrPos = d.ibkr_positions || [];
    if (ibkrPos.length) {
      const rows = ibkrPos.map(p => {
        const qty = parseFloat(p.qty||0), entry = parseFloat(p.avg_entry_price||0), mv = parseFloat(p.market_value||0);
        return `<tr><td>${symHtml(p.symbol)}</td><td>${qty}</td><td>$${entry.toFixed(2)}</td><td>$${mv.toFixed(0)}</td></tr>`;
      }).join('');
      ibkrEl.innerHTML = `<table class="t-table"><thead><tr><th>Sym</th><th>Qty</th><th>PRU</th><th>Val.</th></tr></thead><tbody>${rows}</tbody></table>`;
    } else {
      ibkrEl.innerHTML = ibkrConnected
        ? '<div class="empty-state">Aucune position IBKR</div>'
        : '<div class="empty-state">IB Gateway hors-ligne — relance-le pour voir/trader forex &amp; EU</div>';
    }
  } catch {}
  loadAlpacaOrders();
  loadTradeLog();
}
async function loadAlpacaOrders() {
  // Ordres broker avec HORAIRES (soumission / exécution) — la route
  // /api/trading/orders existait côté serveur mais n'était jamais affichée.
  const el = document.getElementById('alpaca-orders');
  try {
    const d = await fetch('/api/trading/orders').then(r=>r.json());
    const orders = d.orders || [];
    if (!orders.length) { el.innerHTML = '<div class="empty-state">Aucun ordre récent</div>'; return; }
    const stCls = s => ({filled:'tag-green', partially_filled:'tag-amber', new:'tag-cyan',
                         accepted:'tag-cyan', pending_new:'tag-cyan', canceled:'tag-gray',
                         expired:'tag-gray', rejected:'tag-red'})[s] || 'tag-gray';
    const rows = orders.map(o => {
      const side = (o.side||'').toUpperCase();
      const qty  = o.filled_qty && parseFloat(o.filled_qty) > 0 ? o.filled_qty : (o.qty || o.notional && '$'+Math.round(o.notional) || '—');
      const px   = o.filled_avg_price ? '$'+parseFloat(o.filled_avg_price).toFixed(2) : '—';
      return `<tr>
        <td class="dim">${fmtTs(o.submitted_at, true)}</td>
        <td>${symHtml(o.symbol)}</td>
        <td class="${side==='BUY'?'num-up':'num-dn'} bold">${side||'—'}</td>
        <td>${qty}</td>
        <td>${px}</td>
        <td><span class="tag ${stCls(o.status)}">${o.status||'—'}</span></td>
        <td class="dim">${o.filled_at ? fmtTs(o.filled_at, true) : '—'}</td>
      </tr>`;
    }).join('');
    el.innerHTML = `<table class="t-table"><thead><tr><th>Soumis</th><th>Sym</th><th>Sens</th><th>Qté</th><th>Prix moy.</th><th>Statut</th><th>Exécuté</th></tr></thead><tbody>${rows}</tbody></table>`;
  } catch { el.innerHTML = '<div class="empty-state" style="color:var(--red)">Erreur de chargement</div>'; }
}
// toggleAutoTrade supprimé : le système à règles est retiré (seul le bot ML
// trade) ; les endpoints refusent désormais toute activation (HTTP 410).
async function placeOrder(side) {
  const ticker=document.getElementById('order-ticker').value.toUpperCase().trim();
  const qty=parseInt(document.getElementById('order-qty').value);
  const resultEl=document.getElementById('order-result');
  if (!ticker||!qty||qty<1) { resultEl.textContent='⚠ Ticker et quantité requis'; resultEl.style.color='var(--yellow)'; return; }
  resultEl.textContent='⏳ Envoi…'; resultEl.style.color='var(--text-3)';
  try {
    const d=await fetch('/api/trading/order',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ticker,qty,side})}).then(r=>r.json());
    if (d.error) { resultEl.textContent='✗ '+d.error; resultEl.style.color='var(--red)'; }
    else { resultEl.textContent='✓ Ordre passé : '+(d.order_id||'OK'); resultEl.style.color='var(--green)'; setTimeout(()=>{resultEl.textContent='';},5000); loadTrading(); }
  } catch(e) { resultEl.textContent='✗ Erreur : '+e; resultEl.style.color='var(--red)'; }
}
async function loadTradeLog() {
  try {
    const d=await fetch('/api/trade-log').then(r=>r.json()); const trades=d.trades||[];
    if (!trades.length) { document.getElementById('trade-log-table').innerHTML='<div class="empty-state">Aucun trade</div>'; return; }
    const rows=trades.slice(0,20).map(t=>{
      const sideCls=t.side==='buy'?'num-up':'num-dn';
      return `<tr><td class="dim">${t.date?new Date(t.date).toLocaleString('fr-FR'):'—'}</td><td>${symHtml(t.ticker)}</td><td class="${sideCls} bold">${t.side==='buy'?'BUY':'SELL'}</td><td>${t.notional?'$'+t.notional.toFixed(0):'—'}</td><td class="${t.score>0?'num-up':'num-dn'}">${t.score>0?'+':''}${t.score}</td><td><span class="tag tag-gray">${t.mode}</span></td></tr>`;
    }).join('');
    document.getElementById('trade-log-table').innerHTML=`<table class="t-table"><thead><tr><th>Date</th><th>Ticker</th><th>Sens</th><th>Montant</th><th>Score</th><th>Mode</th></tr></thead><tbody>${rows}</tbody></table>`;
  } catch {}
}

// ══════════════════════════════════════════════════════════════
// MONITORING PAGE
// ══════════════════════════════════════════════════════════════
async function loadMonitoring() { await Promise.all([loadProcessStatus(), loadAlertCharts(), loadLogs()]); }
async function loadProcessStatus() {
  try {
    const d=await fetch('/api/monitoring/processes').then(r=>r.json()); const procs=d.processes||[];
    const el=document.getElementById('process-status-list'); const tu=document.getElementById('proc-update-time');
    if (tu) tu.textContent=new Date().toLocaleTimeString('fr-FR');
    if (!procs.length) { el.innerHTML='<div class="empty-state">—</div>'; return; }
    el.innerHTML=procs.map(p=>`<div class="proc-row"><div class="proc-dot ${p.running?'up':'dn'}"></div><span class="proc-name">${p.name}</span><span class="proc-pid">${p.running?'PID '+(p.pid||'—'):'ARRÊTÉ'}</span></div>`).join('');
  } catch {}
}
let alertTypeChartInst=null, alertTimelineChartInst=null;
async function loadAlertCharts() {
  try {
    const d=await fetch('/api/alerts/stats').then(r=>r.json());
    const byType=d.by_type||{}; const typeLabels=Object.keys(byType); const typeVals=Object.values(byType);
    const typeColors=typeLabels.map(t=>({PRIX:'#f5a623',VOLUME:'#00d4ff',INSIDER:'#bb86fc',CLUSTER:'#bb86fc',TECHNIQUE:'#00d4ff',VIX:'#ff4560',ML:'#00e676',MARCHE:'#3a5068'})[t]||'#3a5068');
    const ctx1=document.getElementById('alertTypeChart').getContext('2d');
    if (alertTypeChartInst) alertTypeChartInst.destroy();
    alertTypeChartInst=new Chart(ctx1,{type:'doughnut',data:{labels:typeLabels,datasets:[{data:typeVals,backgroundColor:typeColors,borderColor:'#0a0e1a',borderWidth:2}]},
      options:{responsive:true,maintainAspectRatio:false,plugins:{legend:{position:'right',labels:{boxWidth:8,padding:8,font:{size:10}}}},cutout:'65%'}});
    const timeline=d.timeline||[];
    if (timeline.length) {
      const ctx2=document.getElementById('alertTimelineChart').getContext('2d');
      if (alertTimelineChartInst) alertTimelineChartInst.destroy();
      alertTimelineChartInst=new Chart(ctx2,{type:'bar',data:{labels:timeline.map(x=>x.date),datasets:[{label:'Alertes',data:timeline.map(x=>x.count),backgroundColor:'#f5a62344',borderColor:'#f5a623',borderWidth:1}]},
        options:{responsive:true,maintainAspectRatio:false,plugins:{legend:{display:false}},scales:{x:{grid:{display:false}},y:{grid:{color:'#1a2540'},ticks:{stepSize:1}}}}});
    }
  } catch {}
}
async function loadLogs() {
  try {
    const file=document.getElementById('log-file-select')?.value||'market_agent.log';
    const d=await fetch(`/api/logs?file=${file}`).then(r=>r.json()); const term=document.getElementById('log-terminal'); const lines=d.lines||[];
    if (!lines.length) { term.innerHTML='<span class="txt-muted">Aucun log disponible.</span>'; return; }
    term.innerHTML=lines.map(line=>{
      let cls='';
      if (/ERROR|ERREUR|error/i.test(line)) cls='log-err';
      else if (/WARNING|WARN|warn/i.test(line)) cls='log-warn';
      else if (/✅|OK|success|started|exécuté/i.test(line)) cls='log-ok';
      else if (/INFO|info/i.test(line)) cls='log-info';
      return `<div class="${cls}">${line.replace(/</g,'&lt;')}</div>`;
    }).join('');
    term.scrollTop=term.scrollHeight;
  } catch {}
}

// ══════════════════════════════════════════════════════════════
// CHARTS PAGE
// ══════════════════════════════════════════════════════════════
let priceChart = null;
async function loadChart() {
  const ticker=document.getElementById('chart-ticker').value.toUpperCase().trim();
  const period=document.getElementById('chart-period').value;
  const interval=document.getElementById('chart-interval').value;
  if (!ticker) return;
  document.getElementById('chart-title').textContent=ticker+' — Chargement…';
  const data=await fetch(`/api/price/${ticker}?period=${period}&interval=${interval}`).then(r=>r.json());
  if (data.error) { alert(data.error); return; }
  const color=data.pct>=0?'#00e676':'#ff4560';
  document.getElementById('chart-title').textContent=`${ticker} — ${period}`;
  document.getElementById('chart-price').innerHTML=`<span style="color:${color}">$${data.current} (${data.pct>=0?'+':''}${data.pct}%)</span>`;
  const ctx=document.getElementById('priceChart').getContext('2d');
  if (priceChart) priceChart.destroy();
  priceChart=new Chart(ctx,{type:'line',data:{labels:data.candles.map(c=>new Date(c.t)),datasets:[
    {label:ticker,data:data.candles.map(c=>c.c),borderColor:color,backgroundColor:color+'10',fill:true,tension:.2,pointRadius:0,borderWidth:1.5,yAxisID:'y'},
    {label:'Volume',data:data.candles.map(c=>c.v),type:'bar',backgroundColor:'#1a254888',yAxisID:'y2'}
  ]},options:{responsive:true,maintainAspectRatio:false,interaction:{mode:'index',intersect:false},plugins:{legend:{labels:{boxWidth:8}}},
    scales:{x:{type:'time',time:{unit:period==='5d'?'hour':'day'},grid:{color:'#1a2540'}},y:{position:'left',grid:{color:'#1a2540'},ticks:{callback:v=>'$'+v}},y2:{position:'right',grid:{display:false},ticks:{display:false}}}}});
}
async function loadQuickTickers() {
  try {
    const d=await fetch('/api/watchlist').then(r=>r.json()); const all=Object.values(d).flat().slice(0,24);
    document.getElementById('quick-tickers').innerHTML=all.map(t=>`<span class="ticker-chip" onclick="quickChart('${t}')">${t}</span>`).join('');
  } catch {}
}
function quickChart(ticker) { document.getElementById('chart-ticker').value=ticker; showPage('charts',document.querySelector('[data-page=charts]')); setTimeout(loadChart,100); }

// ══════════════════════════════════════════════════════════════
// WATCHLIST
// ══════════════════════════════════════════════════════════════
const SECTOR_LABELS={tech_ia:'Tech IA',semis:'Semiconducteurs',defense:'Défense',matieres_premieres:'Matières premières',energie_ia:'Énergie IA',indices_etf:'Indices / ETF',allocation_etf:'Allocation (oblig. / or / mat. 1res)',custom:'Personnalisé'};
const SECTOR_ICONS={tech_ia:'bi-robot',semis:'bi-cpu',defense:'bi-shield',matieres_premieres:'bi-gem',energie_ia:'bi-lightning',indices_etf:'bi-bar-chart',allocation_etf:'bi-pie-chart',custom:'bi-star'};
async function loadWatchlist() {
  const data=await fetch('/api/watchlist').then(r=>r.json()); let html='';
  for (const [sector,tickers] of Object.entries(data)) {
    if (!tickers.length) continue;
    const icon=SECTOR_ICONS[sector]||'bi-list';
    html+=`<div class="card-t mb-10"><div class="card-header-t"><span class="card-label"><i class="bi ${icon}" style="margin-right:5px"></i>${SECTOR_LABELS[sector]||sector}</span><span class="tag tag-gray">${tickers.length}</span></div><div>${tickers.map(t=>`<span class="ticker-chip sym-link" onclick="openTicker('${t}')" title="Fiche ${t}">${t}<span class="remove" onclick="event.stopPropagation();removeTicker('${sector}','${t}')" title="Supprimer">✕</span></span>`).join('')}</div></div>`;
  }
  document.getElementById('watchlist-sectors').innerHTML=html||'<div class="empty-state">Aucun ticker</div>';
}
async function addTicker() {
  const ticker=document.getElementById('new-ticker').value.toUpperCase().trim();
  const sector=document.getElementById('new-sector').value;
  const errEl=document.getElementById('add-ticker-error'); errEl.textContent='Vérification…'; errEl.style.color='var(--text-3)';
  const d=await fetch('/api/watchlist/add',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ticker,sector})}).then(r=>r.json());
  if (d.error) { errEl.textContent=d.error; errEl.style.color='var(--red)'; return; }
  errEl.textContent=''; bootstrap.Modal.getInstance(document.getElementById('addTickerModal')).hide(); document.getElementById('new-ticker').value=''; loadWatchlist();
}
async function removeTicker(sector,ticker) { if (!confirm(`Supprimer ${ticker} ?`)) return; await fetch(`/api/watchlist/${sector}/${ticker}`,{method:'DELETE'}); loadWatchlist(); }

// ══════════════════════════════════════════════════════════════
// NEWS
// ══════════════════════════════════════════════════════════════
let _allNews = [];
let _newsFilter = 'all';
async function loadNews() {
  const ticker = document.getElementById('news-ticker')?.value?.trim().toUpperCase() || '';
  const q      = document.getElementById('news-search')?.value?.trim() || '';
  document.getElementById('news-container').innerHTML='<div class="empty-state">Chargement…</div>';
  try {
    const url = ticker ? `/api/news?ticker=${encodeURIComponent(ticker)}`
                       : `/api/news?q=${encodeURIComponent(q)}`;
    const data = await fetch(url).then(r=>r.json());
    _allNews = data.articles || [];
    const lbl = document.getElementById('news-provider-label');
    if (lbl) {
      const src = data.provider === 'newsapi' ? 'NewsAPI multi-sources' : 'Yahoo Finance';
      lbl.textContent = `${_allNews.length} articles · ${src}` + (ticker ? ` · ${ticker}` : q ? ` · « ${q} »` : ' · marché général');
    }
    renderNews();
  } catch {
    document.getElementById('news-container').innerHTML='<div class="empty-state" style="color:var(--red)">Erreur de chargement</div>';
  }
}
function renderNews() {
  let arts = _allNews;
  if (_newsFilter === 'bull') arts = arts.filter(a => (a.sentiment||0) > 0);
  if (_newsFilter === 'bear') arts = arts.filter(a => (a.sentiment||0) < 0);
  if (!arts.length) { document.getElementById('news-container').innerHTML='<div class="empty-state">Aucune actualité.</div>'; return; }
  document.getElementById('news-container').innerHTML = arts.map(a=>{
    const date = a.date ? new Date(a.date).toLocaleString('fr-FR') : '';
    const s = a.sentiment || 0;
    const badge = s > 0 ? '<span class="snt-badge snt-pos">▲ HAUSSIER</span>'
                : s < 0 ? '<span class="snt-badge snt-neg">▼ BAISSIER</span>'
                : '<span class="snt-badge snt-neu">· NEUTRE</span>';
    return `<div class="news-item">
      <div class="news-meta">${badge}${a.publisher||''} · ${date}</div>
      <a href="${a.link}" target="_blank" rel="noopener" class="news-title">${a.title} <i class="bi bi-box-arrow-up-right" style="font-size:9px"></i></a>
      ${a.summary?`<div class="news-summary">${a.summary.slice(0,220)}…</div>`:''}
    </div>`;
  }).join('');
}
function filterNews(f, ev) {
  _newsFilter = f;
  document.querySelectorAll('#news-filter-chips .btn-t').forEach(b => { if (!b.textContent.includes('Marché')) b.className='btn-t btn-ghost'; });
  if (ev?.target) ev.target.className='btn-t btn-amber';
  renderNews();   // filtrage local, aucun refetch
}

// ══════════════════════════════════════════════════════════════
// IA CHAT
// ══════════════════════════════════════════════════════════════
async function sendChat() {
  const input=document.getElementById('chat-input'); const msg=input.value.trim(); if (!msg) return;
  const ticker=document.getElementById('ia-ticker').value.toUpperCase().trim(); input.value='';
  const box=document.getElementById('chat-box');
  box.innerHTML+=`<div class="chat-user">${msg}</div>`;
  box.innerHTML+=`<div class="chat-ai"><div class="chat-ai-label">Market Explainer IA</div><span id="ai-stream">⏳</span></div>`;
  box.scrollTop=box.scrollHeight;
  const r=await fetch('/api/chat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({message:msg,ticker})});
  const reader=r.body.getReader(), dec=new TextDecoder(); const streamEl=document.getElementById('ai-stream'); streamEl.textContent='';
  while(true) { const {done,value}=await reader.read(); if(done)break; streamEl.textContent+=dec.decode(value); box.scrollTop=box.scrollHeight; }
}
function quickQuestion(q) { document.getElementById('chat-input').value=q; sendChat(); }

// ══════════════════════════════════════════════════════════════
// CONFIG
// ══════════════════════════════════════════════════════════════
const CONFIG_FIELDS={
  thr_price_change_pct:    {path:['thresholds','price_change_pct'],   suffix:'%'},
  thr_price_change_small:  {path:['thresholds','price_change_small'],  suffix:'%'},
  thr_volume_multiplier:   {path:['thresholds','volume_multiplier'],   suffix:'x'},
  thr_min_insider_value:   {path:['thresholds','min_insider_value'],   suffix:'$'},
  thr_vix_low:             {path:['thresholds','vix_low'],             suffix:''},
  thr_vix_stress:          {path:['thresholds','vix_stress'],          suffix:''},
  thr_rsi_oversold:        {path:['thresholds','rsi_oversold'],        suffix:''},
  thr_rsi_overbought:      {path:['thresholds','rsi_overbought'],      suffix:''},
  thr_insider_cluster_min: {path:['thresholds','insider_cluster_min'], suffix:''},
  thr_insider_cluster_days:{path:['thresholds','insider_cluster_days'],suffix:'j'},
  fast_interval:           {path:['fast_interval'],                    suffix:'min'},
  slow_interval:           {path:['slow_interval'],                    suffix:'min'},
};
let currentConfig={};
function updateVal(input) {
  const field=CONFIG_FIELDS[input.id]; const suffix=field?field.suffix:''; const val=parseFloat(input.value);
  document.getElementById('val_'+input.id).textContent=input.id.includes('min_insider_value')?(val/1000).toFixed(0)+'k$':val+suffix;
}
async function loadConfig() {
  const r=await fetch('/api/config'); currentConfig=await r.json();
  for (const [id,field] of Object.entries(CONFIG_FIELDS)) {
    const el=document.getElementById(id); if(!el) continue;
    let val=currentConfig; for(const k of field.path) val=val?.[k];
    if(val!==undefined){el.value=val;updateVal(el);}
  }
  loadKeys();
}
const KEY_CAT_LABEL={core:'Core',trading:'Trading',data:'Données',whales:'Whales',notif:'Notifications'};
async function loadKeys() {
  const grid=document.getElementById('keys-grid'); if(!grid) return;
  try {
    const d=await fetch('/api/keys/status').then(r=>r.json());
    const items=d.integrations||[];
    const sm=d.summary||{};
    document.getElementById('keys-summary').textContent=`${sm.configured||0}/${sm.total||0} actives`;
    // Grouper par catégorie
    const byCat={};
    items.forEach(it=>{(byCat[it.category]=byCat[it.category]||[]).push(it);});
    let html='';
    for (const cat of Object.keys(byCat)) {
      html+=`<div class="keys-cat">${KEY_CAT_LABEL[cat]||cat}</div>`;
      for (const it of byCat[cat]) {
        const dot=it.configured?'key-on':'key-off';
        const badge=it.required?'<span class="key-req">requis</span>':'';
        html+=`<div class="key-row">
          <span class="key-dot ${dot}"></span>
          <div class="key-info">
            <div class="key-name">${it.name} ${badge}</div>
            <div class="key-purpose">${it.purpose}</div>
          </div>
          <div class="key-meta">
            <span class="key-tier">${it.tier||''}</span>
            ${it.configured?'<span class="key-status-ok">connecté</span>':`<a href="${it.url}" target="_blank" rel="noopener" class="key-link">obtenir →</a>`}
          </div>
        </div>`;
      }
    }
    grid.innerHTML=html||'<div class="txt-mono txt-sm" style="color:var(--text-3)">Aucune intégration.</div>';
  } catch(e) {
    grid.innerHTML='<div class="txt-mono txt-sm" style="color:var(--red)">Erreur chargement statut clés</div>';
  }
}
async function saveConfig() {
  const body={thresholds:{}};
  for(const [id,field] of Object.entries(CONFIG_FIELDS)){
    const el=document.getElementById(id); if(!el) continue; const val=parseFloat(el.value);
    if(field.path.length===2) body.thresholds[field.path[1]]=val; else body[field.path[0]]=val;
  }
  const d=await fetch('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}).then(r=>r.json());
  const el=document.getElementById('config-status');
  el.textContent=d.ok?'✓ Sauvegardé — redémarre main.py pour appliquer':'✗ Erreur';
  el.style.color=d.ok?'var(--green)':'var(--red)';
  setTimeout(()=>{el.textContent='';},4000);
}

// ══════════════════════════════════════════════════════════════
// INIT & AUTO-REFRESH
// ══════════════════════════════════════════════════════════════
document.addEventListener('DOMContentLoaded', async () => {
  await refreshTickerBar();
  await refreshDashboard();
  loadMacroBand();           // bandeau macro FRED (non bloquant)
  await loadDashChartSPY();
  await loadProcessStatus();
  loadAllocation();
  document.getElementById('last-update').textContent = new Date().toLocaleTimeString('fr-FR');

  // ── Refresh TEMPS RÉEL ──────────────────────────────────────────
  // Chiffres live (prix, P&L, cash) toutes les 8 s ; alertes/process plus espacés.
  // Onglet caché → AUCUN refresh (économie CPU/réseau) ; refresh immédiat au retour.
  let _tick = 0;
  const _doRefresh = async () => {
    _tick++;
    try {
      // UNE requête agrégée (/api/dashboard-state) remplace ticker-bar +
      // portfolio/summary + alerts/stats + top-movers (+ metrics 1 tick/4).
      const wantMetrics = (_tick % 4 === 0) && _activePage === 'dashboard';
      const st = await fetch(`/api/dashboard-state?movers=${_activePage === 'dashboard'}&metrics=${wantMetrics}`)
        .then(r => r.json());
      refreshTickerBar(st.ticker_bar);
      loadDashboardStats(st.summary, st.alerts_stats);
      // Rafraîchir les données de la page active
      if (_activePage === 'trading') loadTrading();
      else if (_activePage === 'ml') loadML();
      else if (_activePage === 'dashboard') { loadTopMovers('up', st.movers_up); }
      // Moins fréquent (toutes les ~32 s) : statut process, courbe, métriques
      if (_tick % 4 === 0) {
        loadProcessStatus();
        if (_activePage === 'dashboard') { loadPortfolioMetrics(st.metrics); loadRecentAlerts(); loadAllocation(); }
      }
      // Macro FRED toutes les ~5 min (cache serveur 30 min de toute façon)
      if (_tick % 40 === 0) loadMacroBand();
    } catch (e) { /* refresh silencieux */ }
    document.getElementById('last-update').textContent = new Date().toLocaleTimeString('fr-FR');
  };
  setInterval(() => { if (!document.hidden) _doRefresh(); }, 8000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) _doRefresh(); });
});
