/* === TraceBeam Dashboard JS === */
const API = '/api';

// --- Health check ---
async function checkHealth() {
    try {
        const r = await fetch(API + '/health');
        const d = await r.json();
        const dot = document.getElementById('health-dot');
        const txt = document.getElementById('health-text');
        if (d.status === 'healthy') {
            dot.className = 'dot healthy';
            txt.textContent = 'Connected';
        } else {
            dot.className = 'dot unhealthy';
            txt.textContent = 'API Error';
        }
    } catch {
        document.getElementById('health-dot').className = 'dot unhealthy';
        document.getElementById('health-text').textContent = 'Offline';
    }
}
checkHealth();
setInterval(checkHealth, 30000);

// --- Helpers ---
function el(tag, cls, html) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (html !== undefined) e.innerHTML = html;
    return e;
}

function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, c => (
        { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
    ));
}

// --- LAN Monitor (continuous per-target monitoring) ---
const LAT_GOOD = 50, LAT_WARN = 150;   // ms latency-quality thresholds
let monWindow = '1h';
let monPaused = false;
let monTimer = null;
let detailId = null;
let detailTarget = null;
let detailChart = null;
const monRows = {};                    // id -> latest summary row

// --- Paging / filtering state -------------------------------------------
// The server owns filtering, sorting and paging so they apply across every
// target, not just the ones currently rendered. The client only remembers
// which slice it asked for.
let monPage = 1;
let monPageSize = 50;
let monPages = 1;
let monTotal = 0;
let monQuery = '';
let monStatusFilter = 'all';
let monSort = 'id';
let monOrder = 'asc';
let monSearchTimer = null;
let monShowStrips = false;
// Selected target ids. Kept across polls and pages so a selection built up by
// paging (or by "select all matching") survives the next refresh.
const monSelected = new Set();

// Drawing a canvas strip per target is the most expensive thing on the page,
// so it stays opt-in above this page size.
const STRIPS_AUTO_MAX = 50;

function fmt(v, unit) {
    if (v == null || isNaN(v)) return '—';
    return (Math.round(v * 100) / 100) + (unit || '');
}
function latClass(v) { if (v == null) return 'bad'; if (v < LAT_GOOD) return 'good'; if (v < LAT_WARN) return 'warn'; return 'bad'; }
function lossClass(p) { if (p == null) return ''; if (p <= 0) return 'good'; if (p < 2) return 'warn'; return 'bad'; }
function mosClass(m) { if (m == null) return 'bad'; if (m >= 4) return 'good'; if (m >= 3) return 'warn'; return 'bad'; }
function statusOf(row) {
    // The server classifies every target over the same window using identical
    // rules, so trust it when present — that keeps the dots consistent with
    // the header totals and with status sorting/filtering, which are computed
    // for targets that aren't on this page at all.
    if (row.status) return row.status === 'paused' || row.status === 'nodata' ? 'gray' : row.status;
    if (row.enabled === false) return 'gray';
    if (!row.count) return 'gray';
    if (row.loss_pct >= 50 || row.cur == null) return 'bad';
    if (row.loss_pct > 0 || (row.avg != null && row.avg >= LAT_WARN)) return 'warn';
    return 'good';
}

// Header roll-up: "4 targets · 3 ok · 1 warn". Comes from the server's totals,
// which cover every target — not just the page being displayed.
function renderHeaderStats(totals) {
    const elStats = document.getElementById('header-stats');
    if (!elStats) return;
    if (!totals || !totals.total) { elStats.textContent = ''; return; }
    const parts = [totals.total.toLocaleString() + ' target' + (totals.total === 1 ? '' : 's')];
    if (totals.good) parts.push(totals.good + ' ok');
    if (totals.warn) parts.push(totals.warn + ' warn');
    if (totals.bad) parts.push(totals.bad + ' down');
    if (totals.nodata) parts.push(totals.nodata + ' no data');
    if (totals.paused) parts.push(totals.paused + ' paused');
    elStats.textContent = parts.join(' · ');
}

// --- Target CRUD ---
async function addTarget() {
    const name = document.getElementById('mon-name').value.trim();
    const address = document.getElementById('mon-address').value.trim();
    const protocol = document.getElementById('mon-protocol').value;
    if (!address) { document.getElementById('mon-address').focus(); return; }
    try {
        const r = await fetch(API + '/monitor/targets', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name: name || null, address, protocol }),
        });
        const d = await r.json();
        if (d.success) {
            document.getElementById('mon-name').value = '';
            document.getElementById('mon-address').value = '';
            loadSummary();
        } else {
            alert('Could not add target: ' + (d.detail || 'Unknown error'));
        }
    } catch (e) {
        alert('Error adding target: ' + e.message);
    }
}

