'use strict';
// waterfall.js — waterfall rendering, spectrum pane, WebSocket row push,
// zoom/pan, feature overlay, click-to-tune, and the mini ADS-B map.

// ---------- waterfall zoom (Ctrl+wheel / trackpad pinch) ----------
// Per-block view state: zoom is the visible fraction of the
// capture span (SDR_KHZ), zoomOffKHz pans the window around the
// tuned center. 1x = the full capture, max 32x = 1/32 of it
// (16 FFT bins at any SDR_RATE).
function wfSpanKhz(b) { return SDR_KHZ / (b.zoom || 1); }
function wfKhzToPct(b, khz) {
    const span = wfSpanKhz(b);
    return 50 + ((khz - (b.zoomOffKHz || 0)) / (span / 2)) * 50;
}
function updateZoomBadge(b) {
    if (!b.zoomBadge) return;
    const z = b.zoom || 1;
    if (z > 1.01) {
        b.zoomBadge.style.display = 'block';
        b.zoomBadge.textContent = '🔍 ' + z.toFixed(1) + '×';
    } else {
        b.zoomBadge.style.display = 'none';
    }
}

// SDR#-style right sidebar: Zoom / Contrast / Range / Offset
// sliders, persisted per dongle id in localStorage, + a reset view
// button. Zoom mirrors the Ctrl+wheel zoom (both recenter); the dB
// controls drive the row paint (buildDbLut) and drawSpectrum and take
// effect on the whole retained history via replayWaterfall.
// `restore=false` skips the localStorage read (used by the reset
// button, which sets values on `b` directly and saves explicitly).
function buildWfControls(b, meta, restore) {
    if (restore !== false) {
        let saved = {};
        try { saved = JSON.parse(localStorage.getItem('wfctl.' + meta.id) || '{}'); } catch (e) {}
        b.dbContrast = saved.contrast !== undefined ? saved.contrast : 1;
        b.dbRange = saved.range !== undefined ? saved.range : 80;
        b.dbOffset = saved.offset !== undefined ? saved.offset : -70;
        b.tRangeSec = saved.time !== undefined ? saved.time : WF_TIME_DEFAULT;
        if (saved.zoom !== undefined) {
            b.zoom = saved.zoom;
            b.zoomOffKHz = saved.zoomOffKHz || 0;
        }
    }
    const el = document.createElement('div');
    el.className = 'wf-controls';
    // Debounced save: slider input fires continuously during drags;
    // localStorage.setItem is synchronous and would jank the drag.
    // save(true) flushes immediately (reset button path).
    let saveTimer = null;
    const save = (immediate) => {
        const doSave = () => {
            saveTimer = null;
            try {
                localStorage.setItem('wfctl.' + meta.id, JSON.stringify(
                    { contrast: b.dbContrast, range: b.dbRange, offset: b.dbOffset,
                      time: b.tRangeSec, zoom: b.zoom, zoomOffKHz: b.zoomOffKHz }));
            } catch (e) {}
        };
        if (saveTimer) { clearTimeout(saveTimer); saveTimer = null; }
        if (immediate) doSave();
        else saveTimer = setTimeout(doSave, 500);
    };
    b.saveWfControls = save;
    const mk = (label, min, max, step, value, fmt, oninput) => {
        const wrap = document.createElement('div');
        wrap.className = 'ctl';
        const row = document.createElement('div');
        row.className = 'ctl-row';
        const name = document.createElement('span');
        name.textContent = label;
        const val = document.createElement('span');
        val.className = 'ctl-val';
        row.appendChild(name); row.appendChild(val);
        const inp = document.createElement('input');
        inp.type = 'range';
        inp.min = min; inp.max = max; inp.step = step;
        inp.value = value;
        const upd = () => { val.textContent = fmt(parseFloat(inp.value)); };
        inp.oninput = () => { upd(); oninput(parseFloat(inp.value)); };
        upd();
        wrap.appendChild(row); wrap.appendChild(inp);
        el.appendChild(wrap);
        return { inp, upd };
    };
    const zVal = v => Math.min(32, Math.max(1, Math.pow(2, v / 100 * 5)));
    const zRaw = z => Math.round(Math.log2(z) / 5 * 100);
    const zctl = mk('Zoom', 0, 100, 1, zRaw(b.zoom || 1),
        v => zVal(v).toFixed(1) + '×', v => {
            b.zoom = zVal(v); b.zoomOffKHz = 0;   // recenter on zoom
            save();
            updateZoomBadge(b); updateFreqLabels(lastSharedMHz);
            scheduleReplay(b);
            if (wfOverlayOn) drawWfOverlay();
        });
    b.syncZoomSlider = () => { zctl.inp.value = zRaw(b.zoom || 1); zctl.upd(); };
    mk('Contrast', 0.3, 3, 0.05, b.dbContrast, v => v.toFixed(2),
        v => { b.dbContrast = v; save(); scheduleReplay(b); });
    mk('Range', 10, 120, 5, b.dbRange, v => v.toFixed(0) + ' dB',
        v => { b.dbRange = v; save(); scheduleReplay(b); });
    mk('Offset', -140, 0, 1, b.dbOffset, v => v.toFixed(0) + ' dB',
        v => { b.dbOffset = v; save(); scheduleReplay(b); });
    const tVal = v => Math.min(WF_TIME_MAX, Math.max(WF_TIME_MIN,
        Math.round(WF_TIME_MIN * Math.pow(2, v / 100 * Math.log2(WF_TIME_MAX / WF_TIME_MIN)))));
    const tRaw = t => Math.round(Math.log2(t / WF_TIME_MIN) / Math.log2(WF_TIME_MAX / WF_TIME_MIN) * 100);
    mk('Time', 0, 100, 1, tRaw(b.tRangeSec || WF_TIME_DEFAULT),
        v => { const t = tVal(v); return t < 60 ? t + ' s' : (t / 60).toFixed(1) + ' min'; },
        v => { b.tRangeSec = tVal(v); save(); scheduleReplay(b); });
    const rst = document.createElement('button');
    rst.textContent = 'Reset view';
    rst.onclick = () => {
        b.zoom = 1; b.zoomOffKHz = 0;
        b.dbContrast = 1; b.dbRange = 80; b.dbOffset = -70;
        b.tRangeSec = WF_TIME_DEFAULT;
        save(true);   // immediate: buildWfControls below must not read stale localStorage
        updateZoomBadge(b); updateFreqLabels(lastSharedMHz);
        el.replaceWith(buildWfControls(b, meta, false));
        scheduleReplay(b);
        if (wfOverlayOn) drawWfOverlay();
    };
    el.appendChild(rst);
    return el;
}
function ensureWfBlock(meta) {
    const idx = meta.id;
    let b = wfBlocks[idx];
    if (b) {
        b.led.className = 'indicator ' + (meta.connected ? 'green' : 'red');
        return b;
    }
    const list = document.getElementById('wf-list');
    const block = document.createElement('div');
    block.className = 'wf-block';
    block.style.cssText = 'margin-bottom:12px;padding-bottom:8px;border-bottom:1px solid #0f3460;';
    const head = document.createElement('div');
    head.style.cssText = 'display:flex;align-items:center;gap:6px;font-size:0.9em;color:#a8b8d8;margin-bottom:3px;';
    const led = document.createElement('span');
    led.className = 'indicator yellow';
    const title = document.createElement('span');
    // Name, source and tuned frequency live on the control card —
    // the head carries only the dongle number + connection LED
    title.textContent = `Dongle ${meta.index}${meta.primary ? ' ★' : ''}`;
    // Options-card toggle: hides just this dongle's control card
    // so its waterfall spans the full width (the ▾ button hides
    // the whole block). State persists per dongle; narrow screens
    // start collapsed — see dongleCardCollapsed.
    const cardBtn = document.createElement('button');
    cardBtn.className = 'wf-collapse-btn wf-card-btn';
    cardBtn.textContent = '⚙';
    cardBtn.title = 'Hide/show this dongle\'s options card — the waterfall goes full width';
    cardBtn.onclick = () => toggleDongleCardCollapse(meta.id);
    cardBtn.style.marginLeft = 'auto';
    const collapseBtn = document.createElement('button');
    collapseBtn.className = 'wf-collapse-btn';
    collapseBtn.textContent = '▾';
    collapseBtn.title = 'Collapse/expand this dongle (waterfall + card)';
    collapseBtn.onclick = () => toggleDongleCollapse(meta.id);
    head.appendChild(led); head.appendChild(title); head.appendChild(cardBtn); head.appendChild(collapseBtn);
    // Row: time gutter | waterfall+spectrum column. The overlays
    // (features, hover, highlight) sit inside the column only, so
    // the hover/click frequency mapping stays relative to the
    // waterfall canvas.
    const row = document.createElement('div');
    row.className = 'wf-block-row';
    const timeCanvas = document.createElement('canvas');
    timeCanvas.width = 54; timeCanvas.height = WF_HEIGHT;
    timeCanvas.className = 'wf-time';
    // CSS height like .wf-canvas: border-box keeps the box at
    // 300 px (attribute height + border would be 302 and drift
    // the gutter off the waterfall it scrolls in sync with)
    timeCanvas.style.height = WF_HEIGHT + 'px';
    const timeCtx = timeCanvas.getContext('2d');
    timeCtx.fillStyle = '#000';
    timeCtx.fillRect(0, 0, 54, WF_HEIGHT);
    // dB scale gutter under the time gutter: same width and
    // look, vertically aligned with the spectrum pane (the
    // 4 px spacer mirrors .wf-spec margin-top)
    const dbScale = document.createElement('canvas');
    dbScale.width = 54; dbScale.height = SPEC_HEIGHT;
    dbScale.className = 'wf-time';
    // same border-box model as .wf-spec (110 px box, border
    // inside): without this the scale sits 2 px lower than the
    // spectrum pane and its 110 canvas px stretch over 112 px
    dbScale.style.height = SPEC_HEIGHT + 'px';
    dbScale.title = 'dBFS scale — Offset sets the center, Range the height';
    const dbScaleCtx = dbScale.getContext('2d');
    const gutter = document.createElement('div');
    gutter.style.cssText = 'display:flex;flex-direction:column;flex-shrink:0;';
    gutter.appendChild(timeCanvas);
    const specGap = document.createElement('div');
    specGap.style.height = '4px';
    gutter.appendChild(specGap);
    gutter.appendChild(dbScale);
    const wrap = document.createElement('div');
    wrap.className = 'wf-wrap';
    // display:flex: the panes are otherwise INLINE canvases, whose
    // line boxes add a baseline descender gap between waterfall
    // and spectrum -- the dB scale gutter could never match that.
    // As flex items they stack exactly 300 + 4 + 110 px, like the
    // gutter column beside them.
    wrap.style.cssText = 'position:relative;flex:1;min-width:0;display:flex;flex-direction:column;';
    const wfCanvas = document.createElement('canvas');
    wfCanvas.width = WF_WIDTH; wfCanvas.height = WF_HEIGHT;
    wfCanvas.className = 'wf-canvas';
    // opaque from the start (a fresh canvas is transparent);
    // the scroll buffers below break the self-referential
    // drawImage(canvas, 0, 1) — the classic source of fixed
    // flickering raster lines on some GPU/driver stacks,
    // while the backing store reads back clean
    const wfCtx0 = wfPainter ? null : wfCanvas.getContext('2d');
    if (wfPainter) {
        // the paint thread owns the visible canvas: transfer its
        // control, then blacken it there (the init also registers
        // the block for all future row/put messages)
        const off = wfCanvas.transferControlToOffscreen();
        wfPainter.postMessage({type: 'init', id: meta.id, canvas: off}, [off]);
    } else {
        wfCtx0.fillStyle = '#000';
        wfCtx0.fillRect(0, 0, WF_WIDTH, WF_HEIGHT);
    }
    const wfBuf = document.createElement('canvas');
    wfBuf.width = WF_WIDTH; wfBuf.height = WF_HEIGHT;
    const timeBuf = document.createElement('canvas');
    timeBuf.width = 54; timeBuf.height = WF_HEIGHT;
    const specCanvas = document.createElement('canvas');
    specCanvas.width = WF_WIDTH; specCanvas.height = SPEC_HEIGHT;
    specCanvas.className = 'wf-spec';
    wrap.appendChild(wfCanvas); wrap.appendChild(specCanvas);
    let hl = null;
    if (meta.primary) {
        hl = document.createElement('div');
        hl.id = 'wf-highlight';
        // left/width are computed from the zoom view in
        // updateDongleCard (zoom-aware band mapping)
        hl.style.cssText = 'display:none;position:absolute;top:0;bottom:0;pointer-events:none;background:rgba(83,215,105,0.10);border-left:1px solid rgba(83,215,105,0.7);border-right:1px solid rgba(83,215,105,0.7);';
        const lbl = document.createElement('div');
        lbl.id = 'wf-highlight-label';
        lbl.style.cssText = 'position:absolute;top:2px;left:50%;transform:translateX(-50%);background:#53d769;color:#1a1a2e;font-size:0.75em;padding:1px 6px;border-radius:3px;white-space:nowrap;';
        hl.appendChild(lbl);
        wrap.appendChild(hl);
    }
    // zoom badge: shown while zoomed in; click resets to 1x
    const zoomBadge = document.createElement('div');
    zoomBadge.title = 'Click to reset the zoom';
    zoomBadge.style.cssText = 'position:absolute;top:2px;right:4px;background:rgba(0,0,0,0.65);color:#a8b8d8;font-size:0.75em;padding:1px 7px;border-radius:3px;cursor:pointer;display:none;z-index:5;';
    zoomBadge.addEventListener('mousedown', e => e.stopPropagation());
    wrap.appendChild(zoomBadge);
    // Satellite downlink marker: dashed line at the tracked
    // satellite's frequency (active or next pass) inside this view
    const satLine = document.createElement('div');
    satLine.style.cssText = 'display:none;position:absolute;top:0;bottom:0;width:0;border-left:1px dashed rgba(52,152,219,0.85);pointer-events:none;z-index:4;';
    const satLineLbl = document.createElement('div');
    satLineLbl.style.cssText = 'position:absolute;top:2px;left:0;transform:translateX(-50%);background:rgba(52,152,219,0.9);color:#1a1a2e;font-size:0.75em;padding:1px 6px;border-radius:3px;white-space:nowrap;';
    satLine.appendChild(satLineLbl);
    wrap.appendChild(satLine);
    const overlay = document.createElement('canvas');
    overlay.style.cssText = 'display:none;position:absolute;top:0;left:0;width:100%;height:100%;pointer-events:none;';
    wrap.appendChild(overlay);
    // Selected (recorded) range band: shown while this dongle has a
    // manual frequency or bandwidth selection — the drag result, the
    // card controls, everything lands here
    const selHl = document.createElement('div');
    selHl.style.cssText = 'display:none;position:absolute;top:0;bottom:0;pointer-events:none;background:rgba(243,156,18,0.10);border-left:1px solid rgba(243,156,18,0.75);border-right:1px solid rgba(243,156,18,0.75);';
    const selLbl = document.createElement('div');
    selLbl.style.cssText = 'position:absolute;bottom:2px;left:50%;transform:translateX(-50%);background:#f39c12;color:#1a1a2e;font-size:0.75em;padding:1px 6px;border-radius:3px;white-space:nowrap;';
    selHl.appendChild(selLbl);
    wrap.appendChild(selHl);
    const hover = document.createElement('canvas');
    hover.className = 'wf-hover';
    wrap.appendChild(hover);
    const controls = document.createElement('div');
    controls.className = 'wf-controls';
    row.appendChild(gutter); row.appendChild(wrap); row.appendChild(controls);
    // Per-block frequency labels under this dongle's waterfall
    // (each dongle can be tuned independently via overrides)
    const labels = document.createElement('div');
    labels.className = 'wf-freq-labels';
    const freqLabels = [];
    for (let i = 0; i < 5; i++) {
        const s = document.createElement('span');
        labels.appendChild(s);
        freqLabels.push(s);
    }
    const wfPart = document.createElement('div');
    wfPart.className = 'dongle-block-wf';
    wfPart.appendChild(row); wfPart.appendChild(labels);
    // In the ADS-B role the waterfall is replaced by the live
    // aircraft map (same data as the /adsb page) — readsb owns
    // the dongle's IQ, so no waterfall rows flow anyway
    const mapWrap = document.createElement('div');
    mapWrap.className = 'adsb-minimap';
    mapWrap.style.cssText = 'display:none;position:relative;height:' + WF_HEIGHT + 'px;background:#000;border:1px solid #0f3460;border-radius:4px;overflow:hidden;';
    const mapBar = document.createElement('div');
    mapBar.style.cssText = 'position:absolute;top:0;left:0;right:0;z-index:500;display:flex;justify-content:space-between;padding:2px 6px;background:rgba(0,0,0,0.65);color:#a8b8d8;font-size:0.75em;pointer-events:none;';
    mapBar.innerHTML = '<span id="adsb-mini-stats-' + meta.id + '">✈️ ADS-B live map</span><a href="/adsb" style="pointer-events:auto;color:#4da6ff;text-decoration:none;">→ full page</a>';
    mapWrap.appendChild(mapBar);
    const mapEl = document.createElement('div');
    mapEl.style.cssText = 'position:absolute;top:0;left:0;right:0;bottom:0;';
    mapWrap.appendChild(mapEl);
    wfPart.appendChild(mapWrap);
    // The dongle control card is created into this holder — waterfall
    // and controls form ONE container, collapsed together
    const cardHolder = document.createElement('div');
    cardHolder.className = 'dongle-block-card';
    const body = document.createElement('div');
    body.className = 'dongle-block-body';
    body.appendChild(wfPart); body.appendChild(cardHolder);
    block.appendChild(head); block.appendChild(body);
    list.appendChild(block);
    b = wfBlocks[idx] = {
        wfCtx: wfCtx0,   // reuse the context obtained above (same object; avoids a second getContext call)
        specCtx: specCanvas.getContext('2d'),
        timeCtx, dbScaleCtx, overlay, hover, title, led, selHl, selLbl,
        wfBufCtx: wfBuf.getContext('2d'), timeBufCtx: timeBuf.getContext('2d'),
        block, collapseBtn, cardBtn, cardHolder, freqLabels,
        wfPart, rowEl: row, labelsEl: labels, mapWrap, mapEl,
        mapOn: false,
        serial: meta.id, centerMHz: null,
        zoom: 1, zoomOffKHz: 0, recHl: hl, zoomBadge, satLine, satLineLbl,
        // dB spectrum state: ring of recent int16 dB*10 rows,
        // newest row, the SDR#-style control values, and the
        // time-range decimation state (pxCarry/accSum/accN;
        // rowTs feeds the row-rate estimate)
        dbRing: new Array(DB_RING_CAP), dbRingHead: 0, dbRingCount: 0,
        dbLatest: null, drawPending: 0, replayPending: 0,
        tRangeSec: WF_TIME_DEFAULT, pxCarry: 0,
        accSum: null, accN: 0, rowTs: [],
    };
    // Reusable 1-px-high RGBA row the paint loop writes into
    // (one putImageData per pixel row); the alpha channel is
    // preset once — the loop only writes RGB
    b.rowImg = new ImageData(WF_WIDTH, 1);
    for (let x = 3; x < WF_WIDTH * 4; x += 4) b.rowImg.data[x] = 255;
    controls.replaceWith(buildWfControls(b, meta));
    drawDbScale(b);   // initial paint before the first row arrives
    wireWfInteractions(b, wrap, wfCanvas, meta);
    zoomBadge.onclick = ev => {
        ev.stopPropagation();
        b.zoom = 1; b.zoomOffKHz = 0;
        if (b.saveWfControls) b.saveWfControls();
        scheduleReplay(b);
        updateZoomBadge(b);
        if (b.syncZoomSlider) b.syncZoomSlider();
        updateFreqLabels(lastSharedMHz);
        if (wfOverlayOn) drawWfOverlay();
    };
    applyDongleCollapse(meta.id);
    applyDongleCardCollapse(meta.id);
    if (wfOverlayOn) { overlay.style.display = 'block'; drawWfOverlay(); }
    return b;
}

