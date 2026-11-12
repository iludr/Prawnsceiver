"""Tests for noaa_receiver.decoding.orbcomm: SDPSK demod (2 sps RRC +
Mueller-Mueller timing + Costas + differential phase), Fletcher-16
framing, 65 A8 F9 sync anchor, Ephemeris parsing (UTC time, az/el),
band channel detection, packet plumbing.

Run: python3 tests/test_orbcomm.py (needs numpy). Asserts:

- Fletcher-16 (mod-256 variant): hand-computed vector, and the tail
  property fletcher16(data + fletcher_tail(data)) == (0, 0)
- the four bit-stream orientations (MSB/LSB-first, polarity) all
  recover the 65 A8 F9 sync pattern; packet_bits is the inverse of
  _bytes_from_bits for the live-satellite orientation
- the header scan anchors a Sync packet at its exact bit position
  inside a noisy stream
- build_ephemeris <-> parse_ephemeris round-trip: position (ECEF
  20-bit quantization), GPS week/time, the UTC time (GPS - 18 s leap)
  and the station-relative az/el survive the packet encoding
- sat registry + channel label: 0x26/0x2E resolve to FM108/FM116,
  a 137.6647 MHz carrier labels as channel 0x109 (137.6625 + 2.2 kHz)
- an end-to-end synthetic RF chain (both the linear-ramp and the
  phase-step SDPSK variant): packets -> SDPSK at 2.4 MHz -> noise ->
  the production demodulator fed in several IQ batches -> the
  original packets back, including grid loss and re-anchor on a
  corrupted slot
- _band_bin_range / _detect_channels: a carrier cluster above the
  tracked noise floor is found at its expected frequency
- handle_packets: live channel registry, packet ring, waterfall marks
  and the persistent orbcomm_messages log (isolated temp database)
"""
import os
import sys

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

import tempfile  # noqa: E402
os.environ.setdefault("PRAWN_DB_FILE",
                     os.path.join(tempfile.mkdtemp(), "station.db"))
from noaa_receiver.decoding import orbcomm
from noaa_receiver import state
from noaa_receiver.config import ORBCOMM_CENTER_HZ, FFT_SIZE
import threading  # noqa: E402

# --- 1. Fletcher-16 (mod 256): hand-computed vector + tail property ---
assert orbcomm.fletcher16(b"ab") == (97 + 98, (97 + 97 + 98) % 256)
for data in (b"", b"\x65", bytes(range(12)), b"orbcomm-downlink"):
    s1, s2 = orbcomm.fletcher16(data + orbcomm.fletcher_tail(data))
    assert (s1, s2) == (0, 0), (data, s1, s2)
print("1. Fletcher-16 mod-256 + tail property: ok")

# --- 2. bit-stream orientations all recover the 65 A8 F9 sync pattern ---
_H = orbcomm._H   # 24-bit MSB-first pattern of 65 A8 F9
assert len(_H) == 24
for rev, pol in ((False, False), (True, False), (False, True), (True, True)):
    base = tuple(1 - b for b in _H) if pol else _H
    if rev:   # reverse within each byte (LSB-first on air), not the sequence
        bits = tuple(b for byte in range(3) for b in reversed(base[byte*8:byte*8+8]))
    else:
        bits = base
    b = orbcomm._bytes_from_bits(bits, rev, pol)
    assert bytes(b[:3]) == bytes([0x65, 0xA8, 0xF9]), (rev, pol, bytes(b[:3]).hex())
print("2. MSB/LSB-first x polarity orientations: ok (65 A8 F9 in all four)")

# --- 3. build_packet -> packet_bits -> _bytes_from_bits round-trip ---
# Sync layout on air: 65 A8 F9 | sat id (byte 3) | channel | frame LE | fletcher
sync = orbcomm.build_packet(0x65, bytes([0xA8, 0xF9, 0x34, 0x09, 1, 2, 3, 4, 5]))
assert len(sync) == 12 and orbcomm.fletcher16(sync) == (0, 0)
assert sync[3] == 0x34 and sync[:3] == bytes([0x65, 0xA8, 0xF9])
bits = orbcomm.packet_bits(sync)          # LSB-first per byte: live case
back = orbcomm._bytes_from_bits(bits, True, False)
assert bytes(back) == sync, (back.hex(), sync.hex())
msg = orbcomm.build_packet(0x1A, bytes(range(10, 19)))
assert len(msg) == 12 and orbcomm.fletcher16(msg) == (0, 0)
print("3. packet build -> air bits -> bytes: ok (%s)" % sync.hex())

# --- 4. header scan anchors the first Sync packet exactly ---
rng = np.random.default_rng(7)
stream = list(rng.integers(0, 2, 150)) + orbcomm.packet_bits(sync) \
    + list(rng.integers(0, 2, 150))
