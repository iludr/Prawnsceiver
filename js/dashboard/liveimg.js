'use strict';
// liveimg.js — browser-side SSTV Robot 36 decoder for the /live.wav stream.
// Disabled by default (LIVE_IMAGE_ENABLED = false); the code stays functional.

// Live image rendering is disabled (browser-side SSTV decode
// of the /live.wav stream). Set to true to re-enable — all the
// renderer code below stays functional.
const LIVE_IMAGE_ENABLED = false;
if (!LIVE_IMAGE_ENABLED) {
    const lip = document.getElementById('liveimg-panel');
    if (lip) lip.hidden = true;
}
// ---------- Live image renderer (ISS Robot 36) ----------
// Decodes the /live.wav FM-demod audio in the browser and paints the
// image as it arrives, next to the polar pass view.
//   Robot 36: 1500-2300 Hz frequency tones, 320x240, 150 ms/line,
//        synced on the 1900/1200 Hz calibration header + VIS code
const LI_RATE = 48000;
const R36 = { W: 320, H: 240, LINE_MS: 150, SYNC_MS: 9, Y_OFF_MS: 12, Y_PX_MS: 0.275, Y_WIN_MS: 2.12, C_OFF_MS: 106, C_PX_MS: 0.1375, C_WIN_MS: 1.06 };
const liveImg = { active: false, mode: null, streaming: false, gen: 0 };

// ---- raw PCM ring buffer, absolute sample indexing ----
const liBuf = { arr: new Float32Array(LI_RATE * 30), start: 0, end: 0, abs: 0 };
function liAppend(samples) {
    if (liBuf.end + samples.length > liBuf.arr.length) {
        const keep = liBuf.end - liBuf.start;
        if (keep > 0) liBuf.arr.copyWithin(0, liBuf.start, liBuf.end);
        liBuf.abs += liBuf.start;
        liBuf.start = 0;
        liBuf.end = keep;
    }
    if (samples.length > liBuf.arr.length) return; // unreachable at 30 s cap
    if (liBuf.end + samples.length > liBuf.arr.length) {
        // drop oldest data, decoders resync on the next marker
        const drop = liBuf.end + samples.length - liBuf.arr.length;
        liBuf.abs += drop;
        liBuf.start += drop;
    }
    liBuf.arr.set(samples, liBuf.end);
    liBuf.end += samples.length;
}
function liAvail() { return liBuf.end - liBuf.start; }
function liWin(absStart, len, out) {
    const off = absStart - liBuf.abs;
    if (off < 0 || off + len > liBuf.end - liBuf.start) return false;
    out.set(liBuf.arr.subarray(liBuf.start + off, liBuf.start + off + len));
    return true;
}

// ---- /live.wav ingestion (skip 44-byte WAV header, byte-align, int16 -> float) ----
let liSkip = 44, liCarry = new Uint8Array(0), liLastData = 0, liAbort = null;
function liFeed(bytes) {
    if (liSkip > 0) {
        if (bytes.length <= liSkip) { liSkip -= bytes.length; return; }
        bytes = bytes.subarray(liSkip);
        liSkip = 0;
    }
    let buf = bytes;
    if (liCarry.length) {
        buf = new Uint8Array(liCarry.length + bytes.length);
        buf.set(liCarry); buf.set(bytes, liCarry.length);
        liCarry = new Uint8Array(0);
    }
    const usable = buf.length & ~1;
    if (usable < buf.length) liCarry = buf.subarray(usable);
    const n = usable >> 1;
    const f = new Float32Array(n);
    for (let i = 0; i < n; i++) f[i] = (buf[2 * i] | (buf[2 * i + 1] << 8)) / 32768;
    liAppend(f);
    liLastData = Date.now();
}