async function deleteTarget(id, name, ev) {
    if (ev) ev.stopPropagation();
    if (!confirm('Remove target "' + name + '" and its history?')) return;
    try {
        await fetch(API + '/monitor/targets/' + id, { method: 'DELETE' });
        if (detailId === id) closeDetail();
        loadSummary();
    } catch (e) {
        alert('Delete failed: ' + e.message);
    }
}

async function toggleTarget(id, enabled, ev) {
    if (ev) ev.stopPropagation();
    try {
        await fetch(API + '/monitor/targets/' + id, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ enabled }),
        });
        loadSummary();
    } catch (e) {
        alert('Update failed: ' + e.message);
    }
}

async function renameTarget(id, currentName, ev) {
    if (ev) ev.stopPropagation();
    const name = prompt('Rename target', currentName);
    if (name == null || !name.trim() || name.trim() === currentName) return;
    try {
        await fetch(API + '/monitor/targets/' + id, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name: name.trim() }),
        });
        loadSummary();
    } catch (e) {
        alert('Rename failed: ' + e.message);
    }
}

// --- Bulk add ---
function toggleBulkAdd(force) {
    const panel = document.getElementById('mon-bulk-panel');
    const open = force === undefined ? panel.style.display === 'none' : force;
    panel.style.display = open ? 'block' : 'none';
    if (open) document.getElementById('mon-bulk-text').focus();
    else document.getElementById('mon-bulk-result').textContent = '';
}

async function submitBulkAdd() {
    const textEl = document.getElementById('mon-bulk-text');
    const resultEl = document.getElementById('mon-bulk-result');
    const btn = document.getElementById('mon-bulk-submit');
    const text = textEl.value;
    if (!text.trim()) { textEl.focus(); return; }

    btn.disabled = true;
    resultEl.textContent = 'Adding…';
    try {
        const r = await fetch(API + '/monitor/targets/bulk', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                text,
                protocol: document.getElementById('mon-bulk-protocol').value,
                skip_duplicates: document.getElementById('mon-bulk-skipdupes').checked,
            }),
        });
        const d = await r.json();
        if (!r.ok) { resultEl.textContent = 'Failed: ' + (d.detail || r.status); return; }

        const bits = ['Added ' + d.added];
        if (d.skipped_duplicates) bits.push(d.skipped_duplicates + ' duplicate(s) skipped');
        if (d.invalid) bits.push(d.invalid + ' invalid');
        if (d.truncated) bits.push('stopped at the ' + d.max_targets + '-target limit');
        resultEl.textContent = bits.join(' · ');

        if (d.errors && d.errors.length) {
            console.warn('Bulk add rejected entries:', d.errors);
            resultEl.textContent += ' (see console for details)';
        }
        if (d.added) textEl.value = '';
        monPage = 1;
        loadSummary();
    } catch (e) {
        resultEl.textContent = 'Error: ' + e.message;
    } finally {
        btn.disabled = false;
    }
}

// --- Selection + bulk actions -------------------------------------------
function clearSelection() {
    monSelected.clear();
    renderBulkBar();
    document.querySelectorAll('#mon-summary-body input.row-check').forEach(c => { c.checked = false; });
    const all = document.getElementById('mon-check-all');
    if (all) { all.checked = false; all.indeterminate = false; }
}

function toggleSelectPage(checked) {
    document.querySelectorAll('#mon-summary-body input.row-check').forEach(c => {
        c.checked = checked;
        const id = Number(c.dataset.id);
        if (checked) monSelected.add(id); else monSelected.delete(id);
    });
    renderBulkBar();
}

function renderBulkBar() {
    const bar = document.getElementById('mon-bulk-bar');
    const count = document.getElementById('mon-bulk-count');
    const allBtn = document.getElementById('mon-select-all-matching');
    if (!bar) return;
    if (!monSelected.size) { bar.style.display = 'none'; return; }
    bar.style.display = 'flex';
    count.textContent = monSelected.size.toLocaleString() + ' selected';
    // Offer widening the selection to everything the current filter matches,
    // which is the only practical way to act on thousands of rows at once.
    if (monSelected.size < monTotal) {
        allBtn.style.display = '';
        allBtn.textContent = 'Select all ' + monTotal.toLocaleString() + ' matching';
    } else {
        allBtn.style.display = 'none';
    }
}

