'use strict';
// dongles.js — dongle management (add/remove), per-dongle status cards,
// role switching, collapse state, and tuning controls.

// ---------- Per-dongle collapse ----------
// ---------- Per-dongle collapse (waterfall + sidebar card) ----------
// One toggle on the waterfall head hides both the dongle's waterfall
// block and its control card; state persists per dongle serial.
function dongleCollapsed(serial) {
    try { return localStorage.getItem('dongle-collapsed-' + serial) === '1'; }
    catch (e) { return false; }
}
function applyDongleCollapse(serial) {
    const collapsed = dongleCollapsed(serial);
    const b = wfBlocks[serial];
    if (b) {
        b.block.classList.toggle('wf-block-collapsed', collapsed);
        b.collapseBtn.classList.toggle('collapsed', collapsed);
    }
}
function toggleDongleCollapse(serial) {
    try { localStorage.setItem('dongle-collapsed-' + serial, dongleCollapsed(serial) ? '0' : '1'); }
    catch (e) {}
    applyDongleCollapse(serial);
    if (wfOverlayOn) drawWfOverlay();
}

// ---------- Per-dongle options-card collapse ----------
// Independent of the block collapse above: hiding the control
// card lets its waterfall span the full width. State persists
// per dongle serial; narrow screens start collapsed so the
// waterfall keeps the full width on mobile devices (the same
// default initPanels applies to the System Status panel).
function dongleCardCollapsed(serial) {
    let v = null;
    try { v = localStorage.getItem('dongle-card-collapsed-' + serial); } catch (e) {}
    return v === '1' || (v === null && window.innerWidth < 860);
}
function applyDongleCardCollapse(serial) {
    const b = wfBlocks[serial];
    if (!b) return;
    const collapsed = dongleCardCollapsed(serial);
    b.cardHolder.style.display = collapsed ? 'none' : '';
    b.cardBtn.classList.toggle('collapsed', collapsed);
}
function toggleDongleCardCollapse(serial) {
    try {
        localStorage.setItem('dongle-card-collapsed-' + serial,
            dongleCardCollapsed(serial) ? '0' : '1');
    } catch (e) {}
    applyDongleCardCollapse(serial);
    if (wfOverlayOn) drawWfOverlay();
}

// ---------- Add / remove dongles ----------
function dongleModeChanged() {
    const mode = document.getElementById('add-dongle-mode').value;
    const usb = mode === 'usb';
    const pna = mode === 'prawntenna';
    document.getElementById('add-dongle-host').style.display = usb ? 'none' : '';
    document.getElementById('add-dongle-port').style.display = usb || pna ? 'none' : '';
    document.getElementById('add-dongle-usb').style.display = usb ? '' : 'none';
    document.getElementById('add-dongle-refresh').style.display = (usb || pna) ? '' : 'none';
    document.getElementById('add-dongle-prawntenna-list').style.display = pna ? '' : 'none';
    if (usb && document.getElementById('add-dongle-usb').options.length <= 1) fetchUsbDongles(false);
    if (pna) fetchPrawntennaDongles();
}

async function fetchPrawntennaDongles() {
    const host = document.getElementById('add-dongle-host').value.trim();
    const box = document.getElementById('add-dongle-prawntenna-list');
    if (!host) { box.innerHTML = ''; return; }
    box.innerHTML = '<div style="color:#888;">querying prawntenna manager on ' + host + ':8080 …</div>';
    try {
        const res = await fetch('/prawntenna_dongles?host=' + encodeURIComponent(host));
        const data = await res.json();
        if (!data.success) { box.innerHTML = '<div style="color:#e74c3c;">error: ' + (data.error || '?') + '</div>'; return; }
        const dongles = data.dongles || [];
        if (!dongles.length) { box.innerHTML = '<div style="color:#888;">no manager answer on ' + host + ':8080 (or no dongles)</div>'; return; }
        box.innerHTML = '';
        for (const d of dongles) {
            if (!d.published) continue;      // only published = rtl_tcp serving
            const row = document.createElement('label');
            row.style.cssText = 'display:flex;gap:6px;align-items:center;padding:2px 0;cursor:pointer;';
            const cb = document.createElement('input');
            cb.type = 'checkbox';
            cb.value = d.port;
            cb.disabled = !!d.added;
            cb.checked = !!d.added;
            const info = document.createElement('span');
            const ant = d.antenna_form
                ? ' · 🎯 ' + d.antenna_form + (d.antenna_tuned_mhz != null ? ' ' + d.antenna_tuned_mhz + ' MHz' : '')
                : '';
            info.textContent = (d.name || '?') + ' (SN ' + (d.serial || d.id || '?') + ', port ' + d.port + ')' + ant
                + (d.added ? ' — already added' : '');
            row.appendChild(cb);
            row.appendChild(info);
            box.appendChild(row);
        }
        if (!box.children.length) box.innerHTML = '<div style="color:#888;">no published dongles on ' + host + '</div>';
    } catch (e) {
        box.innerHTML = '<div style="color:#e74c3c;">receiver unreachable</div>';
    }
}

async function fetchUsbDongles(force) {
    const sel = document.getElementById('add-dongle-usb');
    try {
        const res = await fetch('/usb_dongles.json');
        const data = await res.json();
        const dongles = data.dongles || [];
        const prev = sel.value;
        sel.innerHTML = '';
        if (!dongles.length) {
            sel.innerHTML = '<option value="">no USB dongles found</option>';
        } else {
            for (const u of dongles) {
                const o = document.createElement('option');
                o.value = u.index;
                o.textContent = u.index + ' · ' + (u.name || '?')
                                + (u.serial ? ' (SN ' + u.serial + ')' : '');
                sel.appendChild(o);
            }
            if ([...sel.options].some(o => o.value === prev)) sel.value = prev;
        }
        if (force) toast(dongles.length + ' USB dongle(s) found');
    } catch (e) {
        sel.innerHTML = '<option value="">enumeration failed</option>';
    }
}

async function addDongle() {
    const mode = document.getElementById('add-dongle-mode').value;
    if (mode === 'prawntenna') {
        const host = document.getElementById('add-dongle-host').value.trim();
        const picked = [...document.querySelectorAll('#add-dongle-prawntenna-list input[type=checkbox]:checked:not(:disabled)')]
            .map(cb => cb.value);
        if (!host) { toast('Enter the prawntenna host IP first', true); return; }
        if (!picked.length) { toast('Tick at least one dongle in the list (🔄 re-queries the host)', true); return; }
        let added = 0, known = 0;
        for (const port of picked) {
            try {
                const res = await fetch('/add_dongle?host=' + encodeURIComponent(host) + '&port=' + encodeURIComponent(port));
                const data = await res.json();
                if (data.success) { if (data.created) added++; else known++; }
            } catch (e) { /* reported in the summary below */ }
        }
        toast(added + ' dongle(s) added' + (known ? ', ' + known + ' already registered' : '') + ' from ' + host);
        fetchPrawntennaDongles();
        return;
    }
    let q;
    if (mode === 'usb') {
        const idx = document.getElementById('add-dongle-usb').value;
        if (idx === '') { toast('Pick a USB dongle (refresh re-checks the ports)', true); return; }
        q = 'host=usb&port=' + encodeURIComponent(idx);
    } else {
        const host = document.getElementById('add-dongle-host').value.trim();
        const port = document.getElementById('add-dongle-port').value.trim();
        if (!host || !port) { toast('Enter the rtl_tcp server IP and port (e.g. 192.168.3.146:1234)', true); return; }
        q = 'host=' + encodeURIComponent(host) + '&port=' + encodeURIComponent(port);
    }
    try {
        const res = await fetch('/add_dongle?' + q);
        const data = await res.json();
        if (data.success) {
            document.getElementById('add-dongle-host').value = '';
            document.getElementById('add-dongle-port').value = '';
            toast(data.created ? ('Dongle ' + data.id + ' added — connecting...') : ('Dongle ' + data.id + ' is already registered'));
        } else {
            toast('Add failed: ' + (data.error || 'unknown error'), true);
        }
    } catch (e) { toast('Add failed: receiver unreachable', true); }
}
async function removeDongle(id) {
    const usb = id.startsWith('usb:');
    if (!confirm('Remove dongle ' + id + ' from the receiver? ' + (usb ? '(Its rtl_sdr reader is stopped too — re-add the index anytime.)' : '(The rtl_tcp daemon keeps running — re-add the address anytime.)'))) return;
    try {
        const res = await fetch('/remove_dongle?d=' + encodeURIComponent(id));
        const data = await res.json();
        if (data.success) toast('Dongle ' + id + ' removed');
        else toast('Remove failed: unknown dongle', true);
    } catch (e) { toast('Remove failed: receiver unreachable', true); }
}

// ---------- Per-dongle status cards ----------
function autoDemodKhz(centerMHz) {
    if (centerMHz !== null && centerMHz >= 87.5 && centerMHz <= 108) return 120;
    return 22;
}
function curDongleMHz(serial) {
    const c = dongleCards[serial];
    if (!c || !c.lastD) return null;
    // actual tuned frequency first (set by the capture thread);
    // DAB+ falls back to its block's RF frequency, then the manual
    // override, then the shared satellite tune
    if (c.lastD.tuned_mhz) return c.lastD.tuned_mhz;
    if (c.lastD.dab) return c.lastD.dab_freq_mhz || 178.352;
    if (c.lastD.manual_frequency_mhz !== null && c.lastD.manual_frequency_mhz !== undefined)
        return c.lastD.manual_frequency_mhz;
    // satellite tracker: its own sat mode's track (Meteor/ISS),
    // falling back to the shared summary frequency
    return satModeFreqs[c.lastD.sat_mode || 'meteor'] || lastSharedMHz;
}

