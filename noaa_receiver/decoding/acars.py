"""ACARS (Aircraft Communications Addressing and Reporting System) —
a dongle role like ISM/POCSAG.

A dongle in the ACARS role parks on config.ACARS_CENTER_HZ (131.725 MHz,
the primary VHF ACARS channel in Europe) and decodes the 2400 bps MSK
downlink messages aircraft send on the airband.

References (checked 2026-11-12): acarsdec by T. Leconte
(github.com/TLeconte/acarsdec — acars.c state machine, msk.c demod,
syndrom.h CRC table) and the Stanford EE179 Lab 8 "Decoding ACARS"
(web.stanford.edu/~pauly/ee179/Lab8.html — matched-filter demod + NRZI).

Protocol as implemented here (identical to acarsdec):
- AM signal with carrier; in the envelope the two MSK symbols are a
  half cycle at 1200 Hz (raw bit 0) and a full cycle at 2400 Hz (raw 1),
  one symbol = 1/2400 s; both polarities occur.
- Each message: >=2 symbols at 2400 Hz, then 13 symbols at 1200 Hz
  (sync), then the data bits.
- Data bits are NRZI: a 2400 Hz symbol keeps the previous bit, a 1200 Hz
  symbol flips it.
- Bytes are 7-bit ASCII + one ODD parity bit, sent LSB first.
- Framing: SYN(0x16) SYN(0x16) SOH(0x01) <txt> ETX(0x83)/ETB(0x97)
  <crc0> <crc1>. txt = mode(1) addr(7, '.'-prefixed reg) ack(1)
  label(2) block-id(1) STX(0x02, or 0x03 = no text) [msg-no(4)
  flight-id(6)] text. The 2 CRC bytes are CRC-16/KERMIT (reflected
  0x8408, init 0 — acarsdec's crc_ccitt_table) over txt (SOH excluded)
  plus the two CRC bytes; the check value must be 0. A bit-inverted
  stream is detected via ~SYN (0xE9) and accepted inverted.

Demod (streaming, RAM-bounded): shift the channel to DC, lowpass
9 kHz, AM envelope, decimate to 19200 Hz (8 samples/symbol), subtract a
slow baseline (the carrier), correlate with the 13-symbol 1200 Hz sync
waveform to find bit timing, decide each symbol with matched filters
(half vs full cycle), NRZI-decode, assemble bytes and run the framing
state machine. The rolling envelope buffer is capped at ~1.5 s.
"""
import json
import threading
import time

import numpy as np

from .. import state
from ..config import (ACARS_CENTER_HZ, ACARS_LOG_KEEP_HOURS, SDR_OFFSET_HZ,
                      SDR_RATE)
from .. import db

# envelope rate: 8 samples per 2400-baud symbol
FS2 = 19200
SPS = FS2 // 2400                    # 8
DECIM = SDR_RATE // FS2              # 125

SYN = 0x16
SOH = 0x01
STX = 0x02
ETX = 0x83
ETB = 0x97
NAK = 0x15

MAX_TXT = 240                        # acarsdec's message length cap
# rolling envelope buffer: ~1.5 s (a max-length message is ~0.8 s)
BUF_KEEP = int(1.5 * FS2)
# sync search: 13 half cycles at 1200 Hz
_SYNC_LEN = 13 * SPS
# matched-filter templates, one symbol long
_S0 = np.sin(2 * np.pi * 1200 * np.arange(SPS) / FS2)   # half cycle
_S1 = np.sin(2 * np.pi * 2400 * np.arange(SPS) / FS2)   # full cycle
_SSYNC = np.sin(2 * np.pi * 1200 * np.arange(_SYNC_LEN) / FS2)
_ESS = float(np.sqrt((_SSYNC ** 2).sum()))
# sync correlation-coefficient threshold (1 = perfect match)
_SYNC_THR = 0.40
# candidates closer than this are the same sync (samples)
_SYNC_MIN_GAP = 400
# don't try to decode a sync with fewer than this many bits after it
_MIN_BITS = 24


# ---------- CRC-16/KERMIT (acarsdec's update_crc / crc_ccitt_table) ----------

def _make_crc_table():
    tab = []
    for i in range(256):
        crc = i
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
        tab.append(crc)
    return tab


_CRC_TAB = _make_crc_table()


def crc16_kermit(data):
    """acarsdec's update_crc chain: crc = (crc>>8) ^ tab[(crc^c)&0xff]."""
    crc = 0
    for c in data:
        crc = (crc >> 8) ^ _CRC_TAB[(crc ^ c) & 0xFF]
    return crc


# ---------- framing ----------

