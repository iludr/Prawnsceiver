// ADS-B page: live aircraft map + registry + frame log, mirroring ais.js.
// Subscribes to the 'adsb', 'adsblog' and 'adsb_aircrafts' WS topics; the
// HTTP polling below is the fallback only while the socket is down.

const TC_NAMES = {
    1: 'ID', 2: 'ID', 3: 'ID', 4: 'vel HS', 5: 'vel HS', 6: 'ground',
    7: 'ground', 8: 'ground', 9: 'vel GS', 10: 'vel GS', 11: 'pos',
    12: 'pos', 13: 'pos+vel', 14: 'pos', 15: 'pos', 16: 'surface',
    17: 'surface', 18: 'surface', 19: 'vel air', 20: 'vel air',
    21: 'vel air', 22: 'vel air', 23: 'test', 24: 'reserved',
    25: 'reserved', 26: 'reserved', 27: 'reserved', 28: ' aircraft state',
    29: 'met', 30: 'met2', 31: 'status'
};

function esc(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); }

function fmtTime(ts) {
    return new Date(ts * 1000).toLocaleTimeString([], { hour12: false });
}

function fmtDateTime(ts) {
    const d = new Date(ts * 1000);
    return d.toLocaleDateString() + ' ' + d.toLocaleTimeString([], { hour12: false });
}

function cell(v, cls, dash) { return '<td' + (cls ? ' class="' + cls + '"' : '') + '>' + (v === null || v === undefined ? '<span class="na">' + (dash || '—') + '</span>' : v) + '</td>'; }

// Status dot of an aircraft: airborne (blue) vs on ground (orange) —
// the last surface/airborne position message decides; an aircraft
// without one yet shows a dash.
function stCell(a) {
    if (a.onground === true) return '<td><span style="color:var(--amber)">●</span> on ground</td>';
    if (a.onground === false) return '<td><span style="color:var(--blue)">●</span> airborne</td>';
    return cell(null);
}

// Country flag from the ISO country code (regional indicator symbols)
function flagEmoji(code) {
    if (!code || code.length !== 2) return '';
    return String.fromCodePoint(...code.toUpperCase().split('').map(c => 127397 + c.charCodeAt(0)));
}

// Military flag in its own column (operator request 2026-10-25: the
// icon sat inline in the ICAO cell, easy to miss).
function milCell(a) {
    return a.military
        ? '<td><span class="milbadge" title="ICAO address in a military block">🪖</span></td>'
        : '<td><span class="na">—</span></td>';
}

// ---------- persistent aircraft registry (restored from the database) ------
// One row per plane heard in the last 7 days (the station keeps every
// aircraft ever in the adsb_aircrafts table) with everything merged
// (latest callsign, altitude, speed, track, vertical rate and position
// of that aircraft) plus the message history — the track-mode checkbox
// column draws the last 24 h path on the map above, like the AIS page's
// 'Show path on map'.
const regOpen = new Set();       // ICAOs whose message history is expanded
let trackMode = false;           // 'show path on map' multi-select active
const selectedAircraft = new Set(); // ICAOs whose path is drawn
const trackLayers = {};          // ICAO -> Leaflet polyline
const TRACK_COLORS = ['#ff6b6b', '#ffd93d', '#6bcb77', '#4d96ff', '#c77dff',
                      '#ff9770', '#70d6ff', '#b5e48c', '#f7a072', '#9bd1e5'];
const REG_HEAD_PLAIN = '<th>callsign</th>'
    + '<th title="airborne / on ground (from the last position message)">st</th>'
    + '<th title="military — ICAO address in a military block (heuristic)">🪖</th>'
    + '<th>ICAO</th><th>alt</th>'
    + '<th>speed</th><th>track</th><th>v/s</th><th>position</th>'
    + '<th>first seen</th><th>last seen</th><th>total msgs</th>'
    + '<th>message history</th>';
const REG_HEAD_TRACK = '<th>path</th>' + REG_HEAD_PLAIN;

