"""ACARS decoding (decoding/acars.py): CRC/framing unit tests plus an
end-to-end test of the live streaming decoder against a synthetic
2400 bps MSK/AM signal built exactly per the references (acarsdec's
acars.c/syndrom.h framing + CRC, Stanford EE179 Lab 8 demod).

Run: .venv/bin/python -u tests/test_acars.py
"""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
os.environ.setdefault("PRAWN_DB_FILE", os.path.join(tempfile.mkdtemp(), "station.db"))

import numpy as np
from noaa_receiver.decoding.acars import (AcarsDecoder, _framing,
                                          crc16_kermit, acars_status,
                                          acars_log, handle_message,
                                          restore_aircraft, SYN, SOH, STX,
                                          ETX, FS2, SPS)
from noaa_receiver import state, db
from noaa_receiver.config import SDR_OFFSET_HZ, SDR_RATE
db.query("SELECT 1")   # schema ready against the isolated test DB

# ---------- helpers: a synthetic ACARS transmitter ----------

def odd_parity(byte7):
    """7-bit ASCII -> byte with odd parity in bit 7."""
    return byte7 | (0x80 if bin(byte7).count('1') % 2 == 0 else 0)


def build_frame(mode='2', reg='.D-ABUF', ack=' ', label='B2', bid='1',
                no='L07A', fid='DE0252', text='/EGKK.TI2 HELLO WORLD'):
    """Message bytes incl. SYN SYN SOH ... ETX + CRC, with parity bits."""
    txt = (mode + reg.ljust(7)[:7] + ack + label.ljust(2)[:2] + bid + chr(STX)
           + no.ljust(4)[:4] + fid.ljust(6)[:6] + text)
    txt_b = [odd_parity(ord(c)) for c in txt]
    # acarsdec's TXT state appends ETX to the block before the CRC bytes,
    # so the BCS covers txt INCLUDING the ETX
    crc = crc16_kermit(bytes(txt_b + [ETX]))
    frame = [SYN, SYN, SOH] + txt_b + [ETX, crc & 0xFF, crc >> 8]
    # the transmitter's framing bytes carry parity too
    frame = [b if i >= 3 else odd_parity(b) for i, b in enumerate(frame)]
    return frame


def frame_bits(frame, invert=False):
    """Bytes -> LSB-first bit stream (first bit = bit 0)."""
    bits = []
    for b in frame:
        for k in range(8):
            bits.append((b >> k) & 1)
    if invert:
        bits = [1 - b for b in bits]
    return bits


def nrzi_encode(data_bits):
    """raw[j] = 1 if data bit unchanged, 0 if flipped; the decoder starts
    its NRZI at 0 right after the sync, so encode against prev=0."""
    raw = []
    prev = 0
    for b in data_bits:
        raw.append(1 if b == prev else 0)
        prev = b
    return raw


def msk_modulate(raw_bits, fs=FS2):
    """Continuous-phase MSK: symbol = 1/2400 s, 2400 Hz (raw 1) or
    1200 Hz (raw 0). Returns the real baseband modulation signal."""
    sps = fs // 2400
    out = np.zeros(len(raw_bits) * sps, dtype=np.float64)
    phase = 0.0
    for j, r in enumerate(raw_bits):
        f = 2400.0 if r else 1200.0
        for k in range(sps):
            out[j * sps + k] = np.sin(phase + 2 * np.pi * f * k / fs)
        phase += 2 * np.pi * f * sps / fs
    return out