def _bits_to_bytes(bits):
    """LSB-first bit stream -> bytes (first received bit = bit 0)."""
    n = len(bits) // 8
    b = np.asarray(bits[:n * 8], dtype=np.uint8).reshape(n, 8)
    return (b * (1 << np.arange(8, dtype=np.uint8))).sum(axis=1).astype(np.uint8)


def _parse_message(txt):
    """Split the txt block (after SOH, ETX/ETB inclusive) into fields —
    layout per acarsdec's outputmsg()."""
    def ch(i):
        return chr(txt[i] & 0x7F) if i < len(txt) else ''
    msg = {
        "mode": ch(0),
        "reg": ''.join(ch(i) for i in range(1, 8)).replace('.', ''),
        "ack": '!' if (txt[8] & 0x7F) == NAK else ch(8) if len(txt) > 8 else '',
        "label": ''.join(ch(i) for i in (9, 10)).replace('\x7f', 'd'),
        "bid": ch(11) if len(txt) > 11 else '',
        "no": '', "fid": '', "text": '',
    }
    bs = txt[12] & 0x7F if len(txt) > 12 else STX
    if bs != 0x03 and len(txt) > 22:
        msg["no"] = ''.join(ch(i) for i in range(13, 17))
        msg["fid"] = ''.join(ch(i) for i in range(17, 23))
        msg["text"] = ''.join(ch(i) for i in range(23, len(txt) - 1))
    return msg


def _framing(bits):
    """NRZI-decode + byte-assemble + acarsdec state machine. Returns a
    list of (msg_dict, parity_errs, bits_used) for every CRC-valid frame."""
    out = []
    if len(bits) < 8:
        return out
    raw = np.asarray(bits, dtype=np.uint8)
    # NRZI: 2400 Hz symbol (raw 1) keeps the bit, 1200 Hz (raw 0) flips
    # it; the decoded value after the 13 sync flips starts at 0
    dec = np.cumsum(raw == 0) % 2
    inv = False
    st = 'WSYN'
    txt = bytearray()
    crc = []
    nbyte = 0
    for byte in _bits_to_bytes(dec):
        nbyte += 1
        b = int(byte)
        if st == 'WSYN':
            if b == SYN:
                st = 'SYN2'
            elif b == (~SYN) & 0xFF:
                inv = True
                st = 'SYN2'
        elif st == 'SYN2':
            bb = b ^ 0xFF if inv else b
            if bb == SYN:
                st = 'SOH1'
            elif bb == (~SYN) & 0xFF:
                inv = not inv
            else:
                st = 'WSYN'
        elif st == 'SOH1':
            bb = b ^ 0xFF if inv else b
            if bb == SOH:
                txt = bytearray()
                crc = []
                st = 'TXT'
            else:
                st = 'WSYN'
        elif st == 'TXT':
            bb = b ^ 0xFF if inv else b
            txt.append(bb)
            if bb in (ETX, ETB):
                st = 'CRC1'
            elif len(txt) > MAX_TXT:
                st = 'WSYN'
        elif st == 'CRC1':
            crc = [b ^ 0xFF if inv else b]
            st = 'CRC2'
        elif st == 'CRC2':
            crc.append(b ^ 0xFF if inv else b)
            if crc16_kermit(bytes(txt) + bytes(crc)) == 0:
                perr = sum(1 for x in txt if bin(x).count('1') % 2 == 0)
                m = _parse_message(txt)
                m["hex"] = (bytes([SOH]) + bytes(txt) + bytes(crc)).hex()
                out.append((m, perr, nbyte * 8))
            st = 'WSYN'
    return out


# ---------- live streaming decoder ----------