async function liStream() {
    liveImg.streaming = true;
    const myGen = liveImg.gen;
    let backoff = 2000;
    while (liveImg.active && myGen === liveImg.gen) {
        const ctrl = new AbortController();
        liAbort = ctrl;
        try {
            const res = await fetch('/live.wav', { signal: ctrl.signal });
            if (!res.ok || !res.body) throw new Error('stream unavailable');
            const reader = res.body.getReader();
            for (;;) {
                const { done, value } = await reader.read();
                if (done || !liveImg.active) break;
                liFeed(value);
                backoff = 2000;
            }
        } catch (e) { /* aborted or connection dropped */ }
        if (liveImg.active && myGen === liveImg.gen) {
            liStatus('reconnecting…');
            await new Promise(r => setTimeout(r, backoff));
            backoff = Math.min(backoff * 2, 15000);
        }
    }
    liveImg.streaming = false;
}

function liStatus(text) { document.getElementById('liveimg-status').textContent = text; }

// ---- Goertzel tone power (evaluates the DTFT at an exact frequency;
// short pixel windows are too coarse for integer-bin rounding) ----
function goertzel(win, freq) {
    const n = win.length;
    const coeff = 2 * Math.cos(2 * Math.PI * freq / LI_RATE);
    let s1 = 0, s2 = 0;
    for (let i = 0; i < n; i++) { const s0 = win[i] + coeff * s1 - s2; s2 = s1; s1 = s0; }
    return (s1 * s1 + s2 * s2 - coeff * s1 * s2) / (n * n);
}

// ---- tone -> level (1500 Hz black .. 2300 Hz white, 1900 Hz = chroma 128) ----
const LUM_FREQS = [];
for (let f = 1500; f <= 2300; f += 50) LUM_FREQS.push(f);
const liBank = new Float64Array(LUM_FREQS.length);
function toneLevel(win) {
    for (let i = 0; i < LUM_FREQS.length; i++) liBank[i] = goertzel(win, LUM_FREQS[i]);
    let bi = 0;
    for (let i = 1; i < LUM_FREQS.length; i++) if (liBank[i] > liBank[bi]) bi = i;
    let f = LUM_FREQS[bi];
    if (bi > 0 && bi < LUM_FREQS.length - 1) {
        const a = liBank[bi - 1], b = liBank[bi], c = liBank[bi + 1];
        const denom = a - 2 * b + c;
        if (denom !== 0) {
            const delta = 0.5 * (a - c) / denom;
            if (delta > -1 && delta < 1) f += delta * 50;
        }
    }
    return Math.max(0, Math.min(255, (f - 1500) / 3.1372549));
}

// ---- canvas ----
let liRowImg = null, liPairImg = null;
function liCanvasMode() {
    const c = document.getElementById('liveimg-canvas');
    const ctx = c.getContext('2d');
    c.width = R36.W; c.height = R36.H;
    liRowImg = ctx.createImageData(R36.W, 1); liPairImg = ctx.createImageData(R36.W, 2);
    ctx.fillStyle = '#000';
    ctx.fillRect(0, 0, c.width, c.height);
}

// ---- Robot 36 decoder ----
const w480 = new Float32Array(480), w605 = new Float32Array(605), w432 = new Float32Array(432), w102 = new Float32Array(102), w51 = new Float32Array(51), w1440 = new Float32Array(1440);
const sstv = { scan: 0, state: 'hdr', header: -1, imageStart: -1, lineStart: -1, y: 0, Y: null, C: null, hdrStart: 0, toneRef: 0 };
const ms = n => Math.round(n * LI_RATE / 1000);

function liFindSync(from, limit) {
    // Two-stage sync alignment. Coarse: a window dominated by 1200 Hz.
    // Refine: the 432-sample window (sync length) with the highest
    // 1200 Hz power marks the pulse start to ~0.25 ms.
    let hit = -1;
    for (let j = from; j + w605.length <= limit; j += 24) {
        if (!liWin(j, w605.length, w605)) return -1;
        const g12 = goertzel(w605, 1200);
        if (g12 > 4 * goertzel(w605, 1500) && g12 > 4 * goertzel(w605, 1900)) { hit = j; break; }
    }
    if (hit < 0) return -1;
    let best = -1, bestP = -1;
    for (let k = hit - 24; k + w432.length <= limit; k += 24) {
        if (!liWin(k, w432.length, w432)) break;
        const p = goertzel(w432, 1200);
        if (p > bestP) { bestP = p; best = k; }
        if (k > hit + w605.length) break;
    }
    // Reject noise: the sync must be within ~12 dB of the header leader tone
    if (best < 0 || sstv.toneRef <= 0 || bestP < sstv.toneRef / 4) return -1;
    return best;
}

