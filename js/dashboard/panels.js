'use strict';
// panels.js — collapsible side panels, system controls (tune/record/restore),
// AIS/Orbcomm/APRS/power dashboard sections, WS topic registry, and init.

// ---------- Uptime & logo lightbox ----------
function updateUptime() {
    const s = Math.floor((Date.now() - startTime) / 1000);
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
    document.getElementById('uptime').textContent = `${h}h ${m}m ${sec}s`;
}
function toggleLogoLightbox(force) {
    const open = typeof force === 'boolean' ? force : !logoLightboxOn;
    if (open === logoLightboxOn) return;
    logoLightboxOn = open;
    const lightbox = document.getElementById('logo-lightbox');
    lightbox.hidden = !open;
    lightbox.setAttribute('aria-hidden', String(!open));
    if (open) {
        toggleLogoLightbox._returnFocus = document.activeElement;
        document.getElementById('logo-lightbox-close').focus();
    } else if (toggleLogoLightbox._returnFocus && document.contains(toggleLogoLightbox._returnFocus)) {
        toggleLogoLightbox._returnFocus.focus();
    }
}
// Shared full-size viewer: any site picture (header logo, the
// SatNOGS satellite photo, ...) zooms into the logo lightbox
function openLogoLightbox(src) {
    const img = document.querySelector('#logo-lightbox img');
    if (src && img) {
        delete img.dataset.fallback;
        img.src = src;
    }
    toggleLogoLightbox(true);
}
document.addEventListener('keydown', e => {
    if (!logoLightboxOn) return;
    if (e.key === 'Escape') toggleLogoLightbox(false);
    if (e.key === 'Tab') {
        e.preventDefault();
        document.getElementById('logo-lightbox-close').focus();
    }
});


// ---------- Collapsible side panels ----------
// ---------- Collapsible side panels (dongles / system status) ----------
// State persists in localStorage; narrow screens start collapsed so
// the waterfall keeps the full width on mobile devices.
function togglePanel(id) {
    const el = document.getElementById(id);
    const collapsed = !el.classList.contains('collapsed');
    el.classList.toggle('collapsed', collapsed);
    const button = el.querySelector('.panel-toggle');
    if (button) button.setAttribute('aria-expanded', String(!collapsed));
    try { localStorage.setItem(PANELS[id], collapsed ? '1' : '0'); } catch (e) {}
    // the waterfall column width changed — redraw the feature overlay
    if (wfOverlayOn) drawWfOverlay();
}
function initPanels() {
    const narrow = window.innerWidth < 860;
    for (const [id, key] of Object.entries(PANELS)) {
        let v = null;
        try { v = localStorage.getItem(key); } catch (e) {}
        const panel = document.getElementById(id);
        const collapsed = v === '1' || (v === null && narrow);
        panel.classList.toggle('collapsed', collapsed);
        const button = panel.querySelector('.panel-toggle');
        if (button) button.setAttribute('aria-expanded', String(!collapsed));
    }
}

// ---------- Live audio ----------
function toggleLiveAudio(serial) {
    const audio = document.getElementById('live-audio');
    if (liveAudioOn === serial) {
        audio.pause();
        audio.removeAttribute('src');
        audio.load(); // drop the connection
        liveAudioOn = null;
    } else {
        audio.src = '/live.wav?d=' + encodeURIComponent(serial);
        liveAudioOn = serial;
        audio.play().catch(e => {
            if (liveAudioOn === serial) liveAudioOn = null;
            console.error('Live audio failed:', e);
            toast('Live audio failed: ' + e.message, true);
        });
    }
}

// ---------- Global tune ----------
async function tuneManual() {
    const input = document.getElementById('tune-freq');
    const f = Number(input.value);
    if (!Number.isFinite(f) || f < Number(input.min) || f > Number(input.max)) {
        toast(`Enter a frequency between ${input.min} and ${input.max} MHz`, true);
        input.focus();
        return;
    }
    try {
        const res = await fetch('/tune?f=' + encodeURIComponent(f));
        const data = await res.json();
        if (res.ok && data.success) toast(`Receiver tuned to ${f.toFixed(4)} MHz — satellite tracking paused`);
        else toast('Tune failed: ' + (data.error || res.status), true);
    } catch (e) { toast('Tune failed: receiver unreachable', true); }
}