async function selectAllMatching() {
    try {
        const params = new URLSearchParams({ window: monWindow });
        if (monQuery) params.set('q', monQuery);
        if (monStatusFilter !== 'all') params.set('status', monStatusFilter);
        const r = await fetch(API + '/monitor/targets/ids?' + params);
        const d = await r.json();
        (d.ids || []).forEach(id => monSelected.add(id));
        document.querySelectorAll('#mon-summary-body input.row-check').forEach(c => { c.checked = true; });
        const all = document.getElementById('mon-check-all');
        if (all) { all.checked = true; all.indeterminate = false; }
        renderBulkBar();
    } catch (e) {
        alert('Could not expand selection: ' + e.message);
    }
}

async function bulkAction(action) {
    const ids = Array.from(monSelected);
    if (!ids.length) return;
    const verb = { enable: 'Resume', disable: 'Pause', delete: 'Remove' }[action];
    const noun = ids.length.toLocaleString() + ' target' + (ids.length === 1 ? '' : 's');
    if (action === 'delete' && !confirm('Remove ' + noun + ' and all their history?')) return;
    if (action !== 'delete' && !confirm(verb + ' ' + noun + '?')) return;

    try {
        const r = await fetch(API + '/monitor/targets/bulk-action', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ action, ids }),
        });
        const d = await r.json();
        if (!r.ok) { alert('Bulk ' + action + ' failed: ' + (d.detail || r.status)); return; }
        if (action === 'delete' && detailId != null && monSelected.has(detailId)) closeDetail();
        clearSelection();
        loadSummary();
    } catch (e) {
        alert('Bulk ' + action + ' failed: ' + e.message);
    }
}

// --- Summary view ---
function summaryParams() {
    const p = new URLSearchParams({
        window: monWindow,
        page: String(monPage),
        page_size: String(monPageSize),
        sort: monSort,
        order: monOrder,
    });
    if (monQuery) p.set('q', monQuery);
    if (monStatusFilter !== 'all') p.set('status', monStatusFilter);
    return p;
}

async function loadSummary() {
    try {
        const r = await fetch(API + '/monitor/summary?' + summaryParams());
        const d = await r.json();
        const pg = d.pagination || {};
        monPage = pg.page || 1;
        monPages = pg.pages || 1;
        monTotal = pg.total || 0;
        renderHeaderStats(d.totals);
        renderSummary(d.targets || []);
        renderPager(pg);
        document.getElementById('mon-updated').textContent = 'Updated ' + new Date().toLocaleTimeString();
    } catch (e) {
        console.error('summary error', e);
    }
}

function renderSummary(rows) {
    const body = document.getElementById('mon-summary-body');
    if (!rows.length) {
        const msg = (monQuery || monStatusFilter !== 'all')
            ? 'No targets match this filter.'
            : 'No targets yet — add one above to start monitoring.';
        body.innerHTML = '<tr><td colspan="15" class="empty">' + msg + '</td></tr>';
        renderStrips(rows);
        renderBulkBar();
        return;
    }
    body.innerHTML = '';
    rows.forEach(row => {
        monRows[row.id] = row;
        const paused = row.enabled === false;
        const tr = el('tr', 'mon-row' + (paused ? ' mon-row-paused' : ''));
        // Row actions are wired by delegation (see wireSummaryTable) rather
        // than inline onclick handlers: one listener instead of four per row
        // matters at 200 rows a page, and it keeps target names out of an
        // HTML-attribute JS context where quoting them is fragile.
        tr.dataset.id = row.id;
        tr.dataset.name = row.name;
        tr.dataset.paused = paused ? '1' : '';
        tr.innerHTML = `
            <td class="c-check"><input type="checkbox" class="row-check" data-id="${row.id}"${monSelected.has(row.id) ? ' checked' : ''}></td>
            <td class="c-status"><span class="sdot ${statusOf(row)}"></span></td>
            <td class="c-name">${esc(row.name)}${paused ? ' <span class="paused-tag">paused</span>' : ''}</td>
            <td class="c-ip"><code>${esc(row.host)}</code></td>
            <td class="c-num ${latClass(row.cur)}">${fmt(row.cur)}</td>
            <td class="c-num ${latClass(row.avg)}">${fmt(row.avg)}</td>
            <td class="c-num">${fmt(row.min)}</td>
            <td class="c-num">${fmt(row.max)}</td>
            <td class="c-num">${fmt(row.jitter)}</td>
            <td class="c-num ${lossClass(row.loss_pct)}">${fmt(row.loss_pct)}</td>
            <td class="c-num ${mosClass(row.mos)}">${row.mos == null ? '—' : row.mos.toFixed(2)}</td>
            <td class="c-num muted">${row.count || 0}</td>
            <td class="c-num ${row.err ? 'bad' : 'muted'}">${row.err || 0}</td>
            <td class="c-spark"><canvas class="spark" width="180" height="34"></canvas></td>
            <td class="c-act">
                <button class="icon-btn" data-act="toggle" title="${paused ? 'Resume monitoring' : 'Pause monitoring'}">${paused ? '▶' : '⏸'}</button>
                <button class="icon-btn" data-act="rename" title="Rename">✎</button>
                <button class="icon-btn" data-act="delete" title="Remove">✕</button>
            </td>`;
        body.appendChild(tr);
        drawSparkline(tr.querySelector('canvas.spark'), row.series || []);
    });
    syncCheckAll();
    renderBulkBar();
    renderStrips(rows);
}