const REG_PAGE_SIZE = 25;      // registry table: 25 rows per page
let regPage = 0;               // page 0 = the 25 most recent aircraft

function applyRegistry(aircraft) {
    regAircraft = aircraft;
    updateMapStats();
    document.getElementById('regcount').textContent = aircraft.length;
    renderRegistryPage();
}

// The registry list arrives newest-first and can hold hundreds of
// aircraft — the table renders one page of REG_PAGE_SIZE rows at a
// time (the pager below the table walks the window).
function renderRegistryPage() {
    const rows = document.getElementById('regrows');
    const pages = Math.max(1, Math.ceil(regAircraft.length / REG_PAGE_SIZE));
    if (regPage >= pages) regPage = pages - 1;
    const start = regPage * REG_PAGE_SIZE;
    const slice = regAircraft.slice(start, start + REG_PAGE_SIZE);
    const pager = document.getElementById('regpager');
    pager.style.display = regAircraft.length > REG_PAGE_SIZE ? '' : 'none';
    document.getElementById('reg-prev').disabled = regPage === 0;
    document.getElementById('reg-next').disabled = regPage >= pages - 1;
    document.getElementById('reg-pageinfo').textContent =
        'aircraft ' + (start + 1) + '–' + (start + slice.length)
        + ' of ' + regAircraft.length;
    if (!regAircraft.length) {
        rows.innerHTML = '<tr><td colspan="' + (trackMode ? 14 : 13)
            + '" class="muted">No aircraft heard in the last 7 days — the registry fills as aircraft come into range.</td></tr>';
        return;
    }
    let html = '';
    for (const a of slice) {
        const recent = a.recent || [];
        let msgs = '';
        for (const e of recent.slice().reverse()) {   // newest first
            const t = (e.ts !== undefined && e.ts !== null) ? fmtTime(e.ts) : e.time;
            const pos = (e.lat !== null && e.lat !== undefined)
                ? e.lat.toFixed(4) + ', ' + e.lon.toFixed(4) : '—';
            msgs += '<tr><td class="t">' + esc(t) + '</td>'
                + '<td class="df">' + esc(e.df) + '</td>'
                + '<td class="type">' + esc(TC_NAMES[e.tc] || (e.tc ? 'tc ' + e.tc : '')) + '</td>'
                + '<td class="cs">' + esc(e.callsign || '') + '</td>'
                + '<td>' + esc(pos) + '</td>'
                + '<td class="hex">' + esc(e.hex || '') + '</td></tr>';
        }
        const pos = (a.lat !== null && a.lat !== undefined)
            ? '<a href="https://www.google.com/maps?q=' + a.lat + ',' + a.lon
              + '" target="_blank" rel="noopener">' + a.lat.toFixed(4) + ', ' + a.lon.toFixed(4) + '</a>'
            : null;
        const alt = a.alt_ft !== null && a.alt_ft !== undefined ? a.alt_ft + ' ft' : null;
        const spd = a.speed_kt !== null && a.speed_kt !== undefined ? a.speed_kt + ' kt' : null;
        const trk = a.track_deg !== null && a.track_deg !== undefined ? a.track_deg + '\u00b0' : null;
        const vs = a.vs_fpm !== null && a.vs_fpm !== undefined ? a.vs_fpm + ' fpm' : null;
        html += '<tr data-icao="' + esc(a.icao) + '"'
            + (selectedPlane === a.icao ? ' class="sel"' : '') + '>'
            + (trackMode
                ? '<td class="ck"><input type="checkbox"'
                    + (selectedAircraft.has(a.icao) ? ' checked' : '')
                    + ' onchange="trackToggle(\'' + esc(a.icao) + '\', this.checked)"></td>'
                : '')
            + '<td class="cs">' + esc(a.callsign || '') + '</td>'
            + stCell(a)
            + milCell(a)
            + '<td class="icao">' + (a.country_code ? flagEmoji(a.country_code) + ' ' : '') + esc(a.icao)
            + (a.country ? ' <span class="na">' + esc(a.country) + '</span>' : '')
            + '</td>'
            + cell(alt)
            + cell(spd)
            + cell(trk)
            + cell(vs)
            + cell(pos, 'pos')
            + '<td class="t">' + (a.first_seen ? fmtDateTime(a.first_seen) : '—') + '</td>'
            + '<td class="t">' + (a.last_seen ? fmtDateTime(a.last_seen) : '—') + '</td>'
            + '<td>' + (a.msgs || 0) + '</td>'
            + '<td><details' + (regOpen.has(a.icao) ? ' open' : '')
            + ' ontoggle="regToggle(\'' + esc(a.icao) + '\', this.open)">'
            + '<summary>' + (a.recent === undefined ? 'load history…'
                : recent.length + ' messages (last 20)') + '</summary>'
            + '<table class="regmsgs"><thead><tr><th>time</th><th>DF</th>'
            + '<th>type</th><th>callsign</th><th>position</th><th>raw frame</th>'
            + '</tr></thead><tbody>' + msgs + '</tbody></table>'
            + '</details></td></tr>';
    }
    rows.innerHTML = html;
}

