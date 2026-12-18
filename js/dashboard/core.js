'use strict';
// core.js — shared state, constants, and utilities for the prawnceiver dashboard.
// Loaded first; all other modules reference these via the global lexical scope.

// ---------- Shared state ----------
const startTime = Date.now();
let tleInfo = null;
// TLE sync progress bar state: ms timestamp of the last accepted
// sync request — bridges the gap between the button click and the
// scheduler picking the request up (~10 s) with a "starting" bar.
// tleSyncWasActive: the previous poll saw the sync running, so a
// following inactive poll means it FINISHED — the bar must hide,
// not fall back into the starting window.
let tleSyncClickAt = 0;
let tleSyncWasActive = false;
const WF_WIDTH = 512, WF_HEIGHT = 300, SPEC_HEIGHT = 110;
// Waterfall time axis: the canvas height is fixed; the per-dongle
// Time slider decides how much history those 300 px cover
// (2 s ... 2 min). Incoming rows are averaged into the pixel
// they land in, so a longer range lowers the line resolution,
// never the canvas height
const WF_TIME_MIN = 2, WF_TIME_MAX = 120, WF_TIME_DEFAULT = 5;
// dB row ring: long enough for the longest slider range at the
// WebSocket push rate (120 s x 60 rows/s = 7200 rows, ~7 MB per
// dongle) — replayWaterfall decimates from it on any change
const DB_RING_CAP = 7200;
// Capture span (kHz covered by the 512-bin FFT = SDR_RATE).
// Set from status.json's sdr_khz - NEVER hardcoded again: the
// pre-WebSocket frontend assumed 240 kHz from the original
// low-rate mode while the rows really spanned the full capture
// (2.4 MHz today) - every axis label and click-to-tune was 10x
// off (verified live: a 99.6 MHz broadcast station lands at the
// bin predicted by the 2.4 MHz span, nowhere near the 240 kHz
// model's position).
let SDR_KHZ = 2400;
// One waterfall block per dongle, built dynamically from /dongles.json.
// Blocks are keyed by dongle id ("host:port" of its rtl_tcp
// server; dongles are added/removed at runtime via /add_dongle).
// The primary dongle (live audio, recording) carries the
// recording-band highlight (wf-highlight) and a ★ badge.
const wfBlocks = {};   // dongle serial -> {wfCtx, specCtx, overlay, title, led, sig}

// ---------- Shared mutable state (collected from module sections) ----------
let leafletPromise = null;   // per-block state lives on b.miniMap/b.miniMarkers/b.miniFitted
const LIN_FULLSCALE = 31.875 * 512;   // dBFS reference (0.25*FFT*2)
let wfPainter = null;
if (typeof Worker !== 'undefined' && typeof OffscreenCanvas !== 'undefined') {
    try { wfPainter = new Worker('wf-worker.js'); } catch (e) {}
}
let wfSocket = null, wfWsBackoff = 5000;
const wfDecoder = new TextDecoder();
let wfNarrow = window.innerWidth < 860;
let wfOverlayOn = false;
const dongleCards = {};      // serial -> card handles
const MAX_CARD_POINTS = 300; // ~5 min of signal history at 1 Hz
let lastSharedMHz = null;    // shared tune frequency (from status.json)
const satModeFreqs = {};     // 'meteor'/'iss' -> MHz
let satTrackInfo = null;
let satTxFreqs = [];
let satRecHighlight = false;  // recording-band label shown (dedupe)
let satnogsCatnr = null;
let statusFails = 0;
let logoLightboxOn = false;
const PANELS = { 'status-panel': 'panel-status-collapsed' };
let liveAudioOn = null;   // serial of the dongle currently being listened to

// ---------- Utilities ----------
function flagEmoji(code) {
    if (!code || code.length !== 2) return '';
    return String.fromCodePoint(...code.toUpperCase().split('').map(c => 127397 + c.charCodeAt(0)));
}
function escHtml(s) {
    return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
// Marker color: airborne planes get a continuous altitude gradient —
// orange at low altitude through to violet at very high altitude;
function toast(msg, isError) {
    const t = document.getElementById('toast');
    t.textContent = msg;
    t.setAttribute('role', isError ? 'alert' : 'status');
    t.className = 'show' + (isError ? ' error' : '');
    clearTimeout(toast._timer);
    toast._timer = setTimeout(() => { t.className = ''; }, 4000);
}

// WS topic registry — panels.js populates this before connectWaterfallWS() runs.
const WS_TOPICS = {};
