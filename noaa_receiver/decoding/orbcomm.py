"""Orbcomm receiver: satellite IoT downlink on 137.0-138.0 MHz.

A dongle switched to the Orbcomm mode (dashboard button, mirroring the
AIS mode switch) tunes to config.ORBCOMM_CENTER_HZ = 137.5 MHz: one
2.4 MHz capture spans the whole downlink band. Unlike AIS (two fixed
channels), the satellites sit anywhere in the band on a 2.5 kHz raster
with up to +/-2.5 kHz Doppler, so the receiver finds each active
satellite in the spectrum: per waterfall-row FFT it clusters band
energy above the per-bin noise floor, and every cluster becomes a
dynamically tracked demodulation channel (created on appearance,
dropped after ORBCOMM_CHANNEL_TIMEOUT_SECS of silence).

Radio layer (chain ported from Frank Bieberly's ORBCOMM-receiver,
realtime_decoder.py, validated against real passes; framing cross-checked
against arXiv:2503.02118 (OrbID), patent US8750429B2 and the
emitters.space downlink analysis; confirmed on the station's own
2026-11-11 18:05 UTC capture, Manual_137.7137MHz_20261111_180528):

- SDPSK 4800 sym/s with symmetric +/-90 deg phase steps: a '1' is a
  +90 deg step, a '0' a -90 deg step between neighbouring symbols, so
  the demodulator is DIFFERENTIAL PHASE, not a frequency discriminator
  (measured on the 2026-11-11 capture: the instantaneous frequency sits
  near 0 within a symbol - the old sign-of-instantaneous-frequency slicer
  decoded nothing on real signals). Chain per channel: mix to baseband,
  two-stage low-pass + decimate 2.4 MHz -> 9600 Hz (2 samples/symbol),
  root-raised-cosine matched filter (alpha 0.4, 17 taps), Mueller-Mueller
  symbol-timing loop (5-tap sinc interpolator, 2nd-order loop), Costas
  carrier loop, then bit = sign of the phase step.
- The downlink is a CONTINUOUS 4800 bps stream while a satellite is
  up (not slot bursts like AIS): packets follow each other back-to-back
  on a fixed 96-bit grid, so the bit-grid phase is constant during a
  pass and locks after the first checksum-valid packet.
- Sync packets start with the three bytes 65 A8 F9, followed by the
  one-byte satellite id (byte 3), the downlink channel number, and a
  little-endian frame counter (bytes 6..9); one Sync per minor frame
  (4800 bits = 1 s). The 24-bit sync pattern is the demod anchor.
- Packets: 12 bytes, the first byte is the type (0x65 Sync, 0x1A
  Message, 0x1B Uplink, 0x1C Downlink, 0x1D Network, 0x1E Fill, 0x22
  Orbital); the Ephemeris type 0x1F takes TWO grid slots (24 bytes) and
  carries the satellite's own position (ECEF, 20-bit fields) plus GPS
  week / time-of-week - the live satellite position on the dashboard is
  decoded from the satellite's telemetry itself. The time field counts
  UTC, not GPS time (reading it as GPS time is 18 s ahead - the current
  GPS-UTC leap offset - which put the decoded positions 112 km off
  CelesTrak; read as UTC they match ORBCOMM FM108/FM116 within 5 km).
  Message payloads are user traffic and private - only structure
  (type, length) is surfaced, never content.
- Checksum: Fletcher-16 over the whole packet (mod 256, sum2 trailing
  sum1); a good packet leaves both sums zero. This validates every
  packet before it is logged, like the AIS FCS residue.
- Bit order: bytes are transmitted LSB-first on air (the header byte
  0x65 shows up as the bit pattern 10100110); both byte orders and both
  polarities are tried, whichever validates wins.

Live data (mirrors the AIS dashboard section): per-channel stats and
position in state.orbcomm_channels, the newest decoded packets in
state.orbcomm_packets, and every decoded packet appended to the
orbcomm_messages table (trimmed to ORBCOMM_LOG_KEEP_HOURS).
"""
import json
import threading
import time
from collections import deque
from datetime import datetime, timedelta

import numpy as np

from .. import db
from .. import state
from ..sdr.dsp import frequency_shift, sinc_taps
from ..calibration import SDR_DONGLE_GAIN, correction_info, tuning_correction
from ..config import (ORBCOMM_BAND_HZ, ORBCOMM_CENTER_HZ,
                      ORBCOMM_CHANNEL_TIMEOUT_SECS, ORBCOMM_LOG_KEEP_HOURS,
                      ORBCOMM_SYMRATE, LAT, LON,
                      FFT_SIZE, IQ_BLOCK, SDR_GAIN, SDR_OFFSET_HZ, SDR_RATE)

