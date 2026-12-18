'use strict';
// bands.js — frequency allocation lookup (Germany / ITU Region 1) and band-jump dropdown.

// ---------- Frequency allocation lookup (Germany / ITU Region 1) ----------
// Coarse receive-side overview of what each part of the R820T range
// (24–1766 MHz) is normally used or reserved for — orientation for
// waterfall reading, not an authoritative band plan. When entries
// overlap, the narrowest match wins (e.g. ADS-B inside the aviation
// navigation band, 70 cm inside 433 ISM).
const BANDS = [
    // HF below 24 MHz — reachable only in direct-sampling mode
    // (the ⚡ checkbox); at 2.4 Msps the waterfall shows 0-2.4 MHz
    // and higher HF aliases into it (mod 2.4 MHz)
    { lo: 0.5,     hi: 1.7,    name: 'Medium-wave broadcast (AM)', desc: '531–1602 kHz AM radio, strong at night' },
    { lo: 1.7,     hi: 1.8,    name: 'Maritime / fixed mobile', desc: 'coastal radio, sparse' },
    { lo: 1.8,     hi: 2.0,    name: '160 m amateur band', desc: 'ham CW/SSB, NVIS regional' },
    { lo: 2.0,     hi: 2.3,    name: 'Fixed / maritime mobile', desc: 'utility stations' },
    { lo: 2.3,     hi: 2.5,    name: '120 m shortwave broadcast', desc: 'tropical AM band' },
    { lo: 2.5,     hi: 3.2,    name: 'Fixed / maritime / aero', desc: 'coast stations, VOLMET' },
    { lo: 3.2,     hi: 3.4,    name: '90 m shortwave broadcast', desc: 'tropical AM band' },
    { lo: 3.4,     hi: 3.9,    name: 'Fixed / maritime mobile', desc: 'utilities' },
    { lo: 3.9,     hi: 4.0,    name: '75 m shortwave broadcast', desc: '3.9–4.0 MHz' },
    { lo: 4.0,     hi: 4.75,   name: 'Fixed / maritime mobile', desc: 'coast stations, RTTY' },
    { lo: 4.75,    hi: 5.06,   name: '60 m shortwave broadcast', desc: '4.75–5.06 MHz AM' },
    { lo: 5.06,    hi: 5.9,    name: 'Fixed / maritime / aero', desc: 'utilities, VOLMET' },
    { lo: 5.9,     hi: 6.2,    name: '49 m shortwave broadcast', desc: '5.9–6.2 MHz, strong in the evenings' },
    { lo: 6.2,     hi: 6.4,    name: '43 m pirate radio', desc: 'unlicensed AM/USB broadcasts (~6.2–6.4, also 6.9 USB)' },
    { lo: 6.4,     hi: 7.0,    name: 'Fixed / maritime / aero', desc: 'coast stations, VOLMET' },
    { lo: 7.0,     hi: 7.3,    name: '40 m amateur band', desc: 'ham SSB/CW/digital, busy; pirates on 6.9 USB nearby' },
    { lo: 7.3,     hi: 7.85,   name: '41 m shortwave broadcast', desc: '7.45–7.85 MHz AM' },
    { lo: 7.85,    hi: 9.4,    name: 'Fixed / maritime / aero', desc: 'utilities' },
    { lo: 9.4,     hi: 9.9,    name: '31 m shortwave broadcast', desc: '9.4–9.9 MHz' },
    { lo: 9.9,     hi: 10.15,  name: 'Maritime + 30 m amateur', desc: '10.1–10.15 MHz ham CW/digital' },
    { lo: 10.15,   hi: 11.6,   name: 'Fixed / maritime / aero', desc: 'utilities' },
    { lo: 11.6,    hi: 12.1,   name: '25 m shortwave broadcast', desc: '11.6–12.1 MHz' },
    { lo: 12.1,    hi: 13.57,  name: 'Fixed / maritime / aero', desc: 'utilities, VOLMET' },
    { lo: 13.57,   hi: 13.87,  name: 'ISM 13.56 MHz', desc: 'industrial/scientific, RFID' },
    { lo: 13.87,   hi: 14.0,   name: 'Fixed / maritime', desc: 'utilities' },
    { lo: 14.0,    hi: 14.35,  name: '20 m amateur band', desc: 'the DX band — ham SSB/CW, daytime' },
    { lo: 14.35,   hi: 15.1,   name: 'Fixed / maritime / aero', desc: 'utilities' },
    { lo: 15.1,    hi: 15.8,   name: '19 m shortwave broadcast', desc: '15.1–15.8 MHz' },
    { lo: 15.8,    hi: 16.4,   name: 'Fixed / maritime', desc: 'utilities' },
    { lo: 16.4,    hi: 17.48,  name: 'Fixed / maritime / aero', desc: 'VOLMET, coast stations' },
    { lo: 17.48,   hi: 17.9,   name: '16 m shortwave broadcast', desc: '17.48–17.9 MHz' },
    { lo: 17.9,    hi: 18.068, name: 'Fixed / maritime', desc: 'utilities' },
    { lo: 18.068,  hi: 18.168, name: '17 m amateur band', desc: 'ham SSB/CW' },
    { lo: 18.168,  hi: 19.68,  name: 'Fixed / maritime / aero', desc: 'utilities; 18.9–19.02 broadcast' },
    { lo: 19.68,   hi: 21.0,   name: 'Fixed / maritime', desc: '19.68–19.8 MHz broadcast' },
    { lo: 21.0,    hi: 21.45,  name: '15 m amateur band', desc: 'ham SSB/CW, DX daytime' },
    { lo: 21.45,   hi: 21.85,  name: '13 m shortwave broadcast', desc: '21.45–21.85 MHz' },
    { lo: 21.85,   hi: 24.0,   name: 'Fixed / maritime / aero', desc: 'utilities' },
    { lo: 24.89,   hi: 24.99,  name: '12 m amateur band', desc: 'ham, sparse' },
    { lo: 24,      hi: 26.965,  name: 'Short-range devices', desc: 'below CB, sparse use' },
    { lo: 26.965,  hi: 27.405,  name: 'CB radio (citizens band)', desc: 'AM/FM, 40 channels, truckers & hobby' },
    { lo: 27.405,  hi: 28,      name: 'Short-range devices', desc: 'ISM fringe' },
    { lo: 28,      hi: 29.7,    name: '10 m amateur band', desc: 'ham shortwave, SSB/CW' },
    { lo: 29.7,    hi: 47,      name: 'Military / PMR low band', desc: 'analog FM land mobile, sparse' },
    { lo: 47,      hi: 68,      name: 'PMR / paging (former VHF TV)', desc: 'land mobile after TV moved out' },
    { lo: 68,      hi: 74.875,  name: 'PMR / rail', desc: 'analog land mobile' },
    { lo: 74.875,  hi: 87.5,    name: 'BOS 4 m band (German fire/police/rescue)', desc: 'analog FM dispatch, the scanner classic' },
    { lo: 87.5,    hi: 108,     name: 'FM broadcast radio', desc: 'public FM radio, RDS, always busy' },
    { lo: 108,     hi: 117.975, name: 'Aviation navigation', desc: 'VOR/ILS beacons, Morse IDs' },
    { lo: 117.975, hi: 137,     name: 'Airband (aviation voice AM)', desc: 'towers & aircraft' },
    { lo: 137,     hi: 138,     name: 'Satellite downlinks: Orbcomm IoT + weather sats (LRPT)', desc: 'Orbcomm IoT across the whole 137–138 MHz; Meteor/NOAA LRPT imagery — this station\'s home band' },
    { lo: 138,     hi: 144,     name: 'Space research / satellite downlinks', desc: 'telemetry & data' },
    { lo: 144,     hi: 146,     name: '2 m amateur band', desc: 'APRS DL at 144.8, FM calling 145.5' },
    { lo: 146,     hi: 149.9,   name: 'Commercial PMR', desc: 'taxi, utilities, mostly digital now' },
    { lo: 149.9,   hi: 156.2425,name: 'Rail & commercial PMR', desc: 'shunting & yard radio' },
    { lo: 156.2425,hi: 162.025, name: 'Marine VHF', desc: 'Ch 16 = 156.8 distress & calling' },
    { lo: 162.025, hi: 174,     name: 'Commercial / government PMR', desc: 'mostly digital (DMR/TETRA)' },
    { lo: 174,     hi: 230,     name: 'DAB+ digital radio (band III)', desc: 'former VHF TV, now audio broadcast' },
    { lo: 230,     hi: 400,     name: 'Military aeronautical (NATO UHF)', desc: 'air-ground, mostly encrypted' },
    { lo: 400,     hi: 406,     name: 'Satellite data collection', desc: 'meteorological & Argos' },
    { lo: 406,     hi: 410,     name: 'Radio astronomy / satellite EPIRB', desc: 'passive science; 406.1 distress beacons' },
    { lo: 410,     hi: 430,     name: 'Government / PMR', desc: 'TETRA, digital' },
    { lo: 430,     hi: 440,     name: '70 cm amateur + ISM 433', desc: 'ham + remotes, sensors, weather stations' },
    { lo: 440,     hi: 446,     name: 'Amateur / ISM fringe', desc: 'ATV & experiments' },
    { lo: 446.0,   hi: 446.2,   name: 'PMR446', desc: 'license-free handhelds, analog & digital' },
    { lo: 446.2,   hi: 470,     name: 'Commercial PMR (UHF)', desc: 'analog + digital land mobile' },
    { lo: 470,     hi: 694,     name: 'DVB-T2 digital TV (UHF)', desc: 'channels 21–48, high power' },
    { lo: 694,     hi: 790,     name: 'Mobile networks (700 MHz / 5G)', desc: '5G/LTE downlink' },
    { lo: 790,     hi: 960,     name: 'Mobile networks (GSM/LTE/5G)', desc: 'downlink receive, noise-like signals' },
    { lo: 960,     hi: 1215,    name: 'Aviation navigation (DME/TACAN)', desc: 'distance measuring, pulse pairs' },
    { lo: 1087.5,  hi: 1092.5,  name: 'ADS-B aircraft beacons', desc: 'position squitters at 1090 MHz' },
    { lo: 1215,    hi: 1240,    name: 'GNSS L2 / military', desc: 'GPS L2 1227.6, spread spectrum' },
    { lo: 1240,    hi: 1300,    name: '23 cm amateur band', desc: 'ham, ATV & data' },
    { lo: 1300,    hi: 1400,    name: 'Military radar / ATC (S-band)', desc: 'air surveillance radar, pulse trains' },
    { lo: 1400,    hi: 1427,    name: 'Radio astronomy (passive)', desc: 'Earth exploration, protected' },
    { lo: 1427,    hi: 1525,    name: 'Mobile / space operations', desc: 'mixed government & space' },
    { lo: 1525,    hi: 1559,    name: 'Inmarsat satellite downlink', desc: 'L-band satcom, narrowband channels' },
    { lo: 1559,    hi: 1610,    name: 'GNSS (GPS/Galileo L1)', desc: 'navigation, spread spectrum' },
    { lo: 1610,    hi: 1626.5,  name: 'Iridium satellite downlink', desc: '66-sat constellation, bursty data' },
    { lo: 1626.5,  hi: 1766,    name: 'MSS uplink / aeronautical satcom', desc: 'uplinks — weak on the ground' },
];
// Narrowest containing entry wins (handles nested bands)
function bandFor(mhz) {
    let best = null;
    for (const b of BANDS) {
        if (mhz >= b.lo && mhz < b.hi && (!best || b.hi - b.lo < best.hi - best.lo)) best = b;
    }
    return best;
}
function bandLabel(b) {
    if (!b) return '<span class="value-empty">no allocation data</span>';
    const fmt = (v) => (+v.toFixed(3)) + ' MHz';
    return `${b.name} <span class="band-range">(${fmt(b.lo)}–${fmt(b.hi)})</span>`;
}

