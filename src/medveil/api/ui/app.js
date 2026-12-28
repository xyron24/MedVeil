(() => {
  const $ = (id) => document.getElementById(id);
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
  const RING_CIRC = 106.81;

  const state = {
    health: null,
    reference: null,
    funnel: null,
    divergence: [],
    audit: null,
    catalogs: { conditions: null, medications: null, labs: null },
    explorerTab: 'divergence',
    explorerFilter: '',
    adversarial: null,
    activeSheetTab: 'builder',
  };

  function esc(v) {
    return String(v ?? '').replace(/[&<>"']/g, (c) => ({
      '&': '&amp;',
      '<': '&lt;',
      '>': '&gt;',
      '"': '&quot;',
      "'": '&#39;',
    }[c]));
  }

  function fmt(n) {
    if (n === null || n === undefined || Number.isNaN(Number(n))) return '—';
    return Number(n).toLocaleString();
  }

  function setMsg(text, kind = '') {
    const el = $('msg');
    if (!el) return;
    el.textContent = text;
    el.className = kind ? `toast-bar ${kind}` : 'toast-bar';
  }

  async function api(path, options = {}) {
    const resp = await fetch(path, {
      ...options,
      headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
    });
    const text = await resp.text();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      data = { raw: text };
    }
    return { status: resp.status, ok: resp.ok, data, rawText: text };
  }

  async function copyText(text, btn) {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      const ta = document.createElement('textarea');
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      ta.remove();
    }
    if (!btn) return;
    const prev = btn.textContent;
    btn.textContent = 'Copied';
    btn.dataset.copied = 'true';
    setTimeout(() => {
      btn.textContent = prev;
      delete btn.dataset.copied;
    }, 1400);
  }

  // ---- Clock ----
  function tickClock() {
    const el = $('clock');
    if (!el) return;
    el.textContent = new Date().toLocaleTimeString([], {
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hour12: false,
    });
  }

  // ---- Subtle Cursor Glow & Perimeter Spotlight (Never Auto-Runs) ----
  function initPointerAtmosphere() {
    if (!window.matchMedia('(hover: hover) and (pointer: fine)').matches) return;
    document.addEventListener('pointermove', (e) => {
      document.documentElement.style.setProperty('--mx', `${e.clientX}px`);
      document.documentElement.style.setProperty('--my', `${e.clientY}px`);
    }, { passive: true });

    document.querySelectorAll('.hbg-card').forEach((card) => {
      const spot = card.querySelector('.hbg-spot');
      if (!spot) return;
      card.addEventListener('pointermove', (e) => {
        const rect = card.getBoundingClientRect();
        const x = e.clientX - rect.left - 92;
        const y = e.clientY - rect.top - 92;
        spot.style.transform = `translate3d(${x.toFixed(1)}px, ${y.toFixed(1)}px, 0)`;
        spot.style.opacity = '1';
      }, { passive: true });
      card.addEventListener('pointerleave', () => {
        spot.style.opacity = '0';
      }, { passive: true });
    });
  }

  // ---- Origin-Aware Hover Tooltip Controller ----
  function makePopoverController(wrapId, tipId) {
    let isOpen = false;
    let closeTimer = null;

    function show(anchorEl, htmlText) {
      const wrap = $(wrapId);
      const tip = $(tipId);
      if (!wrap || !tip || !anchorEl) return;
      clearTimeout(closeTimer);
      const wrapRect = wrap.getBoundingClientRect();
      const aRect = anchorEl.getBoundingClientRect();
      const rawX = aRect.left - wrapRect.left + aRect.width / 2;
      const clampedX = Math.max(78, Math.min(wrapRect.width - 78, rawX));
      const y = Math.max(18, aRect.top - wrapRect.top);
      tip.dataset.instant = isOpen ? 'true' : 'false';
      tip.style.left = `${clampedX}px`;
      tip.style.top = `${y}px`;
      tip.innerHTML = htmlText;
      tip.classList.add('show');
      isOpen = true;
    }

    function hide() {
      const tip = $(tipId);
      if (!tip) return;
      closeTimer = setTimeout(() => {
        tip.classList.remove('show');
        isOpen = false;
      }, 90);
    }

    return { show, hide };
  }

  const funnelTip = makePopoverController('funnel-wrap', 'funnel-tip');
  const kanonTip = makePopoverController('kanon-wrap', 'kanon-tip');

  // ---- Gliding Pill Nav Thumb ----
  function positionNavThumb(activeBtn, animate = true) {
    const nav = $('nav-seg');
    const thumb = $('nav-thumb');
    if (!nav || !thumb || !activeBtn) return;
    const navRect = nav.getBoundingClientRect();
    const btnRect = activeBtn.getBoundingClientRect();
    const x = btnRect.left - navRect.left - 3;
    const w = btnRect.width;
    if (!animate || reducedMotion.matches) {
      thumb.style.transition = 'none';
    } else {
      thumb.style.transition = 'transform 260ms cubic-bezier(0.23, 1, 0.32, 1), width 260ms cubic-bezier(0.23, 1, 0.32, 1)';
    }
    thumb.style.width = `${w}px`;
    thumb.style.transform = `translate3d(${x}px, 0, 0)`;
  }

  function initNav() {
    const tabs = Array.from(document.querySelectorAll('.nav-tab'));
    tabs.forEach((btn) => {
      btn.addEventListener('click', () => {
        tabs.forEach((t) => t.setAttribute('aria-selected', String(t === btn)));
        positionNavThumb(btn, true);
        const target = $(btn.dataset.jump);
        if (target) target.scrollIntoView({ behavior: reducedMotion.matches ? 'auto' : 'smooth', block: 'start' });
      });
    });
    const first = tabs[0];
    if (first) requestAnimationFrame(() => positionNavThumb(first, false));
    window.addEventListener('resize', () => {
      const sel = tabs.find((t) => t.getAttribute('aria-selected') === 'true') || first;
      if (sel) positionNavThumb(sel, false);
    });
  }

  // ---- Slide-Over Sheet with Drag-to-Dismiss & Spring-Gliding Tabs ----
  function positionSegThumb(tabKey, animate = true) {
    const seg = $('op-seg');
    const thumb = $('op-seg-thumb');
    const btn = document.querySelector(`.seg button[data-tab="${tabKey}"]`);
    if (!seg || !thumb || !btn) return;
    const idx = ['builder', 'probes', 'inspector'].indexOf(tabKey);
    if (!animate || reducedMotion.matches) {
      thumb.style.transition = 'none';
    } else {
      thumb.style.transition = 'transform 240ms cubic-bezier(0.23, 1, 0.32, 1)';
    }
    thumb.style.transform = `translate3d(${idx * 100}%, 0, 0)`;
  }

  function switchSheetTab(tabKey) {
    state.activeSheetTab = tabKey;
    const titles = {
      builder: 'Cohort Builder',
      probes: 'Privacy Probes',
      inspector: 'Evidence Inspector',
    };
    $('sheet-title').textContent = titles[tabKey] || 'Workspace';
    ['builder', 'probes', 'inspector'].forEach((k) => {
      const btn = $(`tab-btn-${k}`);
      const panel = $(`panel-${k}`);
      if (btn) btn.setAttribute('aria-selected', String(k === tabKey));
      if (panel) panel.hidden = k !== tabKey;
    });
    positionSegThumb(tabKey, true);
  }

  let sheetOpen = false;
  function openSheet(tabKey = 'builder') {
    sheetOpen = true;
    const sheet = $('ops-sheet');
    const scrim = $('sheet-scrim');
    document.body.classList.add('sheet-open');
    scrim.classList.add('open');
    sheet.classList.add('visible');
    sheet.setAttribute('aria-hidden', 'false');
    sheet.style.transition = reducedMotion.matches
      ? 'opacity 180ms ease'
      : 'transform 340ms cubic-bezier(0.32, 0.72, 0, 1)';
    requestAnimationFrame(() => {
      sheet.style.transform = 'translate3d(0, 0, 0)';
      switchSheetTab(tabKey);
    });
  }

  function closeSheet() {
    sheetOpen = false;
    const sheet = $('ops-sheet');
    const scrim = $('sheet-scrim');
    document.body.classList.remove('sheet-open');
    scrim.classList.remove('open');
    sheet.setAttribute('aria-hidden', 'true');
    sheet.style.transition = reducedMotion.matches
      ? 'opacity 150ms ease'
      : 'transform 250ms cubic-bezier(0.23, 1, 0.32, 1)';
    sheet.style.transform = 'translate3d(112%, 0, 0)';
    setTimeout(() => {
      if (!sheetOpen) sheet.classList.remove('visible');
    }, 260);
  }

  function initSheet() {
    $('sheet-close').addEventListener('click', closeSheet);
    $('sheet-scrim').addEventListener('click', closeSheet);
    $('open-builder-btn').addEventListener('click', () => openSheet('builder'));
    $('open-probes-btn').addEventListener('click', () => openSheet('probes'));
    document.querySelectorAll('#op-seg button').forEach((btn) => {
      btn.addEventListener('click', () => switchSheetTab(btn.dataset.tab));
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && sheetOpen) closeSheet();
    });

    // 1:1 Pointer Drag-to-Dismiss on sheet header
    const dragBar = $('sheet-drag');
    const sheet = $('ops-sheet');
    let dragging = false;
    let startX = 0;
    let startTime = 0;
    let currentOffset = 0;

    dragBar.addEventListener('pointerdown', (e) => {
      if (e.target.closest('button')) return;
      dragging = true;
      startX = e.clientX;
      startTime = performance.now();
      currentOffset = 0;
      dragBar.setPointerCapture(e.pointerId);
      sheet.style.transition = 'none';
    });

    dragBar.addEventListener('pointermove', (e) => {
      if (!dragging) return;
      const dx = e.clientX - startX;
      if (dx < 0) {
        currentOffset = -Math.min(28, Math.abs(dx) * 0.22);
      } else {
        currentOffset = dx;
      }
      sheet.style.transform = `translate3d(${currentOffset}px, 0, 0)`;
    });

    function endDrag() {
      if (!dragging) return;
      dragging = false;
      const dt = Math.max(1, performance.now() - startTime);
      const velocity = currentOffset / dt;
      if (currentOffset > 110 || velocity > 0.35) {
        closeSheet();
      } else {
        sheet.style.transition = 'transform 260ms cubic-bezier(0.23, 1, 0.32, 1)';
        sheet.style.transform = 'translate3d(0, 0, 0)';
      }
    }
    dragBar.addEventListener('pointerup', endDrag);
    dragBar.addEventListener('pointercancel', endDrag);
  }

  // ---- Header & KPI Strip ----
  function renderHeaderAndKpis() {
    const h = state.health || {};
    const ref = state.reference || {};
    const audit = state.audit || {};
    const cons = audit.conservation || {};
    const pii = audit.zero_pii_gate || {};
    const latest = audit.latest_run || {};

    const isSandbox = h.dataset_mode === 'synthetic_sandbox';
    $('mode-label').textContent = isSandbox ? 'Synthetic Sandbox' : 'Local Warehouse';
    $('mode-pill').classList.toggle('sandbox', isSandbox);
    $('k-chip').textContent = `k ≥ ${h.min_cohort_size || 10}`;
    $('foot-k').textContent = String(h.min_cohort_size || 10);
    $('foot-salt').textContent = latest.salt_source || '—';
    $('foot-shift').textContent = String(Boolean(latest.date_shifted));

    const tables = Object.values(cons);
    const totalPhysical = tables.reduce((a, t) => a + (t.physical_records || 0), 0);
    const totalKept = tables.reduce((a, t) => a + (t.silver_kept || 0), 0);
    const totalRejected = tables.reduce(
      (a, t) => a + (t.csv_parse_rejects || 0) + (t.pipeline_rejects || 0),
      0,
    );
    $('hero-summary').textContent = isSandbox
      ? '100%-synthetic 240-patient sandbox (live web preview only — raw Coherent CSVs are never uploaded; run locally on the Coherent folder for the canonical dataset results).'
      : `De-identified Silver warehouse served read-only from local DuckDB. ${fmt(totalPhysical)} physical records · k ≥ ${h.min_cohort_size || 10} PrivacyGate active.`;

    // KPI 1: Reference Cohort
    $('kpi-cohort').textContent = fmt(ref.patient_count);
    $('kpi-cohort-sub').textContent = `${fmt(ref.qualifying_rows)} qualifying HbA1c rows`;
    $('kpi-cohort-badge').textContent = ref.suppressed ? `Suppressed (<${h.min_cohort_size || 10})` : `k ≥ ${h.min_cohort_size || 10}`;

    // KPI 2: Row Conservation
    $('kpi-kept').textContent = fmt(totalKept);
    $('kpi-kept-sub').textContent = `${fmt(totalRejected)} quarantined · 0 silent drops`;
    const consOk = Boolean(latest.conservation_passed);
    const riOk = Boolean(latest.referential_integrity_passed);
    const riBadge = $('kpi-ri-badge');
    riBadge.textContent = consOk && riOk ? 'RI & Balanced' : 'Check Audit';
    riBadge.className = consOk && riOk ? 'kpi-badge ok' : 'kpi-badge warn';

    // KPI 3: Zero-PII Gate
    const hits = pii.total_hits ?? 0;
    const piiPassed = Boolean(pii.passed);
    $('kpi-pii').textContent = `${hits} leaks`;
    const mb = pii.binary_bytes_scanned ? (pii.binary_bytes_scanned / (1024 * 1024)).toFixed(1) : '0.0';
    $('kpi-pii-sub').textContent = `${pii.tables_scanned || 0} tables · ${pii.varchar_cols_scanned || 0} cols · ${mb} MB binary`;
    const pct = piiPassed ? 100 : 0;
    $('kpi-pii-pct').textContent = `${pct}%`;
    $('kpi-pii-ring').style.strokeDashoffset = String(RING_CIRC * (1 - pct / 100));
    $('kpi-pii-ring').setAttribute('stroke', piiPassed ? '#699F8D' : '#DC6860');

    // Integrity meters
    const keptPct = totalPhysical > 0 ? Math.min(100, (totalKept / totalPhysical) * 100) : 0;
    $('m-kept-label').textContent = `${fmt(totalKept)} / ${fmt(totalPhysical)}`;
    requestAnimationFrame(() => {
      $('m-kept-bar').style.transform = `scaleX(${(keptPct / 100).toFixed(4)})`;
    });

    const unitOk = Boolean(latest.unit_uniqueness_passed);
    const unitChanges = (audit.unit_normalization_changes || []).length;
    $('m-unit-label').textContent = unitOk ? `100% (${unitChanges} rules)` : 'Conflict';
    requestAnimationFrame(() => {
      $('m-unit-bar').style.transform = `scaleX(${unitOk ? 1 : 0.4})`;
    });

    // Verification facts
    $('f-pii').textContent = piiPassed ? 'PASS (0 hits)' : `FAIL (${hits})`;
    $('f-cons').textContent = consOk ? '100% BALANCED' : 'FAIL';
    $('f-units').textContent = `${unitChanges} rules`;
    $('f-rej').textContent = fmt(totalRejected);
  }

  // ---- Funnel SVG Bar Chart with Step-Delta Hatching ----
  function renderFunnel() {
    const funnel = state.funnel;
    const host = $('funnel-svg-host');
    const legend = $('funnel-legend');
    if (!funnel || !Array.isArray(funnel.steps) || !funnel.steps.length) {
      host.innerHTML = '<div class="empty">No funnel data available.</div>';
      return;
    }
    const steps = funnel.steps;
    const k = funnel.min_cohort_size || 10;
    const maskedCount = steps.filter((s) => s.suppressed).length;
    $('funnel-meta').textContent = maskedCount > 0
      ? `Step-Delta < ${k} Guard · ${maskedCount} masked · √ scale`
      : `Step-Delta < ${k} Guard active · √ scale`;

    const maxVal = Math.max(1, ...steps.map((s) => s.suppressed ? 0 : (s.patient_count || 0)));
    const W = 580;
    const H = 166;
    const padL = 8;
    const padR = 8;
    const padT = 24;
    const padB = 34;
    const chartW = W - padL - padR;
    const chartH = H - padT - padB;
    const slotW = chartW / steps.length;
    const barW = Math.min(54, slotW * 0.62);

    const barColors = ['#4B82CE', '#6BAECB', '#676CE0', '#7C86E8', '#A36CD4', '#699F8D'];
    const scaleH = (val) => Math.max(14, Math.sqrt(Math.max(0, val) / maxVal) * chartH);

    // Determine visual reference height for masked bar (last disclosed value)
    let lastShown = maxVal;
    const shortLabels = ['All pts', 'T2DM', 'Metformin', 'Age ≥18', 'Post-A1c', 'A1c >5.7'];

    const barsSvg = steps.map((s, idx) => {
      const cx = padL + slotW * idx + slotW / 2;
      const x = cx - barW / 2;
      const label = shortLabels[idx] || `Step ${s.step}`;
      let barH = 0;
      let valText = '';
      if (s.suppressed) {
        barH = Math.max(30, scaleH(lastShown));
        valText = `<${k}`;
      } else {
        lastShown = s.patient_count || 0;
        barH = scaleH(lastShown);
        valText = fmt(lastShown);
      }
      const y = padT + (chartH - barH);
      const valFill = s.suppressed ? '#E5B168' : '#F5F5F7';
      const delay = `${idx * 40}ms`;
      const fill = barColors[idx % barColors.length];
      const barRect = s.suppressed
        ? `
          <g class="bar-fill" style="animation-delay:${delay}">
            <rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${barH.toFixed(1)}" rx="7" fill="rgba(212,154,78,0.18)" stroke="#D49A4E" stroke-width="1.4" stroke-dasharray="5 3"/>
            <rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${barH.toFixed(1)}" rx="7" fill="url(#hatch-amber)"/>
          </g>`
        : `<rect class="bar-fill" style="animation-delay:${delay}" x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${barH.toFixed(1)}" rx="7" fill="${fill}"/>`;
      return `
        <g class="bar-col" data-fidx="${idx}" tabindex="0" role="img" aria-label="${esc(s.label)}: ${esc(valText)}">
          <rect class="bar-track" x="${x.toFixed(1)}" y="${padT}" width="${barW.toFixed(1)}" height="${chartH}" rx="7"/>
          ${barRect}
          <text x="${cx.toFixed(1)}" y="${(y - 7).toFixed(1)}" text-anchor="middle" font-family="SF Mono,ui-monospace,monospace" font-size="10.5" font-weight="600" fill="${valFill}">${esc(valText)}</text>
          <text x="${cx.toFixed(1)}" y="${H - 12}" text-anchor="middle" font-family="-apple-system,system-ui,sans-serif" font-size="10.5" fill="#A1A1A6">${esc(label)}</text>
        </g>`;
    }).join('');

    host.innerHTML = `
      <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">
        <defs>
          <pattern id="hatch-amber" width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
            <rect width="8" height="8" fill="rgba(212,154,78,0.16)"/>
            <line x1="0" y1="0" x2="0" y2="8" stroke="rgba(212,154,78,0.65)" stroke-width="2"/>
          </pattern>
        </defs>
        <line x1="${padL}" y1="${padT + chartH}" x2="${W - padR}" y2="${padT + chartH}" stroke="rgba(255,255,255,0.09)" stroke-width="1"/>
        ${barsSvg}
      </svg>`;

    host.querySelectorAll('.bar-col').forEach((col) => {
      const idx = Number(col.dataset.fidx);
      const s = steps[idx];
      const tipHtml = s.suppressed
        ? `<strong>Step ${s.step} · MASKED (&lt;${k})</strong> · ${esc(s.suppression_reason)}`
        : `<strong>Step ${s.step}: ${fmt(s.patient_count)}</strong>${s.excluded_count !== null ? ` · −${fmt(s.excluded_count)} excluded` : ''}`;
      col.addEventListener('pointerenter', () => funnelTip.show(col, tipHtml));
      col.addEventListener('pointerleave', () => funnelTip.hide());
      col.addEventListener('focus', () => funnelTip.show(col, tipHtml));
      col.addEventListener('blur', () => funnelTip.hide());
    });

    legend.innerHTML = steps.map((s, idx) => {
      const color = s.suppressed ? '#D49A4E' : barColors[idx % barColors.length];
      const label = shortLabels[idx] || `Step ${s.step}`;
      const val = s.suppressed ? `MASKED (<${k})` : `${fmt(s.patient_count)}${s.excluded_count !== null ? ` (−${fmt(s.excluded_count)})` : ''}`;
      return `
        <div class="legend-item" title="${esc(s.label)}">
          <span class="legend-l"><span class="legend-dot" style="background:${color}"></span><span>S${s.step} · ${esc(label)}</span></span>
          <span class="legend-val ${s.suppressed ? 'masked' : ''}">${esc(val)}</span>
        </div>`;
    }).join('');
  }

  // ---- k-Anonymity Ladder SVG Curve ----
  function renderKAnonCurve() {
    const ladder = (state.audit && state.audit.k_anonymity_ladder) || [];
    const host = $('kanon-svg-host');
    if (!ladder.length) {
      host.innerHTML = '<div class="empty">k-anonymity ladder unavailable.</div>';
      return;
    }

    const points = ladder.map((row, idx) => {
      const safePct = row.groups > 0 ? ((row.groups - row.groups_lt_10) / row.groups) * 100 : 100;
      const short = row.quasi_identifiers
        .replace(' birth band', '')
        .replace(' + sex + ', '·')
        .replace('Sex + ', 'Sex·');
      return { idx, row, safePct, short };
    });

    const W = 440;
    const H = 128;
    const padL = 22;
    const padR = 22;
    const padT = 18;
    const padB = 26;
    const chartW = W - padL - padR;
    const chartH = H - padT - padB;

    const coords = points.map((p, i) => {
      const x = points.length === 1 ? W / 2 : padL + (chartW * i) / (points.length - 1);
      const y = padT + chartH * (1 - p.safePct / 100);
      return { ...p, x, y };
    });

    const lineD = coords.map((c, i) => `${i === 0 ? 'M' : 'L'} ${c.x.toFixed(1)} ${c.y.toFixed(1)}`).join(' ');
    const areaD = `${lineD} L ${coords[coords.length - 1].x.toFixed(1)} ${(padT + chartH).toFixed(1)} L ${coords[0].x.toFixed(1)} ${(padT + chartH).toFixed(1)} Z`;

    const dots = coords.map((c, i) => {
      const fill = c.row.groups_lt_10 === 0 ? '#699F8D' : '#2E6FD8';
      return `
        <g>
          <circle class="curve-dot" data-kidx="${i}" cx="${c.x.toFixed(1)}" cy="${c.y.toFixed(1)}" r="4.5" fill="${fill}" stroke="#151517" stroke-width="1.5"/>
          <text x="${c.x.toFixed(1)}" y="${H - 8}" text-anchor="middle" font-family="SF Mono,ui-monospace,monospace" font-size="8.6" fill="#A1A1A6">${esc(c.short)}</text>
        </g>`;
    }).join('');

    const finalSafe = coords[coords.length - 1].row.groups_lt_10 === 0;
    $('kanon-meta').textContent = finalSafe
      ? `% groups ≥ 10 (Sex+10y = 100% safe)`
      : '% groups meeting k ≥ 10';

    host.innerHTML = `
      <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">
        <defs>
          <linearGradient id="k-area-grad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="#699F8D" stop-opacity="0.34"/>
            <stop offset="100%" stop-color="#699F8D" stop-opacity="0.02"/>
          </linearGradient>
        </defs>
        <line x1="${padL}" y1="${padT}" x2="${W - padR}" y2="${padT}" stroke="rgba(105,159,141,0.22)" stroke-dasharray="3 3"/>
        <line x1="${padL}" y1="${padT + chartH}" x2="${W - padR}" y2="${padT + chartH}" stroke="rgba(255,255,255,0.09)"/>
        <path class="curve-area" d="${areaD}" fill="url(#k-area-grad)"/>
        <path class="curve-path" d="${lineD}" fill="none" stroke="#699F8D" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>
        ${dots}
      </svg>`;

    host.querySelectorAll('.curve-dot').forEach((dot) => {
      const c = coords[Number(dot.dataset.kidx)];
      const html = `<strong>${esc(c.row.quasi_identifiers)}</strong> · ${c.safePct.toFixed(0)}% ≥10 (min=${c.row.min_group}, singletons=${c.row.singletons})`;
      dot.addEventListener('pointerenter', () => kanonTip.show(dot, html));
      dot.addEventListener('pointerleave', () => kanonTip.hide());
    });
  }

  // ---- Searchable Explorer Table ----
  async function loadCatalogIfNeeded(domain) {
    if (domain === 'divergence' || state.catalogs[domain] !== null) return;
    const res = await api(`/api/v1/catalog/${domain}?limit=200`);
    state.catalogs[domain] = res.ok ? (res.data.items || []) : [];
  }

  function renderExplorer() {
    const tab = state.explorerTab;
    const q = state.explorerFilter.trim().toLowerCase();
    const thead = $('explorer-thead');
    const tbody = $('explorer-tbody');

    if (tab === 'divergence') {
      const rows = (state.divergence || []).filter((r) =>
        !q || r.variant.toLowerCase().includes(q) || (r.note || '').toLowerCase().includes(q),
      );
      $('explorer-count').textContent = `${rows.length} variants`;
      thead.innerHTML = '<tr><th>Interpretation Variant</th><th>Count</th><th>Delta</th><th>Note</th></tr>';
      if (!rows.length) {
        tbody.innerHTML = '<tr><td colspan="4" class="empty">No matching variants.</td></tr>';
        return;
      }
      const k = (state.health && state.health.min_cohort_size) || 10;
      tbody.innerHTML = rows.map((r) => {
        const cnt = r.suppressed
          ? `<span class="badge b-warn">&lt;${k}</span>`
          : `<span class="num">${fmt(r.count)}</span>`;
        const delta = r.suppressed
          ? '<span class="num" style="color:var(--ink-3)">—</span>'
          : `<span class="num" style="color:${r.delta_vs_ref === 0 ? 'var(--green)' : 'var(--ink-2)'}">${r.delta_vs_ref >= 0 ? '+' : ''}${r.delta_vs_ref}</span>`;
        return `<tr><td>${esc(r.variant)}</td><td>${cnt}</td><td>${delta}</td><td style="color:var(--ink-2)">${esc(r.note)}</td></tr>`;
      }).join('');
      return;
    }

    const items = state.catalogs[tab];
    if (items === null) {
      $('explorer-count').textContent = 'Loading…';
      tbody.innerHTML = '<tr><td colspan="4" class="empty">Loading catalog…</td></tr>';
      return;
    }

    if (tab === 'conditions') {
      const rows = items.filter((r) =>
        !q || r.code.toLowerCase().includes(q) || (r.description || '').toLowerCase().includes(q),
      );
      $('explorer-count').textContent = `${rows.length} codes (≥ ${(state.health && state.health.min_cohort_size) || 10} pts)`;
      thead.innerHTML = '<tr><th>SNOMED Code</th><th>Description</th><th>Patients</th><th>Action</th></tr>';
      if (!rows.length) {
        tbody.innerHTML = '<tr><td colspan="4" class="empty">No conditions match (rare codes &lt; k are hidden).</td></tr>';
        return;
      }
      tbody.innerHTML = rows.map((r) => `
        <tr class="clickable" data-fill-domain="condition" data-fill-val="${esc(r.code)}">
          <td><span class="code-chip">${esc(r.code)}</span></td>
          <td>${esc(r.description || '—')}</td>
          <td class="num">${fmt(r.patient_count)}</td>
          <td><span class="badge b-info">Use in Builder</span></td>
        </tr>`).join('');
    } else if (tab === 'medications') {
      const rows = items.filter((r) =>
        !q || r.generic_name.toLowerCase().includes(q) || (r.codes || []).join(' ').toLowerCase().includes(q),
      );
      $('explorer-count').textContent = `${rows.length} generics (≥ ${(state.health && state.health.min_cohort_size) || 10} pts)`;
      thead.innerHTML = '<tr><th>Generic Name</th><th>RxNorm Codes</th><th>Patients</th><th>Action</th></tr>';
      if (!rows.length) {
        tbody.innerHTML = '<tr><td colspan="4" class="empty">No medications match (rare drugs &lt; k are hidden).</td></tr>';
        return;
      }
      tbody.innerHTML = rows.map((r) => `
        <tr class="clickable" data-fill-domain="medication" data-fill-val="${esc(r.generic_name)}">
          <td>${esc(r.generic_name)}</td>
          <td><span class="code-chip">${esc((r.codes || []).slice(0, 3).join(', '))}${(r.codes || []).length > 3 ? '…' : ''}</span></td>
          <td class="num">${fmt(r.patient_count)}</td>
          <td><span class="badge b-info">Use in Builder</span></td>
        </tr>`).join('');
    } else {
      const rows = items.filter((r) =>
        !q || r.code.toLowerCase().includes(q) || (r.description || '').toLowerCase().includes(q),
      );
      $('explorer-count').textContent = `${rows.length} observations (≥ ${(state.health && state.health.min_cohort_size) || 10} pts)`;
      thead.innerHTML = '<tr><th>LOINC Code</th><th>Description</th><th>Canonical Unit</th><th>Patients</th></tr>';
      if (!rows.length) {
        tbody.innerHTML = '<tr><td colspan="4" class="empty">No labs match (rare observations &lt; k are hidden).</td></tr>';
        return;
      }
      tbody.innerHTML = rows.map((r) => `
        <tr class="clickable" data-fill-domain="observation" data-fill-val="${esc(r.code)}" data-fill-unit="${esc(r.canonical_unit || '')}">
          <td><span class="code-chip">${esc(r.code)}</span></td>
          <td>${esc(r.description || '—')}</td>
          <td class="num" style="color:var(--ink-2)">${esc(r.canonical_unit || r.value_type)}</td>
          <td class="num">${fmt(r.patient_count)}</td>
        </tr>`).join('');
    }

    tbody.querySelectorAll('tr.clickable').forEach((tr) => {
      tr.addEventListener('click', () => {
        const domain = tr.dataset.fillDomain;
        const val = tr.dataset.fillVal;
        if (domain === 'condition') $('q-cond').value = val;
        if (domain === 'medication') $('q-med').value = val;
        if (domain === 'observation') {
          $('q-lab').value = val;
          if (tr.dataset.fillUnit === '%' || tr.dataset.fillUnit === 'mmol/mol') {
            $('q-unit').value = tr.dataset.fillUnit;
          } else {
            $('q-unit').value = '';
          }
        }
        openSheet('builder');
        setMsg(`Loaded ${domain} '${val}' into Cohort Builder.`);
      });
    });
  }

  function initExplorer() {
    document.querySelectorAll('.pill-tab').forEach((btn) => {
      btn.addEventListener('click', async () => {
        document.querySelectorAll('.pill-tab').forEach((b) => b.setAttribute('aria-selected', String(b === btn)));
        state.explorerTab = btn.dataset.exp;
        await loadCatalogIfNeeded(state.explorerTab);
        renderExplorer();
      });
    });
    $('explorer-search').addEventListener('input', (e) => {
      state.explorerFilter = e.target.value;
      renderExplorer();
    });
  }

  // ---- Verification & Audit Grid ----
  const DEFAULT_SCENARIOS = [
    ['AT-01', 'Stage 0 Contract'],
    ['AT-02', 'Encoding & Columns'],
    ['AT-03', 'Header Repeat & CSV'],
    ['AT-04', 'Unit Conversion'],
    ['AT-05', 'Temporal Bounds'],
    ['AT-06', 'Orphan Patient FK'],
    ['AT-07', 'Vocabulary Drift'],
    ['AT-08', 'Zero-PII Binary Gate'],
    ['AT-09', 'Leap-Year Date Shift'],
    ['AT-10', 'SQLi & Extra Fields'],
    ['AT-11', 'Uniform 403 & Strata'],
    ['AT-12', 'Step-Delta Funnel'],
  ];

  function openInspector(title, entries) {
    const dl = entries.map(([k, v, mono]) =>
      `<dt>${esc(k)}</dt><dd class="${mono ? 'mono' : ''}">${esc(v)}</dd>`,
    ).join('');
    $('inspector-body').className = '';
    $('inspector-body').innerHTML = `
      <h3 style="margin:0 0 0.25rem;font-size:1.05rem;font-family:var(--display)">${esc(title)}</h3>
      <dl class="insp-dl">${dl}</dl>`;
    openSheet('inspector');
  }

  function renderVerification() {
    const advGrid = $('adv-grid');
    if (state.adversarial && Array.isArray(state.adversarial.results)) {
      advGrid.innerHTML = state.adversarial.results.map((r, i) => `
        <button type="button" class="pipe ${r.passed ? 'pass' : 'fail'}" data-aidx="${i}">
          <span class="pipe-name">${esc(r.scenario_id)} · ${esc(r.layer)}</span>
          <span class="pipe-vals ${r.passed ? 'ok' : 'fail'}">${r.passed ? 'PASS' : 'FAIL'} ${r.duration_ms}ms</span>
        </button>`).join('');
      advGrid.querySelectorAll('.pipe').forEach((btn) => {
        btn.addEventListener('click', () => {
          const r = state.adversarial.results[Number(btn.dataset.aidx)];
          openInspector(`${r.scenario_id} · ${r.layer}`, [
            ['Status', r.passed ? `PASS (${r.duration_ms} ms)` : `FAIL (${r.duration_ms} ms)`, true],
            ['Attack / Bad Input', r.attack, false],
            ['Expected Defense', r.expected_defense, false],
            ['Observed Outcome', r.actual_outcome, true],
          ]);
        });
      });
    } else {
      advGrid.innerHTML = DEFAULT_SCENARIOS.map(([id, label]) => `
        <div class="pipe">
          <span class="pipe-name">${esc(id)} · ${esc(label)}</span>
          <span class="pipe-vals" style="color:var(--ink-3)">READY</span>
        </div>`).join('');
    }

    const audit = state.audit || {};
    const chips = [];
    (audit.rejection_summary || []).forEach((r) => {
      chips.push({
        cls: 'warn',
        name: `${r.source_table}.${r.rule_code}`,
        val: `−${fmt(r.count)}`,
        title: `Quarantine Rule: ${r.rule_code}`,
        detail: [
          ['Source Table', r.source_table, true],
          ['Rule Code', r.rule_code, true],
          ['Rows Quarantined', fmt(r.count), true],
          ['Storage', 'SHA-256 fingerprint only in audit_rejections (zero raw PII).', false],
        ],
      });
    });
    (audit.unit_normalization_changes || []).forEach((u) => {
      chips.push({
        cls: 'pass',
        name: `${u.code} ${u.raw_unit || '<null>'} → ${u.canonical_unit || 'none'}`,
        val: fmt(u.row_count),
        title: `Unit Rule: ${u.code}`,
        detail: [
          ['Status', u.status, true],
          ['Rule', u.conversion_rule, true],
          ['Raw → Canonical', `${u.raw_unit || '<null>'} → ${u.canonical_unit || '<none>'}`, true],
          ['Rows Affected', fmt(u.row_count), true],
        ],
      });
    });
    (audit.quality_warnings || []).forEach((w, idx) => {
      chips.push({
        cls: 'warn',
        name: `Warning #${idx + 1}`,
        val: 'INFO',
        title: `Data Quality Disclosure #${idx + 1}`,
        detail: [['Disclosure', w, false]],
      });
    });

    const aGrid = $('audit-grid');
    $('audit-chips-label').hidden = chips.length === 0;
    aGrid.innerHTML = chips.map((c, idx) => `
      <button type="button" class="pipe ${c.cls}" data-cidx="${idx}">
        <span class="pipe-name">${esc(c.name)}</span>
        <span class="pipe-vals ${c.cls === 'pass' ? 'ok' : 'warn'}">${esc(c.val)}</span>
      </button>`).join('');
    aGrid.querySelectorAll('.pipe').forEach((btn) => {
      btn.addEventListener('click', () => {
        const c = chips[Number(btn.dataset.cidx)];
        openInspector(c.title, c.detail);
      });
    });
  }

  async function runAdversarial() {
    const btns = [$('hero-adv-btn'), $('card-adv-btn')];
    btns.forEach((b) => {
      if (b) {
        b.disabled = true;
        b.textContent = 'Running 12 attacks…';
      }
    });
    setMsg('Executing 12-scenario adversarial verification suite against isolated temp warehouses…');
    try {
      const res = await api('/api/v1/adversarial/run', { method: 'POST', body: '{}' });
      if (!res.ok) {
        setMsg(`Adversarial run failed (HTTP ${res.status}).`, 'err');
        return;
      }
      state.adversarial = res.data;
      renderVerification();
      const cacheNote = res.data.cached ? ' (cached)' : '';
      const ok = res.data.passed === res.data.total;
      setMsg(
        `Adversarial Suite: ${res.data.passed}/${res.data.total} PASSED${cacheNote}. Click any scenario chip to inspect evidence.`,
        ok ? 'ok' : 'err',
      );
    } catch (err) {
      setMsg(`Adversarial run error: ${err.message}`, 'err');
    } finally {
      if ($('hero-adv-btn')) {
        $('hero-adv-btn').disabled = false;
        $('hero-adv-btn').textContent = 'Run 12/12 Adversarial';
      }
      if ($('card-adv-btn')) {
        $('card-adv-btn').disabled = false;
        $('card-adv-btn').textContent = 'Run Adversarial Matrix';
      }
    }
  }

  // ---- Interactive Cohort Builder ----
  function buildQueryPayload() {
    const cond = $('q-cond').value.trim();
    const med = $('q-med').value.trim();
    const lab = $('q-lab').value.trim();
    const op = $('q-op').value;
    const rawVal = $('q-val').value.trim();
    const unit = $('q-unit').value;
    const temporal = $('q-temporal').value;
    const rawAge = $('q-age').value.trim();
    const strat = $('q-strat').value;

    const criteria = [];
    const temporal_constraints = [];
    const age_constraints = [];

    if (cond) {
      criteria.push({ id: 'cond', domain: 'condition', codes: [cond] });
    }
    if (med) {
      criteria.push({ id: 'med', domain: 'medication', generic_names: [med.toLowerCase()], match_combo_ingredients: true, occurrence: 'earliest' });
    }
    if (lab) {
      const c = { id: 'obs', domain: 'observation', codes: [lab] };
      if (rawVal !== '') {
        const vf = { op, value: Number(rawVal) };
        if (unit) vf.unit = unit;
        c.value_filter = vf;
      }
      criteria.push(c);
    }
    if (lab && med && temporal !== 'any') {
      temporal_constraints.push({
        event_id: 'obs',
        reference_event_id: 'med',
        relation: temporal,
      });
    }
    if (med && rawAge !== '') {
      age_constraints.push({
        at_event_id: 'med',
        op: '>=',
        years: Number(rawAge),
      });
    }

    const payload = { criteria, temporal_constraints, age_constraints };
    if (strat) payload.stratify_by = strat;
    if (lab) payload.qualifying_event_id = 'obs';
    return payload;
  }

  function initCohortBuilder() {
    $('cohort-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const btn = $('q-submit');
      btn.disabled = true;
      btn.textContent = 'Running…';
      const payload = buildQueryPayload();
      const curlCmd = `curl -s -X POST ${location.origin}/api/v1/cohort/count -H "Content-Type: application/json" -d '${JSON.stringify(payload)}'`;

      try {
        const res = await api('/api/v1/cohort/count', {
          method: 'POST',
          body: JSON.stringify(payload),
        });
        const box = $('builder-result');
        if (res.status === 200) {
          let strataHtml = '';
          if (Array.isArray(res.data.strata)) {
            strataHtml = `<div class="strata-mini">${res.data.strata.map((s) => `
              <div class="strata-row">
                <span>${esc(s.value)}</span>
                <span style="color:${s.suppressed ? 'var(--orange)' : 'var(--ink)'}">
                  ${s.suppressed ? `MASKED (${esc(s.suppression_type)})` : fmt(s.patient_count)}
                </span>
              </div>`).join('')}</div>`;
          }
          const rowsText = res.data.qualifying_rows !== null && res.data.qualifying_rows !== undefined
            ? `${fmt(res.data.qualifying_rows)} qualifying rows`
            : 'Aggregate count verified';
          box.innerHTML = `
            <div class="result-box ok">
              <div class="result-head">
                <span class="badge b-ok">HTTP 200 OK</span>
                <button type="button" id="copy-curl-btn">Copy curl</button>
              </div>
              <div class="result-big">${fmt(res.data.patient_count)} patients</div>
              <p class="result-note">${esc(rowsText)} · k ≥ ${res.data.min_cohort_size}</p>
              ${strataHtml}
              <details><summary>View JSON response</summary><pre class="json-pre">${esc(JSON.stringify(res.data, null, 2))}</pre></details>
            </div>`;
        } else if (res.status === 403) {
          box.innerHTML = `
            <div class="result-box refused">
              <div class="result-head">
                <span class="badge b-warn">HTTP 403 Refused</span>
                <button type="button" id="copy-curl-btn">Copy curl</button>
              </div>
              <div class="result-big">Suppressed (&lt;${res.data.min_cohort_size || 10})</div>
              <p class="result-note">${esc(res.data.detail || 'Uniform opaque refusal for k = 0..9.')}</p>
              <details><summary>View JSON response</summary><pre class="json-pre">${esc(JSON.stringify(res.data, null, 2))}</pre></details>
            </div>`;
        } else {
          box.innerHTML = `
            <div class="result-box error">
              <div class="result-head">
                <span class="badge b-err">HTTP ${res.status}</span>
                <button type="button" id="copy-curl-btn">Copy curl</button>
              </div>
              <p class="result-note">${esc(res.data.detail || res.data.reason || 'Validation failed.')}</p>
              <details><summary>View JSON response</summary><pre class="json-pre">${esc(JSON.stringify(res.data, null, 2))}</pre></details>
            </div>`;
        }
        const copyBtn = $('copy-curl-btn');
        if (copyBtn) copyBtn.addEventListener('click', () => copyText(curlCmd, copyBtn));
      } finally {
        btn.disabled = false;
        btn.textContent = 'Run Privacy-Safe Query';
      }
    });
  }

  // ---- One-Click Privacy Probes ----
  const PROBES = {
    uniform403: {
      label: 'Uniform 403 Refusal (k = 0)',
      payload: { criteria: [{ id: 'c1', domain: 'condition', codes: ['NONEXISTENT_DX'] }] },
      expectedStatus: 403,
      mustNotContain: ['"complement"', 'NONEXISTENT_DX', 'PAT-'],
    },
    sqli: {
      label: 'SQL Injection Literal',
      payload: { criteria: [{ id: 'c1', domain: 'condition', codes: ["' OR '1'='1' --"] }] },
      expectedStatus: 403,
      mustNotContain: ["OR '1'='1", 'SELECT', 'Traceback', 'PAT-'],
    },
    extraZip: {
      label: 'Forbidden Field (zip)',
      payload: { criteria: [], zip: '02139' },
      expectedStatus: 422,
      mustNotContain: ['02139', 'Traceback', 'PAT-'],
    },
    stratZip: {
      label: 'Disallowed Stratify (zip)',
      payload: { criteria: [], stratify_by: 'zip' },
      expectedStatus: 422,
      mustNotContain: ['SELECT', 'Traceback', 'PAT-'],
    },
  };

  function initProbes() {
    document.querySelectorAll('.probe-btn').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const probe = PROBES[btn.dataset.probe];
        if (!probe) return;
        const res = await api('/api/v1/cohort/count', {
          method: 'POST',
          body: JSON.stringify(probe.payload),
        });
        const leaked = probe.mustNotContain.filter((tok) => res.rawText.includes(tok));
        const ok = res.status === probe.expectedStatus && leaked.length === 0;
        const cls = ok ? 'ok' : 'error';
        const badgeCls = ok ? 'b-ok' : 'b-err';
        const verdict = ok
          ? `PASS · Blocked with HTTP ${res.status} and zero leaked tokens.`
          : `CHECK · Got HTTP ${res.status}, leaks=${JSON.stringify(leaked)}`;
        $('probe-result').innerHTML = `
          <div class="result-box ${cls}">
            <div class="result-head">
              <span class="badge ${badgeCls}">${esc(ok ? 'BLOCKED CLEANLY' : 'CHECK')} · HTTP ${res.status}</span>
            </div>
            <div style="font-size:0.84rem;font-weight:600;color:var(--ink)">${esc(probe.label)}</div>
            <p class="result-note">${esc(verdict)}</p>
            <details open><summary>Response JSON</summary><pre class="json-pre">${esc(JSON.stringify(res.data, null, 2))}</pre></details>
          </div>`;
      });
    });
  }

  // ---- Initial Parallel Load ----
  async function loadAll() {
    try {
      const [h, ref, fun, div, aud] = await Promise.all([
        api('/health'),
        api('/api/v1/research/reference'),
        api('/api/v1/research/funnel'),
        api('/api/v1/research/divergence'),
        api('/api/v1/audit/summary'),
      ]);
      state.health = h.ok ? h.data : {};
      state.reference = ref.ok ? ref.data : {};
      state.funnel = fun.ok ? fun.data : null;
      state.divergence = div.ok ? (div.data.variants || []) : [];
      state.audit = aud.ok ? aud.data : {};

      renderHeaderAndKpis();
      renderFunnel();
      renderKAnonCurve();
      renderExplorer();
      renderVerification();
    } catch (err) {
      setMsg(`Failed to load dashboard telemetry: ${err.message}`, 'err');
    }
  }

  tickClock();
  setInterval(tickClock, 1000);
  initPointerAtmosphere();
  initNav();
  initSheet();
  initExplorer();
  initCohortBuilder();
  initProbes();
  $('hero-adv-btn').addEventListener('click', runAdversarial);
  $('card-adv-btn').addEventListener('click', runAdversarial);
  loadAll();
})();
