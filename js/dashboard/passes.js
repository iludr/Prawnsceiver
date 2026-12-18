'use strict';
// passes.js — station status, upcoming passes, polar track view,
// SatNOGS info card, and TLE sync.

// ---------- SatNOGS DB info card for the active pass ----------
async function fetchSatnogsInfo(catnr, satName) {
    const el = document.getElementById('satnogs-info');
    const request = (fetchSatnogsInfo._request || 0) + 1;
    fetchSatnogsInfo._request = request;
    el.innerHTML = '<div class="sat-card muted">Loading satellite info…</div>';
    try {
        const res = await fetch('/satnogs.json?catnr=' + encodeURIComponent(catnr));
        const data = await res.json();
        if (request !== fetchSatnogsInfo._request) return;
        if (!data.info) { el.replaceChildren(); satTxFreqs = []; return; }
        const s = data.info;
        // Downlink frequencies of this satellite, ascending — feeds
        // the card list below and the extra waterfall markers
        satTxFreqs = (s.transmitters || [])
            .filter(t => t.downlink_hz)
            .map(t => ({ mhz: t.downlink_hz / 1e6, desc: t.description || '', alive: !!t.alive }))
            .sort((a, b) => a.mhz - b.mhz);
        // Compact contact card: photo, name, key facts, and the
        // transmitter list in a short scrollable area
        let html = '<div class="sat-card">';
        html += '<div class="sat-card-head">';
        if (s.image) html += '<img src="' + escHtml(s.image)
            + '" alt="' + escHtml(satName) + '" title="View the full-size picture">';
        html += '<div><div class="sat-name">' + escHtml(satName) + '</div>';
        if (s.names) html += '<div class="sat-sub">' + escHtml(s.names) + '</div>';
        const subs = [];
        if (s.launched) subs.push('launched ' + escHtml(s.launched));
        if (s.countries) subs.push(escHtml(s.countries));
        if (s.status) subs.push(escHtml(s.status));
        html += '<div class="sat-sub">' + subs.join(' · ') + '</div></div></div>';
        if (s.transmitters && s.transmitters.length) {
            // lowest downlink first; entries without a frequency last
            const txs = [...s.transmitters].sort((a, b) =>
                (a.downlink_hz || Infinity) - (b.downlink_hz || Infinity)
                || String(a.description || '').localeCompare(String(b.description || '')));
            html += '<div class="sat-tx">';
            for (const t of txs) {
                const dot = t.alive ? 'green' : 'red';
                const dl = t.downlink_hz ? (t.downlink_hz / 1e6).toFixed(4) + ' MHz' : '';
                html += '<div class="sat-tx-row"><span class="indicator ' + dot + '"></span>'
                      + escHtml(t.description || '?')
                      + ' <span class="sat-tx-meta">' + escHtml(dl)
                      + (t.mode ? ' · ' + escHtml(t.mode) : '') + '</span></div>';
            }
            html += '</div>';
        }
        html += '</div>';
        el.innerHTML = html;
        // Satellite photo: click to view it full size
        const simg = el.querySelector('.sat-card-head img');
        if (simg) {
            simg.addEventListener('click', () => openLogoLightbox(s.image));
            simg.addEventListener('error', () => simg.remove());
        }
    } catch (e) {
        if (request === fetchSatnogsInfo._request) el.replaceChildren();
    }
}