async function tuneAuto() {
    try {
        const res = await fetch('/tune?f=auto');
        const data = await res.json();
        if (res.ok && data.success) toast('Satellite tracking resumed');
        else toast('Auto tune failed: ' + (data.error || res.status), true);
    } catch (e) { toast('Auto tune failed: receiver unreachable', true); }
}

// Global recording pause (System Status panel): server-side flag,
// rendered from status.json so the button survives reloads and
// Station database restore (System Status panel): posts the

// ---------- Backup restore ----------
// chosen backup archive to /restore as a raw zip body.
async function restoreBackup(input) {
    const f = input.files && input.files[0];
    if (!f) return;
    const el = document.getElementById('restore-status');
    if (!confirm('Restore the station database and ALL recordings from ' + f.name + '? The current state is kept as .pre-restore copies.')) {
        input.value = '';
        return;
    }
    el.textContent = 'uploading and restoring...';
    try {
        const res = await fetch('/restore', {method: 'POST', body: f});
        const data = await res.json();
        if (res.ok && data.success) {
            el.textContent = 'restored: ' + data.summary.passes + ' passes, '
                + data.summary.ships + ' ships, ' + data.summary.recording_files
                + ' recording files - restart the receiver to reload everything';
        } else {
            el.textContent = 'restore failed: ' + (data.error || res.status);
        }
    } catch (e) {
        el.textContent = 'restore failed: ' + e;
    }
    input.value = '';
}


// ---------- Recording pause ----------
// reflects changes made from another browser tab.
function renderRecordPause(paused) {
    const btn = document.getElementById('rec-pause-btn');
    const st = document.getElementById('rec-pause-state');
    if (btn) {
        btn.dataset.paused = paused ? '1' : '0';
        btn.textContent = paused ? 'Resume' : 'Pause';
        btn.className = paused ? 'btn btn-warning' : 'btn btn-secondary';
    }
    if (st) {
        st.textContent = paused ? 'Paused — nothing is recorded' : 'Active — WAVs recorded during passes';
        st.classList.toggle('recording-paused', paused);
    }
}

async function toggleRecordPause() {
    const btn = document.getElementById('rec-pause-btn');
    const to = (btn && btn.dataset.paused === '1') ? 0 : 1;
    try {
        const res = await fetch('/record_pause?paused=' + to);
        const data = await res.json();
        if (data.success) {
            renderRecordPause(!!data.recordings_paused);
            toast(data.recordings_paused ? '⏸ Automatic recordings paused' : '▶ Automatic recordings resumed');
        } else {
            toast('Pause failed: ' + (data.error || 'unknown error'), true);
        }
    } catch (e) { toast('Pause failed: receiver unreachable', true); }
}

// ---------- Power status ----------
// Power state — shared by the /power.json fallback poll and the
// WS 'power' topic push; hidden on hosts without any battery.
// Besides the receiver host's own batteries (notebook) this shows
// the PiSugar battery of the TCP dongle hosts
// running prawntenna, probed on port 8422 by the receiver.
function applyPower(data) {
    const el = document.getElementById('power-status');
    const bats = (data.supplies || []).filter(s => s.type === 'Battery');
    const remote = data.remote || [];
    if (!bats.length && !remote.length) { el.hidden = true; return; }
    const parts = [];
    if (bats.length) {
        const batTxt = bats.map(b => `🔋 ${b.name}: ${b.capacity !== null && b.capacity !== undefined ? b.capacity + '%' : '?'} (${b.status})`).join(' · ');
        parts.push((data.ac ? '⚡ AC power' : '🔌 on battery') + ' · ' + batTxt);
    }
    const tips = [];
    for (const r of remote) {
        const cap = (r.capacity !== null && r.capacity !== undefined) ? r.capacity + '%' : '?';
        parts.push(`🪫 ${r.name} @ ${r.host}: ${cap} (${String(r.status || '').toLowerCase()})`);
        tips.push(`${r.name} @ ${r.host}: ${cap}`
            + (r.voltage !== null && r.voltage !== undefined ? ` · ${Number(r.voltage).toFixed(2)} V` : '')
            + (r.charging ? ' · charging' : (r.power_plugged ? ' · input plugged' : ' · on battery')));
    }
    el.textContent = parts.join(' · ');
    el.title = tips.join('\n');
    el.hidden = false;
}