// registry row click -> highlight the plane on the map (checkbox and
// message-details clicks must not trigger it)
document.getElementById('regrows').addEventListener('click', ev => {
    if (ev.target.closest('input, summary')) return;
    const tr = ev.target.closest('tr[data-icao]');
    if (tr) selectPlane(tr.dataset.icao, false);
});

async function loadRegistry() {
    try {
        applyRegistry(await (await fetch('/adsb_aircrafts.json')).json());
    } catch (err) {
        console.error('Aircraft registry load failed:', err);
    }
}

function regToggle(icao, open) {
    if (open) {
        regOpen.add(icao);
        // the registry payload is slimmed (no message history) — fetch
        // this aircraft's history on first expand
        const a = regAircraft.find(x => x.icao === icao);
        if (a && a.recent === undefined) {
            fetch('/adsb_msgs.json?icao=' + encodeURIComponent(icao))
                .then(r => r.json())
                .then(d => { a.recent = d.recent || []; renderRegistryPage(); })
                .catch(() => {});
        }
    } else regOpen.delete(icao);
}

// ---------- path history on the map (like the AIS ship tracks) ----------
function toggleTrackMode() {
    trackMode = !trackMode;
    if (!trackMode) {
        for (const m of Array.from(selectedAircraft)) removeTrack(m);
        selectedAircraft.clear();
    }
    document.getElementById('trackmode-btn').innerHTML =
        trackMode ? '&#10060; Exit path mode' : '&#128506; Show path on map';
    document.getElementById('reghead').innerHTML =
        trackMode ? REG_HEAD_TRACK : REG_HEAD_PLAIN;
    updateTrackHint();
    loadRegistry();
}

function updateTrackHint() {
    const el = document.getElementById('trackmode-hint');
    if (!trackMode) { el.textContent = ''; return; }
    el.textContent = selectedAircraft.size
        ? selectedAircraft.size + ' path(s) drawn (last 24 h) — uncheck to remove'
        : 'select aircraft below to draw their last 24 h path';
}

async function trackToggle(icao, on) {
    if (on) {
        selectedAircraft.add(icao);
        await drawTrack(icao);
    } else {
        selectedAircraft.delete(icao);
        removeTrack(icao);
    }
    updateTrackHint();
}

function removeTrack(icao) {
    if (trackLayers[icao] && map) map.removeLayer(trackLayers[icao]);
    delete trackLayers[icao];
}