// ---------- mini ADS-B map (shown instead of the waterfall) ----------
function loadLeaflet() {
    if (window.L) return Promise.resolve(true);
    if (!leafletPromise) {
        leafletPromise = new Promise(res => {
            const css = document.createElement('link');
            css.rel = 'stylesheet';
            css.href = 'https://unpkg.com/leaflet@1.9.4/dist/leaflet.css';
            document.head.appendChild(css);
            const s = document.createElement('script');
            s.src = 'https://unpkg.com/leaflet@1.9.4/dist/leaflet.js';
            s.onload = () => res(true);
            s.onerror = () => res(false);
            document.head.appendChild(s);
        });
    }
    return leafletPromise;
}
function miniAdsbAltColor(a) {
    if (a.onground) return '#888888';
    const alt = a.alt_ft;
    if (alt === undefined || alt === null) return '#f39c12';
    const t = Math.min(1, Math.max(0, alt / 45000));   // 0..45k ft
    const hue = 30 + (270 - 30) * t;                    // orange -> violet
    return 'hsl(' + Math.round(hue) + ', 85%, 55%)';
}
function miniPlaneIcon(a) {
    const rot = (a.track_deg !== undefined && a.track_deg !== null) ? a.track_deg : 0;
    const color = miniAdsbAltColor(a);
    const shape = '<svg width="20" height="20" viewBox="0 0 24 24">'
        + '<path d="M12 1 L14 9 L21 12 L14 14.5 L14 19 L12 23 L10 19 L10 14.5 L3 12 L10 9 Z"'
        + ' fill="' + color + '" stroke="#10131f" stroke-width="0.8"/></svg>';
    return L.divIcon({
        className: '',
        iconSize: [26, 26],
        iconAnchor: [13, 13],
        popupAnchor: [0, -11],
        html: '<div style="transform:rotate(' + rot + 'deg);width:20px;height:20px;'
        + (a.military ? 'animation:prawn-milblink 1s infinite;' : '') + '">'
        + shape + '</div>'
    });
}
async function applyAdsbMapView(b, d) {
    const on = !!d.adsb;
    if (on === b.mapOn) return;
    if (on) {
        // Set mapOn optimistically so concurrent applyDongles calls
        // don't stack up loadLeaflet() promises, but reset it on
        // failure so a later poll retries (a permanently-true mapOn
        // with no miniMap would early-return forever).
        b.mapOn = true;
        b.rowEl.style.display = 'none';
        b.labelsEl.style.display = 'none';
        b.mapWrap.style.display = 'block';
        const ok = await loadLeaflet();
        if (!ok || !b.mapOn) {
            b.mapOn = false;
            b.rowEl.style.display = '';
            b.labelsEl.style.display = '';
            b.mapWrap.style.display = 'none';
            return;
        }
        if (!b.miniMap) {
            b.miniMap = L.map(b.mapEl, { zoomControl: true }).setView([48.99, 12.09], 5);
            L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
                maxZoom: 19,
                attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
            }).addTo(b.miniMap);
            setTimeout(() => b.miniMap && b.miniMap.invalidateSize(), 50);
        }
        b.miniMap.invalidateSize();
    } else {
        b.mapOn = false;
        b.rowEl.style.display = '';
        b.labelsEl.style.display = '';
        b.mapWrap.style.display = 'none';
        if (b.miniMap) b.miniMap.invalidateSize();
    }
}
// refresh the mini map from /adsb.json while any block shows it
setInterval(async () => {
    let any = false, blocks = [];
    for (const idx in wfBlocks) {
        const b = wfBlocks[idx];
        if (b.mapOn && b.miniMap) { any = true; blocks.push(b); }
    }
    if (!any) return;
    let data;
    try { data = await (await fetch('/adsb.json')).json(); }
    catch (e) { return; }
    for (const b of blocks) {
        if (data.station && !b.stationLayer) {
            b.stationLayer = L.layerGroup();
            for (let km = 50; km <= 400; km += 50) {
                L.circle([data.station.lat, data.station.lon], {
                    radius: km * 1000, color: '#8a8a8a', weight: 1.5,
                    dashArray: '4 5', fillColor: '#aaaaaa',
                    fillOpacity: 0.06, interactive: false
                }).addTo(b.stationLayer);
            }
            L.circleMarker([data.station.lat, data.station.lon], {
                radius: 6, color: '#ffffff', weight: 1.5,
                fillColor: '#000000', fillOpacity: 1
            }).addTo(b.stationLayer);
            b.stationLayer.addTo(b.miniMap);
        }
        const statsEl = document.getElementById('adsb-mini-stats-' + b.serial);
        if (statsEl) statsEl.textContent = '✈️ ' + data.aircraft.length + ' aircraft live';
        const now = Date.now() / 1000;
        const seen = {};
        for (const a of data.aircraft) {
            if (a.lat === undefined || a.lat === null || a.lon === undefined || a.lon === null) continue;
            if (now - (a.last_seen || 0) > 120) continue;
            seen[a.icao] = true;
            b.miniMarkers = b.miniMarkers || {};
            let m = b.miniMarkers[a.icao];
            if (!m) {
                m = L.marker([a.lat, a.lon], { icon: miniPlaneIcon(a) }).addTo(b.miniMap);
                m.bindPopup('<b>' + escHtml(a.callsign || a.icao) + '</b> · ' + escHtml(a.icao)
                    + (a.country_code ? ' ' + flagEmoji(a.country_code) + ' ' + escHtml(a.country) : '')
                    + (a.military ? ' · 🪖 military' : '') + '<br>'
                    + (a.alt_ft != null ? a.alt_ft + ' ft · ' : '')
                    + (a.speed_kt != null ? a.speed_kt + ' kt · ' : '')
                    + (a.track_deg != null ? a.track_deg + '°' : ''));
                b.miniMarkers[a.icao] = m;
            } else {
                m.setLatLng([a.lat, a.lon]);
                m.setIcon(miniPlaneIcon(a));
            }
        }
        for (const icao in b.miniMarkers) {
            if (!seen[icao]) { b.miniMap.removeLayer(b.miniMarkers[icao]); delete b.miniMarkers[icao]; }
        }
        if (!b.miniFitted && Object.keys(seen).length) {
            b.miniFitted = true;
            const pts = data.aircraft.filter(a => seen[a.icao]).map(a => [a.lat, a.lon]);
            if (pts.length) b.miniMap.fitBounds(L.latLngBounds(pts).pad(0.15));
        }
    }
}, 2000);
// ---------- Waterfall hover cursor + click-to-tune ----------
// The whole wrap (waterfall + spectrum) shares one frequency axis:
// the tuned target sits at the horizontal center, the display spans
// the full capture (SDR_KHZ). Hovering shows a dotted line with the exact
// frequency (and its offset from the center); a click tunes THIS
// dongle there via /tune_dongle (Sync on its card rejoins tracking).
function wireWfInteractions(b, wrap, wfCanvas, meta) {
    const hover = b.hover;
    let drag = null;   // {x0, x1} while the left button is held
    const freqAt = (clientX) => {
        const r = wfCanvas.getBoundingClientRect();
        const frac = Math.min(1, Math.max(0, (clientX - r.left) / r.width));
        const span = wfSpanKhz(b);
        return { frac, mhz: b.centerMHz + ((b.zoomOffKHz || 0) + (frac - 0.5) * span) / 1000 };
    };
    const spanOf = (x0, x1) => {
        const a = freqAt(Math.min(x0, x1)), c = freqAt(Math.max(x0, x1));
        const fLo = Math.min(a.mhz, c.mhz), fHi = Math.max(a.mhz, c.mhz);
        return { fLo, fHi, center: (fLo + fHi) / 2, bwKhz: (fHi - fLo) * 1000 };
    };
    const drawHover = (clientX) => {
        const w = hover.clientWidth, h = hover.clientHeight;
        if (!w || !h) return;
        const dpr = window.devicePixelRatio || 1;
        if (hover.width !== Math.round(w * dpr) || hover.height !== Math.round(h * dpr)) {
            hover.width = Math.round(w * dpr); hover.height = Math.round(h * dpr);
        }
        const ctx = hover.getContext('2d');
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, w, h);
        if (drag && Math.abs(drag.x1 - drag.x0) >= 1) {
            // drag in progress: translucent band between the edges,
            // solid edge lines, live center/bandwidth label on top
            const xa = Math.min(drag.x0, drag.x1), xb = Math.max(drag.x0, drag.x1);
            const { frac: fa } = freqAt(xa), { frac: fb } = freqAt(xb);
            const pa = fa * w, pb = fb * w;
            ctx.fillStyle = 'rgba(83, 215, 105, 0.12)';
            ctx.fillRect(pa, 0, pb - pa, h);
            ctx.strokeStyle = 'rgba(83, 215, 105, 0.9)';
            ctx.setLineDash([]);
            for (const px of [pa, pb]) {
                ctx.beginPath(); ctx.moveTo(px, 0); ctx.lineTo(px, h); ctx.stroke();
            }
            const s = spanOf(drag.x0, drag.x1);
            // half the dragged width: the demod bandwidth is a
            // HALF-width (low-pass cutoff, the band shows ±bw)
            // so the label shows exactly what the drag will set
            const bw = Math.max(0.5, Math.min(120, s.bwKhz / 2));
            const label = `→ ${s.center.toFixed(4)} MHz ± ${bw.toFixed(1)} kHz`;
            ctx.font = '12px monospace';
            const tw = ctx.measureText(label).width;
            let lx = (pa + pb) / 2 - tw / 2;
            lx = Math.min(w - tw - 6, Math.max(6, lx));
            ctx.fillStyle = 'rgba(0, 0, 0, 0.8)';
            ctx.fillRect(lx - 3, 4, tw + 6, 17);
            ctx.fillStyle = '#53d769';
            ctx.fillText(label, lx, 17);
            return;
        }
        const { frac, mhz } = freqAt(clientX);
        const x = frac * w;
        ctx.strokeStyle = 'rgba(224, 224, 224, 0.8)';
        ctx.setLineDash([3, 4]);
        ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, h); ctx.stroke();
        ctx.setLineDash([]);
        const delta = (mhz - b.centerMHz) * 1000;
        let label = `${mhz.toFixed(4)} MHz (${delta >= 0 ? '+' : ''}${delta.toFixed(1)} kHz)`;
        if (b.dbLatest && b.dbLatest.db) {
            // Inline the zoom→bin mapping instead of allocating a
            // wfSrcBin closure per mousemove (60+ closures/s otherwise).
            const px = Math.min(511, Math.max(0, Math.round(frac * WF_WIDTH)));
            let sBin;
            if ((b.zoom || 1) <= 1.01) {
                sBin = px;
            } else {
                const binKhz = SDR_KHZ / 512;
                const zbin0 = 256 + ((b.zoomOffKHz || 0) - wfSpanKhz(b) / 2) / binKhz;
                const zspan = wfSpanKhz(b) / binKhz;
                sBin = Math.floor(zbin0 + (px / WF_WIDTH) * zspan);
                sBin = sBin < 0 ? 0 : (sBin >= 512 ? 511 : sBin);
            }
            label += ` · ${(b.dbLatest.db[sBin] / 10).toFixed(1)} dBFS`;
        }
        ctx.font = '12px monospace';
        const tw = ctx.measureText(label).width;
        let lx = x + 8;
        if (lx + tw + 6 > w) lx = x - tw - 12;
        ctx.fillStyle = 'rgba(0, 0, 0, 0.8)';
        ctx.fillRect(lx - 3, 4, tw + 6, 17);
        ctx.fillStyle = '#e0e0e0';
        ctx.fillText(label, lx, 17);
    };
    // Click tunes this dongle to the clicked frequency; drag spans
    // a band whose CENTER becomes the tune frequency and whose WIDTH
    // becomes the recorded (demod) bandwidth — one request, f + bw.
    const applyTune = (center, bwKhz) => {
        // bwKhz is the FULL dragged span; the demod bandwidth is
        // a HALF-width (cutoff) - sending the span whole made the
        // recorded band twice the selection
        const bw = bwKhz ? Math.max(1, Math.min(120, bwKhz / 2)) : 0;
        fetch('/tune_dongle?d=' + encodeURIComponent(b.serial)
                + '&f=' + center.toFixed(4) + (bw ? '&bw=' + bw.toFixed(1) : ''))
            .then(r => r.json())
            .then(data => {
                if (data.success) {
                    // optimistic: the band geometry shows immediately
                    const c = dongleCards[b.serial];
                    if (c && c.lastD) {
                        c.lastD.manual_frequency_mhz = center;
                        if (bw) c.lastD.manual_bw_khz = bw;
                    }
                    if (c && c.bwInput && bw) {
                        c.bwInput.value = String(Math.round(bw * 10) / 10);
                        c.bwInput._typedAt = 0;
                    }
                    b.centerMHz = center;
                    b.zoomOffKHz = 0;   // the view recenters on the new tune
                    if (wfOverlayOn) drawWfOverlay();
                    toast(bw
                        ? `Dongle ${meta.index}${meta.primary ? ' ★' : ''} → ${center.toFixed(4)} MHz, records ±${bw.toFixed(1)} kHz — Sync on its card to rejoin`
                        : `Tuned dongle ${meta.index}${meta.primary ? ' ★' : ''} to ${center.toFixed(4)} MHz — Sync on its card to rejoin`);
                } else {
                    toast(`Tune failed: ${data.error || 'unknown error'}`, true);
                }
            })
            .catch(() => toast('Tune failed: receiver unreachable', true));
    };
    // Ctrl+wheel (or trackpad pinch) zooms this waterfall, anchored
    // at the pointer; plain wheel still scrolls the page
    wrap.addEventListener('wheel', e => {
        if (!e.ctrlKey || b.centerMHz === null) return;
        e.preventDefault();
        const r = wfCanvas.getBoundingClientRect();
        const frac = Math.min(1, Math.max(0, (e.clientX - r.left) / r.width));
        const oldZoom = b.zoom || 1;
        let newZoom = oldZoom * (e.deltaY < 0 ? 1.18 : 1 / 1.18);
        if (newZoom < 1.05) newZoom = 1;
        newZoom = Math.min(32, newZoom);
        if (Math.abs(newZoom - oldZoom) < 0.001) return;   // at the floor/ceiling: nothing to redraw
        const cursorKhz = (b.zoomOffKHz || 0) + (frac - 0.5) * wfSpanKhz(b);
        const newSpan = SDR_KHZ / newZoom;
        let newOff = newZoom === 1 ? 0 : cursorKhz - (frac - 0.5) * newSpan;
        const maxOff = Math.max(0, SDR_KHZ / 2 - newSpan / 2);
        newOff = Math.min(maxOff, Math.max(-maxOff, newOff));
        b.zoom = newZoom;
        b.zoomOffKHz = newOff;
        if (b.saveWfControls) b.saveWfControls();
        scheduleReplay(b);
        updateZoomBadge(b);
        if (b.syncZoomSlider) b.syncZoomSlider();
        updateFreqLabels(lastSharedMHz);
        if (wfOverlayOn) drawWfOverlay();
    }, { passive: false });
    wrap.addEventListener('mousedown', e => {
        if (b.centerMHz === null || e.button !== 0) return;
        drag = { x0: e.clientX, x1: e.clientX };
        e.preventDefault();
    });
    wrap.addEventListener('mousemove', e => {
        if (b.centerMHz === null) return;
        if (drag) drag.x1 = e.clientX;   // band follows the pointer
        drawHover(e.clientX);
    });
    wrap.addEventListener('mouseleave', () => {
        drag = null;
        hover.getContext('2d').clearRect(0, 0, hover.width, hover.height);
    });
    wrap.addEventListener('mouseup', e => {
        if (b.centerMHz === null || !drag) return;
        const x0 = drag.x0, x1 = drag.x1;
        drag = null;
        if (Math.abs(x1 - x0) < 5) {
            applyTune(freqAt(x1).mhz, 0);   // plain click: retune only
            return;
        }
        const { center, bwKhz } = spanOf(x0, x1);
        applyTune(center, bwKhz);
    });
    wrap.title = 'Click to tune this dongle; drag to set frequency (center) and recorded bandwidth (width)';
}