async function fetchPower() {
    try {
        applyPower(await (await fetch('/power.json')).json());
    } catch (e) { document.getElementById('power-status').hidden = true; }
}

// ---------- AIS section ----------
// Dashboard AIS section — shared by the /ais.json fallback poll
// and the WS 'ais' topic push (the full AIS page renders itself)
function applyAis(data) {
    try {
        const panel = document.getElementById('ais-panel');
        panel.hidden = !data.enabled;
        if (!data.enabled) return;
        const ch = data.channels || {};
        const ships = data.ships || [];
        const chStat = ['A', 'B'].map(c => ch[c] ? (c + ': ' + ch[c].frames + '✓') : (c + ': —')).join(' · ');
        document.getElementById('ais-stats').textContent =
            ships.length + ' ships · ch ' + chStat + ' · dongle ' + (data.dongle || '—');
        const now = Date.now() / 1000;
        let html = '';
        ships.forEach(sh => {
            const name = sh.name || ('MMSI ' + sh.mmsi);
            const sub = [sh.cls, sh.status, sh.callsign].filter(Boolean).join(' · ');
            const sog = sh.sog != null ? sh.sog.toFixed(1) + ' kn' : '—';
            const cog = sh.cog != null ? Math.round(sh.cog) + '°' : '—';
            let pos = '<span class="value-empty">—</span>';
            if (sh.lat != null) {
                const maps = 'https://www.google.com/maps?q=' + encodeURIComponent(sh.lat + ',' + sh.lon);
                pos = '<a href="' + maps + '" target="_blank" rel="noopener">' + sh.lat.toFixed(4) + ', ' + sh.lon.toFixed(4) + '</a>';
            }
            const age = Math.max(0, Math.round(now - sh.last_seen));
            html += '<div class="ais-row">' +
                '<div><div class="ais-name">' + escHtml(name) + '</div><div class="ais-sub">#' + escHtml(sh.mmsi) + ' · ' + escHtml(sub) + '</div></div>' +
                '<div class="ais-val">' + escHtml(sog) + '</div>' +
                '<div class="ais-val">' + escHtml(cog) + '</div>' +
                '<div class="ais-pos">' + pos + '</div>' +
                '<div class="ais-val">' + age + 's ago</div>' +
                '<div class="ais-val ais-channel">' + escHtml(sh.last_channel || '') + '</div>' +
                '</div>';
        });
        document.getElementById('ais-list').innerHTML = html ||
            '<div class="empty-state">No ships heard yet.</div>';
        document.getElementById('ais-nmea').textContent = (data.nmea || []).slice(-20).join('\n');
    } catch (e) { console.error('Error applying AIS:', e); }
}

async function fetchAIS() {
    try {
        applyAis(await (await fetch('/ais.json')).json());
    } catch (e) { console.error('Error fetching AIS:', e); }
}