async function drawTrack(icao) {
    if (!map) { alert('The map library is unavailable — paths cannot be drawn.'); return; }
    try {
        const res = await fetch('/adsb_tracks.json?icao='
                                + encodeURIComponent(icao) + '&hours=24');
        const tracks = await res.json();
        const pts = tracks[icao] || [];
        removeTrack(icao);
        if (!pts.length) return;   // no positions in the window: nothing to draw
        const color = TRACK_COLORS[selectedAircraft.size % TRACK_COLORS.length];
        const line = L.polyline(pts.map(p => [p.lat, p.lon]),
                                { color: color, weight: 3, opacity: 0.85 }).addTo(map);
        const t0 = new Date(pts[0].ts * 1000).toLocaleTimeString([], { hour12: false });
        const t1 = new Date(pts[pts.length - 1].ts * 1000).toLocaleTimeString([], { hour12: false });
        const alt0 = pts[0].alt_ft, alt1 = pts[pts.length - 1].alt_ft;
        line.bindPopup('<b>' + esc(icao) + '</b><br>'
            + pts.length + ' positions (24 h)<br>' + t0 + ' — ' + t1
            + (alt1 ? '<br>' + (alt0 || '—') + ' → ' + alt1 + ' ft' : ''));
        trackLayers[icao] = line;
        map.fitBounds(line.getBounds().pad(0.2));
    } catch (err) {
        console.error('Track load failed for ' + icao, err);
    }
}

setInterval(loadRegistry, 30000);   // also while the WS is live: the registry has no WS topic
setInterval(loadCoverage, 300000);
loadRegistry();
document.getElementById('trackmode-btn').addEventListener('click', toggleTrackMode);
document.getElementById('reg-prev').addEventListener('click',
    () => { if (regPage > 0) { regPage--; renderRegistryPage(); } });
document.getElementById('reg-next').addEventListener('click',
    () => { regPage++; renderRegistryPage(); });

// ---------- live aircraft map (Leaflet + OpenStreetMap tiles) ----------
// Aircraft are placed by their latest position and rotated by their
// track; markers fade when silent for 10+ minutes. The area every
// aircraft was ever heard in is drawn as the coverage hull below —
// gone-quiet planes no longer get gray ghost markers.

let map = null, markers = {}, fitted = false;
let regAircraft = [];
let mapStats = { onMap: 0, noPos: 0 };

// ---------- station position + range rings ----------
// Black dot at the station (Hochweg 50, Regensburg) with light grey
// circles every 50 km as a range indicator.
let stationLayer = null;
function drawStation(st) {
    if (!map || !st || st.lat === undefined) return;
    if (stationLayer) { map.removeLayer(stationLayer); stationLayer = null; }
    stationLayer = L.layerGroup();
    for (let km = 50; km <= 400; km += 50) {
        L.circle([st.lat, st.lon], {
            radius: km * 1000, color: '#8a8a8a', weight: 1.5,
            dashArray: '4 5', fillColor: '#aaaaaa', fillOpacity: 0.06,
            interactive: false
        }).addTo(stationLayer);
    }
    L.circleMarker([st.lat, st.lon], {
        radius: 6, color: '#ffffff', weight: 1.5,
        fillColor: '#000000', fillOpacity: 1
    }).bindTooltip('Station (Hochweg 50, Regensburg)').addTo(stationLayer);
    stationLayer.addTo(map);
}

function initMap() {
    if (typeof L === 'undefined') {
        const d = document.getElementById('map');
        d.innerHTML = '<div class="muted">Map library (Leaflet CDN) unreachable — the log below still works.</div>';
        d.style.height = 'auto';
        return;
    }
    map = L.map('map').setView([48.99, 12.09], 13);
    L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
        maxZoom: 19,
        attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
    }).addTo(map);
    document.getElementById('fitbtn').onclick = () => { fitted = false; fitAircraft(); };
}

// Marker color: airborne planes get a continuous altitude gradient —
// orange at low altitude through to violet at very high altitude;
// on the ground is grey; military is red and blinks (CSS class 'mil').
function adsbAltColor(a) {
    // military is NOT red — the blink (CSS class 'mil') marks it; the
    // color stays on the altitude gradient like every other plane
    if (a.onground) return '#8291a7';   // --faint
    const alt = a.alt_ft;
    if (alt === undefined || alt === null) return '#fbbf24';   // --amber
    const t = Math.min(1, Math.max(0, alt / 45000));   // 0..45k ft
    const hue = 30 + (270 - 30) * t;                    // orange -> violet
    return 'hsl(' + Math.round(hue) + ', 85%, 55%)';
}