// ---------- Palette & dB mapping ----------
function magnitudeToColor(m) {
    m = Math.max(0, Math.min(255, m));
    const t = m / 255;
    let r, g, b;
    if (t < 0.2) { r = 0; g = 0; b = t * 5 * 255; }
    else if (t < 0.4) { r = 0; g = (t-0.2)*5*255; b = 255-(t-0.2)*5*255; }
    else if (t < 0.6) { r = (t-0.4)*5*255; g = 255; b = 0; }
    else if (t < 0.8) { r = 255; g = 255-(t-0.6)*5*128; b = 0; }
    else { r = 255; g = 255-(t-0.8)*5*255; b = (t-0.8)*5*255; }
    return [Math.round(r), Math.round(g), Math.round(b)];
}

// The palette as a 256-entry RGBA lookup table, evaluated once.
// The per-row paint below writes straight into an ImageData row
// through this LUT — the old loop called magnitudeToColor per
// pixel and painted 512 individual fillRects, each with a
// freshly parsed rgb() string: 30k+ string parses and fill calls
// per second per dongle, the main reason the waterfall was
// sluggish, worst on mobile CPUs.
const WF_PALETTE = new Uint8ClampedArray(256 * 4);
for (let i = 0; i < 256; i++) {
    const [r, g, bl] = magnitudeToColor(i);
    WF_PALETTE[i * 4] = r; WF_PALETTE[i * 4 + 1] = g;
    WF_PALETTE[i * 4 + 2] = bl; WF_PALETTE[i * 4 + 3] = 255;
}