anchor = orbcomm._find_anchor(np.array(stream, dtype=np.int8))
assert anchor is not None
ix, data, orient = anchor
assert ix == 150 and bytes(data) == sync and orient == (True, False), (ix, data.hex(), orient)
print("4. header anchor at bit %d, orientation %s: ok" % (ix, orient))

# --- 5. Ephemeris build <-> parse round-trip (+ utc, az/el, registry) ---
x, y, z = 3.0e6, 4.0e6, 5.0e6
eph = orbcomm.build_ephemeris(0x2E, x, y, z, week=1300, tow=250000)
assert len(eph) == 24 and orbcomm.fletcher16(eph) == (0, 0)
pos = orbcomm.parse_ephemeris(eph)
assert pos is not None
lat0, lon0, alt0 = orbcomm._ecef_to_lla(x, y, z)
# 20-bit ECEF fields: ~16 m per step, so ~100 m agreement is generous
assert abs(pos["lat"] - lat0) < 0.001 and abs(pos["lon"] - lon0) < 0.001, pos
assert abs(pos["alt"] - alt0) < 200, (pos["alt"], alt0)
assert pos["gps_week"] == 1300
assert pos["sat_id"] == "2e" and pos["sat_name"] == "ORBCOMM FM116" \
    and pos["norad"] == 41189, pos
from datetime import datetime, timedelta
want_gps = (datetime(1980, 1, 6)
            + timedelta(weeks=1300, seconds=250000)).strftime("%Y-%m-%d %H:%M:%S")
assert pos["gps_time"] == want_gps, (pos["gps_time"], want_gps)
want_utc = (datetime(1980, 1, 6) + timedelta(weeks=1300, seconds=250000)
            - timedelta(seconds=orbcomm.GPS_UTC_LEAP_SECONDS)
            ).strftime("%Y-%m-%d %H:%M:%S")
assert pos["utc_time"] == want_utc, (pos["utc_time"], want_utc)
az0, el0 = orbcomm._az_el(x, y, z)
assert abs(pos["az"] - az0) < 0.05 and abs(pos["el"] - el0) < 0.05, (pos, az0, el0)
print("5. Ephemeris round-trip: ok (%.4f, %.4f, %.0f m, week %d, az %.1f el %.1f, utc %s)"
      % (pos["lat"], pos["lon"], pos["alt"], pos["gps_week"], pos["az"], pos["el"],
         pos["utc_time"]))

# --- 5b. sat registry + channel label ---
assert orbcomm.sat_name(0x26) == ("ORBCOMM FM108", 41187)
assert orbcomm.sat_name(0x2E) == ("ORBCOMM FM116", 41189)
assert orbcomm.sat_name(0x99) == (None, None)
cl = orbcomm.channel_label(137.6647e6)
assert cl["channel"] == "0x109" and cl["published"] \
    and abs(cl["nominal_mhz"] - 137.6625) < 1e-9 and abs(cl["offset_khz"] - 2.2) < 0.1, cl
assert orbcomm.channel_label(137.5e6) is None   # NOAA APT, >3 kHz off raster
print("5b. sat registry + channel label: ok (%s)" % cl)

# --- 6. end-to-end SDPSK chain: packets -> RF -> production demod ---
def run_chain(modulate):
    fill = orbcomm.build_packet(0x1E, b"\x00" * 9)
    fill2 = orbcomm.build_packet(0x1E, b"\x11" * 9)
    sync2 = orbcomm.build_packet(0x65, bytes([0xA8, 0xF9, 0x35, 0x09, 6, 7, 8, 9, 10]))
    msg2 = orbcomm.build_packet(0x1A, bytes(range(20, 29)))
    expected = [sync, msg, fill, eph, sync2, msg2, fill2]
    # packets back-to-back on the 96-bit grid (Ephemeris = 2 slots), a
    # corrupted slot of all-ones bits between the two Sync packets, and
    # an alternating idle preamble for the FIR/timing loop to settle into
    tx_bits = ([i % 2 for i in range(400)]
               + orbcomm.packet_bits(sync) + orbcomm.packet_bits(msg)
               + orbcomm.packet_bits(fill) + orbcomm.packet_bits(eph)
               + [1] * 96
               + orbcomm.packet_bits(sync2) + orbcomm.packet_bits(msg2)
               + orbcomm.packet_bits(fill2)
               + [i % 2 for i in range(200)])   # tail for the group delay
    sig = modulate(tx_bits)
    rng2 = np.random.default_rng(2024)
    sig = sig + 0.05 * (rng2.standard_normal(len(sig))
                        + 1j * rng2.standard_normal(len(sig)))
    st = orbcomm.new_channel_state("test:1", "test:1:250",
                                   ORBCOMM_CENTER_HZ + 250e3)
    got = []
    CH = 120000                       # ~240 bits per batch: many batches
    for i in range(0, len(sig), CH):
        got += orbcomm.demod_batch(sig[i:i + CH], st)
    got_hex = [bytes(p).hex() for p in got]
    want_hex = [bytes(p).hex() for p in expected]
    assert got_hex == want_hex, (got_hex, want_hex)
    # the all-ones slot is bad, then the grid re-anchors; the lock
    # transient at the stream start can cost one more
    assert 1 <= st["bad"] <= 3, st["bad"]
    assert st["phase"] is not None   # locked; grid may be dropped at stream end
    return len(got)