// ---------- selection: registry row click <-> map marker click ----------
let selectedPlane = null;

function selectPlane(icao, scrollRow) {
    selectedPlane = icao;
    document.querySelectorAll('#regrows tr.sel').forEach(tr => tr.classList.remove('sel'));
    if (icao) {
        const tr = document.querySelector('#regrows tr[data-icao="' + icao + '"]');
        if (tr) {
            tr.classList.add('sel');
            if (scrollRow) tr.scrollIntoView({ block: 'nearest' });
        }
    }
    for (const k in markers) {
        const f = lastFix[k];
        if (f && f.ac) markers[k].setIcon(planeIcon(f.ac));
    }
}

function planeIcon(a) {
    const rot = (a.track_deg !== undefined && a.track_deg !== null) ? a.track_deg : 0;
    const color = adsbAltColor(a);
    const shape = '<svg width="22" height="22" viewBox="0 0 24 24">'
        + '<path d="M12 1 L14 9 L21 12 L14 14.5 L14 19 L12 23 L10 19 L10 14.5 L3 12 L10 9 Z"'
        + ' fill="' + color + '" stroke="#10131f" stroke-width="0.8"/></svg>';
    return L.divIcon({
        className: '',
        iconSize: [28, 28],
        iconAnchor: [14, 14],
        popupAnchor: [0, -12],
        html: '<div class="planeIcon'
            + (selectedPlane === a.icao ? ' sel' : '')
            + (a.military ? ' mil' : '') + '">'
            + '<div class="rot" style="transform: rotate(' + rot + 'deg)">' + shape + '</div>'
            + (a.callsign ? '<div class="lbl">' + esc(a.callsign) + '</div>' : '')
            + '</div>'
    });
}

// ---------- coverage shape (the area where planes were heard) ----------
// Instead of one gray ghost marker per plane that went quiet, the
// map draws the convex hull of every aircraft position in the
// station's all-time registry (adsb_aircrafts, /adsb_coverage.json),
// so the shape shows what our sky has EVER covered, not just the
// current session. Refreshed every 5 min, live planes keep markers.
let coverageLayer = null, coverageInfo = { points: 0 };
let lastHullSig = '';   // mapped-aircraft set the hull was last drawn from
// Coverage hull window: null = the all-time registry hull (the
// original behavior), else the slider's hour count — only aircraft
// HEARD within that window contribute their last position.
let coverageHours = null;

async function loadCoverage() {
    if (!map) return;
    try {
        const c = await (await fetch('/adsb_coverage.json'
            + (coverageHours ? '?hours=' + coverageHours : ''))).json();
        coverageInfo = c;
        if (coverageLayer) { map.removeLayer(coverageLayer); coverageLayer = null; }
        if (c.hull && c.hull.length >= 3) {
            coverageLayer = L.polygon(c.hull, {
                color: '#5a6478', weight: 2, opacity: 0.7,
                fillColor: '#5a6478', fillOpacity: 0.18, dashArray: '6 6'
            }).addTo(map);
            coverageLayer.bindPopup('🦀 Coverage — convex hull of '
                + c.points + ' aircraft positions'
                + (coverageHours ? ' (heard last ' + coverageHours + ' h)'
                                 : ' (entire registry)'));
            if (!fitted) fitted = true, fitAircraft();
        }
        updateMapStats();
    } catch (err) {
        console.error('Coverage load failed:', err);
    }
}

function updateMapStats() {
    document.getElementById('mapstats').textContent =
        mapStats.onMap + ' aircraft with position on the map'
        + (mapStats.noPos ? ' · ' + mapStats.noPos + ' without position yet' : '')
        + (coverageInfo.points
            ? ' · coverage: ' + coverageInfo.points + ' aircraft positions'
              + (coverageHours ? ' (last ' + coverageHours + ' h)' : ' (all-time)') : '');
}