// Band jump dropdown: typical use cases, one entry per region of the
// spectrum. Selecting one manual-tunes the whole station there
// (pauses satellite tracking, rejected during an active pass);
// "Auto" hands control back to the scheduler.
const BAND_PRESETS = [
    { label: '🛰 Auto — satellite tracking', f: 'auto' },
    { label: '🌊 HF 40 m FT8 → 7.074 MHz', f: 7.074 },
    { label: '🌊 HF 20 m FT8 → 14.074 MHz', f: 14.074 },
    { label: '🌊 HF 31 m shortwave broadcast → 9.7 MHz', f: 9.7 },
    { label: '📻 FM broadcast radio → 98.0 MHz', f: 98.0 },
    { label: '🚒 BOS 4 m fire/police (analog) → 85.5 MHz', f: 85.5 },
    { label: '✈ Airband voice AM (guard) → 121.5 MHz', f: 121.5 },
    { label: '🛰 Meteor LRPT downlink → 137.9 MHz', f: 137.9 },
    { label: '📡 APRS packet radio (DL) → 144.8 MHz', f: 144.8 },
    { label: '📻 2 m amateur FM calling → 145.5 MHz', f: 145.5 },
    { label: '🚢 Marine VHF Ch 16 → 156.8 MHz', f: 156.8 },
    { label: '🎧 DAB+ digital radio → 211.6 MHz', f: 211.6 },
    { label: '🔧 ISM 433 remotes & sensors → 433.92 MHz', f: 433.92 },
    { label: '🛰 ISS / 70 cm amateur → 437.55 MHz', f: 437.55 },
    { label: '📟 PMR446 handhelds → 446.1 MHz', f: 446.1 },
    { label: '📺 DVB-T2 digital TV → 546 MHz', f: 546.0 },
    { label: '📡 ADS-B aircraft beacons → 1090 MHz', f: 1090.0 },
    { label: '🛰 Iridium satellite downlink → 1622.5 MHz', f: 1622.5 },
];
function buildBandJump() {
    const sel = document.getElementById('band-jump');
    sel.replaceChildren();
    const opt = document.createElement('option');
    opt.value = '';
    opt.textContent = '📶 Jump to a band…';
    sel.appendChild(opt);
    for (const p of BAND_PRESETS) {
        const o = document.createElement('option');
        o.value = String(p.f);
        o.textContent = p.label;
        sel.appendChild(o);
    }
    sel.onchange = bandJump;
}
async function bandJump() {
    const sel = document.getElementById('band-jump');
    const val = sel.value;
    if (val === '') return;
    if (val === 'auto') {
        try {
            const res = await fetch('/tune?f=auto');
            const data = await res.json();
            if (res.ok && data.success) toast('Satellite tracking resumed');
            else toast('Auto tune failed: ' + (data.error || res.status), true);
        } catch (e) { toast('Auto tune failed: receiver unreachable', true); }
        sel.value = '';
        return;
    }
    const mhz = parseFloat(val);
    try {
        const res = await fetch('/tune?f=' + encodeURIComponent(mhz));
        const data = await res.json();
        if (!data.success) {
            toast('Tune failed: ' + (data.error || res.status), true);
            sel.value = '';
        } else {
            // Move ALL dongles along: clear per-dongle overrides so
            // every dongle rejoins the freshly selected shared
            // frequency (only after the tune succeeded — on failure,
            // parked dongles stay parked)
            try {
                const dres = await fetch('/dongles.json');
                const dongles = await dres.json();
                await Promise.all(dongles
                    .filter(d => d.manual_frequency_mhz !== null && d.manual_frequency_mhz !== undefined)
                    .map(d => fetch('/tune_dongle?d=' + encodeURIComponent(d.id) + '&f=auto')));
            } catch (e) { /* dongles.json unreachable — overrides survive */ }
            const b = bandFor(mhz);
            toast(`Tuned all dongles to ${mhz.toFixed(4)} MHz — ${b ? b.name : 'unknown band'} · Auto on this menu resumes tracking`);
            sel.value = '';
        }
    } catch (e) {
        toast('Tune failed: receiver unreachable', true);
        sel.value = '';
    }
}