// A dedicated role (AIS / Orbcomm / APRS / POCSAG) re-shapes a
// dongle card at runtime (the role is picked from the card's
// dropdown, so both shapes must be reachable after the card was
// built): the satellite-only controls (tuning, bandwidth, scan,
// record, demod — the dedicated capture threads feed none of
// them) hide, the dropdown follows the role, and a live-audio
// stream is dropped for the roles without audio (APRS stays
// listenable FM).
function dongleRole(d) {
    if (d.ais) return 'ais';
    if (d.orbcomm) return 'orbcomm';
    if (d.aprs) return 'aprs';
    if (d.pocsag) return 'pocsag';
    if (d.adsb) return 'adsb';
    if (d.ism) return 'ism';
    if (d.acars) return 'acars';
    if (d.dab) return 'dab';
    if (d.manual_frequency_mhz !== null && d.manual_frequency_mhz !== undefined) return 'manual';
    // the single satellite-tracking mode split into two (2026-10-25):
    // a tracker follows either the Meteor or the ISS track
    return d.sat_mode === 'iss' ? 'sat_iss' : 'sat_meteor';
}
function applyDongleRole(c, d) {
    const role = dongleRole(d);
    // Manual controls (tuning, bandwidth, scan) live in Manual
    // mode only — the dedicated roles park the dongle on their
    // band and auto tracking needs no manual input. Exception:
    // the demod selector also serves the dedicated roles (live
    // listening demod — see live_audio_demod), except DAB whose
    // audio comes from welle-cli's MP3 streams.
    const dedicated = role === 'ais' || role === 'orbcomm' || role === 'aprs' || role === 'pocsag' || role === 'adsb' || role === 'ism' || role === 'acars' || role === 'dab';
    const free = role === 'manual' ? '' : 'none';
    c.tuneRow.style.display = free;
    c.nudgeRow.style.display = free;
    c.nudgeRow2.style.display = free;
    c.tuneHint.style.display = free;
    // the direct-sampling checkbox is pointless on Blog V4/V4L:
    // they receive HF natively via the upconverter (and direct
    // sampling yields no signal there) — hide it, HF range stays
    c.dsRow.style.display = (free === '' && !/Blog V4/.test(d.usb_name || '')) ? '' : 'none';
    // the bias-tee row exists on Blog V4/V4L dongles only (they
    // have the hardware); it stays visible in every role — it
    // powers the antenna/LNA regardless of what is received
    c.biasRow.style.display = d.bias_tee_supported ? '' : 'none';
    c.bwRow.style.display = free;
    c.scanRow.style.display = free;
    c.scanRow2.style.display = free;
    c.secTune.style.display = free;
    const onSat = role === 'sat_meteor' || role === 'sat_iss';
    // the demod selector also serves the satellite roles: pick the
    // live-listening demodulation for a pass (FM, USB, ...)
    const demodCtl = (role === 'manual' || onSat || (dedicated && role !== 'dab')) ? '' : 'none';
    c.modeRow.style.display = demodCtl;
    c.secMode.style.display = demodCtl;
    c.secBw.style.display = free;
    c.secScan.style.display = free;
    c.recBtn.style.display = (onSat || role === 'manual') ? '' : 'none';
    c.listenBtn.style.display = (onSat || role === 'manual' || (dedicated && role !== 'dab')) ? '' : 'none';
    // the ISS digipeater checkbox only exists in APRS mode
    c.aprsIssRow.style.display = role === 'aprs' ? 'flex' : 'none';
    c.aprsLasarRow.style.display = role === 'aprs' ? 'flex' : 'none';
    // the auto-join checkbox matters in the dedicated roles —
    // and stays visible while the dongle is auto-joined
    // mid-pass (role flags cleared, auto_sat still set), so it
    // can be switched off again
    c.autoSatRow.style.display = (dedicated || d.auto_sat) ? 'flex' : 'none';
    if (c.roleSel._last !== role) { c.roleSel._last = role; c.roleSel.value = role; }
    c.roleLast = role;
    // the live-audio stream only drops for DAB (its audio comes
    // from welle-cli's MP3 streams, not the dongle's demod)
    if (role === 'dab' && liveAudioOn === d.id) toggleLiveAudio(d.id);
}
function ensureDongleCard(d) {
    let c = dongleCards[d.id];
    if (c) return c;
    // The card lives inside its dongle block's holder (created by
    // ensureWfBlock) — waterfall and controls belong to one container
    const col = (wfBlocks[d.id] && wfBlocks[d.id].cardHolder) || document.getElementById('wf-list');
    const card = document.createElement('div');
    card.className = 'status-item';
    // flex:1 stretches the card to line up with its waterfall block;
    // the border visually separates the dongles
    card.style.cssText = 'flex:1;display:flex;flex-direction:column;border-bottom:1px solid #0f3460;margin-bottom:8px;';
    // Identity header: connection LED, dongle name (USB name +
    // serial, else the rtl_tcp address), the source this dongle is
    // fed from, and the live tuned frequency — the waterfall block
    // head above only carries the dongle number
    const idHead = document.createElement('div');
    idHead.style.cssText = 'display:flex;align-items:center;gap:6px;';
    const idLed = document.createElement('span');
    idLed.className = 'indicator yellow';
    idLed.title = 'green = capture streaming, red = disconnected';
    const idName = document.createElement('span');
    idName.style.cssText = 'font-weight:bold;color:#e0e0e0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;';
    idName.textContent = (d.usb_name
        ? `${d.usb_name}${d.usb_serial ? ' (SN ' + d.usb_serial + ')' : ''}`
        : d.host) + (d.primary ? ' ★' : '');
    idName.title = d.primary ? 'Primary dongle — live audio and pass recordings come from it'
                             : 'Secondary dongle';
    idHead.appendChild(idLed); idHead.appendChild(idName);
    const srcLine = document.createElement('div');
    srcLine.style.cssText = 'font-size:0.75em;color:#888;margin-top:1px;';
    srcLine.textContent = d.id.startsWith('usb:')
        ? `🔌 USB device ${d.id.slice(4)} on the receiver host · ${d.tuner || 'rtl_sdr'}`
        : `📡 TCP ${d.label} · ${d.tuner || 'rtl_tcp'}`;
    srcLine.title = 'Tuner chip as reported by the rtl_tcp handshake (Blog V4/V4L recognized by USB product string — their R828D/R828S reports as R820T over I2C)';
    const freqLine = document.createElement('div');
    freqLine.style.cssText = 'margin-top:5px;font-size:1.05em;font-weight:bold;color:#53d769;';
    freqLine.textContent = '—';
    freqLine.title = 'This dongle\'s effective frequency: its manual override if set, else the shared satellite tune';
    // Small section headers structure the card: identity → signal
    // → recording → tuning → bandwidth → scan
    const mkSec = (label) => {
        const s = document.createElement('div');
        s.style.cssText = 'font-size:0.7em;color:#666;text-transform:uppercase;letter-spacing:0.06em;margin:9px 0 3px 0;border-bottom:1px solid rgba(15,52,96,0.8);padding-bottom:1px;';
        s.textContent = label;
        return s;
    };
    // Band allocation of this dongle's effective frequency (its
    // manual override if set, else the shared tune) — orientation
    // for what the waterfall is currently looking at
    const bandTxt = document.createElement('div');
    bandTxt.style.cssText = 'font-size:0.75em;color:#a8b8d8;background:rgba(15,52,96,0.5);border:1px solid #0f3460;border-radius:3px;padding:3px 5px;line-height:1.5;';
    const sigRow = document.createElement('div');
    sigRow.style.cssText = 'display:flex;align-items:center;gap:6px;margin-top:5px;font-size:0.9em;';
    const sigVal = document.createElement('span');
    sigVal.style.cssText = 'color:#e0e0e0;min-width:44px;';
    const bar = document.createElement('div');
    bar.className = 'signal-bar';
    bar.style.flex = '1';
    const sigFill = document.createElement('div');
    sigFill.className = 'signal-fill';
    sigFill.style.width = '0%';
    bar.appendChild(sigFill);
    sigRow.appendChild(sigVal); sigRow.appendChild(bar);
    const tl = document.createElement('canvas');
    tl.width = 250; tl.height = 46;
    tl.style.cssText = 'width:100%;height:46px;background:#000;border:1px solid #0f3460;border-radius:4px;margin-top:5px;';
    const recRow = document.createElement('div');
    recRow.style.cssText = 'display:flex;align-items:center;gap:6px;margin-top:5px;font-size:0.85em;';
    const recLed = document.createElement('span');
    recLed.className = 'indicator red';
    const recTxt = document.createElement('span');
    recTxt.style.cssText = 'color:#a8b8d8;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;';
    recTxt.textContent = 'Idle';
    recRow.appendChild(recLed); recRow.appendChild(recTxt);
    // Manual raw-IQ recording (/record_dongle): captures this
    // dongle's untouched baseband IQ (no audio) until stopped;
    // the finished analysis zip (raw IQ + description.json +
    // waterfall) downloads automatically. The recording line
    // above still shows the live pass WAV, if any.
    const recBtn = document.createElement('button');
    recBtn.textContent = '⏺ Record';
    recBtn.title = 'Record this dongle\'s raw baseband IQ — the analysis zip (raw IQ + description.json + waterfall) downloads when stopped';
    recBtn.style.cssText = 'flex:0 0 auto;margin-left:auto;padding:2px 8px;background:rgba(231,76,60,0.15);color:#e07890;border:1px solid #e07890;border-radius:3px;cursor:pointer;font-family:monospace;font-size:0.85em;';
    const sn_rec = d.id;
    recBtn.onclick = () => {
        const cur = !!(dongleCards[sn_rec] && dongleCards[sn_rec].lastD && dongleCards[sn_rec].lastD.manual_recording);
        fetch('/record_dongle?d=' + encodeURIComponent(sn_rec) + (cur ? '&stop=1' : ''))
            .then(r => r.json())
            .then(data => {
                if (data.success) {
                    toast(cur ? 'Stopping \u2014 finalizing the raw recording, the zip download starts in a moment'
                              : `Recording raw IQ on dongle ${d.index}${d.primary ? ' \u2605' : ''} \u2014 stop it (or wait for the cap) and the analysis zip downloads`);
                } else {
                    toast('Record failed: ' + (data.error || 'unknown error'), true);
                }
            })
            .catch(() => toast('Record failed: receiver unreachable', true));
    };
    recRow.appendChild(recBtn);
    // Manual frequency override: 1 kHz steps (input + Tune), quick
    // nudges, and Sync to rejoin the shared frequency
    const tuneRow = document.createElement('div');
    tuneRow.style.cssText = 'display:flex;gap:4px;align-items:center;margin-top:6px;';
    const dinput = document.createElement('input');
    dinput.type = 'number'; dinput.step = 'any'; dinput.min = '24'; dinput.max = '1766';
    dinput.style.cssText = 'flex:1;min-width:0;background:#0f3460;border:1px solid #53d769;color:#e0e0e0;border-radius:3px;padding:2px 4px;font-family:monospace;font-size:0.9em;';
    const dTune = document.createElement('button');
    dTune.textContent = 'Tune';
    dTune.style.cssText = 'padding:2px 8px;background:#53d769;color:#1a1a2e;border:none;border-radius:3px;cursor:pointer;font-family:monospace;font-size:0.85em;';
    tuneRow.appendChild(dinput); tuneRow.appendChild(dTune);
    const nudgeRow = document.createElement('div');
    nudgeRow.style.cssText = 'display:flex;gap:4px;margin-top:4px;';
    const mkNudge = (label) => {
        const b = document.createElement('button');
        b.textContent = label;
        b.style.cssText = 'flex:1;padding:2px 0;background:#0f3460;color:#53d769;border:1px solid #53d769;border-radius:3px;cursor:pointer;font-family:monospace;font-size:0.85em;';
        return b;
    };
    // fine steps (SSB/CW signals) + Sync to rejoin the shared tune
    const dMinus = mkNudge('−1 kHz'), dPlus = mkNudge('+1 kHz'), dSync = mkNudge('Sync');
    nudgeRow.appendChild(dMinus); nudgeRow.appendChild(dPlus); nudgeRow.appendChild(dSync);
    // coarse steps for jumping between signals across the waterfall
    const nudgeRow2 = document.createElement('div');
    nudgeRow2.style.cssText = 'display:flex;gap:4px;margin-top:4px;';
    const dM100 = mkNudge('−100 kHz'), dM10 = mkNudge('−10 kHz'),
          dP10 = mkNudge('+10 kHz'), dP100 = mkNudge('+100 kHz');
    nudgeRow2.appendChild(dM100); nudgeRow2.appendChild(dM10);
    nudgeRow2.appendChild(dP10); nudgeRow2.appendChild(dP100);
    // Recorded (demod) bandwidth: the IQ low-pass cutoff ahead of
    // the FM demod — what ends up in the WAV and live audio. Auto =
    // mode default (full band on FM broadcast, 22 kHz on satellites)
    const bwRow = document.createElement('div');
    bwRow.style.cssText = 'display:flex;gap:4px;align-items:center;margin-top:4px;font-size:0.8em;';
    // Free-entry field: any 1-120 kHz value (Enter or Set applies),
    // empty = auto. Datalist offers the log-scale presets.
    const bwInput = document.createElement('input');
    bwInput.type = 'text'; bwInput.inputMode = 'decimal';
    bwInput.placeholder = 'auto';
    bwInput.style.cssText = 'flex:1;min-width:0;background:#0f3460;border:1px solid #53d769;color:#e0e0e0;border-radius:3px;padding:2px 4px;font-family:monospace;font-size:0.9em;text-align:center;';
    bwInput.setAttribute('list', 'bw-presets');
    const bwList = document.createElement('datalist');
    bwList.id = 'bw-presets';
    for (const v of [1, 2, 5, 10, 20, 50, 100, 120]) {
        const o = document.createElement('option');
        o.value = String(v); o.label = v + ' kHz';
        bwList.appendChild(o);
    }
    const bwSet = document.createElement('button');
    bwSet.textContent = 'Set';
    bwSet.style.cssText = 'flex:0 0 auto;padding:2px 8px;background:#53d769;color:#1a1a2e;border:none;border-radius:3px;cursor:pointer;font-family:monospace;font-size:0.85em;';
    const sn_bw = d.id;
    const doBwSet = () => {
        const raw = bwInput.value.trim().toLowerCase();
        const val = (raw === '' || raw === 'auto') ? 'auto' : raw;
        fetch('/tune_dongle?d=' + encodeURIComponent(sn_bw) + '&bw=' + encodeURIComponent(val))
            .then(r => r.json())
            .then(data => {
                if (data.success) {
                    bwInput._typedAt = 0;
                    // draw the new geometry immediately — the 200 ms
                    // poll would confirm it a moment later anyway
                    const c = dongleCards[sn_bw];
                    if (c && c.lastD) c.lastD.manual_bw_khz = val === 'auto' ? null : parseFloat(val);
                    if (wfOverlayOn) drawWfOverlay();
                    toast(val === 'auto'
                        ? `Demod bandwidth of dongle ${d.index}${d.primary ? ' ★' : ''} back to auto`
                        : `Dongle ${d.index}${d.primary ? ' ★' : ''} now records ±${val} kHz`);
                } else {
                    toast(`Bandwidth change failed: ${data.error || 'unknown error'}`, true);
                }
            })
            .catch(() => toast('Bandwidth change failed: receiver unreachable', true));
    };
    bwSet.onclick = doBwSet;
    bwInput.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); doBwSet(); } });
    bwInput.addEventListener('input', () => { bwInput._typedAt = Date.now(); });
    // Fit: measure the signal on the current tune (live spectrum)
    // and size the recorded bandwidth to it, so the WAV/live audio
    // band is neither too wide (noise) nor too narrow (clips it)
    const bwFit = document.createElement('button');
    bwFit.textContent = 'Fit';
    bwFit.title = 'Measure the signal on the current tune and fit the recorded bandwidth to it';
    bwFit.style.cssText = 'flex:0 0 auto;padding:2px 8px;background:#0f3460;color:#53d769;border:1px solid #53d769;border-radius:3px;cursor:pointer;font-family:monospace;font-size:0.85em;';
    const sn_fit = d.id;
    bwFit.onclick = () => {
        bwFit.disabled = true;
        fetch('/fit_bw?d=' + encodeURIComponent(sn_fit))
            .then(r => r.json())
            .then(data => {
                bwFit.disabled = false;
                if (data.success) {
                    const c = dongleCards[sn_fit];
                    if (c && c.lastD) c.lastD.manual_bw_khz = data.bw_khz;
                    if (c && c.bwInput) c.bwInput._typedAt = 0;
                    if (wfOverlayOn) drawWfOverlay();
                    toast('Signal ' + data.width_khz + ' kHz wide \u2192 dongle records \u00b1' + data.bw_khz + ' kHz');
                } else {
                    toast('Bandwidth fit failed: ' + (data.error || 'unknown error'), true);
                }
            })
            .catch(() => { bwFit.disabled = false; toast('Bandwidth fit failed: receiver unreachable', true); });
    };
    bwRow.appendChild(bwInput); bwRow.appendChild(bwSet); bwRow.appendChild(bwFit); bwRow.appendChild(bwList);
    // Demodulator mode: what the capture thread demodulates into
    // the live audio and the WAV. Auto = FM everywhere except the
    // airband (118-137 MHz) which demodulates AM.
    const modeRow = document.createElement('div');
    modeRow.style.cssText = 'display:flex;gap:4px;align-items:center;margin-top:4px;font-size:0.85em;';
    const modeSel = document.createElement('select');
    modeSel.style.cssText = 'flex:1;min-width:0;background:#0f3460;border:1px solid #53d769;color:#e0e0e0;border-radius:3px;padding:2px 4px;font-family:monospace;font-size:0.9em;cursor:pointer;';
    modeSel.title = 'Demodulator for live audio and recordings';
    for (const [val, label] of [['auto', 'Auto'], ['fm', 'FM'], ['am', 'AM'],
                                ['usb', 'USB'], ['lsb', 'LSB'], ['cw', 'CW']]) {
        const o = document.createElement('option');
        o.value = val; o.textContent = label;
        modeSel.appendChild(o);
    }
    const modeHint = document.createElement('span');
    modeHint.style.cssText = 'flex:0 0 auto;color:#888;font-size:0.9em;';
    modeRow.appendChild(modeSel); modeRow.appendChild(modeHint);
    const sn_mode = d.id;
    modeSel.addEventListener('change', () => {
        const v = modeSel.value;
        fetch('/tune_dongle?d=' + encodeURIComponent(sn_mode) + '&mode=' + v)
            .then(r => r.json())
            .then(data => {
                if (data.success) {
                    toast(v === 'auto' ? '🎙 Demod back to auto' : '🎙 Demod mode: ' + v.toUpperCase());
                } else {
                    toast('Mode change failed: ' + (data.error || 'unknown error'), true);
                }
            })
            .catch(() => toast('Mode change failed: receiver unreachable', true));
    });
    // Frequency scan: sweep this dongle start\u2192end and park it
    // on the next strong signal (/scan_dongle; see scan.py). The
    // button doubles as Stop while a scan runs; the status line
    // below shows live progress from dongles.json.
    const scanRow = document.createElement('div');
    scanRow.style.cssText = 'display:flex;gap:4px;align-items:center;margin-top:6px;';
    const mkScanInput = () => {
        const i = document.createElement('input');
        i.type = 'number'; i.step = 'any'; i.min = '24'; i.max = '1766';
        i.style.cssText = 'flex:1;min-width:0;background:#0f3460;border:1px solid #53d769;color:#e0e0e0;border-radius:3px;padding:2px 4px;font-family:monospace;font-size:0.85em;';
        i.addEventListener('input', () => { i._typedAt = Date.now(); });
        i.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); doScanToggle(); } });
        return i;
    };
    const scanFrom = mkScanInput(); scanFrom.title = 'scan start (MHz)';
    const scanTo = mkScanInput(); scanTo.title = 'scan end (MHz)';
    const scanArrow = document.createElement('span');
    scanArrow.textContent = '\u2192';
    scanArrow.style.cssText = 'color:#888;flex:0 0 auto;';
    const scanBtn = document.createElement('button');
    scanBtn.textContent = '\uD83D\uDD0D Scan';
    scanBtn.title = 'Sweep this dongle and stop on the next strong signal';
    scanBtn.style.cssText = 'flex:0 0 auto;padding:2px 8px;background:#53d769;color:#1a1a2e;border:none;border-radius:3px;cursor:pointer;font-family:monospace;font-size:0.85em;';
    scanRow.appendChild(scanFrom); scanRow.appendChild(scanArrow); scanRow.appendChild(scanTo); scanRow.appendChild(scanBtn);
    const scanRow2 = document.createElement('div');
    scanRow2.style.cssText = 'display:flex;gap:4px;align-items:center;margin-top:4px;font-size:0.8em;';
    const scanStep = document.createElement('input');
    scanStep.type = 'text'; scanStep.inputMode = 'decimal';
    scanStep.placeholder = '200';
    scanStep.title = 'step width in kHz (20-400)';
    scanStep.style.cssText = 'flex:0 0 40px;min-width:0;background:#0f3460;border:1px solid #53d769;color:#e0e0e0;border-radius:3px;padding:2px 4px;font-family:monospace;font-size:0.9em;text-align:center;';
    scanStep.addEventListener('input', () => { scanStep._typedAt = Date.now(); });
    scanStep.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); doScanToggle(); } });
    const scanStepLbl = document.createElement('span');
    scanStepLbl.textContent = 'kHz step';
    scanStepLbl.style.cssText = 'color:#888;flex:0 0 auto;';
    const scanTxt = document.createElement('span');
    scanTxt.style.cssText = 'flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:#a8b8d8;';
    scanRow2.appendChild(scanStep); scanRow2.appendChild(scanStepLbl); scanRow2.appendChild(scanTxt);
    const sn_scan = d.id;
    const doScanToggle = () => {
        const cur = (dongleCards[sn_scan] && dongleCards[sn_scan].lastD && dongleCards[sn_scan].lastD.scan) || null;
        if (cur && cur.active) {
            fetch('/scan_dongle?d=' + encodeURIComponent(sn_scan) + '&stop=1')
                .then(r => r.json())
                .then(data => { if (data.success) toast('Scan stopping \u2014 dongle stays parked at the current frequency (Sync rejoins tracking)'); })
                .catch(() => toast('Scan stop failed: receiver unreachable', true));
            return;
        }
        const from = parseFloat(scanFrom.value), to = parseFloat(scanTo.value);
        if (isNaN(from) || isNaN(to)) { toast('Enter scan start and end frequencies in MHz (24-1766)', true); return; }
        if (from === to) { toast('Scan start and end must differ', true); return; }
        const step = parseFloat(scanStep.value) || 200;
        fetch('/scan_dongle?d=' + encodeURIComponent(sn_scan)
                + '&start=' + encodeURIComponent(from) + '&end=' + encodeURIComponent(to)
                + '&step=' + encodeURIComponent(step))
            .then(r => r.json())
            .then(data => {
                if (data.success) {
                    toast('Scanning dongle ' + d.index + (d.primary ? ' \u2605' : '') + ': ' + from + ' \u2192 ' + to + ' MHz \u2014 stops on the next strong signal');
                } else {
                    toast('Scan failed: ' + (data.error || 'unknown error'), true);
                }
            })
            .catch(() => toast('Scan failed: receiver unreachable', true));
    };
    scanBtn.onclick = doScanToggle;
    const sn_t = d.id;
    const tuneD = (mhz) => fetch('/tune_dongle?d=' + encodeURIComponent(sn_t) + '&f=' + mhz);
    // Read the input IMMEDIATELY: clicking Tune blurs the field on
    // mousedown, and the 200 ms status poll may overwrite the typed
    // value with the current frequency before the click handler runs
    // (the tune then went nowhere and looked dead)
    const doTune = () => {
        const v = parseFloat(dinput.value);
        const ds = !!(c && c.lastD && c.lastD.direct_sample);
        const hf = ds || /Blog V4/.test((c && c.lastD && c.lastD.usb_name) || '');
        if (isNaN(v)) { toast('Enter a frequency in MHz (' + (hf ? '0.5-1766 (HF + tuner)' : '24-1766') + ')', true); return; }
        tuneD(v.toFixed(4))
            .then(r => r.json())
            .then(data => {
                if (data.success) {
                    dinput._typedAt = 0;
                    toast(`Tuned dongle ${d.index}${d.primary ? ' ★' : ''} to ${v.toFixed(4)} MHz — Sync on its card to rejoin`);
                } else {
                    toast(`Tune failed: ${data.error || 'unknown error'}`, true);
                }
            })
            .catch(() => toast('Tune failed: receiver unreachable', true));
    };
    dTune.onclick = doTune;
    dinput.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); doTune(); } });
    dinput.addEventListener('input', () => { dinput._typedAt = Date.now(); });
    const nudge = (delta) => {
        const cur = curDongleMHz(sn_t);
        if (cur !== null) tuneD((cur + delta).toFixed(4));
    };
    dMinus.onclick = () => nudge(-0.001);
    dPlus.onclick = () => nudge(0.001);
    dSync.onclick = () => tuneD('auto');
    dM100.onclick = () => nudge(-0.1);
    dM10.onclick = () => nudge(-0.01);
    dP10.onclick = () => nudge(0.01);
    dP100.onclick = () => nudge(0.1);
    // Peak: tune to the strongest bin of the latest waterfall row
    // inside the current zoom view — the quickest way to jump onto
    // a signal visible in this dongle's waterfall
    const peakBtn = document.createElement('button');
    peakBtn.textContent = '🎯 Peak';
    peakBtn.title = 'Tune this dongle to the strongest signal in the current waterfall view';
    peakBtn.style.cssText = 'flex:0 0 auto;padding:2px 8px;background:#0f3460;color:#f39c12;border:1px solid #f39c12;border-radius:3px;cursor:pointer;font-family:monospace;font-size:0.85em;';
    peakBtn.onclick = () => {
        const b = wfBlocks[sn_t];
        if (!b || b.centerMHz === null || !b.dbLatest || !b.dbLatest.db) {
            toast('No waterfall data yet for this dongle', true);
            return;
        }
        const srcBin = wfSrcBin(b);
        let bestX = 0, bestDb = -Infinity;
        for (let x = 0; x < WF_WIDTH; x++) {
            const v = b.dbLatest.db[srcBin(x)];
            if (v > bestDb) { bestDb = v; bestX = x; }
        }
        const frac = (bestX + 0.5) / WF_WIDTH;
        const mhz = b.centerMHz + ((b.zoomOffKHz || 0) + (frac - 0.5) * wfSpanKhz(b)) / 1000;
        dinput.value = mhz.toFixed(4);
        dinput._typedAt = Date.now();
        doTune();
    };
    tuneRow.appendChild(peakBtn);
    // discoverability hint for the waterfall's own tuning gestures
    const tuneHint = document.createElement('div');
    tuneHint.style.cssText = 'font-size:0.7em;color:#666;margin-top:3px;';
    tuneHint.textContent = '💡 click the waterfall to tune there · drag across a signal to set frequency + recorded band';
    // Direct sampling checkbox (manual section): bypasses the
    // R820T tuner (rtl_tcp cmd 0x09, Q-ADC) so the dongle receives
    // HF below 24 MHz — the tune field then accepts 0.5-1766 MHz (HF + tuner)
    // (at 2.4 Msps the baseband spans 0-2.4 MHz, higher HF
    // aliases into it). Shown in Manual mode only; the checkbox
    // state mirrors d.direct_sample from dongles.json
    const dsRow = document.createElement('label');
    dsRow.style.cssText = 'display:none;align-items:center;width:100%;margin-top:4px;padding:3px 10px;background:#0f2233;color:#a8b8d8;border:1px solid #1a3a5c;border-radius:3px;cursor:pointer;font-family:monospace;font-size:0.82em;box-sizing:border-box;';
    dsRow.title = 'Direct sampling (Q-ADC): the tuner is bypassed and the RTL2832U samples the antenna directly — receive HF below the R820T\'s 24 MHz floor. Tune range becomes 0.5-1766 MHz (below 24 MHz direct, above via the tuner); at 2.4 Msps the waterfall shows 0-2.4 MHz and higher HF aliases into it (mod 2.4 MHz)';
    const dsBox = document.createElement('input');
    dsBox.type = 'checkbox';
    dsBox.style.cssText = 'accent-color:#f39c12;margin-right:6px;';
    const dsTxt = document.createElement('span');
    dsTxt.textContent = '⚡ Direct sampling (HF below 24 MHz)';
    dsRow.appendChild(dsBox); dsRow.appendChild(dsTxt);
    dsBox.onchange = () => {
        const on = dsBox.checked;
        fetch('/direct_sample_dongle?d=' + encodeURIComponent(d.id) + '&on=' + (on ? 1 : 0))
            .then(r => r.json())
            .then(data => {
                if (data.success) {
                    toast(on ? '⚡ Direct sampling ON — HF tunes below 24 MHz use Q-ADC, above 24 MHz the tuner (range 0.5-1766 MHz)'
                             : '⚡ Direct sampling OFF — back to the R820T tuner (24-1766 MHz)');
                } else {
                    dsBox.checked = !on;
                    toast('Direct sampling switch failed: ' + (data.error || 'unknown error'), true);
                }
            })
            .catch(() => { dsBox.checked = !on; toast('Direct sampling switch failed: receiver unreachable', true); });
    };
    // Bias-tee checkbox (manual section, Blog V4/V4L dongles
    // only): powers an LNA / active antenna over the coax via
    // rtl_tcp command 0x0e (rtlsdrblog fork rtl_tcp on the dongle
    // host). State mirrors d.bias_tee from dongles.json; the row
    // only shows for dongles that support it (d.bias_tee_supported)
    const biasRow = document.createElement('label');
    biasRow.style.cssText = 'display:none;align-items:center;width:100%;margin-top:4px;padding:3px 10px;background:#0f2233;color:#a8b8d8;border:1px solid #1a3a5c;border-radius:3px;cursor:pointer;font-family:monospace;font-size:0.82em;box-sizing:border-box;';
    biasRow.title = 'Bias tee (RTL-SDR Blog V4/V4L): puts 4.5 V (max 180 mA) on the antenna connector to power an LNA or active antenna. WARNING: do not enable with a DC-short antenna — it can be damaged. A red LED by the SMA port lights when active';
    const biasBox = document.createElement('input');
    biasBox.type = 'checkbox';
    biasBox.style.cssText = 'accent-color:#f39c12;margin-right:6px;';
    const biasTxt = document.createElement('span');
    biasTxt.textContent = '🔋 Bias tee (power antenna/LNA)';
    biasRow.appendChild(biasBox); biasRow.appendChild(biasTxt);
    biasBox.onchange = () => {
        const on = biasBox.checked;
        if (on) {
            // Double confirmation before putting 4.5 V on the antenna
            // port (V4/V4L bias tee, max 180 mA): a DC-shorted antenna
            // without an LNA in line can be damaged (rtl-sdr.com V4L
            // guide warning)
            const ok1 = confirm('⚠️ Bias tee ON puts 4.5 V (max 180 mA) on the antenna connector.\n\n' +
                'Only enable it with an LNA / active antenna connected — a DC-short antenna can be damaged.\n\nProceed?');
            const ok2 = ok1 && confirm('⚠️ Really turn the bias tee ON?\n\n' +
                'Check again: is the antenna path DC-short safe (LNA or active antenna, not a plain short)?');
            if (!ok2) {
                biasBox.checked = false;
                return;
            }
        }
        fetch('/bias_dongle?d=' + encodeURIComponent(d.id) + '&on=' + (on ? 1 : 0))
            .then(r => r.json())
            .then(data => {
                if (data.success) {
                    toast(on ? '🔋 Bias tee ON — antenna/LNA powered over the coax'
                             : '🔋 Bias tee OFF');
                } else {
                    biasBox.checked = !on;
                    toast('Bias tee switch failed: ' + (data.error || 'unknown error'), true);
                }
            })
            .catch(() => { biasBox.checked = !on; toast('Bias tee switch failed: receiver unreachable', true); });
    };
    // Tuning/adjustments infobox (per-dongle correction from the
    // server + the shared offset/gain settings). margin-top:auto
    // pins it (with the Listen button) to the card bottom, against
    // the divider that separates this dongle from the next.
    const info = document.createElement('div');
    info.style.cssText = 'margin-top:auto;font-size:0.75em;color:#888;background:rgba(15,52,96,0.5);border:1px solid #0f3460;border-radius:3px;padding:3px 5px;line-height:1.5;';
    const listenBtn = document.createElement('button');
    listenBtn.style.cssText = 'width:100%;margin-top:5px;padding:4px 10px;background:#0f3460;color:#53d769;border:1px solid #53d769;border-radius:3px;cursor:pointer;font-family:monospace;font-size:0.9em;';
    listenBtn.textContent = '🔊 Listen';
    const sn_card = d.id;
    listenBtn.onclick = () => toggleLiveAudio(sn_card);
    card.appendChild(idHead);
    card.appendChild(srcLine);
    card.appendChild(freqLine);
    card.appendChild(bandTxt);
    card.appendChild(sigRow);
    card.appendChild(tl);
    const secRec = mkSec('Recording');
    card.appendChild(secRec); card.appendChild(recRow);
    const secTune = mkSec('Tuning');
    card.appendChild(secTune); card.appendChild(tuneRow);
    card.appendChild(nudgeRow); card.appendChild(nudgeRow2); card.appendChild(tuneHint); card.appendChild(dsRow); card.appendChild(biasRow);
    const secMode = mkSec('Demodulator');
    card.appendChild(secMode); card.appendChild(modeRow);
    const secBw = mkSec('Recorded bandwidth');
    card.appendChild(secBw); card.appendChild(bwRow);
    const secScan = mkSec('Frequency scan');
    card.appendChild(secScan); card.appendChild(scanRow); card.appendChild(scanRow2);
    const removeBtn = document.createElement('button');
    removeBtn.style.cssText = 'width:100%;margin-top:4px;padding:3px 10px;background:rgba(231,76,60,0.15);color:#e07890;border:1px solid #e07890;border-radius:3px;cursor:pointer;font-family:monospace;font-size:0.85em;';
    removeBtn.textContent = '\u2715 Remove dongle';
    removeBtn.title = 'Unregister this rtl_tcp dongle from the receiver';
    removeBtn.onclick = () => removeDongle(d.id);
    // Role dropdown: what this dongle is dedicated to. The four
    // dedicated roles park the dongle on their band and decode it
    // (the capture thread restarts in the new role server-side);
    // "Satellites" returns it to auto tracking. One select
    // instead of four full-width buttons.
    const roleSel = document.createElement('select');
    roleSel.style.cssText = 'width:100%;margin-top:4px;background:#0f3460;color:#4da6ff;border:1px solid #4da6ff;border-radius:3px;padding:3px 6px;font-family:monospace;font-size:0.85em;cursor:pointer;';
    roleSel.title = 'What this dongle listens for';
    const ROLE_OPTS = [
        ['sat_meteor', '🛰 Satellites — Meteor tracking'],
        ['sat_iss',    '🛰 Satellites — ISS tracking'],
        ['manual',  '📻 Manual — free tuning'],
        ['ais',     '🚢 AIS — ship traffic'],
        ['orbcomm', '🛰 Orbcomm — satellite IoT'],
        ['aprs',    '📡 APRS — packet radio'],
        ['pocsag',  '📟 POCSAG — paging'],
        ['ism',     '🌡 ISM — 433 MHz sensors'],
        ['adsb',    '✈️ ADS-B — aircraft'],
        ['acars',   '🛩 ACARS — aircraft messages'],
        ['dab',     '📻 DAB+ — broadcast radio'],
    ];
    for (const [rv, rt] of ROLE_OPTS) {
        const o = document.createElement('option');
        o.value = rv; o.textContent = rt;
        roleSel.appendChild(o);
    }
    const ROLE_ENDPOINT = {
        ais: 'ais_dongle', orbcomm: 'orbcomm_dongle',
        aprs: 'aprs_dongle', pocsag: 'pocsag_dongle',
        adsb: 'adsb_dongle', ism: 'ism_dongle', acars: 'acars_dongle',
        dab: 'dab_dongle',
    };
    const ROLE_TOAST = {
        sat_meteor: '🛰 Meteor tracking — this dongle follows the Meteor-M LRPT passes (137.9 MHz)',
        sat_iss: '🛰 ISS tracking — this dongle follows the ISS passes (437.55 MHz)',
        manual: '📻 Manual mode — tune this dongle freely (frequency + bandwidth)',
        ais: '🚢 Switching this dongle to AIS — ship traffic decoded live',
        orbcomm: '🛰 Switching this dongle to Orbcomm — satellite IoT downlink decoded live',
        aprs: '📡 Switching this dongle to APRS — ham packet radio decoded live',
        pocsag: '📟 Switching this dongle to POCSAG — paging channels decoded live',
        ism: '🌡 Switching this dongle to ISM — sensor telemetry decoded live',
        adsb: '✈️ Switching this dongle to ADS-B — aircraft decoded live',
        acars: '🛩 Switching this dongle to ACARS — aircraft messages decoded live',
        dab: '📻 Switching this dongle to DAB+ — broadcast radio decoded live',
    };
    roleSel.addEventListener('change', () => {
        const want = roleSel.value;
        const ld = c.lastD || {};
        const cur = dongleRole(ld);
        if (want === cur) return;
        const id = encodeURIComponent(d.id);
        const DED = ['ais', 'orbcomm', 'aprs', 'pocsag', 'adsb', 'ism', 'acars', 'dab'];
        // The requests, in order: leaving a dedicated role turns
        // it off; "Manual" parks the dongle at its current
        // frequency (detaching it from the scheduler);
        // "Satellites" also clears a parked manual frequency so
        // the dongle really rejoins auto tracking
        // Page-RELATIVE urls (no leading slash): through the nginx
    // prefix proxy (prawntenna2.derusi.de/prawnceiver/) the
    // browser resolves them against /prawnceiver/, and the
    // sub_filter only rewrites literal fetch('/ strings - these
    // are built into a variable, so the leading slash would send
    // them to the bare root and 404 (observed 2026-10-17: the
    // role dropdown was dead through the proxy)
    const urls = [];
        if (DED.indexOf(cur) >= 0) urls.push(ROLE_ENDPOINT[cur] + '?d=' + id + '&on=0');
        if (want === 'manual') {
            const f = curDongleMHz(d.id);
            if (f === null) { toast('Role switch failed: no frequency to park on', true); roleSel.value = cur; return; }
            urls.push('tune_dongle?d=' + id + '&f=' + f.toFixed(4));
        } else if (want.indexOf('sat_') === 0) {
            // Meteor/ISS tracking: detach a parked manual override,
            // then set the dongle's tracking mode (idempotent —
            // switching between the two modes is this one call)
            if (ld.manual_frequency_mhz !== null && ld.manual_frequency_mhz !== undefined) {
                urls.push('tune_dongle?d=' + id + '&f=auto');
            }
            urls.push('sat_mode?d=' + id + '&mode=' + want.slice(4));
        }
        if (DED.indexOf(want) >= 0) urls.push(ROLE_ENDPOINT[want] + '?d=' + id + '&on=1');
        const fail = (msg) => { toast('Role switch failed: ' + msg, true); roleSel.value = cur; };
        const run = (i) => {
            if (i >= urls.length) {
                toast(ROLE_TOAST[want] || '🛰 Dongle rejoined satellite tracking');
                return;
            }
            fetch(urls[i])
                .then(r => r.json())
                .then(data => { data.success ? run(i + 1) : fail(data.error || 'unknown error'); })
                .catch(() => fail('receiver unreachable'));
        };
        run(0);
    });
    // Auto-join checkbox (shown by
    // applyDongleRole in the dedicated roles): while this dongle
    // listens for AIS/ADS-B/..., it leaves that role when a
    // satellite pass starts — tuning to the pass and recording
    // like any tracker — and returns to the role after set.
    // The checkbox state itself mirrors d.auto_sat from
    // dongles.json
    const autoSatRow = document.createElement('label');
    autoSatRow.style.cssText = 'display:none;align-items:center;width:100%;margin-top:4px;padding:3px 10px;background:#0f2233;color:#a8b8d8;border:1px solid #1a3a5c;border-radius:3px;cursor:pointer;font-family:monospace;font-size:0.82em;box-sizing:border-box;';
    autoSatRow.title = 'Join satellite passes automatically: while this dongle listens in a dedicated role (AIS/ADS-B/...), it leaves that role when a pass starts and returns to it after set — no effect while it tracks the satellites';
    const autoSatBox = document.createElement('input');
    autoSatBox.type = 'checkbox';
    autoSatBox.style.cssText = 'accent-color:#53d769;margin-right:6px;';
    const autoSatTxt = document.createElement('span');
    autoSatTxt.textContent = '🛰 Auto-join satellite passes';
    autoSatRow.appendChild(autoSatBox); autoSatRow.appendChild(autoSatTxt);
    autoSatBox.onchange = () => {
        const on = autoSatBox.checked;
        fetch('/auto_sat_dongle?d=' + encodeURIComponent(d.id) + '&on=' + (on ? 1 : 0))
            .then(r => r.json())
            .then(data => {
                if (data.success) {
                    toast(on ? '🛰 Auto-join ON — this dongle leaves its decode role during passes and returns after set'
                             : '🛰 Auto-join OFF — this dongle stays in its role');
                } else {
                    autoSatBox.checked = !on;
                    toast('Auto-join switch failed: ' + (data.error || 'unknown error'), true);
                }
            })
            .catch(() => { autoSatBox.checked = !on; toast('Auto-join switch failed: receiver unreachable', true); });
    };
    // ISS digipeater checkbox (APRS mode only, shown by
    // applyDongleRole): retunes the APRS channel from the
    // 144.800 MHz DL simplex channel to the ISS (Zarya)
    // digipeater on 145.825 MHz — server-side the capture
    // thread restarts with the new tune. The checkbox state
    // itself mirrors d.aprs_iss from dongles.json
    const aprsIssRow = document.createElement('label');
    aprsIssRow.style.cssText = 'display:none;align-items:center;width:100%;margin-top:4px;padding:3px 10px;background:#0f2233;color:#a8b8d8;border:1px solid #1a3a5c;border-radius:3px;cursor:pointer;font-family:monospace;font-size:0.82em;box-sizing:border-box;';
    aprsIssRow.title = 'While this dongle listens for APRS: tune to the ISS (Zarya) digipeater on 145.825 MHz instead of the 144.800 MHz simplex channel — frames relayed through the ISS show up during passes';
    const aprsIssBox = document.createElement('input');
    aprsIssBox.type = 'checkbox';
    aprsIssBox.style.cssText = 'accent-color:#53d769;margin-right:6px;';
    const aprsIssTxt = document.createElement('span');
    aprsIssTxt.textContent = '🛰 ISS digipeater (145.825 MHz)';
    aprsIssRow.appendChild(aprsIssBox); aprsIssRow.appendChild(aprsIssTxt);
    // LASARsat digipeater checkbox (APRS mode only): retunes to
    // 436.925 MHz and swaps the demod to GFSK 9600 (G3RUH) —
    // LASARsat relays APRS frames during passes. Mutually
    // exclusive with the ISS checkbox (server-side the flags
    // clear each other; both boxes mirror dongles.json)
    const aprsLasarRow = document.createElement('label');
    aprsLasarRow.style.cssText = 'display:none;align-items:center;width:100%;margin-top:4px;padding:3px 10px;background:#0f2233;color:#a8b8d8;border:1px solid #1a3a5c;border-radius:3px;cursor:pointer;font-family:monospace;font-size:0.82em;box-sizing:border-box;';
    aprsLasarRow.title = 'While this dongle listens for APRS: tune to the LASARsat digipeater on 436.925 MHz instead — GFSK 9600 (not Bell 202), frames relayed through the Czech LASARsat CubeSat show up during passes';
    const aprsLasarBox = document.createElement('input');
    aprsLasarBox.type = 'checkbox';
    aprsLasarBox.style.cssText = 'accent-color:#53d769;margin-right:6px;';
    const aprsLasarTxt = document.createElement('span');
    aprsLasarTxt.textContent = '🛰 LASARsat digipeater (436.925 MHz, GFSK 9k6)';
    aprsLasarRow.appendChild(aprsLasarBox); aprsLasarRow.appendChild(aprsLasarTxt);
    aprsLasarBox.onchange = () => {
        const on = aprsLasarBox.checked;
        fetch('/aprs_lasar?d=' + encodeURIComponent(d.id) + '&on=' + (on ? 1 : 0))
            .then(r => r.json())
            .then(data => {
                if (data.success) {
                    toast(on ? '🛰 APRS channel -> 436.925 MHz (LASARsat digipeater, GFSK 9600) — retuning'
                             : '📡 APRS channel -> 144.800 MHz (DL simplex) — retuning');
                } else {
                    aprsLasarBox.checked = !on;
                    toast('LASARsat switch failed: ' + (data.error || 'unknown error'), true);
                }
            })
            .catch(() => { aprsLasarBox.checked = !on; toast('LASARsat switch failed: receiver unreachable', true); });
    };
    aprsIssBox.onchange = () => {
        const on = aprsIssBox.checked;
        fetch('/aprs_iss?d=' + encodeURIComponent(d.id) + '&on=' + (on ? 1 : 0))
            .then(r => r.json())
            .then(data => {
                if (data.success) {
                    toast(on ? '🛰 APRS channel -> 145.825 MHz (ISS digipeater) — retuning'
                             : '📡 APRS channel -> 144.800 MHz (DL simplex) — retuning');
                } else {
                    aprsIssBox.checked = !on;
                    toast('ISS switch failed: ' + (data.error || 'unknown error'), true);
                }
            })
            .catch(() => { aprsIssBox.checked = !on; toast('ISS switch failed: receiver unreachable', true); });
    };
    // Pause/Play: temporarily stops this dongle's capture thread —
    // two dongles recording at once can overload the dongle host's
    // shared USB bus. The dongle stays registered; Play restarts it.
    const pauseBtn = document.createElement('button');
    pauseBtn.style.cssText = 'width:100%;margin-top:4px;padding:3px 10px;background:#0f3460;color:#4da6ff;border:1px solid #4da6ff;border-radius:3px;cursor:pointer;font-family:monospace;font-size:0.85em;';
    pauseBtn.title = 'Temporarily stop this dongle\'s capture — frees the dongle host\'s USB bandwidth (two dongles recording at once overload it). Play restarts the capture.';
    pauseBtn.onclick = () => {
        const on = !(c.lastD && c.lastD.paused);
        fetch('/pause_dongle?d=' + encodeURIComponent(d.id) + '&on=' + (on ? 1 : 0))
            .then(r => r.json())
            .then(data => {
                if (data.success) {
                    toast(on ? '⏸ Paused — capture stopped, USB bandwidth freed'
                             : '▶ Play — capture restarting');
                } else {
                    toast('Pause failed: ' + (data.error || 'unknown error'), true);
                }
            })
            .catch(() => toast('Pause failed: receiver unreachable', true));
    };
    // Tuner gain mode toggle: AGC (the tuner's own automatic gain
    // control) vs the calibrated fixed gain (SDR_DONGLE_GAIN).
    // The state mirrors d.gain_auto from dongles.json (the click
    // flips it server-side; the poll confirms it back).
    const gainBtn = document.createElement('button');
    gainBtn.style.cssText = 'width:100%;margin-top:4px;padding:3px 10px;background:#0f3460;color:#4da6ff;border:1px solid #4da6ff;border-radius:3px;cursor:pointer;font-family:monospace;font-size:0.85em;';
    gainBtn.title = 'Toggle the tuner gain between AGC (automatic) and the calibrated fixed gain';
    gainBtn.textContent = '📶 Gain: fixed (calibrated)';   // replaced by the poll once dongles.json arrives
    gainBtn.onclick = () => {
        const next = c.lastD && c.lastD.gain_auto ? 0 : 1;
        fetch('/gain_dongle?d=' + encodeURIComponent(d.id) + '&on=' + (next ? 1 : 0))
            .then(r => r.json())
            .then(data => {
                if (!data.success) toast('Gain switch failed: ' + (data.error || 'unknown error'), true);
            })
            .catch(() => toast('Gain switch failed: receiver unreachable', true));
    };
    card.appendChild(info); card.appendChild(listenBtn); card.appendChild(roleSel); card.appendChild(gainBtn); card.appendChild(autoSatRow); card.appendChild(aprsIssRow); card.appendChild(aprsLasarRow); card.appendChild(pauseBtn); card.appendChild(removeBtn);
    col.appendChild(card);
    c = dongleCards[d.id] = {
        cardEl: card,
        sigVal, sigFill, tlCtx: tl.getContext('2d'),
        hist: [], recLed, recTxt, recBtn, info, listenBtn, roleSel, gainBtn, autoSatRow, autoSatBox, aprsIssRow, aprsIssBox, aprsLasarRow, aprsLasarBox, pauseBtn, dinput, lastD: d, lastHistTs: 0,
        bandTxt, bwInput, tuneRow, nudgeRow, nudgeRow2, tuneHint, dsRow, dsBox, biasRow, biasBox, bwRow, scanRow, scanRow2, scanFrom, scanTo, scanStep, scanBtn, scanTxt,
        idLed, freqLine, secTune, secMode, secBw, secScan, modeRow, modeSel, modeHint,
    };
    applyDongleRole(c, d);
    return c;
}