// dB -> 0..255 palette level with the SDR#-style controls.
// The per-pixel math (division, clamp, optional Math.pow, multiply)
// is precomputed into a 4096-entry LUT indexed by the int16 dB*10
// value. linToDb produces values in ≈[-2043, +61]; the LUT covers
// [-2048, +2047] with clamping at both ends. Rebuilt only when
// Offset/Range/Contrast change (cache-key checked).
// Without the LUT: 512 px × 60 rows/s × 2 dongles = 61K
// division+pow+multiply chains per second on the main thread.
const DB_LUT_MIN = -2048, DB_LUT_SIZE = 4096;
function buildDbLut(b) {
    const key = b.dbOffset + '/' + b.dbRange + '/' + b.dbContrast;
    if (b.dbLutKey === key) return;
    b.dbLutKey = key;
    if (!b.dbLut) b.dbLut = new Uint8Array(DB_LUT_SIZE);
    const lut = b.dbLut;
    for (let i = 0; i < DB_LUT_SIZE; i++) {
        const db10 = i + DB_LUT_MIN;
        let t = ((db10 / 10) - b.dbOffset) / b.dbRange;
        t = t < 0 ? 0 : (t > 1 ? 1 : t);
        if (b.dbContrast !== 1) t = Math.pow(t, b.dbContrast);
        lut[i] = (t * 255 + 0.5) | 0;
    }
}
// Scalar reference for the dB→level math (the hot pixel loops in
// drawWaterfall/replayWaterfall inline the LUT lookup instead).
// Kept for debugging: dbToLevel(b, db10) === b.dbLut[db10 - DB_LUT_MIN]
// with clamping at the LUT edges.
// Waterfall rows arrive as LINEAR magnitudes (uint16, |X|*2;
// clipping starts at |X| = 32767, far above any real signal).
// Convert to dBFS*10 here in the browser — the per-bin log10
// stays off the server.
function linToDb(lin) {
    const out = new Int16Array(512);
    for (let i = 0; i < 512; i++) {
        const mag = lin[i] / 2;
        out[i] = Math.round(20 * Math.log10(Math.max(mag, 1e-6)
                                           / LIN_FULLSCALE) * 10);
    }
    return out;
}
// srcBin: the visible slice of the 512-bin row is stretched across
// the canvas (nearest bin); at 1x this is the identity mapping
function wfSrcBin(b) {
    const zoom = b.zoom || 1;
    if (zoom <= 1.01) return x => x;
    const offKhz = b.zoomOffKHz || 0;
    const binKhz = SDR_KHZ / 512;
    // window centered on 0 kHz = bin 256, not bin 0: without
    // the center the left half of a zoomed canvas clamps to
    // bin 0 and only half the diagram shows
    const zbin0 = 256 + (offKhz - wfSpanKhz(b) / 2) / binKhz;
    const zspan = wfSpanKhz(b) / binKhz;
    return x => {
        const s = Math.floor(zbin0 + (x / WF_WIDTH) * zspan);
        return s < 0 ? 0 : (s >= 512 ? 511 : s);
    };
}
// Paint ONE pixel row at the waterfall top: scroll the canvas
// down via the offscreen buffer, then write the new row as a
// single ImageData strip (dB -> palette level -> LUT). srcBin is
// the zoom mapping, computed once per frame by the caller. The
// spectrum pane is NOT redrawn here — callers draw it once per
// frame with the newest row.
// Dedicated waterfall paint thread: when Workers + OffscreenCanvas
// are available, each block's canvas control is transferred into
// wf-worker.js and the main thread only ships finished RGBA rows;
// without them the same rows paint inline via b.wfCtx below.