// ---------- Station status ----------
// Station status onto the header/banner/passes UI — shared by
// the /status.json fallback poll and the WS 'status' topic push
function applyStatus(data) {
    try {
        if (data.sdr_khz) {
            SDR_KHZ = data.sdr_khz;
            const sp = document.getElementById('wf-spankhz');
            if (sp) sp.textContent = Math.round(SDR_KHZ / 2);
        }
        if (statusFails >= 2) document.getElementById('conn-banner').hidden = true;
        statusFails = 0;
        document.getElementById('rec-count').textContent = data.recording_count || 0;
        renderRecordPause(!!data.recordings_paused);
        const dsEl = document.getElementById('dongle-status');
        if (dsEl) {
            const dl = data.dongles || [];
            const up = dl.filter(d => d.connected).length;
            dsEl.textContent = dl.length
                ? (up + '/' + dl.length + ' connected — ' + dl.map(d =>
                    d.label + (d.primary ? ' ★' : '') + (d.ais ? ' (AIS)' : (d.orbcomm ? ' (Orbcomm)' : (d.aprs ? ' (APRS)' : '')))
                    + ': ' + (d.connected ? 'live' : 'offline')).join(' · '))
                : 'no dongles — add one below';
        }
        tleInfo = data.tle || null;
        renderTleBar();
        updateTleSyncBar(tleInfo);
        const ageEl = document.getElementById('tle-age');
        if (ageEl) ageEl.textContent = (data.tle_age_min !== null && data.tle_age_min !== undefined)
            ? 'TLEs ' + Math.round(data.tle_age_min) + ' min old' : 'no TLE data yet';

        // Update frequency display
        updateFreqLabels(data.frequency_mhz);
        lastSharedMHz = data.frequency_mhz;
        // per-mode park/tune frequencies for the dongle cards
        if (data.mode_freqs) {
            for (const m in data.mode_freqs) satModeFreqs[m] = data.mode_freqs[m];
        }
        // Waterfall recording-band highlight (the primary block is
        // built dynamically, so guard for it not existing yet)
        const hl = document.getElementById('wf-highlight');
        if (data.recording) {
            if (hl) {
                hl.hidden = false;
                document.getElementById('wf-highlight-label').textContent = `${data.satellite} — ${data.frequency_mhz} MHz`;
            }
        } else {
            if (hl) hl.hidden = true;
        }

        // Satellite marker target: the active pass's downlink, or
        // the next upcoming pass when idle
        if (data.pass_active && data.current_pass) {
            satTrackInfo = { name: data.current_pass.sat_name, freqMHz: data.current_pass.frequency_mhz, active: true };
        } else if (data.next_pass) {
            satTrackInfo = { name: data.next_pass.sat_name, freqMHz: data.next_pass.frequency_mhz, active: false };
        } else {
            satTrackInfo = null;
        }
        satRecHighlight = !!data.recording;

        // Live image renderer follows the active pass (can be
        // disabled below with LIVE_IMAGE_ENABLED — the code stays)
        const liMode = 'sstv';
        if (LIVE_IMAGE_ENABLED) {
            if (data.pass_active) {
                if (!liveImg.active || liveImg.mode !== liMode) liveImgStart(liMode);
            } else if (liveImg.active) {
                liveImgStop();
            }
        } else if (liveImg.active) {
            liveImgStop();
        }

        // Pass banner
        const banner = document.getElementById('pass-banner');
        if (data.manual_frequency_mhz) {
            banner.className = 'status-banner pass-soon';
            banner.textContent = `Manual tune: ${data.manual_frequency_mhz} MHz — satellite tracking paused (select Auto to resume)`;
        } else if (data.pass_active && data.current_pass) {
            banner.className = 'status-banner pass-active';
            banner.textContent = `Live pass: ${data.current_pass.sat_name} (${data.current_pass.frequency_mhz} MHz) — Max ${data.current_pass.max_alt}° — Sets at ${data.current_pass.set_local}` +
                (data.doppler_hz ? ` — Doppler ${(data.doppler_hz/1000 >= 0 ? '+' : '')}${(data.doppler_hz/1000).toFixed(2)} kHz` : '');
        } else if (data.next_pass) {
            const mins = data.next_pass.countdown_min;
            if (mins < 60) {
                banner.className = 'status-banner pass-soon';
                banner.textContent = `Next pass: ${data.next_pass.sat_name} in ${Math.max(0, Math.round(mins))} min — ${data.next_pass.rise_local} — Max ${data.next_pass.max_alt}°`;
            } else {
                banner.className = 'status-banner pass-idle';
                banner.textContent = `Next pass: ${data.next_pass.sat_name} at ${data.next_pass.rise_local} — Max ${data.next_pass.max_alt}° (${Math.round(mins/60*10)/10}h)`;
            }
        } else {
            banner.className = 'status-banner pass-idle';
            banner.textContent = 'No passes predicted in the next 24h';
        }
        if (data.recordings_paused) banner.textContent += ' — Recordings paused';

        // SatNOGS info card: fetch once per pass (per catalog number)
        const activeCatnr = (data.pass_active && data.current_pass) ? data.current_pass.catnr : null;
        if (activeCatnr && activeCatnr !== satnogsCatnr) {
            satnogsCatnr = activeCatnr;
            fetchSatnogsInfo(activeCatnr, data.current_pass.sat_name);
        } else if (!activeCatnr) {
            satnogsCatnr = null;
            satTxFreqs = [];
        }
    } catch(e) {
        console.error('Status apply failed:', e);
    }
}