function syncCheckAll() {
    const all = document.getElementById('mon-check-all');
    if (!all) return;
    const boxes = Array.from(document.querySelectorAll('#mon-summary-body input.row-check'));
    const checked = boxes.filter(b => b.checked).length;
    all.checked = boxes.length > 0 && checked === boxes.length;
    all.indeterminate = checked > 0 && checked < boxes.length;
}

function renderPager(pg) {
    const info = document.getElementById('mon-pager-info');
    const pos = document.getElementById('mon-pager-pos');
    if (!info) return;
    info.textContent = monTotal
        ? `Showing ${pg.start.toLocaleString()}–${pg.end.toLocaleString()} of ${monTotal.toLocaleString()}`
        : 'No targets';
    pos.textContent = `Page ${monPage.toLocaleString()} / ${monPages.toLocaleString()}`;
    document.getElementById('mon-first').disabled = monPage <= 1;
    document.getElementById('mon-prev').disabled = monPage <= 1;
    document.getElementById('mon-next').disabled = monPage >= monPages;
    document.getElementById('mon-last').disabled = monPage >= monPages;
    document.getElementById('mon-pager').style.display = monPages > 1 ? 'flex' : 'none';
}

function goPage(n) {
    const target = Math.min(Math.max(1, n), monPages);
    if (target === monPage) return;
    monPage = target;
    loadSummary();
}

function onSearchInput() {
    // Debounced: typing shouldn't fire a full-table query per keystroke.
    clearTimeout(monSearchTimer);
    monSearchTimer = setTimeout(() => {
        monQuery = document.getElementById('mon-search').value.trim();
        monPage = 1;
        loadSummary();
    }, 250);
}

function onFilterChange() {
    monStatusFilter = document.getElementById('mon-status-filter').value;
    monPage = 1;
    loadSummary();
}

function onPageSizeChange() {
    monPageSize = parseInt(document.getElementById('mon-page-size').value, 10) || 50;
    monPage = 1;
    // A canvas strip per row gets expensive fast; drop back to off rather than
    // silently making the page janky when someone jumps to 200 rows.
    if (monPageSize > STRIPS_AUTO_MAX && monShowStrips) {
        monShowStrips = false;
        document.getElementById('mon-strips-toggle').checked = false;
        document.getElementById('mon-strips').innerHTML = '';
    }
    applyStripsAvailability();
    loadSummary();
}

function onSortClick(key) {
    if (monSort === key) monOrder = monOrder === 'asc' ? 'desc' : 'asc';
    else { monSort = key; monOrder = key === 'status' ? 'asc' : 'desc'; }
    monPage = 1;
    renderSortIndicators();
    loadSummary();
}

function renderSortIndicators() {
    document.querySelectorAll('#mon-summary-table th.sortable').forEach(th => {
        th.classList.toggle('sorted', th.dataset.sort === monSort);
        th.dataset.dir = th.dataset.sort === monSort ? monOrder : '';
    });
}

function onStripsToggle() {
    monShowStrips = document.getElementById('mon-strips-toggle').checked;
    const wrap = document.getElementById('mon-strips');
    if (!monShowStrips) { wrap.innerHTML = ''; wrap.dataset.key = ''; }
    applyStripsAvailability();
    if (monShowStrips && detailId == null) loadSummary();
}

function applyStripsAvailability() {
    const note = document.getElementById('mon-strips-note');
    if (!note) return;
    note.textContent = monShowStrips
        ? 'Drawn for the targets on this page only.'
        : (monPageSize > STRIPS_AUTO_MAX
            ? 'Off — a canvas per row is slow at ' + monPageSize + ' rows a page. Use 50/page or fewer.'
            : 'One stacked timeline per target on this page.');
}