// ---------- Painting ----------
// Route one finished RGBA frame to the paint worker — or put it
// directly on the fallback path. The buffer is TRANSFERRED (not
// cloned): replayWaterfall creates a fresh ImageData per call and
// never touches it after wfPut, so the 600 KB structured-clone copy
// is pure waste. (The per-row 'row' messages below still clone —
// b.rowImg is reused across rows and must stay valid on this thread.)
function wfPut(b, img) {
    if (wfPainter) wfPainter.postMessage({type: 'put', id: b.serial, buf: img.data.buffer, h: img.height},
                                         [img.data.buffer]);
    else b.wfCtx.putImageData(img, 0, 0);
}
function drawWaterfall(b, dbRow, srcBin) {
    // LUT-map the dB row into the reusable strip, then ship the
    // finished row: the paint thread scrolls + composites off the
    // main thread; the inline fallback putImageData's directly.
    buildDbLut(b);
    const lut = b.dbLut;
    const d = b.rowImg.data, pal = WF_PALETTE;
    for (let x = 0; x < WF_WIDTH; x++) {
        const idx = dbRow[srcBin(x)] - DB_LUT_MIN;
        const li = idx < 0 ? 0 : (idx >= DB_LUT_SIZE ? 255 : lut[idx]);
        const o = x * 4, p = li * 4;
        d[o] = pal[p]; d[o + 1] = pal[p + 1]; d[o + 2] = pal[p + 2];
    }
    if (wfPainter) {
        wfPainter.postMessage({type: 'row', id: b.serial, buf: b.rowImg.data.buffer});
    } else {
        // inline fallback: scroll via the buffer, then put the row
        b.wfBufCtx.drawImage(b.wfCtx.canvas, 0, 0);
        b.wfCtx.drawImage(b.wfBufCtx.canvas, 0, 1);
        b.wfCtx.putImageData(b.rowImg, 0, 0);
    }
    // Time gutter: scroll in lockstep; timestamp by wall clock (the
    // row rate varies with the capture rate / feed rate)
    if (b.timeCtx) {
        b.timeBufCtx.drawImage(b.timeCtx.canvas, 0, 0);
        b.timeCtx.drawImage(b.timeBufCtx.canvas, 0, 1);
        const now = Date.now();
        if (now - (b.lastTickTs || 0) > wfTickSec(b) * 1000) {
            b.lastTickTs = now;
            b.timeCtx.fillStyle = '#a8b8d8';
            b.timeCtx.font = '11px monospace';
            b.timeCtx.textBaseline = 'top';
            b.timeCtx.fillText(new Date().toTimeString().slice(0, 8), 2, 1);
        }
    }
}
// dB scale gutter left of the spectrum pane (mirrors the time
// gutter left of the waterfall): the dB numbers moved out of the
// diagram onto it; redrawn only when Offset/Range change
function drawDbScale(b) {
    if (!b.dbScaleCtx) return;
    const key = b.dbOffset + '/' + b.dbRange;
    if (b.dbScaleKey === key) return;
    b.dbScaleKey = key;
    const ctx = b.dbScaleCtx;
    ctx.fillStyle = '#000';
    ctx.fillRect(0, 0, 54, SPEC_HEIGHT);
    const top = b.dbOffset + b.dbRange / 2, bot = b.dbOffset - b.dbRange / 2;
    ctx.font = '9px monospace';
    ctx.textBaseline = 'middle';
    for (let db = Math.ceil(bot / 20) * 20; db <= top; db += 20) {
        const y = (top - db) / (top - bot) * SPEC_HEIGHT;
        // number + tick, right-aligned against the spectrum pane
        ctx.fillStyle = '#5c7290';
        ctx.textAlign = 'right';
        ctx.fillText(String(db), 47, Math.max(5, Math.min(SPEC_HEIGHT - 5, y)));
        ctx.fillRect(50, Math.round(y), 3, 1);
    }
    // unit, rotated along the left edge
    ctx.save();
    ctx.translate(6, SPEC_HEIGHT / 2);
    ctx.rotate(-Math.PI / 2);
    ctx.textAlign = 'center';
    ctx.fillStyle = '#5c7290';
    ctx.fillText('dBFS', 0, 0);
    ctx.restore();
}