n1 = run_chain(orbcomm.sdpsk_modulate)        # linear-ramp CPFSK variant
n2 = run_chain(orbcomm.sdpsk_modulate_steps)  # phase-step variant (real 2026-11-11 signal)
print("6. SDPSK RF chain: %d + %d packets (ramp + step variants), 1 bad slot each, "
      "grid re-anchored: ok" % (n1, n2))

# --- 7. band scan: carrier cluster found at its frequency ---
k_lo, k_hi, bin_hz = orbcomm._band_bin_range(0)
assert 0 < k_lo < k_hi <= FFT_SIZE and 149 <= k_lo <= 151, (k_lo, k_hi)
det = {"floor": None, "channels": {}}
rows = [np.full(FFT_SIZE, 100.0) + rng.normal(0, 2.0, FFT_SIZE)
        for _ in range(60)]
for r in rows:
    orbcomm._detect_channels(r, det, k_lo, k_hi, bin_hz, 0)
assert det["channels"] == {} or all(
    not orbcomm._detect_channels(r, det, k_lo, k_hi, bin_hz, 0) for r in rows[-5:])
B = 220                           # display bin of the fake carrier
for _ in range(6):
    r = rows[0].copy()
    r[B - 1:B + 3] = 600.0        # ~4-bin cluster well above the floor
    found = orbcomm._detect_channels(r, det, k_lo, k_hi, bin_hz, 0)
    if found:
        break
assert found, "carrier cluster not detected"
freq, snr = found[0]
want = ORBCOMM_CENTER_HZ + (B + 0.5 - 256) * bin_hz
assert abs(freq - want) < 5000, (freq, want)
assert snr > 2.0, snr
assert orbcomm._quantize(freq) == round(freq / 500.0) * 500
print("7. band scan: carrier at %.1f kHz (bin %d), SNR %.1f: ok"
      % (freq / 1e3, B, snr))

# --- 8. decoded packets -> live registry / log / waterfall marks ---
state.sdrs["test:1"] = {"lock": threading.Lock()}
st2 = orbcomm.new_channel_state("test:1", "test:1:250",
                                ORBCOMM_CENTER_HZ + 162500)   # 137.6625 MHz, ch 0x109
orbcomm.handle_packets(st2, [sync, eph], now=1000.0)
with state.orbcomm_lock:
    ch = state.orbcomm_channels["test:1:250"]
    pkts = list(state.orbcomm_packets)
assert pkts[0]["sat_id"] == "34"         # Sync byte 3 now, not bytes 6:8
assert ch["sat_id"] == "2e", ch          # Ephemeris byte 1 overrides later
assert ch["frame"] == int.from_bytes(sync[6:10], "little"), ch
assert ch["channel"]["channel"] == "0x109", ch   # 137.6625 MHz published channel
assert ch["lat"] == pos["lat"] and ch["lon"] == pos["lon"], ch
assert ch["az"] == pos["az"] and ch["el"] == pos["el"], ch
assert ch["utc_time"] == pos["utc_time"], ch
assert ch["sat_name"] == "ORBCOMM FM116" and ch["norad"] == 41189, ch  # from ephemeris
assert len(pkts) == 2 and pkts[0]["type"] == "Sync" and pkts[1]["type"] == "Ephemeris"
assert pkts[1]["freq_khz"] == 137662.5
log = orbcomm.orbcomm_log(5)
assert len(log) == 2 and log[0]["hex"] == eph.hex() and log[1]["hex"] == sync.hex()
marks = list(state.sdrs["test:1"]["wf_marks"])
assert marks == [162.5, 162.5], marks
snap = orbcomm.orbcomm_status()
assert snap["channels"][0]["key"] == "test:1:250" and len(snap["packets"]) == 2
print("8. registry / orbcomm_messages log / waterfall marks / status: ok")

print("ALL ORBCOMM TESTS PASSED")