function drawCardTimeline(c) {
    const ctx = c.tlCtx, w = 250, h = 46;
    ctx.fillStyle = '#000';
    ctx.fillRect(0, 0, w, h);
    if (c.hist.length < 2) return;
    const maxVal = Math.max(...c.hist, 10);
    const step = w / (MAX_CARD_POINTS - 1);
    ctx.beginPath();
    ctx.moveTo(0, h);
    for (let i = 0; i < c.hist.length; i++) {
        ctx.lineTo(i * step, h - (c.hist[i] / maxVal) * h);
    }
    ctx.lineTo((c.hist.length - 1) * step, h);
    ctx.closePath();
    ctx.fillStyle = 'rgba(83, 215, 105, 0.2)';
    ctx.fill();
    ctx.beginPath();
    for (let i = 0; i < c.hist.length; i++) {
        const x = i * step, y = h - (c.hist[i] / maxVal) * h;
        if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    }
    ctx.strokeStyle = '#53d769';
    ctx.lineWidth = 1;
    ctx.stroke();
}

function updateDongleCard(d) {
    const c = ensureDongleCard(d);
    // role flips arrive through dongles.json (ais/orbcomm/
    // aprs/pocsag flags)
    if (c.roleLast !== dongleRole(d)) applyDongleRole(c, d);
    // ISS digipeater checkbox mirrors the server flag (the click
    // already flipped it locally; this only follows external
    // changes, e.g. a second browser tab)
    if (c.issLast !== !!d.aprs_iss) { c.issLast = !!d.aprs_iss; c.aprsIssBox.checked = c.issLast; }
    if (c.lasarLast !== !!d.aprs_lasar) { c.lasarLast = !!d.aprs_lasar; c.aprsLasarBox.checked = c.lasarLast; }
    // Auto-join checkbox mirrors the server flag (the click
    // already flipped it locally; this only follows external
    // changes, e.g. a second browser tab)
    if (c.autoSatLast !== !!d.auto_sat) { c.autoSatLast = !!d.auto_sat; c.autoSatBox.checked = c.autoSatLast; }
    // Direct-sampling checkbox mirrors the server flag (the click
    // already flipped it locally; this only follows external
    // changes) — and widens the tune field's range while active
    const hfNative = /Blog V4/.test(d.usb_name || '');   // V4/V4L upconvert HF natively
    if (c.dsLast !== !!d.direct_sample || c.hfLast !== hfNative) {
        c.dsLast = !!d.direct_sample;
        c.hfLast = hfNative;
        c.dsBox.checked = c.dsLast;
        // HF-capable dongles accept the union range 0.5-1766 MHz
        // (HF below 24, tuner above)
        c.dinput.min = (c.dsLast || hfNative) ? '0.5' : '24';
        c.dinput.max = '1766';
    }
    // Bias-tee checkbox mirrors the server flag (the click already
    // flipped it locally; this only follows external changes)
    if (c.biasLast !== !!d.bias_tee) { c.biasLast = !!d.bias_tee; c.biasBox.checked = c.biasLast; }
    // AGC toggle state (button label follows the server flag)
    if (c.gainLast !== !!d.gain_auto) { c.gainLast = !!d.gain_auto; c.gainBtn.textContent = c.gainLast ? '📶 Gain: AGC (auto)' : '📶 Gain: fixed (calibrated)'; }
    c.sigVal.textContent = d.signal ? d.signal.toFixed(1) : '—';
    // Signal metric: ~150 = silence floor, 800+ = strong satellite carrier
    // with auto-gain — map that range onto the bar so idle noise
    // doesn't peg it at 100%
    const pct = Math.max(0, Math.min(100, ((d.signal || 0) - 150) / 7));
    c.sigFill.style.width = pct + '%';
    const now = Date.now();
    if (now - c.lastHistTs >= 1000) {
        c.lastHistTs = now;
        c.hist.push(d.signal || 0);
        if (c.hist.length > MAX_CARD_POINTS) c.hist.shift();
        drawCardTimeline(c);
    }
    c.recLed.className = 'indicator ' + (d.recording ? 'green' : 'red');
    const rec = d.recording ? (d.wav || 'Recording…') : (d.paused ? '⏸ Paused' : 'Idle');
    if (c.recTxt._last !== rec) { c.recTxt._last = rec; c.recTxt.textContent = rec; }
    // Record button mirrors the manual flag (a running pass
    // recording is independent of it); while recording it
    // counts up from manual_rec_since (the raw-IQ capture's
    // start time)
    const recOn = !!d.manual_recording;
    let recBtnTxt = '⏺ Record';
    if (recOn && d.manual_rec_since) {
        const el = Math.max(0, Math.floor(Date.now() / 1000 - d.manual_rec_since));
        recBtnTxt = '⏹ ' + Math.floor(el / 60) + ':' + String(el % 60).padStart(2, '0');
    } else if (recOn) {
        recBtnTxt = '⏹ Stop Rec';
    }
    if (c.recBtn._last !== recBtnTxt) { c.recBtn._last = recBtnTxt; c.recBtn.textContent = recBtnTxt; }
    // Raw recording finished → wait for the zip, then download
    // it automatically (the server builds it a few seconds
    // after the stop; the wait also covers the retune and
    // role-switch paths, where the recording is finalized
    // without a Stop click)
    const _wasRec = c._prevManualRec;
    c._prevManualRec = recOn;
    if (_wasRec === true && !recOn) {
        c._manualZipWait = Date.now() + 120000;
    }
    if (c._manualZipWait && !recOn && d.manual_zip
        && d.manual_zip !== c._lastManualZip) {
        c._manualZipWait = 0;
        c._lastManualZip = d.manual_zip;
        const a = document.createElement('a');
        a.href = d.manual_zip;
        document.body.appendChild(a);
        a.click();
        a.remove();
        toast('\uD83D\uDCE6 ' + d.manual_zip.split('/').pop() + ' \u2014 download started');
    } else if (c._manualZipWait && Date.now() > c._manualZipWait) {
        c._manualZipWait = 0;    // zip never appeared (build failed?)
    }
    c.recBtn.style.background = recOn ? '#e74c3c' : 'rgba(231,76,60,0.15)';
    c.recBtn.style.color = recOn ? '#1a1a2e' : '#e07890';
    // Pause/Play button mirrors the paused flag (orange while paused)
    const pTxt = d.paused ? '▶ Play' : '⏸ Pause';
    if (c.pauseBtn._last !== pTxt) { c.pauseBtn._last = pTxt; c.pauseBtn.textContent = pTxt; }
    c.pauseBtn.style.background = d.paused ? '#2a1a0f' : '#0f3460';
    c.pauseBtn.style.color = d.paused ? '#f39c12' : '#4da6ff';
    c.pauseBtn.style.borderColor = d.paused ? '#f39c12' : '#4da6ff';
    // Manual tuner state: show the effective frequency, highlight
    // the input while this dongle overrides the shared frequency
    c.lastD = d;
    const eff = curDongleMHz(d.id);
    // Demodulator: manual override or auto (AM on the airband
    // 118-137 MHz, FM everywhere else)
    const manualMode = d.manual_mode || 'auto';
    if (c.modeSel._last !== manualMode && document.activeElement !== c.modeSel) {
        c.modeSel._last = manualMode;
        c.modeSel.value = manualMode;
    }
    const airband = eff !== null && eff >= 117.975 && eff < 136.975;
    const hint = manualMode !== 'auto' ? ''
        : 'auto \u2192 ' + (airband ? 'AM' : 'FM');
    if (c.modeHint._last !== hint) { c.modeHint._last = hint; c.modeHint.textContent = hint; }
    // Identity: connection LED + the live tuned frequency —
    // orange while manually overridden, blue on the AIS channels
    c.idLed.className = 'indicator ' + (d.connected ? 'green' : 'red');
    let fTxt = '—', fCol = '#888';
    if (d.ais) { fTxt = '🚢 AIS 161.975 / 162.025 MHz'; fCol = '#4da6ff'; }
    else if (d.orbcomm) { fTxt = '🛰 Orbcomm 137.0-138.0 MHz (center 137.5)'; fCol = '#b39ddb'; }
    else if (d.aprs) { fTxt = '📡 APRS ' + (d.aprs_lasar ? '436.925 MHz (LASARsat)' : (d.aprs_iss ? '145.825 MHz (ISS)' : '144.800 MHz')); fCol = '#53d769'; }
    else if (d.pocsag) { fTxt = '📟 POCSAG 466.0 MHz (±1.2 MHz)'; fCol = '#f39c12'; }
    else if (d.adsb) { fTxt = '✈️ ADS-B 1090.0 MHz'; fCol = '#4da6ff'; }
    else if (d.dab) { fTxt = '📻 DAB+ ' + (d.dab_channel || '5C') + ' ' + ((d.dab_freq_mhz || 178.352)).toFixed(3) + ' MHz'; fCol = '#4da6ff'; }
    else if (eff !== null) {
        fTxt = eff.toFixed(4) + ' MHz' + (d.manual_frequency_mhz ? ' (manual)' : '');
        fCol = d.manual_frequency_mhz ? '#f39c12' : '#53d769';
    }
    if (c.freqLine._last !== fTxt) { c.freqLine._last = fTxt; c.freqLine.textContent = fTxt; }
    c.freqLine.style.color = fCol;
    // What this frequency is normally used for (band allocation)
    const bandHtml = d.ais
        ? '🚢 AIS — Danube ship traffic · 161.975 / 162.025 MHz · <a href="/ais" style="color:#4da6ff;text-decoration:none;">→ full log</a> · <a href="/ais.json" target="_blank" rel="noopener" style="color:#4da6ff;text-decoration:none;">ais.json</a>'
        : (d.orbcomm
            ? '🛰 Orbcomm — satellite IoT downlink · 137.0-138.0 MHz · <a href="/orbcomm" style="color:#b39ddb;text-decoration:none;">→ full log</a> · <a href="/orbcomm.json" target="_blank" rel="noopener" style="color:#b39ddb;text-decoration:none;">orbcomm.json</a>'
            : (d.aprs
            ? '📡 APRS — ' + (d.aprs_lasar ? 'LASARsat digipeater · 436.925 MHz · GFSK 9600' : (d.aprs_iss ? 'ISS (Zarya) digipeater · 145.825 MHz' : 'ham packet radio · 144.800 MHz')) + ' · <a href="/aprs" style="color:#53d769;text-decoration:none;">→ full log</a> · <a href="/aprs.json" target="_blank" rel="noopener" style="color:#53d769;text-decoration:none;">aprs.json</a>'
            : (eff !== null
            ? '📶 ' + bandLabel(bandFor(eff))
              + (eff < 24 ? ' <span style="color:#f39c12;">· 🌊 HF shortwave</span>' : '')
              + (d.direct_sample && eff > 2.4
                 ? ' <span style="color:#f39c12;">· ⚡ aliases to ' + ((eff % 2.4).toFixed(3)) + ' MHz in the 0–2.4 MHz waterfall</span>'
                 : '')
            : '📶 <span style="color:#666;">—</span>')));
    if (c.bandTxt._last !== bandHtml) {
        c.bandTxt._last = bandHtml;
        c.bandTxt.innerHTML = bandHtml;
    }
    if (document.activeElement !== c.dinput && eff !== null
            && Date.now() - (c.dinput._typedAt || 0) > 3000) {
        c.dinput.value = eff.toFixed(4);
    }
    c.dinput.style.border = '1px solid ' + (d.manual_frequency_mhz ? '#f39c12' : '#53d769');
    if (document.activeElement !== c.bwInput
            && Date.now() - (c.bwInput._typedAt || 0) > 3000) {
        const want = d.manual_bw_khz !== null && d.manual_bw_khz !== undefined
            ? String(Math.round(d.manual_bw_khz * 100) / 100) : '';
        if (c.bwInput.value !== want) c.bwInput.value = want;
    }
    // Scan controls: button doubles as Stop while a scan runs, the
    // status line shows live progress / the result; empty from/to
    // fields prefill with the current tune (\u00b15 MHz)
    if (!d.ais && !d.orbcomm && !d.aprs) {
        const sc = d.scan;
        const active = !!(sc && sc.active);
        const btnTxt = active ? '\u23F9 Stop' : '\uD83D\uDD0D Scan';
        if (c.scanBtn._last !== btnTxt) { c.scanBtn._last = btnTxt; c.scanBtn.textContent = btnTxt; }
        c.scanBtn.style.background = active ? '#f39c12' : '#53d769';
        if (eff !== null) {
            if (c.scanFrom.value === '' && Date.now() - (c.scanFrom._typedAt || 0) > 3000) c.scanFrom.value = eff.toFixed(3);
            if (c.scanTo.value === '' && Date.now() - (c.scanTo._typedAt || 0) > 3000) c.scanTo.value = (eff + 5).toFixed(3);
        }
        let st = '';
        if (sc) {
            if (active) st = 'scanning ' + sc.cur_mhz.toFixed(3) + ' MHz\u2026';
            else if (sc.result === 'found') st = 'found ' + sc.found_mhz.toFixed(4) + ' MHz (+' + sc.found_db + ' dB) \u2014 parked'
                + (sc.bw_khz ? ', records \u00b1' + sc.bw_khz + ' kHz' : '');
            else if (sc.result === 'nothing') st = 'done \u2014 nothing found';
            else if (sc.result === 'stopped') st = 'stopped at ' + sc.cur_mhz.toFixed(3) + ' MHz';
            else if (sc.result === 'aborted') st = 'aborted \u2014 satellite pass';
            else if (sc.result === 'nodata') st = 'ended \u2014 no data from this dongle';
        }
        if (c.scanTxt._last !== st) { c.scanTxt._last = st; c.scanTxt.textContent = st; c.scanTxt.title = st; }
    }
    // Selected-range band on the waterfall: visible while a manual
    // frequency or bandwidth selection is active; width = the
    // recorded bandwidth (manual value, else the mode default)
    const selActive = !!d.manual_frequency_mhz
        || (d.manual_bw_khz !== null && d.manual_bw_khz !== undefined);
    const wfB = wfBlocks[d.id];
    if (wfB) {
        if (selActive) {
            let selBwKhz = d.manual_bw_khz;
            if (selBwKhz === null || selBwKhz === undefined) {
                selBwKhz = autoDemodKhz(curDongleMHz(d.id));
            }
            const p1 = Math.max(0, wfKhzToPct(wfB, -selBwKhz));
            const p2 = Math.min(100, wfKhzToPct(wfB, selBwKhz));
            wfB.selHl.style.display = 'block';
            wfB.selHl.style.left = p1 + '%';
            wfB.selHl.style.width = Math.max(0, p2 - p1) + '%';
            wfB.selLbl.textContent = '\u00b1' + (Math.round(selBwKhz * 10) / 10) + ' kHz';
        } else {
            wfB.selHl.style.display = 'none';
        }
        // recording band (primary only) follows the zoom too
        if (wfB.recHl) {
            const p1 = Math.max(0, wfKhzToPct(wfB, -24));
            const p2 = Math.min(100, wfKhzToPct(wfB, 24));
            wfB.recHl.style.left = p1 + '%';
            wfB.recHl.style.width = Math.max(0, p2 - p1) + '%';
        }
        // satellite downlink marker (dashed blue line): active pass
        // if one is up, else the next upcoming — hidden when its
        // frequency is outside this dongle's visible window
        if (satTrackInfo && eff !== null && wfB.satLine) {
            const offKhz = (satTrackInfo.freqMHz - eff) * 1000;
            const spanHalf = wfSpanKhz(wfB) / 2, vOff = wfB.zoomOffKHz || 0;
            if (Math.abs(offKhz - vOff) <= spanHalf + 0.5) {
                wfB.satLine.style.display = 'block';
                wfB.satLine.style.left = wfKhzToPct(wfB, offKhz) + '%';
                // at center during a recording the green highlight
                // label already names the satellite — skip ours
                const showLbl = !(satRecHighlight && d.primary && Math.abs(offKhz) < 5);
                wfB.satLineLbl.style.display = showLbl ? 'block' : 'none';
                wfB.satLineLbl.textContent = (satTrackInfo.active ? '' : 'next: ') + satTrackInfo.name + ' \u00b7 ' + satTrackInfo.freqMHz + ' MHz';
            } else {
                wfB.satLine.style.display = 'none';
            }
        } else if (wfB.satLine) {
            wfB.satLine.style.display = 'none';
        }
        // Extra markers: every other SatNOGS downlink frequency of the
        // current satellite that falls inside this visible window —
        // thin purple dashes with an MHz label at the bottom (the
        // tracked pass frequency itself is already the blue line)
        if (wfB.satLine) {
            const wrapEl = wfB.satLine.parentNode;
            if (!wfB.satExtra) wfB.satExtra = [];
            const spanHalf2 = wfSpanKhz(wfB) / 2, vOff2 = wfB.zoomOffKHz || 0;
            let n = 0;
            if (eff !== null) {
                for (const f of satTxFreqs) {
                    if (satTrackInfo && Math.abs(f.mhz - satTrackInfo.freqMHz) * 1000 < 1) continue;
                    const offKhz = (f.mhz - eff) * 1000;
                    if (Math.abs(offKhz - vOff2) > spanHalf2 + 0.5) continue;
                    let m = wfB.satExtra[n];
                    if (!m) {
                        const line = document.createElement('div');
                        line.style.cssText = 'display:none;position:absolute;top:0;bottom:0;width:0;border-left:1px dashed rgba(178,132,255,0.8);pointer-events:none;z-index:4;';
                        const lbl = document.createElement('div');
                        lbl.style.cssText = 'position:absolute;bottom:2px;left:0;transform:translateX(-50%);background:rgba(178,132,255,0.85);color:#1a1a2e;font-size:0.7em;padding:0 4px;border-radius:3px;white-space:nowrap;';
                        line.appendChild(lbl);
                        wrapEl.appendChild(line);
                        m = wfB.satExtra[n] = { line, lbl };
                    }
                    m.line.style.display = 'block';
                    m.line.style.left = wfKhzToPct(wfB, offKhz) + '%';
                    m.lbl.textContent = f.mhz.toFixed(4) + ' MHz';
                    m.line.title = (f.desc || 'SatNOGS downlink') + (f.alive ? '' : ' (inactive)') + ' · ' + f.mhz.toFixed(4) + ' MHz';
                    n++;
                }
            }
            for (let i = n; i < wfB.satExtra.length; i++) wfB.satExtra[i].line.style.display = 'none';
        }
    }
    // Tuning infobox: this dongle's correction (value + source) and
    // the settings shared by all dongles — the manual override
    // state shows on the frequency line at the top of the card
    const cor = (d.correction_hz || 0) / 1000;
    const infoHtml = `⚙ correction ${cor >= 0 ? '+' : ''}${cor.toFixed(1)} kHz <span style="color:#666">(${d.correction_src || 'n/a'})</span> · IF offset +60 kHz · gain auto`;
    if (c.info._last !== infoHtml) {
        c.info._last = infoHtml;
        c.info.innerHTML = infoHtml;
    }
    const listenTxt = (liveAudioOn === d.id) ? '⏹ Stop Listening' : '🔊 Listen';
    if (c.listenBtn._last !== listenTxt) { c.listenBtn._last = listenTxt; c.listenBtn.textContent = listenTxt; }
    c.listenBtn.style.background = (liveAudioOn === d.id) ? '#53d769' : '#0f3460';
    c.listenBtn.style.color = (liveAudioOn === d.id) ? '#1a1a2e' : '#53d769';
}