async function fetchStatus() {
    try {
        applyStatus(await (await fetch('/status.json')).json());
    } catch(e) {
        if (++statusFails >= 2) document.getElementById('conn-banner').hidden = false;
        console.error('Status fetch failed:', e);
    }
}

// ---------- TLE sync progress ----------
// Progress bar beneath the TLE info box: visible while a sync is
// starting (button pressed, scheduler picks it up within ~10 s) or
// running (status.json tle.active/done/total/current). Hides itself
// once the sync is over or the starting window (60 s) has elapsed.
function updateTleSyncBar(tle) {
    const bar = document.getElementById('tle-sync-bar');
    if (!bar) return;
    const active = !!(tle && tle.active);
    if (active) tleSyncWasActive = true;
    const starting = !active && !tleSyncWasActive && tleSyncClickAt && (Date.now() - tleSyncClickAt) < 60000;
    if (active) {
        const label = document.getElementById('tle-sync-label');
        const count = document.getElementById('tle-sync-count');
        const fill = document.getElementById('tle-sync-fill');
        if (label) label.textContent = 'Updating ' + (tle.current || 'TLE data') + '…';
        if (count) count.textContent = tle.total ? tle.done + '/' + tle.total : '';
        if (fill) fill.style.width = (tle.total ? Math.round((tle.done / tle.total) * 100) : 0) + '%';
        bar.hidden = false;
    } else if (starting) {
        const label = document.getElementById('tle-sync-label');
        const count = document.getElementById('tle-sync-count');
        const fill = document.getElementById('tle-sync-fill');
        if (label) label.textContent = 'Sync starting…';
        if (count) count.textContent = '';
        if (fill) fill.style.width = '0%';
        bar.hidden = false;
    } else {
        bar.hidden = true;
        tleSyncClickAt = 0;
        tleSyncWasActive = false;
    }
}

function renderTleBar() {
    const list = document.getElementById('passes-list');
    if (!list || !tleInfo || !tleInfo.active) return;
    const pct = tleInfo.total ? Math.round((tleInfo.done / tleInfo.total) * 100) : 0;
    list.innerHTML = `<div class="empty-state">Updating TLE data — ${escHtml(tleInfo.current || '')} (${escHtml(tleInfo.done)}/${escHtml(tleInfo.total)})<div class="signal-bar tle-list-progress"><div class="signal-fill" style="width:${pct}%"></div></div></div>`;
}