function fitAircraft() {
    if (!map || !fitted) return;
    let bounds = null;
    const ms = Object.values(markers);
    if (ms.length) bounds = L.latLngBounds(ms.map(m => m.getLatLng()));
    if (coverageLayer) {
        const b = coverageLayer.getBounds();
        bounds = bounds ? bounds.extend(b) : b;
    }
    if (bounds) map.fitBounds(bounds.pad(0.25));
}

function updateMap(aircraft) {
    if (!map) return;
    const now = Date.now() / 1000;
    const seen = new Set();
    let onMap = 0, noPos = 0;
    for (const a of aircraft) {
        if (a.lat === undefined || a.lat === null || a.lon === undefined || a.lon === null) { noPos++; continue; }
        seen.add(String(a.icao));
        onMap++;
        // CLOCK-SKEW IMMUNITY: every 'how long ago' on this page is
        // measured from the moment a row ARRIVES here (local clock),
        // never by comparing the browser clock to server timestamps —
        // a skewed PC clock made the dead-reckoning project planes
        // skew-seconds ahead of their fix every 5 s tick and the
        // next status push snap them back: planes jumping back and
        // forth (2026-10-19).
        heard[a.icao] = now;
        const fixId = (a.last_pos_seen !== undefined && a.last_pos_seen !== null)
            ? a.last_pos_seen : (a.lat + ':' + a.lon);
        let f = lastFix[a.icao];
        const newFix = !f || f.fixId !== fixId;
        if (newFix) {
            // a new real fix — stamp its local arrival; the
            // dead-reckoning timer below projects from here
            f = lastFix[a.icao] = { fixId: fixId, ts: now,
                                   lat: a.lat, lon: a.lon,
                                   speed_kt: a.speed_kt, track_deg: a.track_deg,
                                   onground: a.onground, ac: a };
        } else {
            f.ac = a;    // fresher row (callsign etc) for the popup
        }
        let m = markers[a.icao];
        if (!m) {
            m = markers[a.icao] = L.marker([a.lat, a.lon], { title: a.callsign || a.icao }).addTo(map);
            m.on('click', () => selectPlane(a.icao, true));
        } else if (newFix) {
            // ONLY a genuinely new fix writes the position directly.
            // A status push that repeats the same fix must leave the
            // marker where the 5 s dead-reckoning glide put it — the
            // two writers fighting (snap back on every push, project
            // forward every 5 s) is what made planes twitch around
            // the map even after the 2026-10-19 clock-skew fix.
            m.setLatLng([a.lat, a.lon]);
        }
        m.setIcon(planeIcon(a));
    }
    for (const k of Object.keys(markers)) {
        // drop from the map when absent from the push OR not heard for
        // MARKER_MAX_AGE_S — a gone-quiet plane must not linger as a
        // faded ghost (the registry still keeps it)
        if (!seen.has(k) || now - (heard[k] || 0) > MARKER_MAX_AGE_S) {
            map.removeLayer(markers[k]); delete markers[k]; delete lastFix[k]; delete heard[k];
        }
    }
    if (onMap && !fitted) fitted = true, fitAircraft();
    mapStats = { onMap: onMap, noPos: noPos };
    updateMapStats();
    // the coverage hull follows the map: reload it when the set of
    // mapped aircraft changed (new plane heard / one dropped)
    const sig = [...seen].sort().join(',');
    if (sig !== lastHullSig) {
        lastHullSig = sig;
        loadCoverage();
    }
}

// ---------- dead reckoning: planes glide between real fixes ----------
// ADS-B position squitters arrive only every so often, so between
// fixes each marker is projected forward from its last real position
// along its track at its ground speed — the map keeps moving. The
// projection is capped so a plane that goes silent freezes in place
// instead of flying off into fantasy; the next real fix snaps the
// marker back onto the true path. Grounded planes never move.
const MARKER_MAX_AGE_S = 120;  // map drops planes not heard for this long
const EXTRAP_MS = 5000;        // advance the markers every 5 s
const EXTRAP_MAX_SECS = 120;   // never project further than this
const lastFix = {};            // icao -> last real fix + the aircraft row
const heard = {};              // icao -> local arrival time of its last push