# Demod rate: 2.4 MHz -> 9600 Hz (250x, two stages 10x + 25x) = 2
# samples per symbol at 4800 baud, as in the reference decoder (its
# timing loop and Costas loop run at 2 sps)
ORBCOMM_FS = 2 * ORBCOMM_SYMRATE
SYM_SAMP = 2
assert SDR_RATE % ORBCOMM_FS == 0
_BLK_S = (IQ_BLOCK // 2) / SDR_RATE   # block duration, seconds
ORBCOMM_WF_BLOCKS = max(8, round(4.27e-3 / _BLK_S))   # one row per ~4 ms
# Rolling bit buffer per channel: ~0.9 s of stream. The grid scan
# needs at most 192 bits ahead of its anchor; trials keep a little
# history so a header straddling block edges is still found.
_BITBUF = 4096
_TRIALBUF = 2048
# A channel is dropped when it has produced no checksum-valid packet
# for this long - whether it never locked (a persistent local carrier
# looks like a carrier but never validates) or its last packet is
# older than this (a one-off false lock; real satellites emit Sync
# packets continuously, so seconds without one means not a satellite).
# The band detector opens noise-cluster channels constantly; each
# costs ~3-4 ms of CPU per 13.7 ms batch, so a short timeout plus the
# opening cap keeps the demod budget bounded.
_NOLOCK_TIMEOUT_SECS = 12.0
# Maximum simultaneously demodulating channels. A real pass has 1-2
# satellites; beyond this the detector's noise clusters would spend
# the whole CPU budget (and starve a real satellite's lock attempt).
# A carrier arriving while every slot is taken is ignored until a
# slot frees (drop timeout above, at most _NOLOCK_TIMEOUT_SECS).
_MAX_DEMOD_CHANNELS = 4

# ---------- Fletcher-16 (mod 256, over the whole packet) ----------

def fletcher16(data):
    """(sum1, sum2) of the Fletcher-16 checksum over a bytes-like."""
    s1 = s2 = 0
    for b in bytes(data):     # bytes() also normalizes numpy arrays
        s1 = (s1 + b) % 256
        s2 = (s1 + s2) % 256
    return s1, s2

def fletcher_tail(data):
    """The two bytes that make the full packet's Fletcher sums zero:
    fletcher16(data + fletcher_tail(data)) == (0, 0)."""
    s1, s2 = fletcher16(data)
    return bytes(((-(s1 + s2)) % 256, s2 % 256))

# ---------- packet types and contents ----------

PACKET_TYPES = {
    0x65: "Sync", 0x1A: "Message", 0x1B: "Uplink", 0x1C: "Downlink",
    0x1D: "Network", 0x1E: "Fill", 0x1F: "Ephemeris", 0x22: "Orbital",
}
EPHEMERIS = 0x1F
SYNC = 0x65
# Sync packet layout (measured on the 2026-11-11 capture, matches the
# OrbID paper's Figure 1): 65 A8 F9 | sat id (1 byte, index 3) | downlink
# channel | frame counter (4 bytes LE, indices 6..9) | Fletcher (2 bytes)
SYNC_PATTERN = bytes([0x65, 0xA8, 0xF9])
SYNC_SAT_ID_IX = 3
SYNC_FRAME_IX = 6

# GPS-UTC leap seconds (18 since 2017-01-01, still 18 in 2026). The
# ephemeris time field is labelled GPS week/tow but the satellites
# broadcast UTC in it: read as GPS time the decoded positions were 18 s
# (112 km at 7.17 km/s) off CelesTrak; read as UTC they match within 5 km.
GPS_UTC_LEAP_SECONDS = 18

# Known Orbcomm satellite ids (Sync byte 3) -> (name, NORAD catalog
# number). Verified 2026-11-11 against CelesTrak: decoded positions of
# 0x26 matched ORBCOMM FM108 (41187) and 0x2E ORBCOMM FM116 (41189)
# within 4-5 km. Extend as more ids are seen.
SATELLITES = {
    0x26: ("ORBCOMM FM108", 41187),
    0x2E: ("ORBCOMM FM116", 41189),
}

def sat_name(sat_id):
    """sat id byte (int) -> (name, norad) or (None, None)."""
    if sat_id is None:
        return None, None
    return SATELLITES.get(sat_id, (None, None))

# Published Orbcomm downlink channelization (ORBCOMM system overview,
# Table D.1 / emitters.space): channel number n (hex) -> 137 MHz + n *
# 2.5 kHz. Used only to LABEL a detected carrier with its nominal
# channel; satellites sit anywhere on the 2.5 kHz raster with Doppler.
ORBCOMM_DOWNLINK_CHANNELS = {
    0x050: 137.2000, 0x05A: 137.2250, 0x064: 137.2500, 0x073: 137.2875,
    0x07D: 137.3125, 0x09F: 137.3975, 0x0B0: 137.4400, 0x0B8: 137.4600,
    0x109: 137.6625, 0x10F: 137.6275, 0x113: 137.6875, 0x11B: 137.7075,
    0x11D: 137.7125, 0x127: 137.7375, 0x140: 137.8000,
}

def channel_label(freq_hz):
    """Nearest PUBLISHED downlink channel for a received frequency (the
    satellites sit on the 2.5 kHz raster with up to ~+/-3 kHz Doppler at
    137 MHz, so a carrier can round to a raster point that is not in the
    published table - e.g. 137.6647 MHz is channel 0x109 = 137.6625 MHz
    seen +2.2 kHz): {'channel': '0x109', 'nominal_mhz': 137.6625,
    'offset_khz': 2.2}, or None when farther than +/-3 kHz from every
    published channel."""
    best = None
    for n, mhz in ORBCOMM_DOWNLINK_CHANNELS.items():
        nom = mhz * 1e6
        d = freq_hz - nom
        if best is None or abs(d) < abs(best[2]):
            best = (n, mhz, d)
    n, mhz, d = best
    if abs(d) > 3000.0:
        return None
    return {"channel": f"0x{n:03X}", "nominal_mhz": mhz,
            "offset_khz": round(d / 1e3, 1), "published": True}

def _ecef_to_lla(x, y, z):
    """ECEF (m) -> (lat, lon, alt m); closed-form per EPSG 373-07-2 p.97
    (the same source ORBCOMM-receiver uses)."""
    a = 6378137.0
    f = 1.0 / 298.257223563
    b = a * (1.0 - f)
    e2 = 1.0 - b * b / (a * a)
    eps = e2 / (1.0 - e2)
    p = np.sqrt(x * x + y * y)
    q = np.arctan2(z * a, p * b)
    lat = np.arctan2(z + eps * b * np.sin(q) ** 3,
                     p - e2 * a * np.cos(q) ** 3)
    lon = np.arctan2(y, x)
    v = a / np.sqrt(1.0 - e2 * np.sin(lat) ** 2)
    alt = p / np.cos(lat) - v
    return float(np.degrees(lat)), float(np.degrees(lon)), float(alt)

def _lla_to_ecef(lat_deg, lon_deg, alt_m):
    """(lat, lon, alt) -> ECEF (m), WGS84. Inverse of _ecef_to_lla."""
    lat = np.radians(lat_deg)
    lon = np.radians(lon_deg)
    a = 6378137.0
    f = 1.0 / 298.257223563
    e2 = 1.0 - (1.0 - f) ** 2
    v = a / np.sqrt(1.0 - e2 * np.sin(lat) ** 2)
    return ((v + alt_m) * np.cos(lat) * np.cos(lon),
            (v + alt_m) * np.cos(lat) * np.sin(lon),
            (v * (1.0 - e2) + alt_m) * np.sin(lat))


def _az_el(x, y, z, lat_deg=LAT, lon_deg=LON, alt_m=0.0):
    """Satellite ECEF -> (azimuth, elevation) in degrees as seen from the
    station (config LAT/LON)."""
    sx, sy, sz = _lla_to_ecef(lat_deg, lon_deg, alt_m)
    dx, dy, dz = x - sx, y - sy, z - sz
    lat = np.radians(lat_deg)
    lon = np.radians(lon_deg)
    # ECEF -> ENU rotation
    e = -np.sin(lon) * dx + np.cos(lon) * dy
    n = -np.sin(lat) * np.cos(lon) * dx - np.sin(lat) * np.sin(lon) * dy \
        + np.cos(lat) * dz
    u = np.cos(lat) * np.cos(lon) * dx + np.cos(lat) * np.sin(lon) * dy \
        + np.sin(lat) * dz
    horiz = np.hypot(e, n)
    return float(np.degrees(np.arctan2(e, n)) % 360.0), \
        float(np.degrees(np.arctan2(u, horiz)))


def parse_ephemeris(data):
    """Satellite position + time + station-relative az/el from a 24-byte
    Ephemeris packet.

    Field layout per ORBCOMM-receiver (validated against live
    satellites): payload is packet bytes 2..21 in REVERSE order; the
    20-bit ECEF components are 5-hex-char fields with per-nibble
    reversal, scaled +/- max_r_sat around zero.

    The week/tow field counts UTC, not GPS time (see GPS_UTC_LEAP_SECONDS):
    gps_time is the raw field read as GPS time, utc_time subtracts the
    leap offset - utc_time is the one that matches CelesTrak TLE
    positions (verified 2026-11-11: within 5 km, vs 112 km as GPS time).
    """
    if len(data) < 22:
        return None
    ph = bytes(data).hex()
    payload = "".join(ph[xx:xx + 2] for xx in range(42, 2, -2))
    try:
        week = int(payload[:4], 16)
        tow = int(payload[4:10], 16)

        def comp(field):   # 5 reversed hex chars -> 20-bit int
            s = field[::-1]
            return int(s[:2][::-1], 16) + 256 * int(s[2:4][::-1], 16) \
                + 65536 * int(s[4:], 16)

        max_r, scale = 8378155.0, 1048576.0

        def ecef(field):
            return 2.0 * comp(field) * max_r / scale - max_r

        x = ecef(payload[35:40])
        y = ecef(payload[30:35])
        z = ecef(payload[25:30])
        lat, lon, alt = _ecef_to_lla(x, y, z)
        gps = datetime(1980, 1, 6) + timedelta(weeks=week, seconds=tow)
        utc = gps - timedelta(seconds=GPS_UTC_LEAP_SECONDS)
        az, el = _az_el(x, y, z)
    except (ValueError, ZeroDivisionError):
        return None
    sid = data[1] if len(data) > 1 else None
    name, norad = sat_name(sid)
    return {"lat": round(lat, 5), "lon": round(lon, 5), "alt": round(alt),
            "gps_time": gps.strftime("%Y-%m-%d %H:%M:%S"),
            "utc_time": utc.strftime("%Y-%m-%d %H:%M:%S"),
            "gps_week": week, "az": round(az, 1), "el": round(el, 1),
            "sat_id": f"{sid:02x}" if sid is not None else None,
            "sat_name": name, "norad": norad}

# ---------- bit-level framing ----------

# The Sync packet's first three bytes 65 A8 F9 as they appear on air, in
# all four orientations: (pattern, lsb-first bytes, inverted polarity).
# LSB-first + non-inverted is the live-satellite case (measured on the
# 2026-11-11 capture); the others are kept because a wrong assumption
# costs nothing (the checksum rejects false anchors).
_H = tuple((b >> i) & 1 for b in SYNC_PATTERN for i in range(7, -1, -1))
_H_LSB = tuple(b for byte in range(3) for b in reversed(_H[byte * 8:byte * 8 + 8]))
_HEADER_CANDIDATES = (
    (_H, False, False),
    (_H_LSB, True, False),
    (tuple(1 - b for b in _H), False, True),
    (tuple(1 - b for b in _H_LSB), True, True),
)
# Pre-converted +/-1 match vectors for _find_anchor's correlations
# (it runs up to 10 phases x 4 candidates per channel per batch -
# rebuilding these per call showed up in the profile)
_HEADER_MATCHERS = tuple((np.array(p, dtype=np.int8) * 2 - 1, rev, pol)
                         for p, rev, pol in _HEADER_CANDIDATES)

def _bytes_from_bits(bits, rev, pol):
    """A bit array -> packet bytes. `rev`: the air bits are LSB-first
    per byte; `pol`: the demodulator's frequency polarity was inverted
    (every bit flipped)."""
    n = (len(bits) // 8) * 8
    if n < len(bits):
        bits = np.asarray(bits[:n], dtype=np.int8)
    b = np.asarray(bits, dtype=np.int8).reshape(-1, 8)
    if rev:
        b = b[:, ::-1]
    if pol:
        b = 1 - b
    powers = 2 ** np.arange(7, -1, -1)
    return (b.astype(np.int64) * powers).sum(axis=1).astype(np.uint8)

def _header_byte(bits, rev, pol):
    return int(_bytes_from_bits(bits[:8], rev, pol)[0])

def _try_packet(bits, start, rev, pol, header=None):
    """Checksum-valid packet bytes at `start`, or None. The length is
    192 bits for the Ephemeris type (two grid slots), else 96."""
    seg = bits[start:start + 192 if header == EPHEMERIS else start + 96]
    if len(seg) < (192 if header == EPHEMERIS else 96):
        return None
    data = _bytes_from_bits(seg, rev, pol)
    if header is not None and data[0] != header:
        return None
    s1, s2 = fletcher16(data)
    if s1 or s2:
        return None
    return data

def _find_anchor(bits, from_ix=0):
    """Header scan: the first checksum-valid Sync packet at or after
    `from_ix` in the bit stream, as (start index, packet bytes, (rev,
    pol)). Anchors the 96-bit grid; without a valid Fletcher no random
    bit noise can pass (the AIS flag+CRC scan works the same way).
    Searching forward from the failed slot after a corrupted packet
    is what makes re-anchoring progress: restarting from the buffer
    head would find the already-seen first Sync and rewind the grid
    into seen packets forever.

    from_ix also bounds the correlation itself: a header match at or
    after from_ix has all 8 of its bits there, so the candidate window
    is sliced first - the per-batch incremental scan (demod_batch)
    correlates ~160 bits instead of the whole rolling buffer."""
    if len(bits) < 96:
        return None
    from_ix = max(0, int(from_ix))
    seg = bits[from_ix:]
    x = np.asarray(seg, dtype=np.int8) * 2 - 1
    for f, rev, pol in _HEADER_MATCHERS:
        corr = np.correlate(x, f, mode="valid") == len(f)
        for ix in np.flatnonzero(corr):
            data = _try_packet(bits, int(ix) + from_ix, rev, pol,
                               header=SYNC)
            if data is not None:
                return int(ix) + from_ix, data, (rev, pol)
    return None

# ---------- per-channel demod state ----------

# Channel filter chain (reference decoder's plan, two decimation
# stages so the FIRs stay cheap): 2.4 MHz -> 240 kHz -> 9600 Hz, then
# the RRC matched filter at 2 samples/symbol. SDPSK at 4800 baud with
# RRC alpha 0.4 occupies +/-3.4 kHz; the neighboring Orbcomm channel
# (>=25 kHz away) and the offset-tuned DC spike (60 kHz) stay outside.
_T1 = sinc_taps(60000, 61)                          # 2.4 MHz stage, dec 10
_T1_C = _T1.astype(np.complex64)
_T2 = sinc_taps(4500, 501, fs=240000)               # 240 kHz stage, dec 25
_T2_C = _T2.astype(np.complex64)
_DEC1, _DEC2 = 10, 25
_FS_MID = SDR_RATE // _DEC1                          # 240 kHz


def _rrc_taps(num_taps, alpha, sps):
    """Root-raised-cosine FIR at `sps` samples/symbol (CommPy's
    rrcosfilter, ported - no scipy here)."""
    n = int(num_taps)
    fs = float(sps)
    ts = 1.0
    h = np.zeros(n)
    for x in range(n):
        t = (x - n / 2) / fs
        if t == 0.0:
            h[x] = 1.0 - alpha + 4.0 * alpha / np.pi
        elif alpha != 0 and abs(abs(t) - ts / (4.0 * alpha)) < 1e-9:
            h[x] = (alpha / np.sqrt(2.0)) * (
                (1 + 2 / np.pi) * np.sin(np.pi / (4 * alpha))
                + (1 - 2 / np.pi) * np.cos(np.pi / (4 * alpha)))
        else:
            h[x] = (np.sin(np.pi * t * (1 - alpha) / ts)
                    + 4 * alpha * (t / ts) * np.cos(np.pi * t * (1 + alpha) / ts)) \
                   / (np.pi * t * (1 - (4 * alpha * t / ts) ** 2) / ts)
    return (h / np.sqrt((h ** 2).sum())).astype(np.complex64)


_RRC = _rrc_taps(SYM_SAMP * 8 * 2 + 1, 0.4, SYM_SAMP)   # 17 taps, alpha 0.4

# Timing loop (Mueller-Mueller, as in the reference decoder): 5-tap sinc
# interpolator, error tanh(Re(dz * conj(prev))) once per symbol, 2nd
# order loop. Costas loop removes the residual carrier/Doppler rotation
# before the differential phase slicing.
_TR_TH = np.array([-2., -1., 0., 1., 2.])
_TR_W = np.sqrt(np.hamming(5))
_TR_ALPHA = 0.0005
_TR_BETA = 2.0 * np.sqrt(_TR_ALPHA)
_CL_ALPHA = 0.05
_CL_BETA = 0.2 * _CL_ALPHA ** 2


def new_channel_state(did, key, freq_hz):
    """Fresh demodulation state for one tracked satellite channel."""
    return {
        "dongle": did, "key": key,
        "freq_hz": freq_hz,          # smoothed carrier centroid (display)
        # Fixed rotator offset: recomputing it from the drifting centroid
        # would switch the frequency_shift LUT mid-stream (its period
        # changes with the offset, invalidating st["rot"]) and jump the
        # rotation phase; the Costas loop tracks the residual Doppler
        # instead. Quantized to 500 Hz to bound the LUT cache.
        "shift_hz": int(SDR_OFFSET_HZ + (ORBCOMM_CENTER_HZ
                                        - _quantize(freq_hz))),
        "rot": 0,                    # offset rotator counter (dsp.frequency_shift)
        "t1_tail": np.zeros(len(_T1) - 1, dtype=np.complex64),
        "t2_tail": np.zeros(len(_T2) - 1, dtype=np.complex64),
        "rrc_tail": np.zeros(len(_RRC) - 1, dtype=np.complex64),
        "dec1_pos": 0, "dec2_pos": 0,
        # timing loop + costas loop state
        "tau": 0.0, "dtau": 0.0, "tr_counter": 0,
        "tr_buf": np.zeros(5, dtype=np.complex64),
        "tr_dz": np.zeros(3, dtype=np.complex64),
        "last_sym": 0j,
        "cl_phase": 0.0, "cl_freq": 0.0,
        "f96_count": 0,              # 9600 Hz samples consumed (symbol grid)
        # Carrier tracking: the band detector's centroid can be a few
        # hundred Hz off (offline analysis frequencies by ~1 kHz), which
        # the narrow Costas loop cannot pull in fast (0.25 cycles/symbol
        # at 1 kHz), and the satellite Doppler drifts ~250 Hz over a
        # 48 s capture. Every 2 s the residual carrier is re-estimated as
        # the power-weighted centroid of the 9600 Hz spectrum (the SDPSK
        # hump is symmetric around the carrier; a 4th-power line is NOT
        # reliable here - modulation artifacts sit at ~4.5 kHz in x^4)
        # and removed with a phase-continuous rotator.
        "carr_hz": None, "carr_buf": np.empty(0, dtype=np.complex64),
        "carr_phase": 0.0,
        "sym": np.empty(0, dtype=np.complex64),   # costas-compensated symbols
        "bits": np.empty(0, dtype=np.int8), "bit_base": 0,
        "trial": [np.empty(0, dtype=np.int8) for _ in range(SYM_SAMP)],
        "trial_last": [None] * SYM_SAMP,   # last symbol per trial phase
        "lock_last": None,                  # last symbol of the locked phase
        "phase": None, "orient": None,
        "grid": None,                # next expected packet start (absolute)
        "rescan": None,              # anchor search floor after a bad packet
        "seen": deque(maxlen=64),     # recent packet hex (dedup)
        "packets": 0, "bad": 0, "last_packet": 0.0,
        "sat_id": None, "sat_name": None, "norad": None,
        "lat": None, "lon": None, "alt": None,
        "gps_time": None, "utc_time": None, "gps_week": None,
        "az": None, "el": None,
        "frame": None, "channel": None,
        "first_seen": time.time(), "last_seen": time.time(),
    }


def _channel_filter_batch(c, st):
    """Offset-rotated 2.4 MHz IQ batch -> 9600 Hz complex samples.

    Two polyphase stages (the FIR is evaluated only at the kept
    samples, via sliding_window_view dot products), then the RRC
    matched filter. Filter tails and decimation phases carry across
    batches exactly like the AIS chain."""
    x = np.concatenate([st["t1_tail"], c])
    st["t1_tail"] = x[-(len(_T1) - 1):].copy()
    m1 = len(x) - len(_T1) + 1
    if m1 <= 0:
        return np.empty(0, dtype=np.complex64)
    start1 = (-st["dec1_pos"]) % _DEC1
    st["dec1_pos"] = (st["dec1_pos"] + m1) % _DEC1
    f1 = (np.lib.stride_tricks.sliding_window_view(x, len(_T1))
          [start1::_DEC1] @ _T1_C)
    y = np.concatenate([st["t2_tail"], f1])
    st["t2_tail"] = y[-(len(_T2) - 1):].copy()
    m2 = len(y) - len(_T2) + 1
    if m2 <= 0:
        return np.empty(0, dtype=np.complex64)
    start2 = (-st["dec2_pos"]) % _DEC2
    st["dec2_pos"] = (st["dec2_pos"] + m2) % _DEC2
    f2 = (np.lib.stride_tricks.sliding_window_view(y, len(_T2))
          [start2::_DEC2] @ _T2_C)
    z = np.concatenate([st["rrc_tail"], f2])
    st["rrc_tail"] = z[-(len(_RRC) - 1):].copy()
    m3 = len(z) - len(_RRC) + 1
    if m3 <= 0:
        return np.empty(0, dtype=np.complex64)
    return np.lib.stride_tricks.sliding_window_view(z, len(_RRC)) @ _RRC


def _bits_append(st, new_bits):
    st["bits"] = np.concatenate([st["bits"], new_bits])
    if len(st["bits"]) > _BITBUF:
        cut = len(st["bits"]) - _BITBUF
        st["bits"] = st["bits"][cut:]
        st["bit_base"] += cut


def _scan_channel(st, now):
    """New checksum-valid packets in the locked-phase bit stream.

    While the 96-bit grid is anchored, packets are read back-to-back
    from it (Ephemeris consuming two slots); when a packet fails the
    checksum the grid is dropped and the Sync header scan re-anchors
    it FROM THE FAILED SLOT onward - a corrupted packet costs at most
    the seconds until the next Sync packet, exactly like the AIS flag
    scan between frames."""
    found = []
    bits = st["bits"]
    base = st["bit_base"]
    if st["grid"] is not None:
        while True:
            off = st["grid"] - base
            if off < 0:
                st["grid"] = None   # fell out of the rolling buffer
                st["rescan"] = base  # anchor search: whole buffer
                break
            if off + 96 > len(bits):
                break                # wait for more of the stream
            head = _header_byte(bits[off:], *st["orient"])
            if head not in PACKET_TYPES:
                st["bad"] += 1
                st["grid"] = None
                st["rescan"] = base + off
                break
            need = 192 if head == EPHEMERIS else 96
            if off + need > len(bits):
                break                # wait for the rest of the packet
            data = _try_packet(bits, off, *st["orient"], header=head)
            if data is None:
                st["bad"] += 1
                st["grid"] = None
                st["rescan"] = base + off
                break
            found.append((data, st["grid"]))
            st["grid"] += need
    if st["grid"] is None:
        lo = max(0, st.get("rescan", 0) - base)
        anchor = _find_anchor(bits, lo)
        if anchor is not None:
            ix, data, orient = anchor
            st["orient"] = orient
            st["rescan"] = None
            found.append((data, base + ix))
            st["grid"] = base + ix + (192 if data[0] == EPHEMERIS else 96)
    out = []
    for data, _pos in found:
        hexstr = bytes(data).hex()
        if hexstr in st["seen"]:
            continue
        st["seen"].append(hexstr)
        out.append(data)
    return out


def _timing_costas_batch(mf, st):
    """Matched-filter samples at 9600 Hz -> Costas-compensated symbols.

    Per-sample Mueller-Mueller timing loop (5-tap sinc interpolator,
    error once per symbol) followed by the Costas carrier loop, both
    ported from the reference decoder. Runs at 2 samples/symbol, so a
    27 ms live batch is ~250 iterations - cheap next to the old 48 kHz
    per-batch work."""
    tau, dtau, counter = st["tau"], st["dtau"], st["tr_counter"]
    buf, dz = st["tr_buf"], st["tr_dz"]
    cl_phase, cl_freq = st["cl_phase"], st["cl_freq"]
    last = st["last_sym"]
    out = np.empty(len(mf), dtype=np.complex64)
    th, w = _TR_TH, _TR_W
    for i in range(len(mf)):
        buf[:-1] = buf[1:]
        buf[-1] = mf[i]
        hi = np.sinc(th - tau) * w
        s = np.dot(buf, hi[::-1])
        out[i] = s
        dz[:-1] = dz[1:]
        dz[-1] = s
        d = -np.dot(dz, _DZ_TAPS)
        counter += 1
        if counter >= SYM_SAMP:
            counter -= SYM_SAMP
            prev = out[i - 1] if i else last
            err = np.tanh((d * np.conj(prev)).real)
            dtau += _TR_ALPHA * err
            tau += _TR_BETA * err
        tau += dtau / SYM_SAMP
        comp = s * np.exp(-1j * cl_phase)
        pe = np.sign(comp.real) * comp.imag - np.sign(comp.imag) * comp.real
        cl_freq += _CL_BETA * pe
        cl_phase += _CL_ALPHA * pe + cl_freq
        last = s
    st.update(tau=tau, dtau=dtau, tr_counter=counter, tr_buf=buf.copy(),
              tr_dz=dz.copy(), cl_phase=cl_phase, cl_freq=cl_freq,
              last_sym=last)
    # costas-compensated symbol values at the loop's sample points; the
    # caller slices them per symbol phase
    return out


_DZ_TAPS = np.array([-1.0, 0.0, 1.0])


def demod_batch(c, st):
    """One IQ batch for one channel -> new valid packet bytes.

    Trial phase: the symbol grid phase is unknown, so both sample
    offsets within a symbol (2 sps) are sliced into their own rolling
    bit streams and the Sync scan looks for a validating packet in
    each; the first checksum-valid packet locks the phase (the stream
    is continuous and the timing loop tracks it, so the phase stays
    put for the whole pass). Locked phase: the single stream is
    scanned on its 96-bit grid.

    Bits are differential phase: bit = 1 when the phase step to the
    neighbouring symbol is +90 deg (reference decoder's slicer).
    """
    mf = _channel_filter_batch(c, st)
    if len(mf) < 2 * SYM_SAMP:
        return []
    # rolling buffer of the uncorrected signal; the first estimate comes
    # after just 0.5 s (so a mis-centred channel is corrected before the
    # timing loop can lock onto a bad phase), later ones every 2 s. The
    # centroid of the buffer's spectrum IS the current residual carrier
    # (absolute, relative to the fixed channel shift), assigned directly.
    buf = np.concatenate([st["carr_buf"], mf])
    win = ORBCOMM_FS // 2 if st["carr_hz"] is None else 2 * ORBCOMM_FS
    if len(buf) >= win:
        seg = buf[-win:]
        sp = np.abs(np.fft.fftshift(np.fft.fft(seg))) ** 2
        fr = np.fft.fftshift(np.fft.fftfreq(len(seg), 1.0 / ORBCOMM_FS))
        m = np.abs(fr) <= 4000.0
        w = sp[m]
        cent = float((w * fr[m]).sum() / w.sum())
        if st["carr_hz"] is None:
            state.log_console(f"🛰 Orbcomm: channel {st['key']} carrier offset "
                              f"{cent:+.1f} Hz locked")
        st["carr_hz"] = cent
        st["carr_buf"] = np.empty(0, dtype=np.complex64)
    else:
        st["carr_buf"] = buf
    if st["carr_hz"]:
        # phase-continuous rotator: phase accumulates at the current rate
        n = np.arange(len(mf), dtype=np.float64)
        mf = mf * np.exp(-1j * (st["carr_phase"]
                                + 2 * np.pi * st["carr_hz"] * n / ORBCOMM_FS))
        st["carr_phase"] += 2 * np.pi * st["carr_hz"] * len(mf) / ORBCOMM_FS
    syms = _timing_costas_batch(mf, st)
    n0 = st["f96_count"]
    st["f96_count"] += len(syms)
    now = time.time()
    if st["phase"] is None:
        for ph in range(SYM_SAMP):
            trial = st["trial"][ph]
            start = (ph - n0) % SYM_SAMP
            d = syms[start::SYM_SAMP]
            if len(d) < 1:
                continue
            # carry the last symbol across batches: the differential
            # phase needs the symbol before the first one of this batch
            prev = st["trial_last"][ph]
            d_full = np.concatenate(([prev], d)) if prev is not None else d
            st["trial_last"][ph] = d[-1]
            if len(d_full) < 2:
                continue
            dd = d_full[1:] * np.conj(d_full[:-1])
            new_bits = (np.arctan2(dd.imag, dd.real) > 0).astype(np.int8)
            trial = np.concatenate([trial, new_bits])
            if len(trial) > _TRIALBUF:
                trial = trial[-_TRIALBUF:]
            st["trial"][ph] = trial
            # Only Fletcher-test header matches that involve new bits:
            # the new bits are the last len(new_bits) positions (after
            # the rolling-buffer truncation), and a 96-bit packet that
            # only completes now starts at most 95 bits before them.
            anchor = _find_anchor(trial, max(0, len(trial) - len(new_bits) - 95))
            if anchor is None:
                continue
            ix, data, orient = anchor
            st["phase"] = ph
            st["orient"] = orient
            st["bits"] = trial.astype(np.int8)
            st["bit_base"] = 0
            st["lock_last"] = d[-1]
            st["bad_at_lock"] = st["bad"]
            st["grid"] = ix + (192 if data[0] == EPHEMERIS else 96)
            st["seen"].append(bytes(data).hex())
            return [data]        # lock: the grid takes over from here
        return []
    start = (st["phase"] - n0) % SYM_SAMP
    d = syms[start::SYM_SAMP]
    if len(d) >= 1:
        prev = st["lock_last"]
        d_full = np.concatenate(([prev], d)) if prev is not None else d
        st["lock_last"] = d[-1]
        if len(d_full) >= 2:
            dd = d_full[1:] * np.conj(d_full[:-1])
            _bits_append(st, (np.arctan2(dd.imag, dd.real) > 0).astype(np.int8))
    packets = _scan_channel(st, now)
    # the reference decoder resets when too many packets fail; do the
    # same by dropping the symbol-phase lock (both phases are retried,
    # and the timing loop keeps running so a drifted clock re-locks)
    if st["bad"] - st.get("bad_at_lock", 0) > 8:
        st["phase"] = None
        st["trial"] = [np.empty(0, dtype=np.int8) for _ in range(SYM_SAMP)]
        st["trial_last"] = [None] * SYM_SAMP
        st["bits"] = np.empty(0, dtype=np.int8)
        st["bit_base"] = 0
        st["grid"] = None
        return packets
    return packets

# ---------- decoded packets -> state, log, waterfall marks ----------

def _display_entry(st):
    return {
        "dongle": st["dongle"], "key": st["key"],
        "freq_khz": round(st["freq_hz"] / 1000.0, 1),
        "channel": channel_label(st["freq_hz"]),
        "packets": st["packets"], "bad": st["bad"],
        "first_seen": round(st["first_seen"], 2),
        "last_seen": round(st["last_seen"], 2),
        "last_packet": round(st["last_packet"], 2),
        "sat_id": st["sat_id"], "sat_name": st["sat_name"],
        "norad": st["norad"], "frame": st["frame"],
        "lat": st["lat"], "lon": st["lon"], "alt": st["alt"],
        "az": st["az"], "el": st["el"],
        "gps_time": st["gps_time"], "utc_time": st["utc_time"],
        "gps_week": st["gps_week"],
    }

def handle_packets(st, packets, now=None):
    """Decode contents, update the live channel registry, the packet
    ring, the persistent log and the dongle card's waterfall marks."""
    now = now if now is not None else time.time()
    khz = (st["freq_hz"] - ORBCOMM_CENTER_HZ) / 1000.0
    de = state.sdrs.get(st["dongle"])
    for data in packets:
        st["packets"] += 1
        st["last_packet"] = now
        ptype = PACKET_TYPES.get(data[0], "Unrecognized")
        entry = {
            "ts": round(now, 2),
            "time": datetime.now().strftime("%H:%M:%S"),
            "dongle": st["dongle"],
            "freq_khz": round(st["freq_hz"] / 1000.0, 1),
            "type": ptype, "hex": bytes(data).hex(),
        }
        if ptype == "Sync" and len(data) >= 10:
            # 65 A8 F9 | sat id (byte 3) | channel | frame counter LE
            sid = data[SYNC_SAT_ID_IX]
            name, norad = sat_name(sid)
            st["sat_id"] = f"{sid:02x}"
            st["sat_name"], st["norad"] = name, norad
            st["frame"] = int.from_bytes(bytes(data[SYNC_FRAME_IX:SYNC_FRAME_IX + 4]),
                                         "little")
            st["channel"] = channel_label(st["freq_hz"])
            entry["sat_id"] = st["sat_id"]
            entry["sat_name"] = name
            entry["norad"] = norad
            entry["frame"] = st["frame"]
            entry["channel"] = st["channel"]
        elif ptype == "Ephemeris":
            pos = parse_ephemeris(data)
            if pos:
                st.update(pos)
                entry.update(pos)
                if pos.get("sat_id"):
                    st["sat_id"] = pos["sat_id"]
                    st["sat_name"], st["norad"] = pos["sat_name"], pos["norad"]
        _log_message(entry)
        with state.orbcomm_lock:
            state.orbcomm_packets.append(entry)
            state.orbcomm_channels[st["key"]] = _display_entry(st)
        if de is not None:
            with de["lock"]:
                de.setdefault("wf_marks", deque(maxlen=64)).append(khz)

_log_lock = threading.Lock()
_log_appends = 0

def _trim_log():
    cutoff = time.time() - ORBCOMM_LOG_KEEP_HOURS * 3600
    try:
        with db.write() as cur:
            cur.execute("DELETE FROM orbcomm_messages WHERE ts < ?", (cutoff,))
    except Exception:
        pass

def _log_message(entry):
    """Append one decoded packet to the station database; never fatal."""
    global _log_appends
    with _log_lock:
        try:
            with db.write() as cur:
                cur.execute(
                    "INSERT INTO orbcomm_messages (ts, entry) VALUES (?,?)",
                    (entry.get("ts", time.time()),
                     json.dumps(entry, separators=(",", ":"))))
            _log_appends += 1
            if _log_appends % 256 == 0:
                _trim_log()
        except Exception as e:
            state.log_console(f"Orbcomm log write failed: {e}", "warn")

def orbcomm_log(count=200):
    """Newest-first tail of the persistent packet log."""
    try:
        count = max(1, min(int(count), 2000))
    except ValueError:
        count = 200
    out = []
    for r in db.query("SELECT entry FROM orbcomm_messages"
                      " ORDER BY id DESC LIMIT ?", (count,)):
        try:
            out.append(json.loads(r["entry"]))
        except ValueError:
            continue
    return out

def orbcomm_status():
    """Snapshot for /orbcomm.json and the WS 'orbcomm' topic: tracked
    channels with their stats and satellite positions, plus the most
    recent decoded packets for the live feed."""
    with state.orbcomm_lock:
        channels = sorted(state.orbcomm_channels.values(),
                          key=lambda c: -c.get("last_seen", 0))
        packets = list(state.orbcomm_packets)
        enabled = state.orbcomm_enabled
        dongle = state.orbcomm_dongle
    return {"enabled": enabled, "dongle": dongle, "channels": channels,
            "packets": packets[-40:]}

def load_log_summary():
    """Startup line for the console: how many packets the persistent
    log holds (not loaded into memory - it is queryable via
    /orbcommlog.json)."""
    try:
        r = db.query_one("SELECT COUNT(*) AS n FROM orbcomm_messages")
        state.log_console(f"🛰 Orbcomm packet log: {r['n']} packets "
                          f"on record (last {ORBCOMM_LOG_KEEP_HOURS} h)")
    except Exception:
        pass

# ---------- capture thread ----------

def _band_bin_range(correction):
    """FFT bin slice covering ORBCOMM_BAND_HZ in display (rolled-row)
    coordinates: bin 256 of the rolled row is the display center =
    ORBCOMM_CENTER_HZ + correction (the tuner's crystal correction
    shifts what the labeled center really is)."""
    bin_hz = SDR_RATE / FFT_SIZE
    lo = ORBCOMM_BAND_HZ[0] - ORBCOMM_CENTER_HZ - correction
    hi = ORBCOMM_BAND_HZ[1] - ORBCOMM_CENTER_HZ - correction
    k_lo = max(0, int(256 + np.floor(lo / bin_hz)))
    k_hi = min(FFT_SIZE, int(256 + np.ceil(hi / bin_hz)))
    return k_lo, k_hi, bin_hz

def _detect_channels(mag_rolled, det, k_lo, k_hi, bin_hz, correction):
    """Active carrier clusters in the band -> per-channel updates.

    Per-bin noise-floor EMA: static carriers (the offset-tuned DC
    spike, local land-mobile) raise their own bins' floor and stop
    counting as activity; a satellite that appears lights its bins
    above 2.5x the floor. Clusters (2-bin gaps bridged) become
    channel candidates at their power-weighted centroid.
    """
    band = mag_rolled[k_lo:k_hi]
    if det["floor"] is None:
        det["floor"] = band.astype(np.float64).copy()
    floor = det["floor"]
    floor += 0.02 * (band - floor)
    active = band > 2.5 * floor
    # mask the display position of the dongle's own DC spike
    rot = int(SDR_OFFSET_HZ / SDR_RATE * FFT_SIZE)
    dc = 256 + rot + int(round(correction / bin_hz))
    lo_i = max(0, dc - k_lo - 4)
    hi_i = min(len(active), dc - k_lo + 5)
    active[lo_i:hi_i] = False
    found = []
    n = len(active)
    i = 0
    while i < n:
        if not active[i]:
            i += 1
            continue
        j = i
        gap = 0
        while j < n and gap <= 2:
            if active[j]:
                j += 1
                gap = 0
            else:
                j += 1
                gap += 1
        j -= gap          # trailing gap bins are not part of the cluster
        seg = band[i:j]
        w = seg / max(seg.sum(), 1e-9)
        center_bin = i + float((w * np.arange(len(seg))).sum())
        freq = (ORBCOMM_CENTER_HZ + correction
                + (center_bin - (256 - k_lo)) * bin_hz)
        found.append((freq, float(seg.max() / max(floor[i:j].mean(), 1e-9))))
        i = j
    return found

def _quantize(freq_hz):
    """500 Hz steps: bounds the frequency_shift phasor cache (the
    per-channel shift follows the Doppler-drifting centroid, and every
    distinct offset value would otherwise live in the LUT cache
    forever); residual offset is removed by the demodulator's
    two-tone center tracker."""
    return int(round(freq_hz / 500.0) * 500)

def orbcomm_capture_thread(did):
    """rtl_tcp/rtl_sdr connection + band-scan + per-channel demod for a
    dongle switched to Orbcomm reception. Mirrors the AIS capture
    thread's connection lifecycle (handshake, gain, reconnect with
    backoff); instead of two fixed channels it tracks every carrier it
    finds in the 137.0-138.0 MHz downlink band."""
    from ..sdr.dsp import dc_remove, iq_to_complex
    from ..sdr.radio import (_IQReader, _PipeRecv, dongle_gain_db, push_wf_row,
                             live_audio_demod, new_state,
                             _kill_rtl_sdr, _rtl_tcp_connect, _spawn_rtl_sdr,
                             CAPTURE_BATCH, IQ_BLOCK, fft_offsets,
                             RTL_TCP_SET_FREQ, TUNER_NAMES, _rtl_tcp_set)

    entry = state.sdrs[did]
    det = {"floor": None, "channels": {}}
    dst = new_state()   # dsp chain state for the live-audio demod

    def orbcomm_reception_off():
        others = [d for d, e in state.sdrs.items()
                  if d != did and e.get('orbcomm')
                  and not e.get('closed') and not e.get('paused')]
        with state.orbcomm_lock:
            if others:
                state.orbcomm_enabled = True
                state.orbcomm_dongle = others[0]
                return
            state.orbcomm_enabled = False
            state.orbcomm_dongle = None

    with state.orbcomm_lock:
        state.orbcomm_enabled = True
        state.orbcomm_dongle = did
        state.orbcomm_channels = {}
    state.log_console(f"🛰 Orbcomm receiver on dongle {did}: "
                      f"{ORBCOMM_BAND_HZ[0]/1e6:.1f}-{ORBCOMM_BAND_HZ[1]/1e6:.1f} MHz")
    restart_backoff = 5.0
    while True:
        if entry.get("closed") or not entry.get("orbcomm") or entry.get("paused"):
            orbcomm_reception_off()
            return
        run_started = time.time()
        sock = None
        try:
            correction = tuning_correction(ORBCOMM_CENTER_HZ, did)
            tune = ORBCOMM_CENTER_HZ + SDR_OFFSET_HZ + correction
            entry["correction"], entry["correction_src"] = correction_info(ORBCOMM_CENTER_HZ, did)
            gain_db = dongle_gain_db(did)
            wf_phase = 0
            if entry.get("usb_idx") is not None:
                proc = _spawn_rtl_sdr(entry, tune, gain_db)
                if proc is None:
                    raise RuntimeError("rtl_sdr not available on this host")
                entry["proc"] = proc
                entry["connected"] = True
                entry["tuner"] = "USB (rtl_sdr)"
                entry["last_data"] = time.time()
                state.log_console(f"Connected to Orbcomm USB dongle {did} "
                                  f"(device {entry['usb_idx']}, rtl_sdr), tuned {tune}Hz "
                                  f"(offset +{SDR_OFFSET_HZ + correction}Hz, correction {correction:+d}Hz)")
                reader = _IQReader(_PipeRecv(proc.stdout), IQ_BLOCK)
            else:
                sock, tuner_type, _gain_count = _rtl_tcp_connect(entry["host"], entry["port"], gain_db)
                _rtl_tcp_set(sock, RTL_TCP_SET_FREQ, tune)
                entry['tuned_hz'] = tune - SDR_OFFSET_HZ
                entry["sock"] = sock
                entry["connected"] = True
                entry["tuner"] = TUNER_NAMES.get(tuner_type, f"rtl_tcp type {tuner_type}")
                entry["last_data"] = time.time()
                state.log_console(f"Connected to Orbcomm rtl_tcp {did}, tuned {tune}Hz "
                                  f"(offset +{SDR_OFFSET_HZ + correction}Hz, correction {correction:+d}Hz)")
                reader = _IQReader(sock, IQ_BLOCK)
            k_lo, k_hi, bin_hz = _band_bin_range(correction)
            sig_bins = max(1, round(39375 / (SDR_RATE / FFT_SIZE)))
            while True:
                if entry.get("closed") or not entry.get("orbcomm"):
                    break
                raw = reader.read_batch(CAPTURE_BATCH)
                if raw is None:
                    state.log_console(f"IQ stream ended (Orbcomm dongle {did}), reconnecting...", "warn")
                    break
                entry["last_data"] = time.time()
                c = iq_to_complex(raw)
                c = dc_remove(c, dst)   # LO/DC spike cancellation (all modes)
                # Live audio for the 🔊 Listen button: mode-dispatched demod
                # of the batch center (the dashboard's demod selector applies
                # here too) — skipped unless someone is listening
                audio = live_audio_demod(entry, did, c, ORBCOMM_CENTER_HZ, dst,
                                         only_if_listeners=True)
                if audio:
                    state.push_live_audio(entry, audio)
                # Waterfall + signal for the dongle card, plus the band
                # energy scan riding on the same FFTs (push_wf_row hands
                # back the rolled pre-normalization magnitude)
                wf_indices, wf_phase = fft_offsets(
                    len(c) // FFT_SIZE, ORBCOMM_WF_BLOCKS, wf_phase)
                for k in wf_indices:
                    try:
                        rolled = push_wf_row(entry, c, k, sig_bins)
                        for freq, _snr in _detect_channels(
                                rolled, det, k_lo, k_hi, bin_hz, correction):
                            _track_candidate(det, did, freq, bin_hz)
                    except Exception:
                        pass
                _demod_channels(det, c)
                _prune_channels(det)
        except Exception as e:
            if not entry.get("closed") and entry.get("orbcomm") and not entry.get("paused"):
                state.log_console(f"Orbcomm thread error (dongle {did}): {e}", "error")
        entry["connected"] = False
        entry["sock"] = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        _kill_rtl_sdr(entry.pop("proc", None))
        if entry.get("closed") or not entry.get("orbcomm") or entry.get("paused"):
            orbcomm_reception_off()
            return
        if time.time() - run_started >= 30:
            restart_backoff = 5.0
        else:
            restart_backoff = min(restart_backoff * 2, 15.0)
        time.sleep(restart_backoff)

def _track_candidate(det, did, freq, bin_hz):
    """Match a detected carrier to an existing channel (within 4 kHz -
    a pass's Doppler drifts by ~5 kHz over minutes, never 4 kHz per
    scan) or open a new one; refreshes the channel's last_seen. New
    channels open only while a demod slot is free (_MAX_DEMOD_CHANNELS
    - every channel costs CPU per batch, and the detector feeds noise
    clusters in constantly)."""
    for key, st in det["channels"].items():
        if abs(st["freq_hz"] - freq) < 4000.0:
            st["freq_hz"] += 0.25 * (freq - st["freq_hz"])
            st["last_seen"] = time.time()
            return
    if len(det["channels"]) >= _MAX_DEMOD_CHANNELS:
        return
    key = f"{did}:{_quantize(freq) // 1000}"
    st = new_channel_state(did, key, freq)
    det["channels"][key] = st
    state.log_console(f"🛰 Orbcomm: new carrier at "
                      f"{freq / 1e6:.4f} MHz — demodulating (channel {key})")

def _demod_channels(det, c):
    """One IQ batch through every tracked channel's demodulator."""
    for st in det["channels"].values():
        cc = frequency_shift(c, st["shift_hz"], SDR_RATE, st)
        packets = demod_batch(cc, st)
        if packets:
            handle_packets(st, packets)

def _prune_channels(det):
    """Drop dead channels: no carrier for ORBCOMM_CHANNEL_TIMEOUT_SECS
    (pass over / noise cluster), or no checksum-valid packet for
    _NOLOCK_TIMEOUT_SECS - a channel that never locked (persistent
    local carrier) and one whose last packet has gone stale (a one-off
    false lock would otherwise occupy a demod slot forever, since the
    carrier keeps being re-detected). The live registry entry lingers
    on the dashboard until it times out there."""
    now = time.time()
    for key in [k for k, st in det["channels"].items()
                if now - st["last_seen"] > ORBCOMM_CHANNEL_TIMEOUT_SECS
                or (st["packets"] == 0
                    and now - st["first_seen"] > _NOLOCK_TIMEOUT_SECS)
                or (st["packets"] > 0
                    and now - st["last_packet"] > _NOLOCK_TIMEOUT_SECS)]:
        st = det["channels"].pop(key)
        state.log_console(f"🛰 Orbcomm: channel {key} at "
                          f"{st['freq_hz'] / 1e6:.4f} MHz dropped "
                          f"({st['packets']} packets)")

# ---------- test/simulation helpers (used by tests/test_orbcomm.py) ----------

def sdpsk_modulate(data_bits, fs=SDR_RATE, amp=0.6):
    """SDPSK test signal, linear-ramp variant: +90 deg/symbol for a 1,
    -90 for a 0 ramps the carrier == continuous-phase +/-1200 Hz FSK
    (modulation index 0.5). The differential-phase slicer recovers the
    bits either way (over one symbol the phase advances +/-90 deg)."""
    up = np.repeat(np.array(data_bits, dtype=np.int8) * 2 - 1,
                   fs // ORBCOMM_SYMRATE)
    fm = up * (ORBCOMM_SYMRATE / 4.0)
    phase = 2 * np.pi * np.cumsum(fm) / fs
    return (amp * np.exp(1j * phase)).astype(np.complex64)

def sdpsk_modulate_steps(data_bits, fs=SDR_RATE, amp=0.6):
    """SDPSK test signal, phase-STEP variant (what the 2026-11-11
    recording actually shows: symmetric +/-90 deg steps at the symbol
    boundaries, near-zero instantaneous frequency within a symbol):
    each symbol holds a constant phase, advanced by +/-90 deg."""
    steps = (np.array(data_bits, dtype=np.int8) * 2 - 1) * (np.pi / 2.0)
    phase = np.repeat(np.cumsum(steps), fs // ORBCOMM_SYMRATE)
    return (amp * np.exp(1j * phase)).astype(np.complex64)

def packet_bits(data):
    """Packet bytes -> on-air bit order: LSB-first per byte (the
    orientation live satellites use)."""
    bits = []
    for b in data:
        for i in range(8):
            bits.append((b >> i) & 1)
    return bits

def build_packet(ptype, payload, sat_id=None):
    """A checksum-valid packet: type byte + payload + Fletcher tail."""
    data = bytes([ptype]) + bytes(payload)
    if sat_id is not None:
        data = bytes([ptype, sat_id]) + bytes(payload)
    return data + fletcher_tail(data)

def build_ephemeris(sat_id, x, y, z, week, tow):
    """24-byte Ephemeris packet for a chosen ECEF position (m) and GPS
    time (the inverse of parse_ephemeris)."""
    max_r, scale = 8378155.0, 1048576.0

    def field(v):
        t = int(round((v + max_r) * scale / (2 * max_r)))
        t = max(0, min(t, 2 ** 20 - 1))
        a, t = t & 0xFF, t >> 8
        b, c = t & 0xFF, t >> 8
        s = f"{a:02X}"[::-1] + f"{b:02X}"[::-1] + f"{c:1X}"
        return s[::-1]

    payload = (f"{week:04X}" + f"{tow:06X}"
               + field(0) * 3          # velocities: unused by the parser
               + field(z) + field(y) + field(x))
    # payload is packet bytes 2..21 in reverse order
    body = bytes([EPHEMERIS, sat_id]) + bytes.fromhex(
        "".join(payload[xx:xx + 2] for xx in range(len(payload) - 2, -1, -2)))
    return body + fletcher_tail(body)