// ---------- Orbcomm section ----------
// Dashboard Orbcomm section — shared by the /orbcomm.json fallback
// poll and the WS 'orbcomm' topic push (the full log page renders
// itself). Channels are the satellite carriers the receiver is
// currently demodulating (freq + packet counters, position once a
// Sync/Ephemeris pair identified the satellite)
function applyOrbcomm(data) {
    try {
        const panel = document.getElementById('orbcomm-panel');
        panel.hidden = !data.enabled;
        if (!data.enabled) return;
        const chans = data.channels || [];
        const totPk = chans.reduce((s, ch) => s + (ch.packets || 0), 0);
        document.getElementById('orbcomm-stats').textContent =
            chans.length + ' satellite channel' + (chans.length === 1 ? '' : 's')
            + ' · ' + totPk + ' packets · dongle ' + (data.dongle || '—')
            + ' · 137.0-138.0 MHz';
        const now = Date.now() / 1000;
        let html = '';
        chans.forEach(ch => {
            const name = ch.sat_id ? ('🛰 ' + ch.sat_id.toUpperCase()) : ('carrier ' + ch.freq_khz.toFixed(1) + ' kHz');
            const sub = ch.freq_khz.toFixed(1) + ' kHz · ch ' + ch.key;
            let pos = '<span class="value-empty">—</span>';
            if (ch.lat != null) {
                const maps = 'https://www.google.com/maps?q=' + encodeURIComponent(ch.lat + ',' + ch.lon);
                pos = '<a href="' + maps + '" target="_blank" rel="noopener">'
                    + ch.lat.toFixed(3) + ', ' + ch.lon.toFixed(3) + '</a>';
            } else if (ch.gps_week) {
                pos = '<span class="value-empty">GPS wk ' + escHtml(ch.gps_week) + '</span>';
            }
            const age = Math.max(0, Math.round(now - ch.last_seen));
            html += '<div class="orbcomm-row">' +
                '<div><div class="ais-name">' + escHtml(name) + '</div><div class="ais-sub">' + escHtml(sub) + '</div></div>' +
                '<div class="ais-pos">' + pos + '</div>' +
                '<div class="ais-val">' + escHtml(ch.packets || 0) + ' pkt</div>' +
                '<div class="ais-val">' + Math.round(now - ch.first_seen) + 's</div>' +
                '<div class="ais-val' + (ch.bad ? ' warning-text' : '') + '">' + escHtml(ch.bad || 0) + ' bad</div>' +
                '<div class="ais-val">' + age + 's ago</div>' +
                '</div>';
        });
        document.getElementById('orbcomm-channels').innerHTML = html ||
            '<div class="empty-state">No satellite carriers in the band right now.</div>';
        const pk = (data.packets || []).slice(-25).map(e =>
            e.time + '  ' + e.type +
            (e.sat_id ? '  sat ' + e.sat_id.toUpperCase() : '') +
            '  ' + e.freq_khz + ' kHz  ' + e.hex);
        document.getElementById('orbcomm-packets').textContent = pk.join('\n');
    } catch (e) { console.error('Error applying Orbcomm:', e); }
}

async function fetchOrbcomm() {
    try {
        applyOrbcomm(await (await fetch('/orbcomm.json')).json());
    } catch (e) { console.error('Error fetching Orbcomm:', e); }
}