class AcarsDecoder:
    """Stateful AM/MSK envelope decoder across IQ blocks.

    feed(raw_bytes, now) -> list of decoded message dicts. The baseband
    around the tuned channel is shifted to DC, lowpassed to 9 kHz,
    AM-envelope-detected and decimated to 19200 Hz (8 samples/symbol);
    the carrier baseline is removed and the remainder kept in a rolling
    ~1.5 s buffer. Each feed re-scans the buffer for the 13-symbol 1200
    Hz sync (matched correlation), decodes the bits after it with
    per-symbol matched filters, NRZI-decodes and runs the framing state
    machine; only CRC-valid messages are returned.
    """

    def __init__(self):
        from ..sdr.dsp import new_state
        self.st = new_state()      # IQ chain state (shift + LP phase)
        self.st_env = new_state()  # baseline LP state
        self.sig = np.zeros(0, dtype=np.float32)
        self.base_abs = 0          # absolute envelope-sample index of sig[0]
        self.consumed = 0          # absolute index past decoded messages
        self.tried = {}            # sync pos -> bit count already tried
        self._seen = {}            # message hex -> ts (dedupe window)

    def feed(self, raw, now):
        from ..sdr.dsp import (dc_remove, iq_to_complex, frequency_shift,
                               lowpass, lowpass_audio, decimate_cont)
        c = dc_remove(iq_to_complex(raw), self.st)
        # the capture tunes ACARS_CENTER_HZ + SDR_OFFSET_HZ: shift the
        # channel to DC (same convention as the ISM role)
        c = frequency_shift(c, SDR_OFFSET_HZ, SDR_RATE, self.st)
        c = lowpass(c, 9000.0, self.st)
        env = np.abs(c).astype(np.float32)
        env = decimate_cont(env, DECIM, self.st)
        base = lowpass_audio(env, 60.0, self.st_env)
        sig = env - base
        self.sig = np.concatenate([self.sig, sig])
        if len(self.sig) > BUF_KEEP + 4096:
            drop = len(self.sig) - BUF_KEEP
            self.sig = self.sig[drop:]
            self.base_abs += drop
        return self._scan(now)

    def _scan(self, now):
        out = []
        sig = self.sig
        n = len(sig)
        if n < _SYNC_LEN + _MIN_BITS * SPS:
            return out
        # sync correlation over the rolling buffer
        corr = np.correlate(sig, _SSYNC, 'valid') if n >= _SYNC_LEN else \
            np.zeros(0)
        if len(corr) == 0:
            return out
        # local energy normalization -> correlation coefficient
        c2 = np.concatenate([[0.0], np.cumsum(sig.astype(np.float64) ** 2)])
        e = np.sqrt(np.maximum(c2[_SYNC_LEN:] - c2[:-_SYNC_LEN], 1e-12)) * _ESS
        coeff = np.abs(corr) / e
        # candidate syncs: every local max above threshold (the 2400 Hz
        # preamble half-correlates with the 1200 Hz template, so the
        # strongest peak is not necessarily the first local max — try
        # them best-first, not left-to-right)
        idx = np.where((coeff[1:-1] >= _SYNC_THR)
                       & (coeff[1:-1] >= coeff[:-2])
                       & (coeff[1:-1] >= coeff[2:]))[0] + 1
        # strongest first, cap the count (noise can flicker above thr)
        idx = idx[np.argsort(-coeff[idx])][:48]
        cand = []
        for i in idx:
            a = self.base_abs + int(i) + _SYNC_LEN   # first data sample
            if a + _MIN_BITS * SPS <= self.base_abs + n and a > self.consumed:
                cand.append(a)
        cand.sort(key=lambda a: -coeff[a - _SYNC_LEN - self.base_abs])
        for a in cand:
            end = self.base_abs + n
            nbits = min((end - a) // SPS, 8 * (MAX_TXT + 20))
            if nbits < _MIN_BITS or self.tried.get(a, -1) >= nbits:
                continue     # not enough bits yet, or already tried this much
            self.tried[a] = nbits
            w = sig[a - self.base_abs: a - self.base_abs + nbits * SPS]
            w = w.reshape(nbits, SPS)
            c0 = w @ _S0
            c1 = w @ _S1
            raw = (np.abs(c1) > np.abs(c0)).astype(np.uint8)
            for m, perr, bits_used in _framing(raw):
                # dedupe: the same frame can decode from neighbouring
                # sync offsets — drop repeats within a few seconds
                key = m.get("hex", "")
                if key and now - self._seen.get(key, -1e9) < 5.0:
                    continue
                if key:
                    self._seen[key] = now
                    if len(self._seen) > 256:
                        cut = now - 60
                        self._seen = {k: v for k, v in self._seen.items()
                                      if v > cut}
                m["ts"] = round(now, 2)
                m["freq_mhz"] = round(ACARS_CENTER_HZ / 1e6, 4)
                m["err"] = perr
                m["snr"] = round(float(coeff[a - _SYNC_LEN - self.base_abs]), 2)
                out.append(m)
                # a decoded message consumes its sync + its own bits
                self.consumed = max(self.consumed, a + bits_used * SPS)
        # trim the buffer behind the consumed point (keep ~1.25 s) and
        # forget tried-syncs that fell out of the buffer
        keep_from = max(self.consumed - _SYNC_LEN, self.base_abs + n - BUF_KEEP)
        if keep_from > self.base_abs:
            drop = keep_from - self.base_abs
            self.sig = self.sig[drop:]
            self.base_abs += drop
            self.tried = {a: b for a, b in self.tried.items()
                          if a >= self.base_abs}
        return out


# ---------- registry + log ----------

def _register(m):
    """Merge one decoded message into the in-memory aircraft registry."""
    reg = m.get("reg") or "?"
    now = time.time()
    with state.acars_lock:
        a = state.acars_aircraft.get(reg)
        if a is None:
            a = state.acars_aircraft[reg] = {
                "reg": reg, "first_seen": now, "msgs": 0}
        a["flight"] = m.get("fid") or a.get("flight")
        a["label"] = m.get("label")
        a["mode"] = m.get("mode")
        a["last_text"] = m.get("text")
        a["last_seen"] = now
        a["msgs"] += 1


def restore_aircraft():
    """Rebuild the aircraft registry from the last 24 h of the log."""
    since = time.time() - 24 * 3600
    for r in db.query("SELECT entry FROM acars_messages WHERE ts > ?"
                      " ORDER BY ts", (since,)):
        try:
            m = json.loads(r["entry"])
        except ValueError:
            continue
        _register(m)


def acars_status():
    """Snapshot for /acars.json and the WS 'acars' topic."""
    with state.acars_lock:
        enabled = state.acars_enabled
        dongle = state.acars_dongle
        aircraft = sorted(state.acars_aircraft.values(),
                          key=lambda a: -a.get("last_seen", 0))
        recent = list(state.acars_messages)
    now = time.time()
    for a in aircraft:
        a["last_seen_age_s"] = round(now - a.get("last_seen", now), 1)
    return {
        "enabled": enabled, "dongle": dongle,
        "freq_mhz": round(ACARS_CENTER_HZ / 1e6, 4),
        "aircraft": aircraft, "recent": recent,
    }


def acars_log(count=200):
    """Newest-first tail of the persistent decoded-message log."""
    try:
        count = max(1, min(int(count), 2000))
    except ValueError:
        count = 200
    out = []
    for r in db.query("SELECT entry FROM acars_messages"
                      " ORDER BY id DESC LIMIT ?", (count,)):
        try:
            out.append(json.loads(r["entry"]))
        except ValueError:
            continue
    return out


def _log_message(m):
    try:
        with db.write() as cur:
            cur.execute("INSERT INTO acars_messages (ts, entry) VALUES (?,?)",
                        (m.get("ts", time.time()),
                         json.dumps(m, separators=(",", ":"))))
            cur.execute("DELETE FROM acars_messages WHERE ts < ?",
                        (time.time() - ACARS_LOG_KEEP_HOURS * 3600,))
    except Exception as e:
        state.log_console(f"ACARS log write failed: {e}", "warn")


def handle_message(m):
    """One decoded message, in the process that owns the registries
    (the master; worker processes forward here — see sdr/worker.py)."""
    with state.acars_lock:
        state.acars_messages.append(m)
    _register(m)
    _log_message(m)
    state.log_console(
        f"🛩 ACARS {m.get('freq_mhz', 0):.4f} MHz: {m.get('reg')}"
        + (f" {m['fid']}" if m.get("fid") else "")
        + f" label {m.get('label')} bid {m.get('bid')}"
        + (f" no {m['no']}" if m.get("no") else "")
        + (f" ack {m['ack']}" if m.get("ack") else "")
        + (f" — {m['text']}" if m.get("text") else ""))


# ---------- capture thread ----------

def acars_capture_thread(did):
    """rtl_tcp/rtl_sdr connection + ACARS decoding for a dongle switched
    to the ACARS role. Mirrors the ISM capture thread's connection
    lifecycle (handshake, gain, reconnect with backoff, role handover);
    the IQ stream is AM-envelope/MSK-demodulated on config.ACARS_CENTER_HZ
    and every CRC-valid message decoded (see AcarsDecoder)."""
    from ..sdr.radio import (_IQReader, _PipeRecv, dongle_gain_db,
                             push_wf_row, live_audio_demod,
                             _kill_rtl_sdr, _rtl_tcp_connect,
                             _spawn_rtl_sdr, CAPTURE_BATCH, IQ_BLOCK,
                             FFT_SIZE, FFT_EVERY,
                             RTL_TCP_SET_FREQ, TUNER_NAMES, _rtl_tcp_set)

    entry = state.sdrs[did]

    def reception_off():
        others = [d for d, e in state.sdrs.items()
                  if d != did and e.get('acars')
                  and not e.get('closed') and not e.get('paused')]
        with state.acars_lock:
            if others:
                state.acars_enabled = True
                state.acars_dongle = others[0]
                return
            state.acars_enabled = False
            state.acars_dongle = None

    with state.acars_lock:
        state.acars_enabled = True
        state.acars_dongle = did
    state.log_console(f"🛩 ACARS receiver on dongle {did}: "
                      f"{ACARS_CENTER_HZ / 1e6:.3f} MHz — decoding aircraft "
                      f"datalink messages (2400 bps MSK)")
    dec = AcarsDecoder()
    restart_backoff = 5.0
    while True:
        if entry.get("closed") or not entry.get("acars") or entry.get("paused"):
            reception_off()
            return
        run_started = time.time()
        sock = None
        try:
            from ..calibration import tuning_correction, correction_info
            correction = tuning_correction(ACARS_CENTER_HZ, did)
            tune = ACARS_CENTER_HZ + SDR_OFFSET_HZ + correction
            entry["correction"], entry["correction_src"] = \
                correction_info(ACARS_CENTER_HZ, did)
            gain_db = dongle_gain_db(did)
            if entry.get("usb_idx") is not None:
                proc = _spawn_rtl_sdr(entry, tune, gain_db)
                if proc is None:
                    raise RuntimeError("rtl_sdr not available on this host")
                entry["proc"] = proc
                entry["connected"] = True
                entry["tuner"] = "USB (rtl_sdr)"
                entry["last_data"] = time.time()
                state.log_console(f"Connected to ACARS USB dongle {did}, "
                                  f"tuned {tune}Hz")
                reader = _IQReader(_PipeRecv(proc.stdout), IQ_BLOCK)
            else:
                sock, tuner_type, _g = _rtl_tcp_connect(
                    entry["host"], entry["port"], gain_db)
                _rtl_tcp_set(sock, RTL_TCP_SET_FREQ, tune)
                entry['tuned_hz'] = tune - SDR_OFFSET_HZ
                entry["sock"] = sock
                entry["connected"] = True
                entry["tuner"] = TUNER_NAMES.get(tuner_type,
                                                 f"rtl_tcp type {tuner_type}")
                entry["last_data"] = time.time()
                state.log_console(f"Connected to ACARS rtl_tcp {did}, "
                                  f"tuned {tune}Hz "
                                  f"(offset +{SDR_OFFSET_HZ + correction}Hz, "
                                  f"correction {correction:+d}Hz)")
                reader = _IQReader(sock, IQ_BLOCK)
            sig_bins = max(1, round(39375 / (SDR_RATE / FFT_SIZE)))
            # separate DSP state for the waterfall rows: the decoder's
            # state carries the demod's shift/LP phase continuity
            from ..sdr.dsp import new_state as _ns, iq_to_complex as _i2c, \
                frequency_shift as _fs, dc_remove as _dc
            wf_st = _ns()
            dst = _ns()   # dsp chain state for the live-audio demod
            while True:
                if entry.get("closed") or not entry.get("acars"):
                    break
                raw = reader.read_batch(CAPTURE_BATCH)
                if raw is None:
                    state.log_console(f"IQ stream ended (ACARS dongle {did}),"
                                      " reconnecting...", "warn")
                    break
                entry["last_data"] = time.time()
                now = time.time()
                # waterfall + signal for the dongle card; cancel the LO/DC
                # spike (at 0 Hz) before the offset shift, like every other
                # role — otherwise it shows in the card waterfall
                c = _dc(_i2c(raw), wf_st)
                # Live audio for the 🔊 Listen button: AM on the airband
                # (136.90 MHz is inside AIRBAND) — skipped unless
                # someone is listening
                audio = live_audio_demod(entry, did, c, ACARS_CENTER_HZ, dst,
                                         only_if_listeners=True)
                if audio:
                    state.push_live_audio(entry, audio)
                c = _fs(c, SDR_OFFSET_HZ, SDR_RATE, wf_st)
                for k in range(0, len(c) // FFT_SIZE, FFT_EVERY):
                    try:
                        push_wf_row(entry, c, k, sig_bins)
                    except Exception:
                        pass
                for m in dec.feed(raw, now):
                    handle_message(m)
        except Exception as e:
            if not entry.get("closed") and entry.get("acars") \
                    and not entry.get("paused"):
                state.log_console(f"ACARS thread error (dongle {did}): {e}",
                                  "error")
        entry["connected"] = False
        entry["sock"] = None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        _kill_rtl_sdr(entry.pop("proc", None))
        if entry.get("closed") or not entry.get("acars") or entry.get("paused"):
            reception_off()
            return
        if time.time() - run_started >= 30:
            restart_backoff = 5.0
        else:
            restart_backoff = min(restart_backoff * 2, 15.0)
        time.sleep(restart_backoff)