// Stacked per-target timeline strips (current page only).
function renderStrips(rows) {
    const wrap = document.getElementById('mon-strips');
    if (!wrap) return;
    if (!monShowStrips) { wrap.innerHTML = ''; wrap.dataset.key = ''; return; }
    // (Re)build the strip cards only when the set of targets changes; otherwise
    // just redraw the canvases in place so it stays smooth.
    const key = rows.map(r => r.id).join(',');
    if (wrap.dataset.key !== key) {
        wrap.dataset.key = key;
        wrap.innerHTML = '';
        rows.forEach(row => {
            const card = el('div', 'strip-card');
            card.dataset.id = row.id;
            card.onclick = () => openDetail(row.id);
            card.innerHTML = `
                <div class="strip-head">
                    <span class="strip-name">${esc(row.name)}</span>
                    <span class="strip-host">${esc(row.host)}</span>
                    <span class="strip-win">${monWindow}</span>
                </div>
                <canvas class="strip-canvas" height="120"></canvas>`;
            wrap.appendChild(card);
        });
    }
    rows.forEach(row => {
        const card = wrap.querySelector('.strip-card[data-id="' + row.id + '"]');
        if (!card) return;
        card.querySelector('.strip-win').textContent = monWindow;
        drawStrip(card.querySelector('canvas.strip-canvas'), row.series || []);
    });
}