// ---------- APRS section ----------
// Dashboard APRS section — shared by the /aprs.json fallback poll
// and the WS 'aprs' topic push (the full log page renders itself).
// Stations are the callsigns heard this run; packets the ring of
// newest decoded frames.
function applyAprs(data) {
    try {
        const panel = document.getElementById('aprs-panel');
        panel.hidden = !data.enabled;
        if (!data.enabled) return;
        const st = data.stations || [];
        const frames = (data.stats && data.stats.frames) || 0;
        document.getElementById('aprs-stats').textContent =
            st.length + ' station' + (st.length === 1 ? '' : 's') + ' heard'
            + ' · ' + frames + ' frames · dongle ' + (data.dongle || '—')
            + ' · ' + (data.freq_mhz ? data.freq_mhz.toFixed(3) + ' MHz' : '—');
        let html = '';
        st.slice(0, 8).forEach(c => {
            let pos = '<span class="value-empty">—</span>';
            if (c.lat != null) {
                pos = '<a href="https://www.google.com/maps?q=' + encodeURIComponent(c.lat + ',' + c.lon)
                    + '" target="_blank" rel="noopener">' + c.lat.toFixed(4) + ', ' + c.lon.toFixed(4) + '</a>';
            }
            html += '<div class="aprs-row">' +
                '<div><div class="ais-name">' + escHtml(c.call) + '</div>' +
                '<div class="ais-sub">' + escHtml(c.text || '') + '</div></div>' +
                '<div class="ais-pos">' + pos + '</div>' +
                '<div class="ais-val">' + (c.via ? escHtml(c.via) : 'direct') + '</div>' +
                '<div class="ais-val">' + escHtml(c.msgs || 0) + ' frm</div>' +
                '<div class="ais-val">' + Math.max(0, Math.round(Date.now() / 1000 - c.last_seen)) + 's ago</div>' +
                '</div>';
        });
        document.getElementById('aprs-stations').innerHTML = html ||
            '<div class="empty-state">The APRS channel is quiet — no stations heard this run.</div>';
        const pk = (data.packets || []).slice(-25).map(e =>
            e.time + '  ' + e.call + '>' + e.dst + '  ' + (e.text || ''));
        document.getElementById('aprs-packets').textContent = pk.join('\n');
    } catch (e) { console.error('Error applying APRS:', e); }
}

async function fetchAprs() {
    try {
        applyAprs(await (await fetch('/aprs.json')).json());
    } catch (e) { console.error('Error fetching APRS:', e); }
}

// ---------- Init ----------
// Init
connectWaterfallWS();
// WebSocket JSON topics: while the socket is live these replace
// EVERY periodic fetch — the intervals below only run as the
// HTTP fallback (same data, same cadences as the pushes)
// ---------- live transcription (📝 Voxtral) ----------
// Captions render inside each dongle's OWN transcript box under its
// waterfall (wfBlocks[id].trLines, created by ensureWfBlock) — there is
// no global panel any more. Visibility + the Voxtral status pill are
// driven by updateDongleCard (dongles topic); this only fills lines.
function applyTranscript(lines) {
    const byDid = {};
    for (const l of (lines || [])) {
        (byDid[l.did] = byDid[l.did] || []).push(l);
    }
    for (const id of Object.keys(wfBlocks)) {
        const b = wfBlocks[id];
        if (!b.trLines) continue;
        const mine = byDid[id] || [];
        b.trHasLines = mine.length > 0;
        // sig covers every line's text + final flag: partial caption
        // lines are mutated in place by the backend deltas and
        // finalized on pauses
        const sig = mine.map(l => (l.time || '') + (l.final ? 'F' : 'P') + (l.text || '')).join('|');
        if (b.trLines._sig === sig) continue;      // this dongle unchanged
        b.trLines._sig = sig;
        if (mine.length && b.trBox) b.trBox.hidden = false;
        const atBottom = b.trLines.scrollHeight - b.trLines.scrollTop - b.trLines.clientHeight < 40;
        b.trLines.querySelectorAll('.transcript-line, .tr-empty').forEach(n => n.remove());
        if (!mine.length) {
            const e = document.createElement('div');
            e.className = 'empty-state tr-empty';
            e.textContent = 'Listening — captions appear here when speech is heard.';
            b.trLines.appendChild(e);
            continue;
        }
        for (const l of mine.slice(-40)) {
            const div = document.createElement('div');
            div.className = 'transcript-line' + (l.final ? '' : ' partial');
            const t = document.createElement('span');
            t.className = 'tr-time'; t.textContent = l.time || '';
            const x = document.createElement('span');
            x.className = 'tr-text'; x.textContent = l.text || '';
            div.appendChild(t); div.appendChild(x);
            b.trLines.appendChild(div);
        }
        if (atBottom) b.trLines.scrollTop = b.trLines.scrollHeight;
    }
}
async function fetchTranscript() {
    try { applyTranscript(await (await fetch('/transcript.json')).json()); } catch (e) {}
}