// ---------- Upcoming passes ----------
// poll and the WS 'passes' topic push
function applyPasses(passes) {
    try {
        const list = document.getElementById('passes-list');
        if (!Array.isArray(passes) || passes.length === 0) {
            list.innerHTML = '<div class="empty-state">No passes found in the next 24 hours.</div>';
            return;
        }
        const now = Date.now() / 1000;
        const nextIndex = passes.findIndex(x => x.rise_timestamp > now);
        let html = '';
        passes.forEach((p, i) => {
            const isActive = p.rise_timestamp <= now && p.set_timestamp >= now;
            const isNext = !isActive && nextIndex === i;
            const quality = ['high', 'medium', 'low'].includes(p.quality) ? p.quality : 'unknown';
            const cls = isActive ? 'active' : (isNext ? 'next ' : '') + quality;
            const countdown = isActive ? 'NOW' : (p.rise_timestamp - now > 0
                ? `${Math.floor((p.rise_timestamp - now) / 60)}min` : '');
            const txDead = p.tx && p.tx.alive === false;
            const homeDark = p.tx_home && Number(p.tx_home.dark_streak) >= 3;
            const mode = String(p.mode || '');
            const modeClass = mode.toLowerCase().replace(/[^a-z0-9_-]/g, '');
            const modeCls = 'pass-mode m-' + modeClass + (txDead ? ' tx-dead' : '');
            let planTip = String(p.plan || '');
            if (p.tx) planTip += `\nSatNOGS: ${p.tx.description || '?'} [${p.tx.mode || '?'}] ${p.tx.alive === false ? 'inactive' : 'active'} · ${p.tx.downlink_mhz} MHz`;
            if (p.tx_home) planTip += `\nCrabArk ledger: ${p.tx_home.dark_streak} dark pass(es) of ${p.tx_home.passes} tracked, last image ${p.tx_home.last_heard_ts ? Math.round((now - p.tx_home.last_heard_ts) / 3600) + ' h ago' : 'never'}`;
            if (p.freq_note) planTip += `\n${p.freq_note}`;
            const modeChip = (mode ? `<span class="${modeCls}">${escHtml(mode)}</span>` : '')
                + (homeDark ? `<span class="pass-mode tx-dead" title="Our decode history: no image in ${escHtml(p.tx_home.dark_streak)} passes">🦀${escHtml(p.tx_home.dark_streak)}×</span>` : '')
                + (p.freq_note ? `<span class="pass-mode m-sstv" title="${escHtml(p.freq_note)}">🔄</span>` : '');
            html += `<div class="pass-row ${cls}" title="${escHtml(planTip)}">
                <div class="pass-sat"><span class="quality-dot ${quality}" title="${quality} elevation quality"></span><span class="pass-sat-name">${escHtml(p.sat_name || 'Unknown satellite')}</span>${modeChip}</div>
                <div class="pass-time">${escHtml(p.rise_local)} → ${escHtml(p.set_local)}</div>
                <div class="pass-alt">${escHtml(p.max_alt)}°</div>
                <div class="pass-freq">${escHtml(p.frequency_mhz)} MHz</div>
                <div class="pass-countdown">${countdown}</div>
            </div>`;
        });
        list.innerHTML = html;
    } catch(e) { console.error('Error applying passes:', e); }
}

async function fetchPasses() {
    try {
        if (tleInfo && tleInfo.active) { renderTleBar(); return; }
        applyPasses(await (await fetch('/passes.json')).json());
    } catch(e) { console.error('Error fetching passes:', e); }
}

// ---------- Recordings count ----------
// Decoded-recording count — shared by the /recordings.json
// fallback poll and the WS 'recordings' topic push
function applyRecordings(recordings) {
    const crabEl = document.getElementById('crab-count');
    if (crabEl) crabEl.textContent = (Array.isArray(recordings) ? recordings : []).filter(r => r.decoded).length;
}

async function fetchCrabCount() {
    try {
        applyRecordings(await (await fetch('/recordings.json')).json());
    } catch(e) { console.error('Error fetching recordings:', e); }
}

// ---------- Polar track view ----------
// Polar pass view — shared by the /track.json fallback poll and
// the WS 'track' topic push
function applyTrack(data) {
    try {
        const section = document.getElementById('track-section');
        if (!data.active) {
            section.hidden = true;
            return;
        }
        section.hidden = false;
        document.getElementById('track-sat').textContent = `${data.sat_name} (az ${data.now ? data.now.az : '—'}° / el ${data.now ? data.now.alt : '—'}°)`;
        drawTrack(data);
    } catch(e) { console.error('Error applying track:', e); }
}

async function fetchTrack() {
    try {
        applyTrack(await (await fetch('/track.json')).json());
    } catch(e) { console.error('Error fetching track:', e); }
}