function formatSeriesTime(iso) {
    const dt = new Date(iso);
    const secs = monWindow.endsWith('m') || monWindow === '1h';
    return dt.toLocaleTimeString([], secs ? { hour: '2-digit', minute: '2-digit' } : { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}

function drawStrip(canvas, series) {
    const ctx = canvas.getContext('2d');
    // Match backing store to displayed width for crisp full-width rendering.
    const cssW = canvas.clientWidth || canvas.parentElement.clientWidth || 800;
    if (canvas.width !== cssW) canvas.width = cssW;
    const W = canvas.width, H = canvas.height;
    ctx.clearRect(0, 0, W, H);

    const AXIS_H = 14;   // bottom strip reserved for x-axis time labels
    const plotH = H - AXIS_H;

    const rtts = series.map(p => p.rtt).filter(v => v != null);
    const max = rtts.length ? Math.max(Math.max(...rtts) * 1.1, LAT_WARN * 1.2) : LAT_WARN * 1.2;
    const yFor = v => plotH - 4 - (v / max) * (plotH - 8);

    // latency quality zones (subtle)
    const zones = [[0, LAT_GOOD, 'rgba(34,197,94,0.10)'], [LAT_GOOD, LAT_WARN, 'rgba(245,158,11,0.10)'], [LAT_WARN, max, 'rgba(239,68,68,0.10)']];
    zones.forEach(([lo, hi, c]) => {
        if (hi <= lo) return;
        const yt = yFor(Math.min(hi, max)), yb = yFor(lo);
        ctx.fillStyle = c; ctx.fillRect(0, yt, W, yb - yt);
    });

    if (!series.length) return;
    const n = series.length, bw = W / n;

    // red packet-loss bands
    series.forEach((p, i) => {
        if (p.loss > 0) {
            ctx.fillStyle = 'rgba(239,68,68,' + (0.22 + 0.6 * Math.min(1, p.loss)) + ')';
            ctx.fillRect(i * bw, 0, Math.max(1, bw + 0.5), plotH);
        }
    });

    // latency line
    ctx.beginPath();
    let started = false;
    series.forEach((p, i) => {
        if (p.rtt == null) { started = false; return; }
        const x = i * bw + bw / 2, y = yFor(p.rtt);
        if (!started) { ctx.moveTo(x, y); started = true; } else ctx.lineTo(x, y);
    });
    ctx.strokeStyle = '#e2e8f0';
    ctx.lineWidth = 1.2;
    ctx.stroke();

    // y-axis labels: top = max latency, bottom = 0
    ctx.fillStyle = 'rgba(148,163,184,0.9)';
    ctx.font = '10px -apple-system, sans-serif';
    ctx.textAlign = 'left';
    ctx.textBaseline = 'top';
    ctx.fillText(Math.round(max) + ' ms', 4, 3);
    ctx.textBaseline = 'alphabetic';
    ctx.fillText('0 ms', 4, plotH - 3);

    // x-axis labels: a few evenly-spaced timestamps below the plot
    const tickCount = Math.min(series.length, W < 500 ? 3 : 5);
    if (tickCount >= 2) {
        ctx.textBaseline = 'top';
        for (let i = 0; i < tickCount; i++) {
            const idx = Math.round(i * (series.length - 1) / (tickCount - 1));
            const p = series[idx];
            if (!p || !p.t) continue;
            const x = idx * bw + bw / 2;
            ctx.textAlign = i === 0 ? 'left' : (i === tickCount - 1 ? 'right' : 'center');
            ctx.fillText(formatSeriesTime(p.t), Math.min(Math.max(x, 2), W - 2), plotH + 2);
        }
    }
}

function drawSparkline(canvas, series) {
    const ctx = canvas.getContext('2d');
    const W = canvas.width, H = canvas.height;
    ctx.clearRect(0, 0, W, H);
    if (!series.length) return;
    const rtts = series.map(p => p.rtt).filter(v => v != null);
    const max = rtts.length ? Math.max(...rtts) : 1;
    const n = series.length;
    const bw = W / n;

    // Red packet-loss bands
    series.forEach((p, i) => {
        if (p.loss > 0) {
            ctx.fillStyle = 'rgba(239,68,68,' + (0.25 + 0.55 * Math.min(1, p.loss)) + ')';
            ctx.fillRect(i * bw, 0, Math.max(1, bw), H);
        }
    });

    // Latency line
    ctx.beginPath();
    let started = false;
    series.forEach((p, i) => {
        if (p.rtt == null) { started = false; return; }
        const x = i * bw + bw / 2;
        const y = H - 3 - (p.rtt / (max || 1)) * (H - 6);
        if (!started) { ctx.moveTo(x, y); started = true; }
        else ctx.lineTo(x, y);
    });
    const avg = rtts.length ? rtts.reduce((a, b) => a + b, 0) / rtts.length : null;
    ctx.strokeStyle = avg == null ? '#64748b' : (avg < LAT_GOOD ? '#22c55e' : avg < LAT_WARN ? '#f59e0b' : '#ef4444');
    ctx.lineWidth = 1.5;
    ctx.stroke();
}

// --- Detail view ---
function openDetail(id) {
    detailId = id;
    detailTarget = monRows[id] || null;
    document.getElementById('monitor-summary').style.display = 'none';
    document.getElementById('monitor-detail').style.display = 'block';
    document.getElementById('detail-name').textContent = detailTarget ? detailTarget.name : 'Target';
    document.getElementById('detail-host').textContent = detailTarget ? detailTarget.host : '';
    document.getElementById('detail-hops-body').innerHTML = '<tr><td colspan="11" class="empty">Loading…</td></tr>';
    scheduleMonitor();   // detail view polls faster
    loadDetail();
}

function exportCsv() {
    if (detailId == null) return;
    // Content-Disposition on the endpoint makes the browser download rather than navigate.
    window.location = API + '/monitor/targets/' + detailId + '/export?window=' + monWindow;
}

function closeDetail() {
    detailId = null;
    detailTarget = null;
    if (detailChart) { detailChart.destroy(); detailChart = null; }
    detailChartKey = null;
    document.getElementById('monitor-detail').style.display = 'none';
    document.getElementById('monitor-summary').style.display = 'block';
    scheduleMonitor();
    loadSummary();
}

async function loadDetail() {
    if (detailId == null) return;
    const id = detailId;
    try {
        const [hopsR, seriesR] = await Promise.all([
            fetch(API + '/monitor/targets/' + id + '/hops'),
            fetch(API + '/monitor/targets/' + id + '/series?window=' + monWindow),
        ]);
        const hopsD = await hopsR.json();
        const seriesD = await seriesR.json();
        if (detailId !== id) return;   // user navigated away
        renderHops(hopsD.hops || [], hopsD.permission_denied);
        document.getElementById('detail-mtr-ts').textContent =
            hopsD.run_ts ? 'Hops: ' + new Date(hopsD.run_ts).toLocaleTimeString() : '';
        renderTimeline(seriesD);
    } catch (e) {
        console.error('detail error', e);
    }
}

function renderHops(hops, permissionDenied) {
    const body = document.getElementById('detail-hops-body');
    if (!hops.length) {
        body.innerHTML = permissionDenied
            ? '<tr><td colspan="11" class="empty error">Hop data needs elevated privileges on this OS — see README "Permissions".</td></tr>'
            : '<tr><td colspan="11" class="empty">No hop data yet — runs every ~45s.</td></tr>';
        return;
    }
    const scaleMax = Math.max(1, ...hops.map(h => h.worst_ms || 0));

    // Loss at a hop only matters if it carries on to the hops after it. Many
    // routers rate-limit the "time exceeded" replies traceroute relies on
    // while forwarding traffic perfectly, so a hop can show 60% while every
    // later hop shows 0%. Colour by the loss that persists downstream; the
    // PL% cell still prints what was measured. Silent (???) hops don't count
    // as downstream evidence either way.
    const carried = new Array(hops.length);
    let downstream = Infinity;
    for (let i = hops.length - 1; i >= 0; i--) {
        const own = hops[i].loss_pct || 0;
        carried[i] = Math.min(own, downstream);
        if (hops[i].host !== '???') downstream = Math.min(downstream, own);
    }

    body.innerHTML = '';
    hops.forEach((h, i) => {
        const own = h.loss_pct || 0;
        const real = carried[i];
        const st = h.host === '???' ? 'gray' : (real >= 50 ? 'bad' : real > 0 ? 'warn' : 'good');
        const lossCls = real < own ? (real > 0 ? lossClass(real) : 'muted') : lossClass(h.loss_pct);
        const lossTip = real < own
            ? ` title="${real > 0
                ? `Only ${fmt(real)}% of this continues to later hops; the rest is this router not answering traceroute.`
                : `This router is not answering ${own >= 100 ? '' : 'every '}traceroute probe${own >= 100 ? 's' : ''}; later hops show no loss, so traffic is not being dropped here.`}"`
            : '';
        const tr = el('tr');
        // No replies, no latency: draw an empty track rather than a stub bar.
        let bar = '';
        if (h.avg_ms != null) {
            const best = h.best_ms || 0, worst = h.worst_ms || 0, avg = h.avg_ms;
            const left = (best / scaleMax) * 100;
            const width = Math.max(2, ((worst - best) / scaleMax) * 100);
            const avgPos = (avg / scaleMax) * 100;
            bar = `<div class="hopbar-range ${latClass(h.avg_ms)}" style="left:${left}%;width:${width}%"></div>
                    <div class="hopbar-avg" style="left:${avgPos}%"></div>`;
        }
        tr.innerHTML = `
            <td class="c-status"><span class="sdot ${st}"></span></td>
            <td class="c-num">${h.hop_no}</td>
            <td class="c-ip"><code>${esc(h.host)}</code></td>
            <td class="c-name">${esc(h.name)}</td>
            <td class="c-num ${lossCls}"${lossTip}>${fmt(h.loss_pct)}</td>
            <td class="c-num muted">${h.sent || 0}</td>
            <td class="c-num">${fmt(h.last_ms)}</td>
            <td class="c-num ${latClass(h.avg_ms)}">${fmt(h.avg_ms)}</td>
            <td class="c-num">${fmt(h.best_ms)}</td>
            <td class="c-num">${fmt(h.worst_ms)}</td>
            <td class="c-graph">
                <div class="hopbar">
                    ${bar}
                </div>
            </td>`;
        body.appendChild(tr);
    });
}

// Chart.js inline plugins: latency quality zones + red packet-loss bands.
const zonesPlugin = {
    id: 'zones',
    beforeDatasetsDraw(chart) {
        const { ctx, chartArea: area, scales: { y } } = chart;
        if (!area || !y) return;
        const bands = [
            [0, LAT_GOOD, 'rgba(34,197,94,0.08)'],
            [LAT_GOOD, LAT_WARN, 'rgba(245,158,11,0.08)'],
            [LAT_WARN, y.max, 'rgba(239,68,68,0.09)'],
        ];
        ctx.save();
        bands.forEach(([lo, hi, color]) => {
            if (hi <= lo) return;
            const yTop = y.getPixelForValue(Math.min(hi, y.max));
            const yBot = y.getPixelForValue(Math.max(lo, y.min));
            ctx.fillStyle = color;
            ctx.fillRect(area.left, yTop, area.right - area.left, yBot - yTop);
        });
        ctx.restore();
    },
};
const lossBandsPlugin = {
    id: 'lossBands',
    beforeDatasetsDraw(chart) {
        const { ctx, chartArea: area, scales: { x } } = chart;
        const loss = chart.$lossSeries || [];
        if (!area || !x || !loss.length) return;
        const bw = (area.right - area.left) / loss.length;
        ctx.save();
        loss.forEach((v, i) => {
            if (v > 0) {
                ctx.fillStyle = 'rgba(239,68,68,' + (0.2 + 0.55 * Math.min(1, v)) + ')';
                ctx.fillRect(area.left + i * bw, area.top, Math.max(1, bw), area.bottom - area.top);
            }
        });
        ctx.restore();
    },
};

let detailChartKey = null;   // identifies target+window the chart is built for

function renderTimeline(data) {
    const series = data.series || [];
    const canvas = document.getElementById('detail-chart');
    if (!canvas) return;
    const labels = series.map(p => formatSeriesTime(p.t));
    const rtt = series.map(p => p.rtt);
    const lossArr = series.map(p => p.loss || 0);
    const key = detailId + '|' + monWindow;

    // Fast path: same target+window -> update the existing chart's data in place
    // (no destroy/recreate), which keeps the timeline smooth on every poll.
    if (detailChart && detailChartKey === key) {
        detailChart.data.labels = labels;
        detailChart.data.datasets[0].data = rtt;
        detailChart.$lossSeries = lossArr;
        detailChart.update('none');
        return;
    }

    if (detailChart) { detailChart.destroy(); detailChart = null; }
    detailChartKey = key;
    detailChart = new Chart(canvas.getContext('2d'), {
        type: 'line',
        data: {
            labels,
            datasets: [{
                label: 'Latency (ms)',
                data: rtt,
                borderColor: '#e2e8f0',
                borderWidth: 1.3,
                pointRadius: 0,
                spanGaps: false,
                tension: 0.2,
            }],
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            animation: false,
            interaction: { intersect: false, mode: 'index' },
            scales: {
                x: { ticks: { color: '#94a3b8', maxTicksLimit: 12, maxRotation: 0 }, grid: { color: 'rgba(148,163,184,0.08)' } },
                y: { beginAtZero: true, ticks: { color: '#94a3b8' }, grid: { color: 'rgba(148,163,184,0.08)' }, title: { display: true, text: 'Latency (ms)', color: '#94a3b8' } },
            },
            plugins: {
                legend: { display: false },
                tooltip: {
                    backgroundColor: '#0f172a', titleColor: '#e2e8f0', bodyColor: '#cbd5e1', borderColor: '#334155', borderWidth: 1,
                    callbacks: {
                        afterBody: (items) => {
                            const i = items[0].dataIndex;
                            const l = lossArr[i];
                            return l > 0 ? 'Packet loss: ' + Math.round(l * 100) + '%' : 'No loss';
                        },
                    },
                },
            },
        },
        plugins: [zonesPlugin, lossBandsPlugin],
    });
    detailChart.$lossSeries = lossArr;
    detailChart.update('none');
}

// --- Monitor controls / polling ---
// Short windows refresh live; long windows barely change per tick, so poll
// them less often to keep SQLite reads light.
const SHORT_WINDOWS = new Set(['5m', '15m', '30m', '1h']);
function pollInterval() {
    if (detailId != null) return 2000;               // detail view: live-feel refresh
    return SHORT_WINDOWS.has(monWindow) ? 5000 : 20000;
}

function onWindowChange() {
    monWindow = document.getElementById('mon-window').value;
    scheduleMonitor();
    if (detailId != null) loadDetail(); else loadSummary();
}
function togglePause() {
    monPaused = !monPaused;
    document.getElementById('mon-pause').textContent = monPaused ? '▶ Resume' : '⏸ Pause';
}
function monitorTick() {
    if (monPaused) return;
    if (detailId != null) loadDetail(); else loadSummary();
}
function scheduleMonitor() {
    if (monTimer) clearInterval(monTimer);
    monTimer = setInterval(monitorTick, pollInterval());
}

// One listener on the tbody handles row clicks, the action buttons and the
// selection checkboxes for every row, however many are rendered.
function wireSummaryTable() {
    const body = document.getElementById('mon-summary-body');
    if (!body) return;

    body.addEventListener('change', e => {
        const box = e.target.closest('input.row-check');
        if (!box) return;
        const id = Number(box.dataset.id);
        if (box.checked) monSelected.add(id); else monSelected.delete(id);
        syncCheckAll();
        renderBulkBar();
    });

    body.addEventListener('click', e => {
        const tr = e.target.closest('tr.mon-row');
        if (!tr) return;
        const id = Number(tr.dataset.id);
        const name = tr.dataset.name;

        if (e.target.closest('td.c-check')) return;   // checkbox handles itself

        const btn = e.target.closest('button.icon-btn');
        if (btn) {
            e.stopPropagation();
            if (btn.dataset.act === 'toggle') toggleTarget(id, !!tr.dataset.paused, e);
            else if (btn.dataset.act === 'rename') renameTarget(id, name, e);
            else if (btn.dataset.act === 'delete') deleteTarget(id, name, e);
            return;
        }
        openDetail(id);
    });

    document.querySelectorAll('#mon-summary-table th.sortable').forEach(th => {
        th.addEventListener('click', () => onSortClick(th.dataset.sort));
    });
}

function startMonitor() {
    wireSummaryTable();
    renderSortIndicators();
    applyStripsAvailability();
    loadSummary();
    scheduleMonitor();
    const addr = document.getElementById('mon-address');
    if (addr) addr.addEventListener('keydown', e => { if (e.key === 'Enter') addTarget(); });
}

// --- Init ---
startMonitor();