function liSstv() {
    const absEnd = liBuf.abs + liAvail();
    if (sstv.state === 'hdr') {
        if (!liSstv.searchShown && sstv.scan > sstv.hdrStart + ms(2000)) {
            liStatus('Robot 36 — searching for SSTV header…');
            liSstv.searchShown = true;
        }
        while (sstv.scan + ms(650) <= absEnd) {
            const s = sstv.scan;
            const hdr = liWin(s, 480, w480) && goertzel(w480, 1900) > 4 * goertzel(w480, 1200)
                && liWin(s + ms(300), 480, w480) && goertzel(w480, 1200) > 4 * goertzel(w480, 1900)
                && liWin(s + ms(310), 480, w480) && goertzel(w480, 1900) > 4 * goertzel(w480, 1200)
                && liWin(s + ms(610), 480, w480) && goertzel(w480, 1200) > 4 * goertzel(w480, 1900);
            if (hdr) {
                sstv.header = s;
                sstv.toneRef = goertzel(w480, 1900);
                sstv.state = 'vis';
                liStatus('Robot 36 — header found, VIS…');
                break;
            }
            sstv.scan += 96; // 2 ms steps
        }
    }
    if (sstv.state === 'vis' && sstv.header + ms(910) <= absEnd) {
        let code = 0, ones = 0, ok = true;
        for (let i = 0; i < 8; i++) {
            if (!liWin(sstv.header + ms(640) + i * ms(30), 1440, w1440)) { ok = false; break; }
            if (goertzel(w1440, 1100) > goertzel(w1440, 1300)) { ones++; if (i < 7) code |= 1 << i; }
        }
        if (ok) {
            if (ones % 2 === 0 && code === 8) { // Robot 36
                sstv.imageStart = sstv.header + ms(910);
                sstv.lineStart = -1;
                sstv.y = 0;
                sstv.state = 'img';
                sstv.Y = new Float32Array(R36.W * R36.H);
                sstv.C = new Float32Array(R36.W * R36.H);
                liCanvasMode('sstv');
                liStatus('Robot 36 — image incoming…');
            } else {
                liSstvToHdr(sstv.header + 96);
            }
        }
    }
    if (sstv.state === 'img') {
        while (sstv.state === 'img') {
            if (sstv.lineStart < 0) {
                if (sstv.imageStart + ms(150) > absEnd) break;
                const p = liFindSync(sstv.imageStart, Math.min(absEnd, sstv.imageStart + ms(2500)));
                if (p < 0) {
                    if (sstv.imageStart + ms(2500) > absEnd) break;
                    liSstvToHdr(sstv.imageStart);
                    break;
                }
                sstv.lineStart = p;
            }
            if (sstv.lineStart + ms(R36.LINE_MS) > absEnd) break;
            liDecodeR36Line(sstv.lineStart, sstv.y);
            sstv.y++;
            if (sstv.y >= R36.H) {
                liSstvToHdr(sstv.lineStart + ms(R36.LINE_MS));
                liStatus('Robot 36 — image complete ✓');
                break;
            }
            const next = liFindSync(sstv.lineStart + ms(R36.LINE_MS), Math.min(absEnd, sstv.lineStart + ms(R36.LINE_MS + 40)));
            if (next < 0) {
                if (sstv.lineStart + ms(R36.LINE_MS + 40) > absEnd) break;
                liSstvToHdr(sstv.lineStart + ms(R36.LINE_MS));
                liStatus(`Robot 36 — signal lost after ${sstv.y} lines`);
                break;
            }
            sstv.lineStart = next;
            liStatus(`Robot 36 — line ${sstv.y}/${R36.H}`);
        }
    }
}