def synth_iq(frame, n_pre=6, n_sil=4000, noise=0.02):
    """Full synthetic u8 IQ capture at SDR_RATE: AM carrier at
    -SDR_OFFSET_HZ (the capture tunes offset above the channel) with the
    MSK envelope, 2400 Hz preamble symbols + 13x 1200 Hz sync symbols,
    then the NRZI-coded message bits."""
    raw = [1] * n_pre + [0] * 13 + nrzi_encode(frame_bits(frame))
    mod = msk_modulate(raw)
    env = 1.0 + 0.8 * mod
    n = len(env) * (SDR_RATE // FS2) + 2 * n_sil
    t = np.arange(n) / SDR_RATE
    carr = np.exp(-2j * np.pi * SDR_OFFSET_HZ * t)   # signal at -60 kHz
    env_full = np.concatenate([np.ones(n_sil), env.repeat(SDR_RATE // FS2),
                               np.ones(n_sil)])
    env_full = env_full[:n]
    c = (env_full * carr).astype(np.complex64)
    c += noise * (np.random.randn(n) + 1j * np.random.randn(n))
    u8 = np.empty(2 * n, dtype=np.uint8)
    u8[0::2] = np.clip(c.real * 100 + 127.5, 0, 255).astype(np.uint8)
    u8[1::2] = np.clip(c.imag * 100 + 127.5, 0, 255).astype(np.uint8)
    return u8.tobytes()


# ---------- 1. CRC-16/KERMIT ----------
assert crc16_kermit(b"123456789") == 0x2189, hex(crc16_kermit(b"123456789"))
print("1. CRC-16/KERMIT check vector OK (0x2189)")

# ---------- 2. BCS residue property (acarsdec: crc over txt+crc == 0) ----------
txt = [odd_parity(ord(c)) for c in '2.D-ABUF B2' + chr(STX)]
crc = crc16_kermit(bytes(txt))
assert crc16_kermit(bytes(txt) + bytes([crc & 0xFF, crc >> 8])) == 0
print("2. BCS append-gives-zero-residue OK")

# ---------- 3. framing: bits -> message ----------
frame = build_frame()
msgs = _framing(nrzi_encode(frame_bits(frame)))
assert len(msgs) == 1, msgs
m, perr, bits_used = msgs[0]
assert m["reg"] == "D-ABUF", m
assert m["fid"] == "DE0252", m
assert m["label"] == "B2" and m["bid"] == "1" and m["no"] == "L07A", m
assert m["mode"] == "2", m
assert m["text"] == "/EGKK.TI2 HELLO WORLD", m
assert perr == 0, perr
print("3. framing decode OK:", m["reg"], m["fid"], m["label"], repr(m["text"]))

# ---------- 4. inverted polarity (acarsdec's ~SYN path) ----------
msgs = _framing(nrzi_encode(frame_bits(frame, invert=True)))
assert len(msgs) == 1 and msgs[0][0]["reg"] == "D-ABUF", msgs
print("4. inverted-polarity decode OK")

# ---------- 5. corrupted CRC -> no message ----------
bad = frame_bits(frame)
bad[100] ^= 1
# keep the CRC wrong: flip a data bit and re-encode CRC-less -> just flip
# one bit inside the text region without fixing the checksum
assert _framing(nrzi_encode(bad)) == []
print("5. corrupted frame rejected OK")

# ---------- 6. end-to-end: synthetic IQ through the streaming decoder ----------
np.random.seed(42)
raw = synth_iq(build_frame())
dec = AcarsDecoder()
out = []
CHUNK = 1 << 16
for off in range(0, len(raw), CHUNK):
    out += dec.feed(raw[off:off + CHUNK], time.time())
assert len(out) == 1, out
m = out[0]
assert m["reg"] == "D-ABUF" and m["fid"] == "DE0252", m
assert m["text"] == "/EGKK.TI2 HELLO WORLD", m
assert m["freq_mhz"] == 131.725, m
print("6. end-to-end IQ -> message OK:", m["reg"], m["fid"], repr(m["text"]),
      "snr", m["snr"])

# ---------- 7. two messages in one capture ----------
np.random.seed(7)
raw2 = synth_iq(build_frame(text='FIRST')) + synth_iq(build_frame(text='SECOND'), n_sil=8000)
dec2 = AcarsDecoder()
out2 = []
for off in range(0, len(raw2), CHUNK):
    out2 += dec2.feed(raw2[off:off + CHUNK], time.time())
texts = sorted(m["text"] for m in out2)
assert texts == ['FIRST', 'SECOND'], texts
print("7. two messages in one stream OK:", texts)

# ---------- 8. status / log / registry plumbing ----------
state.acars_enabled = True
state.acars_dongle = "test:1"
handle_message(dict(m))
handle_message(dict(m, reg="F-GSPZ", fid="AF0940", text="SECOND"))
st = acars_status()
assert st["enabled"] and st["dongle"] == "test:1"
assert st["freq_mhz"] == 131.725
regs = {a["reg"] for a in st["aircraft"]}
assert regs == {"D-ABUF", "F-GSPZ"}, regs
assert len(st["recent"]) == 2
assert len(acars_log(10)) == 2
state.acars_aircraft.clear()
restore_aircraft()
assert {a["reg"] for a in acars_status()["aircraft"]} == {"D-ABUF", "F-GSPZ"}
print("8. status/log/registry plumbing OK")

print("ALL ACARS TESTS PASSED")
os._exit(0)