function drawTrack(data) {
    const canvas = document.getElementById('track-canvas');
    const ctx = canvas.getContext('2d');
    const w = canvas.width, h = canvas.height;
    const cx = w / 2, cy = h / 2;
    const R = Math.min(w, h) / 2 - 22;
    const rad = Math.PI / 180;

    ctx.fillStyle = '#000';
    ctx.fillRect(0, 0, w, h);

    // Elevation rings: 0, 30, 60 degrees
    ctx.strokeStyle = '#1c2a3d';
    ctx.lineWidth = 1;
    for (const alt of [0, 30, 60]) {
        ctx.beginPath();
        ctx.arc(cx, cy, (90 - alt) / 90 * R, 0, 2 * Math.PI);
        ctx.stroke();
    }
    // Cross-hair + azimuth labels
    ctx.strokeStyle = '#2b3c52';
    ctx.beginPath();
    ctx.moveTo(cx - R, cy); ctx.lineTo(cx + R, cy);
    ctx.moveTo(cx, cy - R); ctx.lineTo(cx, cy + R);
    ctx.stroke();
    ctx.fillStyle = '#8291a7';
    ctx.font = '11px Consolas, monospace';
    ctx.textAlign = 'center';
    ctx.fillText('N', cx, cy - R - 6);
    ctx.fillText('S', cx, cy + R + 14);
    ctx.textAlign = 'left';
    ctx.fillText('E', cx + R + 4, cy + 4);
    ctx.textAlign = 'right';
    ctx.fillText('W', cx - R - 4, cy + 4);
    ctx.textAlign = 'center';
    ctx.fillText('90°', cx, cy + 4);

    function project(pt) {
        const r = (90 - pt.alt) / 90 * R;
        const a = pt.az * rad;
        return [cx + r * Math.sin(a), cy - r * Math.cos(a)];
    }

    const nowTs = data.now ? data.now.t : Date.now() / 1000;
    const track = data.track || [];
    if (track.length > 1) {
        // Remaining pass (dashed, dim)
        ctx.strokeStyle = '#444';
        ctx.setLineDash([4, 3]);
        ctx.beginPath();
        let started = false;
        for (const pt of track) {
            if (pt.t < nowTs) continue;
            const [x, y] = project(pt);
            if (!started) { ctx.moveTo(x, y); started = true; }
            else ctx.lineTo(x, y);
        }
        ctx.stroke();
        ctx.setLineDash([]);
        // Flown portion (solid green)
        ctx.strokeStyle = '#5eead4';
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        started = false;
        for (const pt of track) {
            if (pt.t > nowTs) break;
            const [x, y] = project(pt);
            if (!started) { ctx.moveTo(x, y); started = true; }
            else ctx.lineTo(x, y);
        }
        ctx.stroke();
    }

    // Current position
    if (data.now) {
        const [x, y] = project(data.now);
        ctx.fillStyle = '#5eead4';
        ctx.beginPath();
        ctx.arc(x, y, 5, 0, 2 * Math.PI);
        ctx.fill();
        ctx.strokeStyle = 'rgba(94, 234, 212, 0.4)';
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.arc(x, y, 10, 0, 2 * Math.PI);
        ctx.stroke();
    }
}

// ---------- TLE sync trigger ----------
async function syncTle() {
    // Show the bar immediately on click; kept up on success (and on
    // "already running") until the scheduler reports progress or the
    // sync finishes — updateTleSyncBar drives it from status.json
    tleSyncClickAt = Date.now();
    updateTleSyncBar(null);
    try {
        const res = await fetch('/sync_tle');
        const data = await res.json();
        if (data.success) {
            toast('🔄 TLE sync started — pass predictions refresh when it finishes');
        } else {
            if (!(data.error || '').includes('already running')) {
                tleSyncClickAt = 0;
                updateTleSyncBar(null);
            }
            toast('Sync failed: ' + (data.error || 'unknown error'), true);
        }
    } catch (e) {
        tleSyncClickAt = 0;
        updateTleSyncBar(null);
        toast('Sync failed: receiver unreachable', true);
    }
}