function liSstvToHdr(scanPos) {
    sstv.state = 'hdr';
    sstv.scan = scanPos;
    sstv.hdrStart = scanPos;
    liSstv.searchShown = false;
}

function liDecodeR36Line(start, y) {
    const base = y * R36.W;
    for (let i = 0; i < R36.W; i++) {
        const s = Math.round(start + (R36.Y_OFF_MS + i * R36.Y_PX_MS - R36.Y_WIN_MS / 2) * LI_RATE / 1000);
        if (!liWin(s, 102, w102)) return;
        sstv.Y[base + i] = toneLevel(w102);
    }
    for (let i = 0; i < R36.W; i++) {
        const s = Math.round(start + (R36.C_OFF_MS + i * R36.C_PX_MS - R36.C_WIN_MS / 2) * LI_RATE / 1000);
        if (!liWin(s, 51, w51)) return;
        sstv.C[base + i] = toneLevel(w51);
    }
    // show luma immediately, colorize the line pair once chroma is in
    const ctx = document.getElementById('liveimg-canvas').getContext('2d');
    const d = liRowImg.data;
    for (let x = 0; x < R36.W; x++) {
        const v = sstv.Y[base + x];
        d[4 * x] = d[4 * x + 1] = d[4 * x + 2] = v; d[4 * x + 3] = 255;
    }
    ctx.putImageData(liRowImg, 0, y);
    if (y % 2 === 1) {
        const p = liPairImg.data;
        for (let yy = 0; yy < 2; yy++) {
            const row = (y - 1 + yy) * R36.W;
            for (let x = 0; x < R36.W; x++) {
                const Y = sstv.Y[row + x];
                const even = ((y - 1 + yy) % 2 === 0);
                const cb = sstv.C[(even ? y - 1 + yy + 1 : y - 1 + yy) * R36.W + x];
                const cr = sstv.C[(even ? y - 1 + yy : y - 1 + yy - 1) * R36.W + x];
                const o = 4 * (yy * R36.W + x);
                p[o] = Math.max(0, Math.min(255, Y + 1.402 * (cr - 128)));
                p[o + 1] = Math.max(0, Math.min(255, Y - 0.344136 * (cb - 128) - 0.714136 * (cr - 128)));
                p[o + 2] = Math.max(0, Math.min(255, Y + 1.772 * (cb - 128)));
                p[o + 3] = 255;
            }
        }
        ctx.putImageData(liPairImg, 0, y - 1);
    }
}

// ---- lifecycle ----
function liveImgStart(mode) {
    liveImg.active = true;
    document.getElementById('liveimg-panel').hidden = false;
    document.getElementById('track-section').classList.add('live-image-on');
    liveImg.gen++;
    liveImg.mode = 'sstv';
    document.getElementById('liveimg-mode').textContent = 'ISS Robot 36';
    liCanvasMode();
    // reset all decoder state
    liBuf.start = liBuf.end = 0; liBuf.abs = 0;
    liSkip = 44; liCarry = new Uint8Array(0); liLastData = Date.now();
    Object.assign(sstv, { scan: 0, state: 'hdr', header: -1, imageStart: -1, lineStart: -1, y: 0, Y: null, C: null, hdrStart: 0, toneRef: 0 });
    liSstv.searchShown = false;
    liStatus('Robot 36 — waiting for transmission…');
    liStream();
}

function liveImgStop() {
    liveImg.active = false;
    document.getElementById('track-section').classList.remove('live-image-on');
    liStatus('pass ended');
    if (liAbort) { try { liAbort.abort(); } catch (e) {} }
}

function liveImgTick() {
    if (!liveImg.active) return;
    if (Date.now() - liLastData > 12000 && liAbort) {
        // stalled stream (server restart): force a reconnect
        try { liAbort.abort(); } catch (e) {}
        liLastData = Date.now();
    }
    liSstv();
}