function projectedLatLng(f, nowSec) {
    const dt = Math.min(Math.max(0, nowSec - f.ts), EXTRAP_MAX_SECS);
    if (f.onground || !f.speed_kt || f.track_deg === undefined
            || f.track_deg === null || dt <= 0) return [f.lat, f.lon];
    const nm = f.speed_kt * dt / 3600;              // nautical miles travelled
    const tr = f.track_deg * Math.PI / 180;
    const dLat = nm * Math.cos(tr) / 60;            // 1 nm = 1/60° latitude
    const dLon = nm * Math.sin(tr) / (60 * Math.cos(f.lat * Math.PI / 180));
    return [f.lat + dLat, f.lon + dLon];
}

function advanceMarkers() {
    if (!map) return;
    const now = Date.now() / 1000;
    for (const icao in markers) {
        const f = lastFix[icao];
        if (!f) continue;
        const p = projectedLatLng(f, now);
        markers[icao].setLatLng(p);
    }
}
setInterval(advanceMarkers, EXTRAP_MS);

initMap();
loadCoverage();   // the map exists now — the early call above only armed the timer

// ---------- coverage hull window slider ----------
// The hull redraws for the selected 'planes heard in the last X hours'
// window; 'all-time' restores the original every-aircraft-ever hull.
const covHours = document.getElementById('covhours');
const covHoursVal = document.getElementById('covhours-val');
const covAll = document.getElementById('covall');
if (covHours && covHoursVal && covAll) {
    coverageHours = parseInt(covHours.value, 10) || null;
    covHoursVal.textContent = covHours.value + ' h';
    covHours.addEventListener('input', () => {
        covHoursVal.textContent = covHours.value + ' h';
    });
    // fetch on release ('change'), not on every drag tick
    covHours.addEventListener('change', () => {
        if (covAll.checked) return;
        coverageHours = parseInt(covHours.value, 10) || null;
        loadCoverage();
    });
    covAll.addEventListener('change', () => {
        covHours.disabled = covAll.checked;
        coverageHours = covAll.checked ? null : (parseInt(covHours.value, 10) || null);
        loadCoverage();
    });
}

// ---------- status header + map (WS 'adsb' / /adsb.json) ----------
function applyAdsbStatus(s) {
    if (s.station) drawStation(s.station);
    const st = s.stats || {};
    let frames = 0;
    const statTxt = Object.keys(st).map(k => k + ' ' + st[k]).join(' · ');
    for (const k in st) if (/frames$/.test(k)) frames += st[k];
    document.getElementById('stats').textContent =
        (s.enabled ? 'Receiver live on dongle ' + s.dongle
                   : 'ADS-B disabled (no dongle in the ADS-B role) — showing the persisted log')
        + ' · ' + (s.freq_mhz || 1090.0) + ' MHz'
        + (statTxt ? ' · ' + statTxt : '')
        + ' · aircraft tracked: ' + (s.aircraft ? s.aircraft.length : 0);
    updateMap(s.aircraft || []);
}