// SDR#-style spectrum pane: dBFS Y axis scaled by the same
// offset/range view as the waterfall palette, grid + trace + the
// green tuning line at the tracked center
function drawSpectrum(b, dbRow, srcBin) {
    const ctx = b.specCtx;
    const top = b.dbOffset + b.dbRange / 2, bot = b.dbOffset - b.dbRange / 2;
    const dbToY = db => (top - db) / (top - bot) * SPEC_HEIGHT;
    // Cached background (black fill + grid lines): only changes when
    // Offset/Range change, but was being redrawn every frame (60 fps).
    // Pre-render to an offscreen canvas and blit.
    const bgKey = b.dbOffset + '/' + b.dbRange;
    if (b.specBgKey !== bgKey) {
        b.specBgKey = bgKey;
        if (!b.specBg) {
            b.specBg = document.createElement('canvas');
            b.specBg.width = WF_WIDTH; b.specBg.height = SPEC_HEIGHT;
        }
        const bgCtx = b.specBg.getContext('2d');
        bgCtx.fillStyle = '#000';
        bgCtx.fillRect(0, 0, WF_WIDTH, SPEC_HEIGHT);
        bgCtx.strokeStyle = 'rgba(15, 52, 96, 0.9)';
        for (let db = Math.ceil(bot / 20) * 20; db <= top; db += 20) {
            const y = dbToY(db);
            bgCtx.beginPath(); bgCtx.moveTo(0, y); bgCtx.lineTo(WF_WIDTH, y); bgCtx.stroke();
        }
    }
    ctx.drawImage(b.specBg, 0, 0);
    drawDbScale(b);
    // trace (the palette color, so the pane reads at a glance)
    ctx.strokeStyle = '#53d769';
    ctx.lineWidth = 1;
    ctx.beginPath();
    for (let x = 0; x < WF_WIDTH; x++) {
        const db = dbRow[srcBin(x)] / 10;
        const y = Math.max(0, Math.min(SPEC_HEIGHT - 1, dbToY(db)));
        if (x === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    }
    ctx.stroke();
    // tuning line: the tracked center (kHz 0 in the rotated frame)
    const cx = wfKhzToPct(b, 0) / 100 * WF_WIDTH;
    if (cx >= 0 && cx <= WF_WIDTH) {
        ctx.strokeStyle = '#53d769';
        ctx.setLineDash([4, 3]);
        ctx.beginPath(); ctx.moveTo(cx, 0); ctx.lineTo(cx, SPEC_HEIGHT); ctx.stroke();
        ctx.setLineDash([]);
    }
}

// Row-rate estimate: the WebSocket pushes ~60 rows/s, the polling
// fallback far less — the time-range decimation needs the actual
// rate. Rolling window over the last 240 row timestamps
// (= 4 s at the WebSocket rate)
function estRowsPerSec(b) {
    const t = b.rowTs;
    if (t.length < 12) return 60;
    const dt = (t[t.length - 1] - t[0]) / 1000;
    if (dt < 0.5) return 60;
    return (t.length - 1) / dt;
}
// Time-gutter tick step: a nice round spacing that yields
// roughly 5 labels across the currently shown range
function wfTickSec(b) {
    const want = (b.tRangeSec || WF_TIME_DEFAULT) / 5;
    for (const sec of [1, 2, 5, 10, 15, 30, 60, 120, 300, 600])
        if (sec >= want) return sec;
    return 600;
}


// ---------- WebSocket dB row push (/waterfall.ws) ----------
// One socket for all dongles; binary frames
// [type=1][u16be id_len][id utf8][512 x uint16le linear magnitudes].
// The client sets its own row rate with a text frame ('rate=60').
// Whenever the socket is not open, fetchWaterfallRows falls back to
// HTTP polling (/waterfall.json?last=1).
// One retained INPUT row: { db: Int16Array } - linear rows
// converted to dB at ingest (WebSocket binary and the
// /waterfall.json polling fallback alike). The ring keeps the
// dB input (NOT the mapped palette levels), so every control or
// zoom change can re-map the retained history via replayWaterfall.
function wfRowIn(b, entry) {
    entry.receivedAt = Date.now();
    b.rowTs.push(performance.now());
    if (b.rowTs.length > 240) b.rowTs.shift();
    b.dbRing[b.dbRingHead] = entry;
    b.dbRingHead = (b.dbRingHead + 1) % DB_RING_CAP;
    b.dbRingCount = Math.min(DB_RING_CAP, b.dbRingCount + 1);
    b.dbLatest = entry;
    if (document.hidden) return;
    // Time-range decimation: the canvas height is fixed and the
    // Time slider sets the covered span, so every incoming row
    // advances pxPerRow pixel rows — rows landing in the same
    // pixel are averaged into it. More range = coarser lines,
    // never a taller canvas.
    if (!b.accSum) b.accSum = new Float64Array(512);
    for (let i = 0; i < 512; i++) b.accSum[i] += entry.db[i];
    b.accN++;
    b.pxCarry += WF_HEIGHT / Math.max(1, estRowsPerSec(b) * (b.tRangeSec || WF_TIME_DEFAULT));
    if (!b.drawPending) {
        b.drawPending = requestAnimationFrame(() => {
            b.drawPending = 0;
            let n = Math.floor(b.pxCarry);
            if (n <= 0 || !b.accN) return;
            b.pxCarry -= n;
            if (n > WF_HEIGHT) n = WF_HEIGHT;
            // Reuse a per-block mean buffer instead of allocating
            // a fresh Int16Array every animation frame.
            if (!b.liveMean) b.liveMean = new Int16Array(512);
            const mean = b.liveMean;
            for (let i = 0; i < 512; i++) mean[i] = Math.round(b.accSum[i] / b.accN);
            b.accSum.fill(0); b.accN = 0;
            // one zoom mapping + one spectrum redraw per frame,
            // not per pixel row (n rows share this mean)
            const srcBin = wfSrcBin(b);
            for (let k = 0; k < n; k++) drawWaterfall(b, mean, srcBin);
            drawSpectrum(b, mean, srcBin);
        });
    }
}
function wfWsRate() { return wfNarrow ? 30 : 60; }
function wfWsLive() { return wfSocket && wfSocket.readyState === 1; }
function connectWaterfallWS() {
    // Guard against duplicate sockets: if one is already CONNECTING
    // or OPEN, don't create a second one (both would receive rows).
    if (wfSocket && (wfSocket.readyState === 0 || wfSocket.readyState === 1)) return;
    try {
        const proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
        const ws = new WebSocket(proto + location.host + '/waterfall.ws');
        wfSocket = ws;
        ws.binaryType = 'arraybuffer';
        // one open handler (the previous duplicate had silently
        // disabled the backoff reset): request the row rate and
        // subscribe to the JSON topics — every periodic fetch
        // below goes silent while the socket is live
        ws.onopen = () => {
            wfWsBackoff = 5000;   // reset after a good run
            try {
                // 30 rows/s on narrow screens: the paint load
                // halves with the rate and the default 5 s time
                // range still fills at 2 px/row
                ws.send('rate=' + wfWsRate());
                ws.send('sub=dongles,status,passes,track,ais,orbcomm,aprs,power,recordings');
            } catch (e) {}
        };
        ws.onmessage = ev => {
            if (typeof ev.data === 'string') return;
            const u = new Uint8Array(ev.data);
            if (u.length < 4) return;
            const nlen = (u[1] << 8) | u[2];
            if (u[0] === 2) {
                // JSON topic push: [type=2][u16be topic_len][topic][json]
                if (u.length < 3 + nlen) return;
                const topic = wfDecoder.decode(u.subarray(3, 3 + nlen));
                const apply = WS_TOPICS[topic];
                if (!apply) return;
                try {
                    apply(JSON.parse(wfDecoder.decode(u.subarray(3 + nlen))));
                } catch (e) { console.error('WS topic ' + topic + ' failed:', e); }
                return;
            }
            if (u[0] === 3) {
                // AIS frame mark: a decoded frame on this dongle -
                // bake a small red box at the channel frequency
                // into the canvas TOP, where it scrolls down with
                // the rows exactly like the signal itself. Baked
                // pixels do not survive a zoom/contrast replay.
                if (u.length < 3 + nlen + 2) return;
                const did = wfDecoder.decode(u.subarray(3, 3 + nlen));
                const b = wfBlocks[did];
                if (!b) return;
                const mk = new Int16Array(ev.data.slice(3 + nlen, 3 + nlen + 2))[0] / 10;
                // the box spans the 25 kHz AIS channel
                const x1 = wfKhzToPct(b, mk - 12) / 100 * WF_WIDTH;
                const x2 = wfKhzToPct(b, mk + 12) / 100 * WF_WIDTH;
                const xa = Math.min(x1, x2);
                const w = Math.max(2, Math.abs(x2 - x1));
                const x0 = Math.max(0, xa);
                if (x0 >= WF_WIDTH || xa + w <= 0) return;
                if (wfPainter) wfPainter.postMessage({type: 'mark', id: did, x0, w});
                else {
                    b.wfCtx.fillStyle = 'rgba(231, 76, 60, 0.95)';
                    b.wfCtx.fillRect(x0, 0,
                        Math.min(WF_WIDTH, xa + w) - x0, 3);
                }
                return;
            }
            if (u[0] !== 1) return;
            if (u.length < 3 + nlen + 1024) return;
            const did = wfDecoder.decode(u.subarray(3, 3 + nlen));
            const b = wfBlocks[did];
            if (!b) return;
            // slice(off, off+1024): bound the copy to exactly 512
            // uint16 values — reading to end-of-buffer would silently
            // pick up trailing bytes if the server ever appends data.
            // The copy also re-aligns the payload to offset 0 (the
            // dongle id length can make 3+nlen odd).
            const row = linToDb(new Uint16Array(ev.data.slice(3 + nlen, 3 + nlen + 1024)));
            wfRowIn(b, { db: row });
        };
        // back off 5 -> 10 -> 20 -> 40 -> 60 s while the socket
        // stays unavailable (e.g. nginx not proxying it yet -
        // browsers log one console error per attempt, a 5 s loop
        // was noisy); reset on the first successful open
        ws.onclose = () => {
            wfSocket = null;
            setTimeout(connectWaterfallWS, wfWsBackoff);
            wfWsBackoff = Math.min(60000, wfWsBackoff * 2);
        };
        ws.onerror = () => { try { ws.close(); } catch (e) {} };
    } catch (e) {
        wfSocket = null;
        setTimeout(connectWaterfallWS, wfWsBackoff);
        wfWsBackoff = Math.min(60000, wfWsBackoff * 2);
    }
}
// redraw the retained dB history: zoom and dB control changes take
// effect on the whole waterfall immediately (SDR# behaviour)

// ---------- Replay & labels ----------
function replayWaterfall(b) {
    if (b.drawPending) {
        cancelAnimationFrame(b.drawPending);
        b.drawPending = 0;
    }
    if (b.replayPending) {
        cancelAnimationFrame(b.replayPending);
        b.replayPending = 0;
    }
    if (!wfPainter) { b.wfCtx.fillStyle = '#000'; b.wfCtx.fillRect(0, 0, WF_WIDTH, WF_HEIGHT); }
    b.lastTickTs = 0;
    drawDbScale(b);
    // restart the live decimator from a clean slate
    if (b.accSum) b.accSum.fill(0);
    b.accN = 0; b.pxCarry = 0;
    // redraw the retained history decimated to the CURRENT time
    // range: rate x range rows (clamped to what the ring holds),
    // averaged exactly like the live path so old and new lines
    // end up with the same resolution
    const want = Math.max(1, Math.round(estRowsPerSec(b) * (b.tRangeSec || WF_TIME_DEFAULT)));
    const rowCount = Math.min(want, b.dbRingCount);
    if (!rowCount) {
        // No retained data: clear ALL panes so a black waterfall
        // doesn't sit next to a stale spectrum trace / time gutter.
        b.specCtx.fillStyle = '#000';
        b.specCtx.fillRect(0, 0, WF_WIDTH, SPEC_HEIGHT);
        if (b.timeCtx) {
            b.timeCtx.fillStyle = '#000';
            b.timeCtx.fillRect(0, 0, 54, WF_HEIGHT);
        }
        return;
    }
    const first = (b.dbRingHead - rowCount + DB_RING_CAP) % DB_RING_CAP;
    const oldestTs = b.dbRing[first].receivedAt;
    const newestTs = b.dbRing[(b.dbRingHead - 1 + DB_RING_CAP) % DB_RING_CAP].receivedAt;
    const spanMs = Math.max(1, newestTs - oldestTs);
    const pxPerRow = WF_HEIGHT / rowCount;
    // Reuse the accumulation buffers across replays (cached on the
    // block). The ImageData itself cannot be cached: wfPut TRANSFERS
    // its buffer to the worker (zero-copy), detaching it.
    if (!b.replaySum) b.replaySum = new Float64Array(512);
    if (!b.replayMean) b.replayMean = new Int16Array(512);
    const sum = b.replaySum;
    sum.fill(0);
    buildDbLut(b);
    const lut = b.dbLut;
    const image = new ImageData(WF_WIDTH, WF_HEIGHT);
    const pixels = image.data;
    for (let i = 3; i < pixels.length; i += 4) pixels[i] = 255;
    const srcBin = wfSrcBin(b);
    let n = 0, carry = 0, writeY = WF_HEIGHT - 1;
    let lastMean = null;
    for (let row = 0; row < rowCount; row++) {
        const e = b.dbRing[(first + row) % DB_RING_CAP];
        for (let i = 0; i < 512; i++) sum[i] += e.db[i];
        n++;
        carry += pxPerRow;
        let k = Math.floor(carry);
        if (k > 0) {
            carry -= k;
            const mean = b.replayMean;
            for (let i = 0; i < 512; i++) mean[i] = Math.round(sum[i] / n);
            lastMean = mean;
            for (let j = 0; j < k && writeY >= 0; j++, writeY--) {
                for (let x = 0; x < WF_WIDTH; x++) {
                    const idx = mean[srcBin(x)] - DB_LUT_MIN;
                    const level = idx < 0 ? 0 : (idx >= DB_LUT_SIZE ? 255 : lut[idx]);
                    const colorOffset = level * 4;
                    const offset = (writeY * WF_WIDTH + x) * 4;
                    pixels[offset] = WF_PALETTE[colorOffset];
                    pixels[offset + 1] = WF_PALETTE[colorOffset + 1];
                    pixels[offset + 2] = WF_PALETTE[colorOffset + 2];
                }
            }
            sum.fill(0); n = 0;
        }
    }
    wfPut(b, image);
    if (lastMean) drawSpectrum(b, lastMean, srcBin);

    if (b.timeCtx) {
        const ctx = b.timeCtx;
        ctx.fillStyle = '#000';
        ctx.fillRect(0, 0, 54, WF_HEIGHT);
        ctx.fillStyle = '#a8b8d8';
        ctx.font = '11px monospace';
        ctx.textBaseline = 'top';
        const tickMs = wfTickSec(b) * 1000;
        const firstTick = Math.ceil(oldestTs / tickMs) * tickMs;
        for (let ts = firstTick; ts <= newestTs; ts += tickMs) {
            const y = Math.max(0, Math.min(WF_HEIGHT - 12,
                (newestTs - ts) / spanMs * WF_HEIGHT));
            ctx.fillText(new Date(ts).toTimeString().slice(0, 8), 2, y);
        }
    }
}

// Replays are coalesced onto the next animation frame while controls are dragged.
function scheduleReplay(b) {
    if (b.replayPending) return;
    b.replayPending = requestAnimationFrame(() => {
        b.replayPending = 0;
        replayWaterfall(b);
    });
}

document.addEventListener('visibilitychange', () => {
    if (!document.hidden)
        for (const b of Object.values(wfBlocks)) replayWaterfall(b);
});
function updateFreqLabels(freqMHz) {
    if (freqMHz === null || freqMHz === undefined) return;
    document.getElementById('wf-freq').textContent = freqMHz.toFixed(3) + ' MHz';
    // Per-block labels reflect each dongle's own center frequency
    // (manual overrides retune dongles independently)
    for (const idx in wfBlocks) {
        const b = wfBlocks[idx];
        if (!b.freqLabels) continue;
        const c = (b.centerMHz !== null && b.centerMHz !== undefined) ? b.centerMHz : freqMHz;
        const step = (SDR_KHZ / 1000 / (b.zoom || 1)) / 4;
        const cView = c + (b.zoomOffKHz || 0) / 1000;
        const dec = step >= 0.01 ? 3 : 4;
        b.freqLabels.forEach((el, i) => {
            el.textContent = (cView + (i - 2) * step).toFixed(dec);
        });
    }
}


// ---------- Feature overlay ----------
function toggleWfOverlay() {
    wfOverlayOn = !wfOverlayOn;
    for (const idx in wfBlocks) {
        wfBlocks[idx].overlay.style.display = wfOverlayOn ? 'block' : 'none';
    }
    document.getElementById('wf-overlay-btn').textContent = wfOverlayOn ? '🧭 Bands ✓' : '🧭 Bands';
    if (wfOverlayOn) drawWfOverlay();
}

function wfOverlayLabel(ctx, x, y, text, color, align) {
    ctx.font = '12px monospace';
    ctx.textAlign = align || 'center';
    const tw = ctx.measureText(text).width;
    const bx = align === 'right' ? x - tw : (align === 'left' ? x : x - tw / 2);
    ctx.fillStyle = 'rgba(0, 0, 0, 0.75)';
    ctx.fillRect(bx - 3, y - 10, tw + 6, 14);
    ctx.fillStyle = color;
    ctx.fillText(text, x, y);
}

function drawWfOverlay() {
    // Per-dongle feature overlay: dongles can differ in tune
    // frequency (manual overrides) AND in demod (recorded)
    // bandwidth, so each block draws its own actual geometry
    for (const idx in wfBlocks) {
    const block = wfBlocks[idx];
    const canvas = block.overlay;
    const w = canvas.clientWidth, h = canvas.clientHeight;
    if (w === 0 || h === 0) continue;
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    // x position of a frequency offset in kHz relative to the
    // target center — zoom-aware (the visible window is
    // [off - span/2, off + span/2] around the target center)
    const spanHalf = wfSpanKhz(block) / 2, vOff = block.zoomOffKHz || 0;
    const x = khz => w / 2 + ((khz - vOff) / spanHalf) * (w / 2);
    const inView = k => k >= vOff - spanHalf - 0.5 && k <= vOff + spanHalf + 0.5;

    // Actually recorded (demod) bandwidth of THIS dongle: the
    // manual override if set, else the mode default (full ±120 kHz
    // on broadcast-FM tunes, 22 kHz on satellite bands)
    const dmeta = (dongleCards[idx] && dongleCards[idx].lastD) || null;
    let bwKhz;
    if (dmeta && dmeta.manual_bw_khz !== null && dmeta.manual_bw_khz !== undefined) {
        bwKhz = dmeta.manual_bw_khz;
    } else {
        const c = (block.centerMHz !== null && block.centerMHz !== undefined) ? block.centerMHz : lastSharedMHz;
        bwKhz = autoDemodKhz(c);
    }

    // Expected signal band at the target center: ±17.5 kHz FM
    // deviation on the ISS SSTV downlink; the Meteor LRPT stream
    // is wide OQPSK (~±60 kHz)
    const lrpt = !!(satTrackInfo && /meteor/i.test(satTrackInfo.name || ''));
    const sigHalf = lrpt ? 60 : 17.5;
    const sigName = lrpt ? 'LRPT signal \u00b160 kHz' : 'SSTV/FM signal \u00b117.5 kHz';
    ctx.fillStyle = 'rgba(83, 215, 105, 0.08)';
    ctx.fillRect(x(-sigHalf), 0, x(sigHalf) - x(-sigHalf), h);
    ctx.strokeStyle = 'rgba(83, 215, 105, 0.5)';
    ctx.setLineDash([]);
    for (const k of [-sigHalf, sigHalf]) {
        ctx.beginPath(); ctx.moveTo(x(k), 0); ctx.lineTo(x(k), h); ctx.stroke();
    }

    // Recorded (demod) passband edges at the ACTUAL bandwidth
    ctx.strokeStyle = 'rgba(243, 156, 18, 0.8)';
    if (bwKhz < 120) {
        ctx.setLineDash([5, 4]);
        for (const k of [-bwKhz, bwKhz]) {
            ctx.beginPath(); ctx.moveTo(x(k), 0); ctx.lineTo(x(k), h); ctx.stroke();
        }
        ctx.setLineDash([]);
    }

    // Signal-strength measurement band: center 20 FFT bins ≈ ±4.7 kHz
    ctx.strokeStyle = 'rgba(46, 204, 113, 0.9)';
    for (const k of [-4.7, 4.7]) {
        ctx.beginPath(); ctx.moveTo(x(k), h - 46); ctx.lineTo(x(k), h - 26); ctx.stroke();
    }

    // DC spike: dongle is tuned +60 kHz off, so the spike sits at
    // +60 kHz — the middle of the right half of the display
    ctx.strokeStyle = 'rgba(231, 76, 60, 0.9)';
    ctx.setLineDash([2, 3]);
    ctx.beginPath(); ctx.moveTo(x(60), 0); ctx.lineTo(x(60), h); ctx.stroke();
    ctx.setLineDash([]);

    // kHz axis relative to the target center, along the bottom
    ctx.font = '12px monospace';
    ctx.textAlign = 'center';
    ctx.fillStyle = '#888';
    // axis ticks adapt to the zoom window
    const stepKhz = spanHalf <= 4 ? 1 : spanHalf <= 8 ? 2.5 : spanHalf <= 15 ? 5
                  : spanHalf <= 30 ? 10 : spanHalf <= 60 ? 30 : 60;
    const t0 = Math.ceil((vOff - spanHalf) / stepKhz) * stepKhz;
    for (let k = t0; k <= vOff + spanHalf + 0.01; k += stepKhz) {
        ctx.fillText((k > 0 ? '+' : '') + (Math.round(k * 10) / 10), x(k), h - 4);
    }

    // Band allocation areas (BANDS) intersecting the visible
    // window — light shading with a name label; the band holding
    // the current center (e.g. the whole 137–138 MHz Orbcomm
    // downlink band in Orbcomm mode) is emphasized in green
    const centerMHz = (block.centerMHz !== null && block.centerMHz !== undefined) ? block.centerMHz : lastSharedMHz;
    const visLo = vOff - spanHalf, visHi = vOff + spanHalf;
    for (const band of BANDS) {
        if (centerMHz === null) break;
        const loK = (band.lo - centerMHz) * 1000, hiK = (band.hi - centerMHz) * 1000;
        if (hiK < visLo - 0.5 || loK > visHi + 0.5) continue;   // not visible
        const x1 = Math.max(0, x(loK)), x2 = Math.min(w, x(hiK));
        if (x2 - x1 < 2) continue;
        const isCenter = centerMHz >= band.lo && centerMHz < band.hi;
        ctx.fillStyle = isCenter ? 'rgba(83, 215, 105, 0.13)' : 'rgba(120, 144, 180, 0.07)';
        ctx.fillRect(x1, 0, x2 - x1, h);
        if (x2 - x1 > 70) wfOverlayLabel(ctx, (x1 + x2) / 2, 30, band.name, isCenter ? '#53d769' : '#8fa3c8');
    }

    // Labels (only what is inside the visible window)
    if (inView(0)) wfOverlayLabel(ctx, x(0), 44, sigName, '#53d769');
    if (bwKhz < 120) {
        if (inView(-bwKhz)) wfOverlayLabel(ctx, x(-bwKhz) + 6, 16, '◄ recorded ±' + bwKhz + ' kHz', '#f39c12', 'left');
        if (inView(bwKhz)) wfOverlayLabel(ctx, x(bwKhz) - 6, 16, 'recorded ±' + bwKhz + ' kHz ►', '#f39c12', 'right');
    } else {
        if (inView(0)) wfOverlayLabel(ctx, x(0), 16, 'recorded: full ±120 kHz band', '#f39c12');
    }
    if (inView(0)) wfOverlayLabel(ctx, x(0), h - 30, 'signal meter ±5 kHz', '#2ecc71');
    if (inView(60)) wfOverlayLabel(ctx, x(60), h - 12, 'DC spike +60 kHz', '#e74c3c');
    }
}

window.addEventListener('resize', () => {
    if (wfOverlayOn) drawWfOverlay();
    // crossing the mobile breakpoint re-negotiates the WebSocket
    // row rate (30 rows/s narrow, 60 wide — see connectWaterfallWS)
    const narrow = window.innerWidth < 860;
    if (narrow !== wfNarrow) {
        wfNarrow = narrow;
        if (wfWsLive()) {
            try { wfSocket.send('rate=' + wfWsRate()); } catch (e) {}
        }
    }
});

// ---------- Dongle state → waterfall blocks ----------
async function fetchWaterfall() {
    try {
        applyDongles(await (await fetch('/dongles.json')).json());
    } catch(e) { /* fetch failed — cards keep last state */ }
}

// Dongle state onto the waterfall blocks + control cards —
// shared by the /dongles.json fallback poll and the WS 'dongles'
// topic push
function applyDongles(dongles) {
    try {
        // prune blocks/cards of dongles removed at runtime
        // (Set lookup: O(1) per block instead of O(n) some() scan)
        const activeIds = new Set(dongles.map(d => d.id));
        for (const rid of Object.keys(wfBlocks)) {
            if (!activeIds.has(rid)) {
                const rb = wfBlocks[rid];
                if (rb.block && rb.block.parentNode) rb.block.parentNode.removeChild(rb.block);
                delete wfBlocks[rid];
                delete dongleCards[rid];
            }
        }
        for (const d of dongles) {
            const b = ensureWfBlock(d);
            applyAdsbMapView(b, d);
            // Frequency axis center for hover/click: the dongle's
            // manual override if set, else the shared tune frequency
            // The waterfall centers on the dongle's ACTUAL tuned
            // frequency (dongles.json tuned_mhz, set by the capture
            // thread on every connect/retune); fall back to the
            // manual override, DAB block, or the shared satellite
            // tune only before the first connect
            b.centerMHz = d.tuned_mhz
                || (d.dab && d.dab_freq_mhz ? d.dab_freq_mhz : null)
                || ((d.manual_frequency_mhz !== null && d.manual_frequency_mhz !== undefined)
                ? d.manual_frequency_mhz : (satModeFreqs[d.sat_mode || 'meteor'] || lastSharedMHz));
            updateDongleCard(d);
        }
        // the overlay follows per-dongle geometry (recorded
        // bandwidth, override frequencies) — redraw with the poll
        if (wfOverlayOn) drawWfOverlay();
    } catch(e) { /* bad data — cards keep last state */ }
}

// Polling-fallback row fetch (only while the WebSocket is down):
// last=1 per dongle — the waterfall scrolls client-side, the full
// buffer need not be transferred. Runs at 200 ms so the fallback
// keeps its old ~5 rows/s rate without dragging dongles.json along.
// Re-entrancy guard: a slow fetch must not overlap the next interval
// tick (overlapping loops would double-feed rows into the ring).
// Dongles are fetched in parallel via Promise.all, not sequentially.
let fetchRowsBusy = false;
async function fetchWaterfallRows() {
    if (fetchRowsBusy) return;
    fetchRowsBusy = true;
    try {
        const ids = Object.keys(wfBlocks).filter(idx => {
            const b = wfBlocks[idx];
            return b.centerMHz !== null && b.centerMHz !== undefined;
        });
        await Promise.all(ids.map(async idx => {
            const b = wfBlocks[idx];
            try {
                const r = await fetch('/waterfall.json?d=' + encodeURIComponent(idx) + '&last=1');
                const data = await r.json();
                if (data.length > 0)
                    wfRowIn(b, { db: linToDb(data[data.length - 1]) });
            } catch(e) {}
        }));
    } finally {
        fetchRowsBusy = false;
    }
}

