// ACARS page: aircraft registry (live status) + recent message log.
// HTTP poll fallback + WebSocket push (topics 'acars' and 'acarslog').
function esc(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); }
function fmtTime(ts) {
    if (!ts) return '';
    return new Date(ts * 1000).toLocaleTimeString([], { hour12: false });
}
function cell(v, cls) {
    return '<td' + (cls ? ' class="' + cls + '"' : '') + '>'
        + (v === null || v === undefined || v === '' ? '<span class="muted">—</span>' : v) + '</td>';
}

function aircraftHtml(a) {
    return '<tr>'
        + cell(esc(a.reg || ''), 'reg')
        + cell(esc(a.flight || ''), 'fid')
        + cell(esc(a.mode || ''))
        + cell(esc(a.label || ''), 'label')
        + cell(esc(a.last_text || ''), 'txt')
        + cell(a.last_seen_age_s !== undefined ? esc(a.last_seen_age_s.toFixed(0) + ' s ago') : null, 't')
        + cell(esc(a.msgs || 0))
        + '</tr>';
}

function msgHtml(m) {
    return '<tr>'
        + cell(fmtTime(m.ts), 't')
        + cell(esc(m.reg || ''), 'reg')
        + cell(esc(m.fid || ''), 'fid')
        + cell(esc(m.label || ''), 'label')
        + cell(esc(m.bid || ''))
        + cell(esc(m.no || ''))
        + cell(esc(m.text || ''), 'txt')
        + cell(esc(m.hex || ''), 'hex')
        + '</tr>';
}

// ---------- live status (aircraft registry) ----------
function applyStatus(s) {
    const aircraft = s.aircraft || [];
    document.getElementById('acount').textContent = aircraft.length;
    document.getElementById('stats').textContent =
        (s.enabled ? 'Receiver live on dongle ' + s.dongle
                   : 'ACARS decoding disabled (no dongle in the ACARS role)')
        + ' · ' + (s.freq_mhz ? s.freq_mhz.toFixed(4) + ' MHz' : '') + ' · '
        + aircraft.length + ' aircraft heard';
    const arows = document.getElementById('acrows');
    arows.innerHTML = aircraft.length
        ? aircraft.map(aircraftHtml).join('')
        : '<tr><td colspan="7" class="muted">No aircraft yet — messages appear as planes pass on the airband.</td></tr>';
}

// ---------- message log ----------
async function loadLog() {
    const count = document.getElementById('count').value;
    try {
        const rows = await (await fetch('/acarslog.json?count=' + count)).json();
        document.getElementById('rows').innerHTML = rows.length
            ? rows.map(msgHtml).join('')
            : '<tr><td colspan="8" class="muted">No messages yet.</td></tr>';
    } catch (err) {
        console.error('ACARS log load failed:', err);
    }
}

async function load() {
    try {
        applyStatus(await (await fetch('/acars.json')).json());
    } catch (err) {
        console.error('ACARS load failed:', err);
    }
    if (document.getElementById('autorefresh').checked) loadLog();
}
setInterval(() => { if (!acarsWsLive()) load(); }, 10000);
load();
document.getElementById('count').addEventListener('change', loadLog);
document.getElementById('autorefresh').addEventListener('change', load);

// ---------- WebSocket live updates ----------
let acarsSocket = null, acarsWsBackoff = 2000;
function acarsWsLive() { return acarsSocket && acarsSocket.readyState === 1; }
function sendAcarsSub() {
    try {
        acarsSocket.send('sub=acars');
        acarsSocket.send('sub=acarslog');
    } catch (e) {}
}
function connectAcarsWs() {
    try {
        const proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
        const ws = new WebSocket(proto + location.host + '/waterfall.ws');
        acarsSocket = ws;
        ws.onopen = () => { acarsWsBackoff = 2000; sendAcarsSub(); };
        ws.onmessage = ev => {
            if (typeof ev.data === 'string') return;
            const u = new Uint8Array(ev.data);
            if (u.length < 4 || u[0] !== 2) return;
            const nlen = (u[1] << 8) | u[2];
            if (u.length < 3 + nlen) return;
            const topic = new TextDecoder().decode(u.subarray(3, 3 + nlen));
            try {
                const data = JSON.parse(new TextDecoder().decode(u.subarray(3 + nlen)));
                if (topic === 'acars') applyStatus(data);
                else if (topic === 'acarslog') {
                    if (document.getElementById('autorefresh').checked) {
                        document.getElementById('rows').innerHTML = data.length
                            ? data.map(msgHtml).join('')
                            : '<tr><td colspan="8" class="muted">No messages yet.</td></tr>';
                    }
                }
            } catch (e) { console.error('WS topic ' + topic + ' failed:', e); }
        };
        ws.onclose = () => {
            acarsSocket = null;
            setTimeout(connectAcarsWs, acarsWsBackoff);
            acarsWsBackoff = Math.min(60000, acarsWsBackoff * 2);
        };
        ws.onerror = () => { try { ws.close(); } catch (e) {} };
    } catch (e) {
        acarsSocket = null;
        setTimeout(connectAcarsWs, acarsWsBackoff);
        acarsWsBackoff = Math.min(60000, acarsWsBackoff * 2);
    }
}
connectAcarsWs();