// ---------- frame log tail (WS 'adsblog' / /adsblog.json) ----------
function applyAdsbLog(log) {
    document.getElementById('loadinfo').textContent = ' · showing ' + log.length + ' log lines';
    const rows = document.getElementById('rows');
    if (!log.length) {
        rows.innerHTML = '<tr><td colspan="11" class="muted">No ADS-B frames decoded yet — the log fills as aircraft come into range.</td></tr>';
        return;
    }
    let html = '';
    for (const e of log) {
        const t = (e.ts !== undefined && e.ts !== null) ? fmtTime(e.ts) : e.time;
        const pos = (e.lat !== null && e.lat !== undefined)
            ? '<a href="https://www.google.com/maps?q=' + e.lat + ',' + e.lon + '" target="_blank" rel="noopener">' + e.lat.toFixed(4) + ', ' + e.lon.toFixed(4) + '</a>'
            : null;
        const alt = e.alt_ft !== null && e.alt_ft !== undefined ? e.alt_ft + ' ft' : null;
        const spd = e.speed_kt !== null && e.speed_kt !== undefined ? e.speed_kt + ' kt' : null;
        const trk = e.track_deg !== null && e.track_deg !== undefined ? e.track_deg + '\u00b0' : null;
        const vs = e.vs_fpm !== null && e.vs_fpm !== undefined ? e.vs_fpm + ' fpm' : null;
        html += '<tr>'
            + cell(esc(t), 't')
            + cell(esc(e.df), 'df')
            + cell(esc(TC_NAMES[e.tc] || (e.tc !== undefined && e.tc !== null ? 'tc ' + e.tc : '')), 'type')
            + cell(esc(e.icao), 'icao')
            + cell(esc(e.callsign || ''), 'cs')
            + cell(pos, 'pos')
            + cell(alt)
            + cell(spd)
            + cell(trk)
            + cell(vs)
            + cell(esc(e.hex || ''), 'hex')
            + '</tr>';
    }
    rows.innerHTML = html;
}

async function load() {
    try {
        const n = document.getElementById('count').value;
        applyAdsbLog(await (await fetch('/adsblog.json?count=' + n)).json());
        applyAdsbStatus(await (await fetch('/adsb.json')).json());
    } catch (err) {
        console.error('ADS-B log load failed:', err);
    }
}

document.getElementById('count').addEventListener('change', () => {
    if (adsbWsLive()) sendAdsbSub(); else load();
});

let timer = null;
function setTimer() {
    if (timer) clearInterval(timer);
    if (document.getElementById('autorefresh').checked)
        timer = setInterval(() => { if (!adsbWsLive()) load(); }, 10000);
}
document.getElementById('autorefresh').addEventListener('change', setTimer);
load();
setTimer();

// ---------- WebSocket live updates (JSON topic push over /waterfall.ws) ----------
let adsbSocket = null, adsbWsBackoff = 2000;

function adsbWsLive() { return adsbSocket && adsbSocket.readyState === 1; }

function sendAdsbSub() {
    try { adsbSocket.send('sub=adsb,adsb_aircrafts,adsblog=' + (document.getElementById('count').value || 200)); } catch (e) {}
}

function connectAdsbWs() {
    try {
        const proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
        const ws = new WebSocket(proto + location.host + '/waterfall.ws');
        adsbSocket = ws;
        ws.binaryType = 'arraybuffer';
        ws.onopen = () => { adsbWsBackoff = 2000; sendAdsbSub(); };
        ws.onmessage = ev => {
            if (typeof ev.data === 'string') return;
            const u = new Uint8Array(ev.data);
            if (u.length < 4 || u[0] !== 2) return;
            const nlen = (u[1] << 8) | u[2];
            if (u.length < 3 + nlen) return;
            const topic = new TextDecoder().decode(u.subarray(3, 3 + nlen));
            try {
                const data = JSON.parse(new TextDecoder().decode(u.subarray(3 + nlen)));
                if (topic === 'adsb') applyAdsbStatus(data);
                else if (topic === 'adsblog') applyAdsbLog(data);
                else if (topic === 'adsb_aircrafts') applyRegistry(data);
            } catch (e) { console.error('WS topic ' + topic + ' failed:', e); }
        };
        ws.onclose = () => {
            adsbSocket = null;
            setTimeout(connectAdsbWs, adsbWsBackoff);
            adsbWsBackoff = Math.min(60000, adsbWsBackoff * 2);
        };
        ws.onerror = () => { try { ws.close(); } catch (e) {} };
    } catch (e) {
        adsbSocket = null;
        setTimeout(connectAdsbWs, adsbWsBackoff);
        adsbWsBackoff = Math.min(60000, adsbWsBackoff * 2);
    }
}
connectAdsbWs();