Object.assign(WS_TOPICS, {
    dongles: applyDongles,
    status: applyStatus,
    passes: applyPasses,
    track: applyTrack,
    ais: applyAis,
    orbcomm: applyOrbcomm,
    aprs: applyAprs,
    power: applyPower,
    recordings: applyRecordings,
    transcript: applyTranscript,
});
setInterval(() => { if (!wfWsLive()) fetchWaterfall(); }, 1000);
setInterval(() => { if (!wfWsLive()) fetchWaterfallRows(); }, 200);
setInterval(() => { if (!wfWsLive()) fetchStatus(); }, 3000);
setInterval(() => { if (!wfWsLive()) fetchPasses(); }, 30000);
setInterval(() => { if (!wfWsLive()) fetchTrack(); }, 2000);
setInterval(() => { if (!wfWsLive()) fetchCrabCount(); }, 10000);
setInterval(() => { if (!wfWsLive()) fetchAIS(); }, 10000);
setInterval(() => { if (!wfWsLive()) fetchOrbcomm(); }, 10000);
setInterval(() => { if (!wfWsLive()) fetchAprs(); }, 10000);
setInterval(() => { if (!wfWsLive()) fetchPower(); }, 15000); fetchPower();
setInterval(() => { if (!wfWsLive()) fetchTranscript(); }, 2000); fetchTranscript();
setInterval(updateUptime, 1000);
setInterval(liveImgTick, 250);
document.getElementById('tune-freq').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); tuneManual(); } });
fetchWaterfall(); fetchStatus(); fetchPasses(); fetchTrack(); fetchCrabCount(); fetchAIS(); fetchOrbcomm(); fetchAprs(); updateUptime(); initPanels(); dongleModeChanged(); buildBandJump();

// ---------- static wiring (the markup carries no inline JS) ----------
(function wireStaticControls() {
    document.querySelector('#header img.logo').addEventListener('click',
        () => openLogoLightbox('/prawnceiver_full.jpg'));
    document.getElementById('add-dongle-form').addEventListener('submit', function (e) {
        e.preventDefault();
        addDongle();
    });
    document.getElementById('add-dongle-mode').addEventListener('change', dongleModeChanged);
    document.getElementById('add-dongle-refresh').addEventListener('click', function () {
        if (document.getElementById('add-dongle-mode').value === 'prawntenna') fetchPrawntennaDongles();
        else fetchUsbDongles(true);
    });
    document.getElementById('add-dongle-host').addEventListener('change', function () {
        if (document.getElementById('add-dongle-mode').value === 'prawntenna') fetchPrawntennaDongles();
    });
    document.getElementById('wf-overlay-btn').addEventListener('click', toggleWfOverlay);
    document.getElementById('status-panel-toggle').addEventListener('click', function () { togglePanel('status-panel'); });
    document.getElementById('tune-manual-btn').addEventListener('click', tuneManual);
    document.getElementById('tune-auto-btn').addEventListener('click', tuneAuto);
    document.getElementById('tle-sync-btn').addEventListener('click', syncTle);
    document.getElementById('rec-pause-btn').addEventListener('click', toggleRecordPause);
    document.getElementById('restore-btn').addEventListener('click', function () {
        document.getElementById('restore-file').click();
    });
    document.getElementById('restore-file').addEventListener('change', function () { restoreBackup(this); });
    document.getElementById('logo-lightbox-close').addEventListener('click', function (e) {
        e.stopPropagation();
        toggleLogoLightbox(false);
    });
    document.getElementById('logo-lightbox').addEventListener('click', function (e) {
        if (e.target === e.currentTarget) toggleLogoLightbox(false);
    });
    var lbImg = document.querySelector('#logo-lightbox img');
    if (lbImg) lbImg.addEventListener('error', function () {
        if (lbImg.dataset.fallback) return;
        lbImg.dataset.fallback = '1';
        lbImg.src = '/prawnceiver.jpg';
    });
})();
