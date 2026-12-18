"""SDR threads: per-dongle rtl_tcp capture, waterfall FFT, FM demod, WAV recording.

All attached dongles run on the same frequency with the same settings (they
re-tune together via state.current_frequency). A dongle is a REMOTE rtl_tcp
server identified by "host:port" — e.g. the prawntenna dongle manager
publishing one rtl_tcp server per dongle (the serving host pins
which physical dongle answers on which port). A dongle plugged into
the receiver host itself ("usb:<index>") needs no daemon: the capture
threads read it directly with an rtl_sdr child process (raw u8 IQ on
stdout, same sample format — see _spawn_rtl_sdr). Dongles are
added/removed at runtime from the dashboard (radio.add_dongle /
remove_dongle, persisted in the station database).

Each dongle's capture thread reads the IQ stream from its socket and
retunes by sending rtl_tcp frequency commands — the stream keeps flowing
while the tuner re-locks, so a frequency switch takes milliseconds and
does not restart anything, gap the audio, or split the recording. The
configured primary dongle feeds the live audio stream and records WAVs
during passes. Every dongle gets its own waterfall buffer and signal
strength, so receive quality can be compared on the dashboard.
"""
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import wave
import zipfile
from collections import deque
from datetime import datetime, timezone

from .. import db
from .. import state
from ..calibration import (AIRBAND, AIS_DONGLE, DEFAULT_DONGLES, FM_BAND, PRIMARY_DONGLE,
                          SDR_DONGLE_GAIN, correction_info, tuning_correction)
from ..config import (AUDIO_RATE, DOPPLER_APPLY_RANGE_HZ, DECIMATION,
                     DONGLE_WORKER_PROCESSES, FFT_SIZE, IQ_BLOCK,
                     IQ_RECORD_FREQS, LAT, LOGDIR, LON,
                     MANUAL_REC_MAX_SECS, RECORD_LOCAL_DIR, SDR_GAIN,
                     SDR_OFFSET_HZ,
                     SDR_RATE, WATERFALL_ROWS)

from ..decoding.decode import sat_short_name
from .dsp import (am_demodulate, dc_remove, doppler_shift, fm_demodulate,
                  frequency_shift, iq_to_complex, new_state, ssb_demodulate)

# Waterfall/signal FFT cadence: compute the FFT only every Nth IQ block. The
# dashboard draws ~5 rows/s, so ~234 rows/s (960 kHz: 1875 blocks/s / 8) is still 40x
# oversampled. At full block rate the FFT + row conversion (~1 ms/block on the
# Pi) starved the demod once two dongles were attached.
FFT_EVERY = max(32, round(0.00427 * SDR_RATE / (IQ_BLOCK // 2)))  # ~13 ms of RF between FFTs at any SDR_RATE (32 blocks at 960 kHz)

def fft_offsets(frame_count, stride, phase):
    """Return stride-spaced frame offsets and the phase for the next batch."""
    first = (-phase) % stride
    return range(first, frame_count, stride), (phase + frame_count) % stride

# Blocks of IQ processed per capture-loop iteration (both capture
# threads). Per-block processing at 2.4 Msps meant ~25 numpy calls
# 4700 times a second per dongle; two dongles saturated the GIL
# (~80% of a core each) and each capture thread reached only
# ~65-72% of real time - the audio rings under-delivered and
# live-edge listeners heard constant stutter (2026-10-11, the
# 'regular audio hangs'). 64 blocks = one 65536-byte pipe chunk =
# ~13.6 ms of RF at 2.4 Msps; the DSP states carry phase/filter
# tails across calls of ANY length, so batching is bit-transparent
# to every downstream demod.
CAPTURE_BATCH = 64

# Retry interval for a WAV that could not be opened/written (disk full etc.)
WAV_RETRY_SECS = 10.0

# The prawntenna manager's HTTP API port (its API.md: "All examples
# assume the manager runs on http://HOST:8080/"). Only used to republish
# a dongle whose rtl_tcp died — see _manager_republish.
MANAGER_API_PORT = 8080

_fft_window = None

def _get_fft_window():
    """FFT_SIZE-point Hamming window, computed once."""
    global _fft_window
    if _fft_window is None:
        import numpy as np
        _fft_window = np.hamming(FFT_SIZE)
    return _fft_window


def live_audio_demod(entry, did, c, freq_now, dst, only_if_listeners=False):
    """Demodulate one shifted complex batch for live listening — the
    mode dispatch shared by the satellite capture thread and the
    dedicated decode roles (the dashboard's per-dongle demod selector,
    /tune_dongle?mode=). Mode: the manual per-dongle override
    (state.manual_dongle_mode), else auto = AM on the airband voice
    segment, FM everywhere else; the demod channel width = the manual
    per-dongle bandwidth override if set, else the mode default.
    Returns int16 PCM bytes; b'' on demod failure — and immediately,
    without demodulating, when only_if_listeners is set and nobody is
    listening on /audio/ (the dedicated roles demodulate ONLY for live
    listening, so the CPU is spent only while someone listens; the
    satellite thread always demodulates — the pass WAV needs it).
    Audio recording (state.manual_audio_recording) and live transcription
    (state.transcribing) also force demodulation even with no listeners."""
    with state.status_lock:
        force_demod = (did in state.manual_audio_recording
                       or did in state.transcribing)
    if only_if_listeners and not entry['la'].get('listeners') and not force_demod:
        return b''
    with state.status_lock:
        mode = state.manual_dongle_mode.get(did)
        bw_hz = state.manual_dongle_bw.get(did)
    if mode is None:
        mode = 'am' if AIRBAND[0] <= freq_now <= AIRBAND[1] else 'fm'
    try:
        if mode == 'am':
            return am_demodulate(c, DECIMATION, iq_cutoff_hz=bw_hz or 10000, st=dst)
        if mode in ('usb', 'lsb', 'cw'):
            return ssb_demodulate(c, DECIMATION, mode,
                                  iq_cutoff_hz=bw_hz or (4000 if mode == 'cw' else 6000),
                                  st=dst)
        if FM_BAND[0] <= freq_now <= FM_BAND[1]:
            return fm_demodulate(c, DECIMATION, iq_cutoff_hz=bw_hz, audio_cutoff_hz=18000, st=dst)
        # Auto demod width: the narrow 22 kHz satellite default
        return fm_demodulate(c, DECIMATION, iq_cutoff_hz=bw_hz or 22000, st=dst)
    except Exception:
        return b''

def push_wf_row(entry, c, k, sig_bins):
    """One dongle-card feed update from FFT block k of complex batch c —
    the waterfall/signal block shared by the decode capture threads
    (AIS/APRS/Orbcomm/POCSAG; the satellite thread keeps its own richer
    variant inline in sdr_capture_thread, with scanner + signal-history
    extras). Emits the display row peak-normalized to 0..255 (rolled by
    the display offset so the card's center label matches), the true
    dBFS row for the WS feed (absolute level, computed pre-normalization
    — the normalization destroys level, useless for the spectrum display)
    and the signal metric from sig_bins around the band center. Returns
    the rolled pre-normalized magnitude for callers riding extra
    analysis on the same FFT (Orbcomm's channel scan)."""
    import numpy as np
    window = _get_fft_window()
    magnitude = np.abs(np.fft.fftshift(np.fft.fft(
        c[k * FFT_SIZE:(k + 1) * FFT_SIZE] * window)))
    center = len(magnitude) // 2
    rot = int(SDR_OFFSET_HZ / SDR_RATE * FFT_SIZE)
    # linear magnitude row (uint16, |X|*2, rolled past the DC
    # offset): the browser converts to dBFS + color, keeping the
    # per-bin log10 off the server (full scale |X| ~ 0.25*FFT_SIZE
    # saturates the u2)
    lin_row = np.roll(np.minimum(magnitude * 2.0, 65535.0)
                      .astype('<u2'), rot).tobytes()
    rolled = np.roll(magnitude, rot)
    with entry["lock"]:
        entry["last_mag"] = rolled.astype(np.float32)
        entry["last_mag_ts"] = time.time()
        entry["signal"] = float(
            magnitude[center - sig_bins:center + sig_bins].mean())
        peak = magnitude.max()
        if peak > 0:
            entry["wf_db"].append(lin_row)
            if _wf_row_hook is not None:
                try:
                    _wf_row_hook(entry["wf_db_seq"], lin_row)
                except Exception:
                    pass
        entry["wf_db_seq"] += 1
    return rolled

# ---------- rtl_tcp control protocol ----------
# rtl_tcp exposes a dongle over TCP: a continuous IQ stream plus a tiny
# command channel (1-byte command + 4-byte big-endian value). Frequency
# changes apply while the stream keeps flowing, so a retune is one socket
# write instead of a kill-restart-sleep cycle (~8 s of dead air).
RTL_TCP_SET_FREQ = 0x01
RTL_TCP_SET_SAMPLE_RATE = 0x02
RTL_TCP_SET_GAIN_MODE = 0x03   # 0 = tuner AGC, 1 = manual
RTL_TCP_SET_GAIN = 0x04        # value = gain in tenths of dB
RTL_TCP_SET_DIRECT_SAMPLING = 0x09  # 0 = off, 1 = I-ADC, 2 = Q-ADC (HF mode)
RTL_TCP_SET_BIAS_TEE = 0x0e         # rtlsdrblog rtl-sdr fork only: 1 = on, 0 = off

# Tuner type ids from the rtl_tcp handshake (librtlsdr), for the dongle
# cards' labels. Unknown types fall back to a numeric label.
TUNER_NAMES = {
    1: "E4000", 2: "FC0013", 3: "FC0012", 4: "FC2520",
    5: "R820T", 6: "R828D",
}

def _rtl_tcp_set(sock, cmd, value):
    """Send one rtl_tcp control command: 1 byte command + uint32 big-endian
    ('!BI' is network byte order, standard sizes, no padding: 5 bytes)."""
    value = int(value)
    if not 0 <= value <= 0xFFFFFFFF:
        raise ValueError(f'rtl_tcp command value out of range: {value}')
    sock.sendall(struct.pack('!BI', cmd, value))

def _recv_exact(sock, n):
    """Read exactly n bytes from the socket; None when the stream ends."""
    buf = b''
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf

def _rtl_tcp_connect(host, port, gain_db, direct=False, bias_tee=None):
    """Open one rtl_tcp connection: connect, verify the 'RTL0' handshake,
    set the sample rate (always) and a fixed manual gain (when configured)
    over the control protocol — the rtl_tcp CLI parses -g as an int, so
    fractional gain steps like the R820T's 29.7 dB must go through the
    socket. With direct=True the tuner is bypassed (RTL2832U Q-ADC
    direct sampling, HF below the R820T range) — sent explicitly both
    ways because the daemon keeps the mode of its last client. With
    bias_tee set (True/False) the bias tee is switched via command 0x0e,
    which only the rtlsdrblog rtl-sdr fork understands (stock rtl_tcp
    ignores it) — for RTL-SDR Blog V4/V4L dongles.

    Returns (socket, tuner_type, gain_count); the IQ stream starts flowing
    immediately (the caller reads it via _IQReader).
    """
    sock = socket.create_connection((host, int(port)), timeout=10)
    # The IQ stream delivers a block every ~2 ms; 30 s of silence is a dead
    # stream (daemon wedged, network drop) -> the capture loop reconnects.
    sock.settimeout(30)
    header = _recv_exact(sock, 12)
    if header is None or header[:4] != b'RTL0':
        sock.close()
        raise RuntimeError('bad rtl_tcp handshake (not an rtl_tcp server?)')
    tuner_type, gain_count = struct.unpack('!II', header[4:12])
    # Explicit sample rate on every connect: a daemon spawned without -s
    # serves rtl_tcp's default (~2.4 MHz) while every demodulator here
    # needs SDR_RATE. The AIS dongle's daemon had no -s and the demod
    # silently processed a ~10x-rate stream: waterfall alive, zero
    # decodes, on every antenna and gain (2026-10-10).
    _rtl_tcp_set(sock, RTL_TCP_SET_SAMPLE_RATE, SDR_RATE)
    if gain_db:
        _rtl_tcp_set(sock, RTL_TCP_SET_GAIN_MODE, 1)
        _rtl_tcp_set(sock, RTL_TCP_SET_GAIN, int(round(gain_db * 10)))
    else:
        # explicit AGC: the tuner's own gain control follows the signal
        _rtl_tcp_set(sock, RTL_TCP_SET_GAIN_MODE, 0)
    # Direct sampling (Q-ADC) bypasses the tuner entirely — HF reception
    # below the R820T's 24 MHz floor. Explicit off otherwise: a previous
    # client (SDR# etc.) may have left the daemon in direct mode.
    _rtl_tcp_set(sock, RTL_TCP_SET_DIRECT_SAMPLING, 2 if direct else 0)
    # Bias tee (Blog V4/V4L, fork-only command 0x0e): re-assert the
    # persisted state on every connect — the daemon keeps the mode of its
    # last client, and a reboot of the dongle host resets the GPIO
    if bias_tee is not None:
        _rtl_tcp_set(sock, RTL_TCP_SET_BIAS_TEE, 1 if bias_tee else 0)
    return sock, tuner_type, gain_count


def _manager_republish(host, port, api_port=None):
    """Republish a remote dongle whose rtl_tcp died, via the prawntenna
    manager (see its API.md).

    The manager's watchdog kills a wedged/stalled rtl_tcp and frees its
    port, but it never restarts it — its documented client flow is "if
    /dongles.json shows the dongle as not published, call /publish again".
    Without this the capture thread's retry loop hammers a dead port
    forever and the receiver stays deaf until someone republishes by
    hand (observed live 2026-10-22: both dongles' rtl_tcp stalled at
    09:48, the manager freed the ports, and the receiver logged handshake
    errors for 14 min until an operator called /publish).

    Best effort, never raises: setups without a manager (a bare rtl_tcp
    server) fail the /dongles.json fetch and the retry loop behaves
    exactly as before. A plain /publish?d=ID&port=P restores the dongle's
    remembered spawn options (API.md).
    """
    api_port = api_port or MANAGER_API_PORT
    base = f"http://{host}:{api_port}"
    try:
        with urllib.request.urlopen(base + "/dongles.json", timeout=5) as r:
            dongles = (json.loads(r.read().decode()) or {}).get("dongles") or []
    except Exception:
        return          # no manager (or unreachable) — keep retrying as before
    for dg in dongles:
        if dg.get("port") == port and dg.get("published"):
            return          # already served — the next retry connects
    for dg in dongles:
        if dg.get("remembered_port") == port and not dg.get("published"):
            try:
                with urllib.request.urlopen(
                        f"{base}/publish?d={dg.get('id')}&port={port}",
                        timeout=10) as r:
                    res = json.loads(r.read().decode()) or {}
                if res.get("success"):
                    state.log_console(f"🔄 Republished dongle {dg.get('id')} "
                                      f"on {host}:{port} via the prawntenna "
                                      f"manager — its rtl_tcp had died")
                else:
                    state.log_console(f"Prawntenna could not republish "
                                      f"{dg.get('id')} on port {port}: "
                                      f"{res.get('message')}", "warn")
            except Exception as e:
                state.log_console(f"Prawntenna republish call failed "
                                  f"({host}:{port}): {e}", "warn")
            return


def _manager_dongle_name(host, port, api_port=None):
    """Ask the prawntenna manager which USB dongle serves host:port and
    return (name, serial) — e.g. ('RTLSDRBlog, Blog V4L', '00000001').
    Remote dongles carry no USB identity of their own; the manager's
    /dongles.json lists name + serial per published rtl_tcp port. Best
    effort: None when there is no manager or no match."""
    api_port = api_port or MANAGER_API_PORT
    try:
        with urllib.request.urlopen(f"http://{host}:{api_port}/dongles.json",
                                    timeout=5) as r:
            dongles = (json.loads(r.read().decode()) or {}).get("dongles") or []
    except Exception:
        return None
    for dg in dongles:
        if dg.get("port") == port:
            name = dg.get("name") or ''
            serial = dg.get("serial")
            if name:
                # split "RTLSDRBlog, Blog V4L" into manufacturer/product
                parts = [p.strip() for p in name.split(',', 1)]
                return (parts[1] if len(parts) > 1 else name), serial
    return None


def _manager_dongle_antenna(host, port, api_port=None):
    """Ask the prawntenna manager for the antenna hardware attached to the
    dongle serving host:port. Antenna FORM and TUNED FREQUENCY are polled
    as two SEPARATE endpoints, so each can be deployed/updated on the
    prawntenna side independently:

        GET /antenna_form?d=<manager dongle id>   -> {"success": true,
                                                       "antenna_form": "v-dipole"}
        GET /antenna_tuned?d=<manager dongle id>  -> {"success": true,
                                                       "tuned_mhz": 127.0}

    Returns (antenna_form, tuned_mhz); each element is None when the
    endpoint is missing (older prawntenna without the feature), the value
    is unset, or there is no manager. Best effort, never raises — the
    dashboard simply shows no antenna info until prawntenna serves it."""
    api_port = api_port or MANAGER_API_PORT
    try:
        with urllib.request.urlopen(f"http://{host}:{api_port}/dongles.json",
                                    timeout=5) as r:
            dongles = (json.loads(r.read().decode()) or {}).get("dongles") or []
    except Exception:
        return None, None
    did = None
    for dg in dongles:
        if dg.get("port") == port:
            did = dg.get("id")
            break
    if did is None:
        return None, None

    def _get(path, key):
        try:
            with urllib.request.urlopen(
                    f"http://{host}:{api_port}{path}?d={did}", timeout=5) as r:
                res = json.loads(r.read().decode()) or {}
            if res.get("success"):
                return res.get(key)
        except Exception:
            pass        # endpoint absent on older prawntenna — fine
        return None

    return _get("/antenna_form", "antenna_form"), _get("/antenna_tuned", "tuned_mhz")


def manager_dongle_list(host, api_port=None):
    """List every dongle a prawntenna manager host currently has, for the
    dashboard's "add via prawntenna host" picker: GET /dongles.json on the
    manager, then per published dongle the two antenna endpoints (form +
    tuned frequency, polled separately — see _manager_dongle_antenna).

    Returns a list of dicts: {id, port, name, serial, published,
    antenna_form, antenna_tuned_mhz, added} ('added' = prawnceiver already
    has this host:port registered). Empty list when there is no manager or
    it is unreachable — never raises."""
    api_port = api_port or MANAGER_API_PORT
    try:
        with urllib.request.urlopen(f"http://{host}:{api_port}/dongles.json",
                                    timeout=5) as r:
            dongles = (json.loads(r.read().decode()) or {}).get("dongles") or []
    except Exception:
        return []
    out = []
    for dg in dongles:
        port = dg.get("port") or dg.get("remembered_port")
        entry = {
            "id": dg.get("id"),
            "port": port,
            "name": dg.get("name"),
            "serial": dg.get("serial"),
            "published": bool(dg.get("published")),
            "antenna_form": None,
            "antenna_tuned_mhz": None,
            "added": f"{host}:{port}" in state.sdrs if port else False,
        }
        if dg.get("published") and dg.get("id"):
            form, tuned = _manager_dongle_antenna(host, port, api_port)
            entry["antenna_form"], entry["antenna_tuned_mhz"] = form, tuned
        out.append(entry)
    return out


class _IQReader:
    """Block reader for the rtl_tcp IQ stream.

    One recv() takes whatever has arrived (up to `chunk` bytes — it does
    not wait for the chunk to fill, so no latency is added) and the capture
    loop slices IQ_BLOCK-sized blocks off it: ~16x fewer syscalls than one
    recv() per 1 kB block. read_block() returns None when the stream ends.
    """
    def __init__(self, sock, block, chunk=65536):
        self.sock, self.block, self.chunk = sock, block, chunk
        self.buf, self.pos = bytearray(), 0

    def _read(self, need):
        buf, pos = self.buf, self.pos
        if len(buf) - pos < need:
            if pos:
                del buf[:pos]
                pos = 0
            while len(buf) < need:
                data = self.sock.recv(self.chunk)
                if not data:
                    return None
                buf.extend(data)
        self.pos = pos + need
        return bytes(buf[pos:self.pos])

    def read_block(self):
        return self._read(self.block)

    def read_batch(self, count):
        """Concatenated bytes of `count` blocks (same None-at-EOF
        contract as read_block): one iteration's worth of the batched
        capture loop - one pipe read fills it, no extra latency."""
        return self._read(self.block * count)

class _PipeRecv:
    """Adapter that makes an rtl_sdr stdout pipe look like a socket for
    _IQReader (recv -> blocking read)."""
    def __init__(self, pipe):
        self.pipe = pipe

    def recv(self, n):
        return self.pipe.read(n)

def _spawn_rtl_sdr(entry, tune_hz, gain_db):
    """Start rtl_sdr for a USB dongle ("usb:<index>"): raw u8 IQ on
    stdout, the exact sample format rtl_tcp serves, so the whole
    capture chain (offset rotation, Doppler NCO, FFT, demod) is
    unchanged.

    The device is chosen by index (-d) and tuned with -f at the same
    offset+correction the rtl_tcp path applies; a fixed gain goes in
    tenths of dB, no -g keeps the tuner AGC. Buffer options are never
    touched (non-default -b/-n collapsed dongle throughput on the old
    Pi, measured 2026-10-10). rtl_sdr cannot be retuned while running
    — a band switch restarts the process (the capture loop treats it
    like any lost connection). Returns the Popen, or None when rtl_sdr
    is not installed / cannot start (warned once per dongle).
    """
    idx = entry.get('usb_idx')
    exe = shutil.which('rtl_sdr')
    if not exe:
        if not entry.get('usb_warned'):
            entry['usb_warned'] = True
            state.log_console(f"rtl_sdr not found on this host — cannot read USB dongle {idx}", "warn")
        return None
    argv = [exe, '-d', str(idx), '-f', str(int(tune_hz)), '-s', str(SDR_RATE)]
    if gain_db:
        argv += ['-g', str(int(round(gain_db * 10)))]
    argv += ['-']   # IQ to stdout
    try:
        return subprocess.Popen(argv, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL,
                                 stdin=subprocess.DEVNULL)
    except Exception as e:
        state.log_console(f"Cannot start rtl_sdr for USB dongle {idx}: {e}", "warn")
        return None

def _kill_rtl_sdr(proc):
    """Stop an rtl_sdr child for good. A bare terminate() is NOT enough:
    a healthy rtl_sdr exits on SIGTERM, but one blocked writing to a
    full pipe (its reader stalled or gone) never rechecks the exit
    flag and survives SIGTERM forever while holding the USB device -
    observed live 2026-10-11: the role-switched dongle stayed hostage
    to its old rtl_sdr until SIGKILL. Grace first (clean exit), then
    an untrappable SIGKILL; wait() also reaps the zombie.
    """
    if proc is None:
        return
    try:
        proc.terminate()
        try:
            proc.wait(timeout=2)
            return
        except subprocess.TimeoutExpired:
            pass
    except Exception:
        pass
    try:
        proc.kill()
        proc.wait(timeout=2)
    except Exception:
        pass


# Direct sampling needs the rtl_tcp control protocol (command 0x09) —
# the rtl_sdr CLI has no direct-sampling flag ("Invalid option -- 'D'"
# on stock osmocom builds). For a LOCAL USB dongle in direct-sampling
# mode we therefore spawn a throwaway rtl_tcp on 127.0.0.1 and drive it
# over the same socket path as the remote dongles.
LOCAL_RTL_TCP_PORT_BASE = 35000   # port = base + usb_idx


def _spawn_local_rtl_tcp(entry):
    """Start a private rtl_tcp for a local USB dongle (127.0.0.1, port
    LOCAL_RTL_TCP_PORT_BASE + usb_idx) so direct sampling can be set via
    the control protocol. Returns (Popen, port); None when rtl_tcp is
    not installed (warned once per dongle)."""
    idx = entry.get('usb_idx')
    exe = shutil.which('rtl_tcp')
    if not exe:
        if not entry.get('usb_warned'):
            entry['usb_warned'] = True
            state.log_console(f"rtl_tcp not found on this host — cannot direct-sample USB dongle {idx}", "warn")
        return None
    port = LOCAL_RTL_TCP_PORT_BASE + int(idx)
    entry['local_tcp_port'] = port
    argv = [exe, '-a', '127.0.0.1', '-p', str(port), '-d', str(idx)]
    try:
        return subprocess.Popen(argv, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                stdin=subprocess.DEVNULL), port
    except Exception as e:
        state.log_console(f"Cannot start local rtl_tcp for USB dongle {idx}: {e}", "warn")
        return None


def usb_dongles():
    """Enumerate the USB dongles on this host exactly the way rtl_sdr
    itself sees them (name + serial per device index): rtl_sdr is run
    with an out-of-range -d index, so it prints the "Found N device(s)"
    list and exits without touching any device. The indexes shown here
    are the very ones the capture threads use (rtl_sdr -d / "usb:<i>").
    Returns [] when rtl_sdr is missing or the list cannot be parsed.
    """
    exe = shutil.which('rtl_sdr')
    if not exe:
        return []
    try:
        out = subprocess.run([exe, '-d', '99', '-f', '100000000',
                              '-s', '240000', '-'],
                             capture_output=True, text=True, timeout=10)
        text = (out.stderr or '') + (out.stdout or '')
    except Exception:
        return []
    dongles = []
    for m in re.finditer(r'^\s*(\d+):\s*(.+),\s*SN:\s*(\S+)\s*$',
                         text, re.M):
        dongles.append({'index': int(m.group(1)),
                        'name': m.group(2).strip(),
                        'serial': m.group(3).strip()})
    return dongles


def _stop_capture(entry):
    """Close a dongle's IQ source under its capture thread (remove,
    pause, role switch): the rtl_tcp socket and/or the spawned
    rtl_sdr process."""
    if DONGLE_WORKER_PROCESSES and entry['id'] in _workers:
        # the socket lives in the dongle's worker process — just tell it
        # to reconfigure; its own supervisor restarts the right role
        _push_worker(entry['id'], _worker_cfg(entry['id']) or {"cmd": "cfg"})
        return
    sock = entry.get('sock')
    if sock is not None:
        try:
            sock.close()
        except OSError:
            pass
    _kill_rtl_sdr(entry.get('proc'))

# ---------- dongle registry (add/remove at runtime, persisted) ----------

def _dongle_id(host, port):
    """Dongle id: the rtl_tcp server address."""
    return f'{host}:{int(port)}'

_persist_dongles_lock = threading.Lock()

def _persist_dongles():
    """Write the registered dongle list to the station database (dongles
    table), so a restart keeps the runtime-added set and each dongle's
    role.

    Never fatal: on a database error the receiver keeps running with
    the in-memory set (the dashboard shows a warning once).
    """
    try:
        with _persist_dongles_lock:
            with state.status_lock:
                entries = [dict(e) for e in state.sdrs.values()]
            with db.write() as cur:
                cur.execute("DELETE FROM dongles")
                for e in entries:
                    if e.get('usb_idx') is not None:
                        # A USB dongle persists as its rtl_sdr device index,
                        # not a network address
                        host, port = 'usb', int(e['usb_idx'])
                    else:
                        host, port = e['host'], int(e['port'])
                    cur.execute("INSERT INTO dongles (host, port, ais, orbcomm,"
                                " aprs, aprs_iss, aprs_lasar, pocsag, adsb,"
                                " auto_sat, sat_mode, ism, acars, dab, dab_channel,"
                                " gain_auto, direct_sample, bias_tee, added_ts)"
                                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (host, port,
                                 1 if e.get('ais') else 0,
                                 1 if e.get('orbcomm') else 0,
                                 1 if e.get('aprs') else 0,
                                 1 if e.get('aprs_iss') else 0,
                                 1 if e.get('aprs_lasar') else 0,
                                 1 if e.get('pocsag') else 0,
                                 1 if e.get('adsb') else 0,
                                 1 if e.get('auto_sat') else 0,
                                 e.get('sat_mode') or 'meteor',
                                 1 if e.get('ism') else 0,
                                 1 if e.get('acars') else 0,
                                 1 if e.get('dab') else 0,
                                 e.get('dab_channel') or '5C',
                                 1 if e.get('gain_auto') else 0,
                                 1 if e.get('direct_sample') else 0,
                                 1 if e.get('bias_tee') else 0, time.time()))
    except Exception as e:
        state.log_console(f"Cannot persist dongle list: {e}", "warn")


def _new_entry(did, host, port, primary, usb_idx=None, usb_name=None,
               usb_serial=None, antenna_form=None, antenna_tuned_mhz=None):
    """Fresh state.sdrs entry for one dongle address (shared by load and
    add_dongle). The primary dongle aliases the legacy waterfall globals so
    the rest of the system (status, live audio, recording) keeps working."""
    lock = threading.Lock()
    if usb_idx is None and host.lower() == 'usb':
        # Local USB dongle ("usb:<index>"): every capture thread branches on
        # usb_idx (rtl_sdr child instead of an rtl_tcp socket). add_dongle
        # parses it before calling us, but the worker process builds its
        # entry straight from the id — derive it here so both agree.
        try:
            usb_idx = int(port)
        except (TypeError, ValueError):
            usb_idx = None
    return {
        'id': did, 'host': host, 'port': int(port),
        'label': f'{host}:{port}', 'tuner': 'rtl_tcp', 'primary': primary,
        'ais': did == AIS_DONGLE, 'orbcomm': False, 'aprs': False,
        'aprs_iss': False, 'aprs_lasar': False,
        'pocsag': False, 'adsb': False, 'ism': False, 'acars': False,
        'auto_sat': False, 'dab': False, 'dab_channel': '5C',
        'sat_mode': 'meteor', 'direct_sample': False, 'bias_tee': False,
        'usb_idx': usb_idx, 'proc': None,
        'usb_name': usb_name, 'usb_serial': usb_serial,
        # antenna hardware attached to this dongle, as reported by the
        # prawntenna manager (see _manager_dongle_antenna) — None until the
        # manager serves the /antenna_form + /antenna_tuned endpoints
        'antenna_form': antenna_form, 'antenna_tuned_mhz': antenna_tuned_mhz,
        # dBFS spectrum rows for the WebSocket feed: int16 dB*10 per
        # bin, appended with the display row; wf_db_seq counts them
        'wf_db': deque(maxlen=512), 'wf_db_seq': 0,
        # shifted complex batches waiting for the dongle's waterfall FFT
        # thread (see _wf_enqueue / _wf_thread)
        'wfq': deque(), 'wfq_lock': threading.Lock(),
        'paused': False,
        # actual channel frequency the capture thread last tuned the
        # dongle to (Hz, without the +SDR_OFFSET_HZ LO offset) — set on
        # every connect/retune; None until the first connect
        'tuned_hz': None,
        'lock': lock,        'signal': 0.0, 'last_mag': None, 'connected': False,
        'sock': None, 'last_data': 0.0,
        # Live audio ring for this dongle's demodulated audio
        'la': {'data': [], 'base': 0, 'total': 0, 'cond': threading.Condition()},
        # WAV recording state (every dongle records its own file)
        'is_recording': False, 'wav': None, 'wav_path': None, 'iq': None,
    }

def add_dongle(host, port):
    """Register a dongle by its rtl_tcp server address ("host:port"), or a
    USB dongle plugged into the receiver host itself as ("usb", rtl_sdr
    device index): creates its state entry, starts its capture thread
    (via the supervisor loop) and persists the set. Idempotent: a known
    dongle is not added twice.

    Returns (did, created): the dongle id and whether it was newly added.
    """
    host = (host or '').strip().rstrip(':')
    usb_idx = usb_name = usb_serial = None
    antenna_form = antenna_tuned_mhz = None
    if host.lower() == 'usb':
        # Local USB dongle: "port" is the rtl_sdr device index. The id
        # stays "usb:<index>" so calibration and pinning survive
        # restarts; the capture threads read it with rtl_sdr directly
        try:
            usb_idx = int(port)
        except (TypeError, ValueError):
            raise ValueError(f'invalid USB device index: {port!r}')
        if not 0 <= usb_idx <= 31:
            raise ValueError('USB device index must be 0-31')
        did = f'usb:{usb_idx}'
        host = 'usb'
        # Identity for the dashboard (waterfall titles, dongle cards):
        # name + serial as rtl_sdr itself reports them
        usb_name = usb_serial = None
        for u in usb_dongles():
            if u['index'] == usb_idx:
                usb_name, usb_serial = u['name'], u['serial']
                break
    else:
        try:
            port = int(port)
        except (TypeError, ValueError):
            raise ValueError(f'invalid port: {port!r}')
        if not host or not 1 <= port <= 65535:
            raise ValueError('host must be non-empty and port in 1-65535')
        did = _dongle_id(host, port)
        # Remote dongle: pick up its USB identity (model, serial) from the
        # prawntenna manager once at registration — the master process may
        # never open the rtl_tcp socket itself (worker-delegated capture),
        # so the connect-time fetch would never run here
        ident = _manager_dongle_name(host, port)
        if ident:
            usb_name, usb_serial = ident
        # Antenna hardware attached to this dongle (separate endpoints on
        # the prawntenna manager — both None until prawntenna serves them)
        antenna_form, antenna_tuned_mhz = _manager_dongle_antenna(host, port)
    if did in state.sdrs:
        return did, False
    with state.status_lock:
        # The primary dongle (live audio, WAV recording) is decided once, at
        # the first added non-AIS dongle: the configured PRIMARY_DONGLE when
        # it matches, else the first one added (the AIS dongle never becomes
        # primary)
        if state.primary_dongle is None and did != AIS_DONGLE:
            state.primary_dongle = did
            if did != PRIMARY_DONGLE and PRIMARY_DONGLE is not None:
                state.log_console(f"Configured primary dongle {PRIMARY_DONGLE} not added — using {did}", "warn")
        primary = (did == state.primary_dongle)
        state.sdrs[did] = _new_entry(did, host, port, primary, usb_idx,
                                    usb_name, usb_serial, antenna_form,
                                    antenna_tuned_mhz)
    if state.sdrs[did]['ais']:
        state.log_console(f"Dongle {did} dedicated to AIS (ship traffic) — excluded from satellite tracking")
    _name = f" ({usb_name}, SN {usb_serial})" if usb_idx is not None and usb_name else ""
    state.log_console(f"🔌 Dongle added: {did}{_name}" + (" — primary" if primary else ""))
    _persist_dongles()
    return did, True

def remove_dongle(did):
    """Unregister a dongle: its capture thread stops (the socket is closed
    under it, a running WAV is closed by the thread), its overrides and
    scan state are cleared, and the set is persisted. Unknown id: False."""
    entry = state.sdrs.get(did)
    if entry is None:
        return False
    entry['closed'] = True
    if DONGLE_WORKER_PROCESSES:
        _kill_worker(did)
    _stop_capture(entry)
    from . import scan
    scan.stop_scan(did)
    was_primary = entry['primary']
    with state.status_lock:
        state.sdrs.pop(did, None)
        state.manual_dongle_freq.pop(did, None)
        state.manual_dongle_bw.pop(did, None)
        state.manual_recording.pop(did, None)
        state.scans.pop(did, None)
        # Promote the first remaining non-AIS dongle to primary (it takes
        # over the legacy waterfall globals); with no dongle left there is
        # no primary either
        if was_primary:
            nxt = next((d for d, e in state.sdrs.items()
                        if not e.get('ais')), None)
            state.primary_dongle = nxt
            if nxt is not None:
                e = state.sdrs[nxt]
                e['primary'] = True
                state.log_console(f"Dongle {nxt} is now the primary (live audio, recordings)")
    state.log_console(f"🔌 Dongle removed: {did}")
    _persist_dongles()
    return True

# The dedicated decode roles a dongle can take (dashboard role
# dropdown): flag name -> console prefix + band description. One dongle,
# one role — switching one on ends every other role session on it.
_ROLE_DEFS = {
    'ais': ('🚢', 'AIS (161.975/162.025 MHz)'),
    'orbcomm': ('🛰', 'Orbcomm (137.0-138.0 MHz)'),
    'aprs': ('📡', 'APRS ({})'),
    'pocsag': ('📟', 'POCSAG paging (466.0 MHz)'),
    'adsb': ('✈️', 'ADS-B (1090 MHz)'),
    'ism': ('🌡', 'ISM sensors (433.92 MHz)'),
    'acars': ('🛩', 'ACARS aircraft messages (136.900 MHz)'),
    'dab': ('📻', 'DAB+ broadcast radio (band III)'),
}


def _role_band(entry, role):
    """Human-readable band description for a role — APRS names its live
    channel from the entry's sub-mode presets (ISS / LASARsat
    digipeater or the 144.800 MHz simplex channel)."""
    band = _ROLE_DEFS[role][1]
    if role == 'aprs':
        band = band.format('436.925 MHz (LASARsat digipeater)'
                           if entry.get('aprs_lasar')
                           else '145.825 MHz (ISS digipeater)'
                           if entry.get('aprs_iss') else '144.800 MHz')
    return band


def _set_dongle_role(did, role, on):
    """Switch one dongle between satellite tracking and a dedicated
    decode role (AIS / Orbcomm / APRS / POCSAG — the dashboard's role
    dropdown; with a single dongle this is how it listens for ships,
    Orbcomm, packet radio or pagers without a dedicated receiver).

    Flips the registry flag and closes the running capture thread's
    socket under it: the thread leaves its read loop, notices the flag
    no longer matches its role and exits; the supervisor loop
    (sdr_thread) then starts the capture thread for the new role
    within ~2 s. The dongle stays registered — its id, waterfall and
    card survive the switch. On=1 also ends every other role on the
    dongle and drops a dangling manual recording (a decode capture
    neither records nor demodulates FM — the flag would sit there and
    resume the moment the dongle is switched back). A manual role
    change also cancels a pending auto-join restore (see
    set_dongle_auto_sat): the operator's choice always wins over the
    pass-end restore. Unknown id: False; a no-op request still
    succeeds.
    """
    entry = state.sdrs.get(did)
    if entry is None:
        return False
    on = bool(on)
    if bool(entry.get(role)) == on:
        return True
    emoji = _ROLE_DEFS[role][0]
    band = _role_band(entry, role)
    with state.status_lock:
        entry[role] = on
        if on:
            for other in _ROLE_DEFS:
                if other != role:
                    entry[other] = False
            state.manual_recording.pop(did, None)
        # a manual role choice always wins over a pending auto-join
        # restore: the operator just picked this dongle's role by hand,
        # so the pass-end restore must not stomp it
        entry.pop('auto_saved_role', None)
        entry.pop('auto_saved_aprs_iss', None)
        entry.pop('auto_saved_aprs_lasar', None)
    if on:
        state.log_console(f"{emoji} Dongle {did} switched to {band} — satellite reception on it paused")
    else:
        state.log_console(f"🛰 Dongle {did} switched back to satellite tracking")
    _persist_dongles()
    _stop_capture(entry)
    return True


def set_dongle_ais(did, on):
    """Dedicate this dongle to the marine AIS channels (161.975/162.025
    MHz, both decoded) and back — see _set_dongle_role."""
    return _set_dongle_role(did, 'ais', on)


def set_dongle_orbcomm(did, on):
    """Dedicate this dongle to the Orbcomm satellite downlink band
    (137.0-138.0 MHz, one 2.4 MHz capture covers it, every carrier
    decoded) and back — see _set_dongle_role."""
    return _set_dongle_role(did, 'orbcomm', on)


def set_dongle_aprs(did, on):
    """Dedicate this dongle to the APRS channel (144.800 MHz, or
    145.825 MHz ISS digipeater when aprs_iss is set, or 436.925 MHz
    GFSK 9600 LASARsat digipeater when aprs_lasar is set — see
    set_dongle_aprs_iss / set_dongle_aprs_lasar) and back — see
    _set_dongle_role."""
    return _set_dongle_role(did, 'aprs', on)


def set_dongle_pocsag(did, on):
    """Dedicate this dongle to the paging band (466.0 MHz — one 2.4 MHz
    capture covers the local paging ecosystem, every channel decoded
    in parallel) and back — see _set_dongle_role."""
    return _set_dongle_role(did, 'pocsag', on)


def set_dongle_dab(did, on):
    """Dedicate this dongle to DAB+ broadcast radio (band III — the
    ensemble decoded by welle-cli, see decoding/dab.py) and back — see
    _set_dongle_role."""
    return _set_dongle_role(did, 'dab', on)


def set_dongle_ism(did, on):
    """Dedicate this dongle to the 433.92 MHz ISM band (the cheap
    thermo-hygrometer telemetry decoded in place — Nexus/Rubicson
    family) and back — see _set_dongle_role."""
    return _set_dongle_role(did, 'ism', on)


def set_dongle_acars(did, on):
    """Dedicate this dongle to the ACARS aircraft datalink (136.900 MHz,
    2400 bps MSK downlink messages — see decoding/acars.py) and back —
    see _set_dongle_role."""
    return _set_dongle_role(did, 'acars', on)


def set_dongle_adsb(did, on):
    """Dedicate this dongle to the ADS-B downlink (1090 MHz — Mode S
    extended squitters: aircraft identification, position and
    velocity) and back — see _set_dongle_role."""
    return _set_dongle_role(did, 'adsb', on)


def set_dongle_aprs_iss(did, on):
    """Flip one dongle's APRS channel between the European simplex
    channel (144.800 MHz) and the ISS (Zarya) digipeater (145.825 MHz)
    — the checkbox under the APRS button on the dashboard card. Only
    meaningful while the dongle is in the APRS role: a running APRS
    capture thread is restarted so it retunes (within ~2 s); when the
    dongle is on the satellites the flag is just stored and takes
    effect on the next APRS switch. Like the role flags it survives
    restarts via the dongles table. Unknown id: False; a no-op request
    still succeeds."""
    entry = state.sdrs.get(did)
    if entry is None:
        return False
    on = bool(on)
    if bool(entry.get('aprs_iss')) == on:
        return True
    with state.status_lock:
        entry['aprs_iss'] = on
        if on:      # the channel presets are mutually exclusive
            entry['aprs_lasar'] = False
    freq = "145.825 MHz" if on else "144.800 MHz"
    if entry.get('aprs'):
        state.log_console(f"🛰 Dongle {did} APRS channel -> {freq} — retuning")
        _stop_capture(entry)
    else:
        state.log_console(f"🛰 Dongle {did} APRS channel preset to {freq} (not in APRS role yet)")
    _persist_dongles()
    return True

def set_dongle_aprs_lasar(did, on):
    """Flip one dongle's APRS channel to the LASARsat digipeater
    (436.925 MHz — GFSK 9600 bps AX.25 with G3RUH scrambling, a
    different demodulator from Bell 202; LASARsat relays APRS frames
    during passes) and back — the second checkbox under the APRS
    button, mutually exclusive with the ISS preset. A running APRS
    capture thread is restarted so it retunes AND swaps its demod
    (within ~2 s); when the dongle is on the satellites the flag is
    just stored and takes effect on the next APRS switch. Like the
    role flags it survives restarts via the dongles table. Unknown id:
    False; a no-op request still succeeds."""
    entry = state.sdrs.get(did)
    if entry is None:
        return False
    on = bool(on)
    if bool(entry.get('aprs_lasar')) == on:
        return True
    with state.status_lock:
        entry['aprs_lasar'] = on
        if on:      # the channel presets are mutually exclusive
            entry['aprs_iss'] = False
    freq = "436.925 MHz (LASARsat)" if on else "144.800 MHz"
    if entry.get('aprs'):
        state.log_console(f"🛰 Dongle {did} APRS channel -> {freq} — retuning")
        _stop_capture(entry)
    else:
        state.log_console(f"🛰 Dongle {did} APRS channel preset to {freq} (not in APRS role yet)")
    _persist_dongles()
    return True

# The dedicated decode role flags (dashboard role dropdown) — one
# dongle, one role
_ROLE_FLAGS = ('ais', 'orbcomm', 'aprs', 'pocsag', 'adsb', 'ism', 'acars',
               'dab')


def _dongle_role(entry):
    """The dedicated decode role a dongle is currently in ('ais',
    'orbcomm', 'aprs', 'pocsag', 'adsb', 'ism', 'acars', 'dab'), or None
    when it tracks the satellites (a manual frequency override is not a
    role)."""
    for role in _ROLE_FLAGS:
        if entry.get(role):
            return role
    return None


def set_dongle_auto_sat(did, on):
    """Toggle one dongle's auto-join (the checkbox under the role
    dropdown on its dashboard card): while the dongle listens in a
    dedicated decode role (AIS / Orbcomm / APRS / POCSAG / ADS-B), it
    leaves that role when a pass of ITS sat mode starts (set_dongle_sat_mode:
    'meteor' or 'iss') — tuning to the pass and recording like any
    tracker — and returns to the role after set. The flag persists in
    the dongles table; the suspended role is in-memory pass state only.
    Unknown id: False; a no-op request still succeeds.

    Enabling the checkbox during a running pass joins it immediately.
    Disabling cancels a pending role restore: the dongle stays in
    whatever role it is in right now (a manual choice always wins)."""
    entry = state.sdrs.get(did)
    if entry is None:
        return False
    on = bool(on)
    if bool(entry.get('auto_sat')) == on:
        return True
    with state.status_lock:
        entry['auto_sat'] = on
        if not on:
            entry.pop('auto_saved_role', None)
            entry.pop('auto_saved_aprs_iss', None)
            entry.pop('auto_saved_aprs_lasar', None)
        mode = entry.get('sat_mode') or 'meteor'
        active = state.mode_pass[mode] is not None
    if on:
        state.log_console(f"🛰 Dongle {did}: auto-join satellite passes ON — its decode role is suspended during {entry.get('sat_mode', 'meteor').upper()} passes")
        if active:
            _auto_sat_join(did, entry.get('sat_mode') or 'meteor')
    else:
        state.log_console(f"🛰 Dongle {did}: auto-join satellite passes OFF")
    _persist_dongles()
    return True


def dongle_gain_db(did):
    """The tuner gain (dB) to apply for a dongle, or None for AGC.

    The dashboard's AGC toggle (the gain_auto flag, persisted in the
    dongles table) overrides the calibrated fixed gain
    (calibration.SDR_DONGLE_GAIN): the capture threads pass the return
    value straight to their gain handling — None leaves the tuner on
    its own automatic gain control."""
    entry = state.sdrs.get(did)
    if entry is not None and entry.get('gain_auto'):
        return None
    return SDR_DONGLE_GAIN.get(did, SDR_GAIN)


def set_dongle_gain_auto(did, on):
    """Toggle one dongle's automatic gain control (the AGC switch on its
    dashboard card): on = the tuner's own AGC decides the gain, off = the
    calibrated fixed gain (SDR_DONGLE_GAIN). Persists in the dongles
    table; a running capture is restarted so the change takes effect at
    once. Unknown id: False; a no-op request still succeeds."""
    entry = state.sdrs.get(did)
    if entry is None:
        return False
    on = bool(on)
    if entry.get('gain_auto') == on:
        return True
    entry['gain_auto'] = on
    state.log_console(f"📶 Dongle {did}: tuner gain -> "
                      + ("AGC (automatic)" if on else "fixed (calibrated)"))
    _persist_dongles()
    # the gain is applied when the capture (re)connects — restart it
    _stop_capture(entry)
    return True


def set_dongle_direct_sample(did, on):
    """Toggle one dongle's direct sampling mode (the checkbox in the
    manual section of its dashboard card): on = the R820T tuner is
    bypassed and the RTL2832U Q-ADC samples the antenna directly, so
    the dongle receives HF below the tuner's 24 MHz floor (0.5-28.8 MHz
    tuning range; at the station's 2.4 Msps the baseband is 0-2.4 MHz
    and higher HF aliases into it). Over rtl_tcp this is control command
    0x09; a local USB dongle gets a private rtl_tcp on 127.0.0.1 because
    the rtl_sdr CLI has no direct-sampling flag. Persists in the dongles
    table; the capture is restarted so the change takes effect at once
    (turning it off also drops a manual override below 24 MHz, which the
    tuner could not follow). Unknown id: False; a no-op still succeeds."""
    entry = state.sdrs.get(did)
    if entry is None:
        return False
    on = bool(on)
    if on and 'Blog V4' in (entry.get('usb_name') or ''):
        # V4/V4L have a native HF upconverter; direct sampling on them
        # yields no results (rtl-sdr.com V4L guide) — refuse instead of
        # breaking HF reception
        state.log_console(f"⚡ Dongle {did}: direct sampling refused — Blog V4/V4L "
                          f"receive HF natively (upconverter), Q-ADC mode gives no signal",
                          "warn")
        return False
    if bool(entry.get('direct_sample')) == on:
        return True
    entry['direct_sample'] = on
    if not on:
        with state.status_lock:
            f = state.manual_dongle_freq.get(did)
            if f is not None and f < 24_000_000:
                state.manual_dongle_freq.pop(did, None)
                state.log_console(f"🎛 Dongle {did} frequency override {f / 1e6:.4f} MHz cleared — below the R820T range")
    state.log_console(f"⚡ Dongle {did}: direct sampling (Q-ADC, HF) -> "
                      + ("ON — tuner bypassed, 0.5-28.8 MHz range" if on
                         else "OFF — back to the R820T tuner (24-1766 MHz)"))
    _persist_dongles()
    # applied on the next connect — restart the capture
    _stop_capture(entry)
    return True


def dongle_bias_tee_supported(entry):
    """True when this dongle has a software-switchable bias tee: the
    RTL-SDR Blog V4/V4L hardware (detected via the USB product string,
    fetched from the prawntenna manager for remote dongles) and a host
    running the rtlsdrblog rtl-sdr fork, whose rtl_tcp understands
    control command 0x0e. Stock rtl_tcp silently ignores 0x0e, and local
    USB dongles are driven by rtl_sdr (no control channel)."""
    model = (entry.get('usb_name') or '')
    return 'Blog V4' in model and entry.get('usb_idx') is None


def set_dongle_bias_tee(did, on):
    """Toggle one dongle's bias tee (RTL-SDR Blog V4/V4L only — powers
    an LNA / active antenna over the coax): /bias_dongle?d=<id>&on=1.
    Over rtl_tcp this is control command 0x0e, understood only by the
    rtlsdrblog rtl-sdr fork's rtl_tcp. Persists in the dongles table and
    is re-asserted on every (re)connect; applied live on the running
    capture socket when one exists, otherwise via a short standalone
    connection (only when no capture — and no other client like readsb —
    holds the daemon). Unknown id or unsupported dongle: False."""
    entry = state.sdrs.get(did)
    if entry is None:
        return False
    if not dongle_bias_tee_supported(entry):
        state.log_console(f"🔋 Dongle {did}: bias tee not supported "
                          f"(needs a Blog V4/V4L on a fork-rtl_tcp host)", "warn")
        return False
    on = bool(on)
    if bool(entry.get('bias_tee')) == on:
        return True
    entry['bias_tee'] = on
    state.log_console(f"🔋 Dongle {did}: bias tee -> " + ("ON" if on else "OFF"))
    _persist_dongles()
    # apply live: prefer the running capture socket (single-client
    # daemon — a second connection would steal the IQ stream)
    sock = entry.get('sock')
    if sock is not None:
        try:
            _rtl_tcp_set(sock, RTL_TCP_SET_BIAS_TEE, 1 if on else 0)
            return True
        except OSError:
            pass    # dead socket — the reconnect re-asserts the flag anyway
    if not entry.get('connected'):
        # no client holds the daemon: a short standalone connection is safe
        try:
            s, _, _ = _rtl_tcp_connect(entry['host'], entry['port'], None)
            _rtl_tcp_set(s, RTL_TCP_SET_BIAS_TEE, 1 if on else 0)
            s.close()
        except Exception as e:
            state.log_console(f"🔋 Dongle {did}: bias tee command failed ({e}) — "
                              f"applied on next connect", "warn")
    return True


def set_dongle_sat_mode(did, mode):
    """Set which satellite family this dongle tracks: 'meteor' (Meteor-M
    LRPT passes) or 'iss' (ISS passes). The two modes replaced the single
    auto-tracking mode (2026-10-25): every dongle — on the satellites or
    parked in a dedicated decode role with auto-join — follows ONLY its
    mode's passes, and the scheduler runs the two tracks independently.
    Persists in the dongles table. A running capture thread retunes live
    from the mode snapshot (idle park or pass band of the new mode); a
    dongle auto-joined into the OLD mode's pass gets its role restored
    immediately — the operator's choice wins over the pending pass-end
    restore. Unknown id or mode: False; a no-op request still succeeds."""
    entry = state.sdrs.get(did)
    if entry is None or mode not in state.SAT_MODES:
        return False
    if entry.get('sat_mode') == mode:
        return True
    with state.status_lock:
        entry['sat_mode'] = mode
        # a mode change mid-join ends the join: restore the saved role
        # at once (the dongle must not sit on the other family's pass)
        role = entry.pop('auto_saved_role', None)
        if role is not None:
            iss = entry.pop('auto_saved_aprs_iss', False)
            lasar = entry.pop('auto_saved_aprs_lasar', False)
            entry[role] = True
            if role == 'aprs':
                entry['aprs_iss'] = iss
                entry['aprs_lasar'] = lasar
    if role is not None:
        emoji = _ROLE_DEFS[role][0]
        state.log_console(f"{emoji} Dongle {did} back to {_role_band(entry, role)} — sat mode changed")
    state.log_console(f"🛰 Dongle {did}: tracking mode -> {mode.upper()}"
                      f" ({'Meteor-M LRPT 137.9 MHz' if mode == 'meteor' else 'ISS 437.55 MHz'})")
    # the new mode's pass may be live right now: a dedicated-role dongle
    # with auto-join joins it immediately (same as set_dongle_auto_sat)
    with state.status_lock:
        active = state.mode_pass[mode] is not None
    if active and entry.get('auto_sat'):
        _auto_sat_join(did, mode)
    _persist_dongles()
    return True


def _auto_sat_join(did, mode):
    """Suspend one dongle's decode role for the running pass of `mode`
    (the scheduler's PASS START hook for that track; also used when
    auto-join or the sat mode is enabled mid-pass). The role flags clear,
    so the supervisor hands the dongle to its satellite capture thread,
    which retunes to the pass and records. Returns the suspended role
    name, or None when there is nothing to do (no auto-join, a different
    sat mode, paused, a Prawntuner session owns the dongle, already on
    the satellites, already joined this pass)."""
    entry = state.sdrs.get(did)
    if entry is None:
        return None
    from .. import tuner   # lazy: tuner imports this module
    if tuner.has_active_session(did):
        # a Prawntuner session owns the dongle (it may have put it in
        # this very role) — yanking it mid-measurement would break the
        # session; the operator stops the session first
        return None
    with state.status_lock:
        if not entry.get('auto_sat') or entry.get('paused'):
            return None
        if entry.get('sat_mode') != mode:
            return None
        role = _dongle_role(entry)
        if role is None or entry.get('auto_saved_role'):
            return None
        entry['auto_saved_role'] = role
        entry['auto_saved_aprs_iss'] = bool(entry.get('aprs_iss'))
        entry['auto_saved_aprs_lasar'] = bool(entry.get('aprs_lasar'))
        for flag in _ROLE_FLAGS:
            entry[flag] = False
    state.log_console(f"🛰 Dongle {did} auto-joined the {mode.upper()} pass — {_role_band(entry, role)} resumes after set")
    _stop_capture(entry)
    return role


def auto_sat_join_all(mode):
    """PASS START hook for one mode's track: every dongle whose sat mode
    is `mode` and that has auto-join enabled leaves its decode role for
    the pass. Idempotent — dongles already joined this pass
    (auto_saved_role set) are skipped, so the direct switch between
    overlapping passes does not re-suspend anything."""
    for did in list(state.sdrs):
        _auto_sat_join(did, mode)


def auto_sat_leave_all(mode):
    """PASS END hook for one mode's track: return every dongle suspended
    by the auto-join to the role it was in (APRS keeps its ISS/LASARsat
    channel preset). Dongles whose role was changed by hand mid-pass
    carry no saved role anymore — the manual choice stands and nothing
    is restored. (A dongle only ever joins its own sat mode's pass, so
    the saved roles all belong to this track.)"""
    for did in list(state.sdrs):
        entry = state.sdrs.get(did)
        if entry is None:
            continue
        with state.status_lock:
            role = entry.pop('auto_saved_role', None)
            iss = entry.pop('auto_saved_aprs_iss', False)
            lasar = entry.pop('auto_saved_aprs_lasar', False)
            if role is None:
                continue
            entry[role] = True
            if role == 'aprs':
                entry['aprs_iss'] = iss
                entry['aprs_lasar'] = lasar
        emoji = _ROLE_DEFS[role][0]
        state.log_console(f"{emoji} Dongle {did} back to {_role_band(entry, role)} — the pass is over")
        _stop_capture(entry)


def load_dongles():
    """Register the startup dongle set: the persisted dongles table when
    it has rows, else calibration.DEFAULT_DONGLES (persisted right away,
    so later dashboard additions update the database)."""
    entries = [(r['host'], r['port'], bool(r['ais']), bool(r['orbcomm']),
                bool(r['aprs']), bool(r['aprs_iss']), bool(r['aprs_lasar']),
                bool(r['pocsag']), bool(r['adsb']), bool(r['auto_sat']),
                r['sat_mode'] or 'meteor', bool(r['ism']), bool(r['acars']),
                bool(r['gain_auto']), bool(r['dab']),
                r['dab_channel'] or '5C', bool(r['direct_sample']),
                bool(r['bias_tee']))
               for r in db.query("SELECT host, port, ais, orbcomm, aprs,"
                                 " aprs_iss, aprs_lasar, pocsag, adsb,"
                                 " auto_sat, sat_mode, ism, acars, gain_auto,"
                                 " dab, dab_channel, direct_sample, bias_tee"
                                 " FROM dongles ORDER BY port, host")]
    from_db = bool(entries)   # persisted rows are the source of truth
    if not entries:
        entries = [(h, p, False, False, False, False, False, False, False,
                    False, 'meteor', False, False, False, False, '5C', False,
                    False)
                   for h, p in DEFAULT_DONGLES]
    for host, port, was_ais, was_orbcomm, was_aprs, was_iss, was_lasar, \
            was_pocsag, was_adsb, was_auto_sat, was_sat_mode, was_ism, \
            was_acars, was_gain_auto, was_dab, was_dab_channel, \
            was_direct_sample, was_bias_tee in entries:
        try:
            did, _ = add_dongle(host, port)
        except ValueError as e:
            state.log_console(f"Skipping persisted dongle {host}:{port}: {e}", "warn")
            continue
        if from_db:
            # the persisted role flags are authoritative: clear the
            # calibration AIS pin (_new_entry marks AIS_DONGLE) and any
            # other default before restoring what the operator last
            # chose — otherwise a dongle moved to another role comes
            # back up with BOTH flags (the supervisor would run AIS on
            # the ADS-B dongle, measured live 2026-10-17)
            with state.status_lock:
                for flag in ('ais', 'orbcomm', 'aprs', 'aprs_iss',
                             'aprs_lasar', 'pocsag', 'adsb', 'acars'):
                    state.sdrs[did][flag] = False
                # the auto-join checkbox is a setting, not a role: it
                # restores independently of the role chain below
                state.sdrs[did]['auto_sat'] = was_auto_sat
                # the sat mode is a setting too: which pass family
                # (meteor / iss) this dongle tracks or auto-joins
                if was_sat_mode in state.SAT_MODES:
                    state.sdrs[did]['sat_mode'] = was_sat_mode
                # the ISM and ACARS roles and the AGC flag are settings too
                state.sdrs[did]['ism'] = was_ism
                state.sdrs[did]['acars'] = was_acars
                state.sdrs[did]['gain_auto'] = was_gain_auto
                # direct sampling (HF) is a setting too
                state.sdrs[did]['direct_sample'] = was_direct_sample
                # the bias tee (Blog V4/V4L) is a setting too
                state.sdrs[did]['bias_tee'] = was_bias_tee
                # the DAB+ tuned channel is a setting too (the role flag
                # itself is restored by the was_dab branch below)
                state.sdrs[did]['dab_channel'] = was_dab_channel
        if was_ais:
            # the AIS switch is persisted too - a restart must not silently
            # put a dongle the operator dedicated to ship traffic back on
            # the satellites (capture threads have not started yet)
            with state.status_lock:
                state.sdrs[did]['ais'] = True
            state.log_console(f"Dongle {did} restored to AIS (ship traffic) - persisted role")
        elif was_orbcomm:
            # same for the Orbcomm role: the receiver comes back up
            # listening to the satellite downlink band
            with state.status_lock:
                state.sdrs[did]['orbcomm'] = True
            state.log_console(f"Dongle {did} restored to Orbcomm (satellite IoT downlink) - persisted role")
        elif was_aprs:
            # and the APRS role: the receiver resumes on 144.800 MHz (or
            # 145.825 MHz, the ISS digipeater / 436.925 MHz, the
            # LASARsat digipeater, when a checkbox was set)
            with state.status_lock:
                state.sdrs[did]['aprs'] = True
                state.sdrs[did]['aprs_iss'] = was_iss and not was_lasar
                state.sdrs[did]['aprs_lasar'] = was_lasar
            state.log_console(f"Dongle {did} restored to APRS (ham packet radio)"
                              + (" — LASARsat digipeater 436.925 MHz" if was_lasar
                                 else " — ISS digipeater 145.825 MHz" if was_iss
                                 else "")
                              + " - persisted role")
        elif was_pocsag:
            # and the POCSAG role: the receiver resumes on the paging
            # band (every channel decoded, see decoding/pocsag.py)
            with state.status_lock:
                state.sdrs[did]['pocsag'] = True
            state.log_console(f"Dongle {did} restored to POCSAG (paging)"
                              + " - persisted role")
        elif was_adsb:
            # and the ADS-B role: the receiver resumes on 1090 MHz,
            # decoding aircraft squitters (see decoding/adsb.py)
            with state.status_lock:
                state.sdrs[did]['adsb'] = True
            state.log_console(f"Dongle {did} restored to ADS-B (aircraft)"
                              + " - persisted role")
        elif was_ism:
            # and the ISM role: the receiver resumes on 433.92 MHz,
            # decoding the sensor telemetry (see decoding/ism.py) —
            # the flag itself was restored with the settings above
            state.log_console(f"Dongle {did} restored to ISM (433.92 MHz sensors)"
                              + " - persisted role")
        elif was_acars:
            # and the ACARS role: the receiver resumes on 136.900 MHz,
            # decoding aircraft datalink messages (see decoding/acars.py)
            # — the flag itself was restored with the settings above
            state.log_console(f"Dongle {did} restored to ACARS (136.900 MHz"
                              " aircraft messages) - persisted role")
        elif was_dab:
            # and the DAB+ role: the receiver resumes on the persisted
            # DAB block (see decoding/dab.py) — the flag itself was
            # restored with the settings above
            with state.status_lock:
                state.sdrs[did]['dab'] = True
            state.log_console(f"Dongle {did} restored to DAB+ (channel "
                              f"{was_dab_channel}) - persisted role")
    _persist_dongles()


def set_dongle_paused(did, on):
    """Temporarily stop one dongle's capture (dashboard pause/play
    button).

    Two dongles recording at the same time overload the dongle host's
    shared USB bus (measured 2026-10-10 on the Pi: both streams
    collapsed to a few percent of their nominal rate); pausing one
    frees its bandwidth until the operator plays it back. Closes the
    running capture thread's socket under it - the thread notices the
    flag, closes any recording and exits; the supervisor loop starts
    a fresh thread within ~2 s of unpausing. The dongle stays
    registered - its id, waterfall and card survive. Pause is runtime
    only: a restart brings every dongle back live. Unknown id: False;
    a no-op request still succeeds.
    """
    entry = state.sdrs.get(did)
    if entry is None:
        return False
    on = bool(on)
    if bool(entry.get('paused')) == on:
        return True
    with state.status_lock:
        entry['paused'] = on
    if on:
        _stop_capture(entry)
        state.log_console(f"\u23f8 Dongle {did} paused — capture stopped")
    else:
        if DONGLE_WORKER_PROCESSES and did in _workers:
            # the worker's supervisor only restarts its capture thread
            # once it learns paused=False — push the new cfg
            _push_worker(did, _worker_cfg(did) or {"cmd": "cfg"})
        state.log_console(f"\u25b6 Dongle {did} played — capture restarting")
    return True


def set_manual_audio_recording(did, on):
    """Start/stop one dongle's manual AUDIO recording (dashboard "Record
    Audio" button). Records only the demodulated PCM (the same audio that
    feeds the live audio ring) to a standalone WAV — not the raw IQ.
    Works in EVERY role, dedicated decode roles included: the flag is
    pushed to the worker via the cfg frame (like manual_recording) so
    live_audio_demod demodulates even with no listeners. The WAV file
    itself is opened here in the MASTER process and written via
    state.push_live_audio (state.audio_rec_feed) — the capture-loop
    process only needs the flag. Unknown id: False."""
    entry = state.sdrs.get(did)
    if entry is None:
        return False
    if on:
        with state.status_lock:
            if did in state.manual_audio_recording:
                return True  # already recording
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            safe_id = did.replace(':', '-').replace('/', '_')
            path = os.path.join(RECORD_LOCAL_DIR, f"Audio_{safe_id}_{ts}.wav")
            n = 1
            while os.path.exists(path):
                n += 1
                path = os.path.join(RECORD_LOCAL_DIR, f"Audio_{safe_id}_{ts}-{n}.wav")
            try:
                wav = wave.open(path, 'wb')
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(AUDIO_RATE)
            except Exception as e:
                state.log_console(f"Cannot open audio recording {path}: {e}", "error")
                return False
            now = time.time()
            state.manual_audio_recording[did] = now
            state.audio_rec_files[did] = {"wav": wav, "path": path, "start_ts": now,
                                          "tuned_hz": entry.get('tuned_hz')}
        state.log_console(f"🎙 Audio recording started (dongle {did}): {path}")
    else:
        state.audio_rec_stop(did)
    if DONGLE_WORKER_PROCESSES and did in _workers:
        _push_worker(did, _worker_cfg(did) or {"cmd": "cfg"})
    return True


def set_manual_recording(did, on):
    """Start/stop one dongle's manual raw-IQ recording (dashboard Record
    button). The flag lives in state.manual_recording, but with
    DONGLE_WORKER_PROCESSES the capture loop that consumes it runs in the
    dongle's worker process — push the new cfg frame so the worker's own
    copy of the flag is updated too (the worker mirrors the flag back in
    its status reports, since it also clears it on stop/cap/retune).
    Unknown id: False."""
    if state.sdrs.get(did) is None:
        return False
    with state.status_lock:
        if on:
            state.manual_recording[did] = True
        else:
            state.manual_recording.pop(did, None)
    if DONGLE_WORKER_PROCESSES and did in _workers:
        _push_worker(did, _worker_cfg(did) or {"cmd": "cfg"})
    return True


# ---------- per-dongle worker processes (DONGLE_WORKER_PROCESSES) ----------
# When enabled, each dongle's capture pipeline runs in its own subprocess
# (noaa_receiver.sdr.worker) so one dongle's load/crash can never stall the
# other. The master mirrors worker reports into state.sdrs, so the web
# layer is unchanged. Protocol: Unix socket, frames [u32be len][u8 type]
# [payload]; type 1 = JSON command master->worker, 2 = status JSON,
# 3 = wf row (u32be seq + bytes), 4 = decode JSON, 5 = log JSON,
# 6 = audio bytes, all worker->master.

_workers = {}          # did -> {"proc": Popen, "conn": socket}
_workers_lock = threading.Lock()
_worker_sock_dir = "/tmp/prawn-workers"


def _worker_sock_path(did):
    return os.path.join(_worker_sock_dir,
                        f'{did.replace(":", "_")}.sock')


def _push_worker(did, obj):
    """Send one JSON command frame to a dongle's worker (no-op if none)."""
    with _workers_lock:
        w = _workers.get(did)
    if not w:
        return
    try:
        payload = json.dumps(obj).encode()
        w["conn"].sendall(len(payload).to_bytes(4, 'big') + b'\x01' + payload)
    except OSError:
        pass


def _worker_cfg(did):
    """The cfg frame for one dongle: role flags + settings the worker
    needs to mirror the master's entry."""
    e = state.sdrs.get(did)
    if e is None:
        return None
    with e['lock']:
        cfg = {"cmd": "cfg"}
        for flag in ('ais', 'orbcomm', 'aprs', 'aprs_iss', 'aprs_lasar',
                     'pocsag', 'adsb', 'ism', 'acars', 'dab', 'auto_sat',
                     'paused', 'gain_auto', 'direct_sample', 'bias_tee'):
            cfg[flag] = bool(e.get(flag))
        cfg['sat_mode'] = e.get('sat_mode') or 'meteor'
        cfg['dab_channel'] = e.get('dab_channel') or '5C'
        cfg['manual_freq_hz'] = state.manual_dongle_freq.get(did)
        cfg['manual_bw_hz'] = state.manual_dongle_bw.get(did)
        cfg['manual_mode'] = state.manual_dongle_mode.get(did)
        with state.status_lock:
            cfg['manual_recording'] = did in state.manual_recording
            cfg['manual_audio_recording'] = did in state.manual_audio_recording
            cfg['transcribing'] = did in state.transcribing
        return cfg


def _sched_frame():
    with state.status_lock:
        return {"cmd": "sched",
                "mode_freq": dict(state.mode_freq),
                "mode_sat_name": dict(state.mode_sat_name),
                "mode_doppler_hz": dict(state.mode_doppler_hz),
                "mode_doppler_freq_hz": dict(state.mode_doppler_freq_hz),
                "mode_pass": {m: (p["sat_name"] if p else None)
                              for m, p in state.mode_pass.items()},
                "recordings_paused": state.recordings_paused,
                "manual": {d: {"freq": state.manual_dongle_freq.get(d),
                               "bw": state.manual_dongle_bw.get(d),
                               "mode": state.manual_dongle_mode.get(d)}
                           for d in state.sdrs}}


def _broadcast_sched():
    while True:
        time.sleep(0.5)
        frame = _sched_frame()
        for did in list(state.sdrs):
            _push_worker(did, frame)


def _apply_decode(mod, args):
    """Apply one decoded message in the MASTER process (single writer for
    the DB + live registries the API serves)."""
    from ..decoding import acars, adsb, ais, aprs, orbcomm, pocsag, ism
    try:
        if mod == 'adsb':
            adsb.handle_message(args[0])
        elif mod == 'ais':
            ais.handle_frames(args[0], args[1], args[2] if len(args) > 2 else {})
        elif mod == 'aprs':
            st = args[1] if len(args) > 1 else {}
            if isinstance(st, dict):
                st.setdefault('dongle', None)
            aprs.handle_frames(args[0], st)
        elif mod == 'orbcomm':
            orbcomm.handle_packets({'dongle': None}, args[1])
        elif mod == 'pocsag':
            pocsag._log_page(args[0])
        elif mod == 'ism':
            ism._register(args[0])
        elif mod == 'acars':
            acars.handle_message(args[0])
    except Exception as e:
        state.log_console(f"worker decode apply failed ({mod}): {e}", "warn")


def _worker_reader(did, conn):
    """Apply one worker's frames into the master's state.sdrs mirror."""
    buf = b''
    while True:
        try:
            chunk = conn.recv(65536)
        except OSError:
            break
        if not chunk:
            break
        buf += chunk
        while len(buf) >= 5:
            ln = int.from_bytes(buf[:4], 'big')
            if len(buf) < 5 + ln:
                break
            ftype = buf[4]
            payload = buf[5:5 + ln]
            buf = buf[5 + ln:]
            entry = state.sdrs.get(did)
            if entry is None:
                continue
            if ftype == 2:
                try:
                    msg = json.loads(payload)
                    t = msg.get('t')
                    if t == 'status':
                        with entry['lock']:
                            for k in ('connected', 'tuner', 'signal',
                                      'last_data', 'correction',
                                      'correction_src', 'is_recording',
                                      'wav_path', 'manual_rec_start',
                                      'manual_zip'):
                                if k in msg:
                                    entry[k] = msg[k]
                            # tuned_hz: only the process that owns the rtl_tcp
                            # socket knows it (role threads run in the worker;
                            # readsb instances in the master) — never let a
                            # worker's None clobber the master's value
                            if msg.get('tuned_hz'):
                                entry['tuned_hz'] = msg['tuned_hz']
                            if entry.get('paused'):
                                entry['connected'] = False
                        # A manual audio recording must not span two tunes
                        # (same rule as the raw-IQ recording): the worker
                        # retuned, so stop it here in the master, where the
                        # WAV file lives, and push the cleared flag back.
                        rec = state.audio_rec_files.get(did)
                        if rec is not None and msg.get('tuned_hz'):
                            if not rec.get('tuned_hz'):
                                rec['tuned_hz'] = msg['tuned_hz']
                            elif msg['tuned_hz'] != rec['tuned_hz']:
                                state.audio_rec_stop(did)
                                _push_worker(did, _worker_cfg(did) or {"cmd": "cfg"})
                        # same retune rule for live transcription
                        t_tuned = state.transcribe_tuned.get(did)
                        if did in state.transcribing and msg.get('tuned_hz'):
                            if not t_tuned:
                                state.transcribe_tuned[did] = msg['tuned_hz']
                            elif msg['tuned_hz'] != t_tuned:
                                state.transcribe_set(did, False)
                                _push_worker(did, _worker_cfg(did) or {"cmd": "cfg"})
                        if 'manual_recording' in msg:
                            # the worker owns the capture loop, so it also
                            # clears the flag on stop/cap/retune — mirror
                            # its view back, otherwise a stale True here
                            # would be re-pushed to the worker on the next
                            # cfg and restart a finalized recording
                            with state.status_lock:
                                if msg['manual_recording']:
                                    state.manual_recording[did] = True
                                else:
                                    state.manual_recording.pop(did, None)
                        # the decode-role enable flags live in the worker
                        # process; mirror them here from the role flags
                        for flag in ('ais', 'orbcomm', 'aprs', 'pocsag',
                                     'ism', 'acars', 'dab', 'adsb'):
                            en = f'{flag}_enabled'
                            dg = f'{flag}_dongle'
                            if entry.get(flag):
                                setattr(state, en, True)
                                setattr(state, dg, did)
                            elif getattr(state, dg, None) == did:
                                setattr(state, en, False)
                                setattr(state, dg, None)
                        if 'adsb_stats' in msg:
                            with state.adsb_lock:
                                state.adsb_stats = msg['adsb_stats']
                        if 'pocsag_channels' in msg:
                            with state.pocsag_lock:
                                state.pocsag_channels = {
                                    c.get('freq_mhz', i): c
                                    for i, c in enumerate(msg['pocsag_channels'])}
                        if 'ism_sensors' in msg:
                            with state.ism_lock:
                                state.ism_sensors = {
                                    (s.get('proto'), s.get('id'),
                                     s.get('channel')): s
                                    for s in msg['ism_sensors']}
                        if 'acars_aircraft' in msg:
                            with state.acars_lock:
                                state.acars_aircraft = {
                                    a.get('reg'): a
                                    for a in msg['acars_aircraft']}
                    elif t == 'log':
                        state.log_console(msg.get('msg', ''),
                                          msg.get('level', 'info'))
                    elif t == 'decode':
                        _apply_decode(msg.get('mod'), msg.get('args') or [])
                except (ValueError, KeyError):
                    pass
            elif ftype == 3 and len(payload) >= 4:
                seq = int.from_bytes(payload[:4], 'big')
                row = payload[4:]
                with entry['lock']:
                    entry['wf_db'].append(row)
                    entry['wf_db_seq'] = seq
            elif ftype == 4:
                try:
                    msg = json.loads(payload)
                    _apply_decode(msg.get('mod'), msg.get('args') or [])
                except ValueError:
                    pass
            elif ftype == 6:
                state.push_live_audio(entry, payload)
    # worker gone: mark the mirror disconnected
    entry = state.sdrs.get(did)
    if entry is not None:
        with entry['lock']:
            entry['connected'] = False
    # the worker owned the capture loop — no more PCM will arrive, so
    # close the master's audio recording WAV for this dongle (if any)
    state.audio_rec_stop(did)
    state.transcribe_set(did, False)
    with _workers_lock:
        w = _workers.pop(did, None)
    if w:
        try:
            w["proc"].terminate()
        except Exception:
            pass


def _spawn_worker(did):
    import subprocess
    os.makedirs(_worker_sock_dir, exist_ok=True)
    path = _worker_sock_path(did)
    try:
        os.unlink(path)
    except OSError:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)
    srv.settimeout(15)
    proc = subprocess.Popen(
        [sys.executable, '-m', 'noaa_receiver.sdr.worker', did, path],
        cwd=os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))))
    try:
        conn, _ = srv.accept()
    except OSError:
        srv.close()
        proc.terminate()
        return
    srv.close()
    conn.settimeout(None)
    with _workers_lock:
        _workers[did] = {"proc": proc, "conn": conn}
    threading.Thread(target=_worker_reader, args=(did, conn),
                     daemon=True, name=f'wfread-{did}').start()
    _push_worker(did, _worker_cfg(did) or {"cmd": "cfg"})
    state.log_console(f"🧵 Worker process started for dongle {did} (pid {proc.pid})")


def _kill_worker(did):
    with _workers_lock:
        w = _workers.pop(did, None)
    if not w:
        return
    _push_worker(did, {"cmd": "shutdown"})
    try:
        w["conn"].close()
    except OSError:
        pass
    try:
        w["proc"].terminate()
    except Exception:
        pass


def _worker_supervisor():
    """Spawn/oversee one worker process per registered dongle."""
    load_dongles()
    threading.Thread(target=_broadcast_sched, daemon=True,
                     name='worker-sched').start()
    while True:
        for did, entry in list(state.sdrs.items()):
            with _workers_lock:
                w = _workers.get(did)
                alive = w is not None and w["proc"].poll() is None
            if alive:
                continue
            if w is not None:
                with _workers_lock:
                    _workers.pop(did, None)
            if entry.get('closed') or entry.get('paused'):
                continue
            try:
                _spawn_worker(did)
            except Exception as e:
                state.log_console(f"worker spawn failed for {did}: {e}", "warn")
        for did in [d for d in list(_workers) if d not in state.sdrs]:
            _kill_worker(did)
        time.sleep(2)


def sdr_thread():
    """Keep one capture thread per registered dongle.

    Dongles come and go at runtime (dashboard add/remove): the supervisor
    loop starts a capture thread for every new state.sdrs entry and lets
    threads of removed dongles exit (their entry carries a 'closed' flag).
    A capture thread whose rtl_tcp server goes away simply retries until
    it comes back — the reconnect cadence is the thread's own backoff.

    With DONGLE_WORKER_PROCESSES the same job is done by one subprocess
    per dongle (see _worker_supervisor) — full OS-level isolation."""
    from ..decoding import adsb_readsb
    threading.Thread(target=adsb_readsb.readsb_supervisor, daemon=True,
                     name='readsb-sched').start()
    if DONGLE_WORKER_PROCESSES:
        _worker_supervisor()
        return
    load_dongles()
    threads = {}
    while True:
        for did, entry in list(state.sdrs.items()):
            t = threads.get(did)
            if t is not None and not t.is_alive():
                t = None
            if t is None and not entry.get('paused'):
                # a paused dongle (dashboard pause button) gets its
                # thread back on play, not before
                if entry.get('ais'):
                    from ..decoding.ais import ais_capture_thread
                    t = threading.Thread(target=ais_capture_thread, args=(did,),
                                         daemon=True, name=f'ais-{did}')
                elif entry.get('orbcomm'):
                    from ..decoding.orbcomm import orbcomm_capture_thread
                    t = threading.Thread(target=orbcomm_capture_thread, args=(did,),
                                         daemon=True, name=f'orbcomm-{did}')
                elif entry.get('aprs'):
                    from ..decoding.aprs import aprs_capture_thread
                    t = threading.Thread(target=aprs_capture_thread, args=(did,),
                                         daemon=True, name=f'aprs-{did}')
                elif entry.get('pocsag'):
                    from ..decoding.pocsag import pocsag_capture_thread
                    t = threading.Thread(target=pocsag_capture_thread, args=(did,),
                                         daemon=True, name=f'pocsag-{did}')
                elif entry.get('adsb'):
                    from ..decoding import adsb_readsb
                    if adsb_readsb.is_readsb_dongle(did):
                        # readsb owns this dongle's rtl_tcp feed — do not
                        # connect ourselves; the master's readsb consumer
                        # (adsb_readsb.readsb_supervisor) decodes its output
                        t = None
                    else:
                        from ..decoding.adsb import adsb_capture_thread
                        t = threading.Thread(target=adsb_capture_thread, args=(did,),
                                             daemon=True, name=f'adsb-{did}')
                elif entry.get('dab'):
                    from ..decoding.dab import dab_capture_thread
                    t = threading.Thread(target=dab_capture_thread, args=(did,),
                                         daemon=True, name=f'dab-{did}')
                elif entry.get('ism'):
                    from ..decoding.ism import ism_capture_thread
                    t = threading.Thread(target=ism_capture_thread, args=(did,),
                                         daemon=True, name=f'ism-{did}')
                elif entry.get('acars'):
                    from ..decoding.acars import acars_capture_thread
                    t = threading.Thread(target=acars_capture_thread, args=(did,),
                                         daemon=True, name=f'acars-{did}')
                else:
                    t = threading.Thread(target=sdr_capture_thread, args=(did,),
                                         daemon=True, name=f'sdr-{did}')
                if t is not None:
                    t.start()
                    threads[did] = t
        # Threads of removed dongles leave the map on their own death
        for did in [d for d, t in threads.items() if not t.is_alive()]:
            threads.pop(did, None)
        time.sleep(2)

# ---------- dedicated waterfall FFT thread ----------
# The waterfall/signal FFT rows used to be computed INLINE in the
# satellite capture thread — the same loop that demodulates and writes
# the pass WAV/IQ recordings. A slow recording write or a demod burst
# stalled the waterfall feed, and an FFT hiccup delayed the recording.
# The capture thread now only hands the shifted complex batch to a
# bounded drop-newest queue, and this thread owns all FFT/signal state
# updates. The decode-role threads (adsb/ais/aprs/pocsag/ism/orbcomm)
# keep their inline push_wf_row: they never record, and Orbcomm rides
# its channel scan on the same FFT result.

WFQ_CAP = 2   # batches in flight (~27 ms of RF each) before drops start

# Forwarding hook, set only inside per-dongle worker processes: called
# with (did, seq, row_bytes) after each wf_db append so the worker can ship
# the row to the master process. None in the master / thread mode.
_wf_row_hook = None

def _wf_enqueue(entry, c):
    """Hand one shifted complex batch to the dongle's waterfall thread.
    Drops the batch when the queue is full: the waterfall may skip rows
    under load but never lags behind live."""
    with entry['wfq_lock']:
        if len(entry['wfq']) < WFQ_CAP:
            entry['wfq'].append(c)

def _wf_thread(did):
    """Per-dongle waterfall/signal FFT loop (fed by _wf_enqueue).
    Maintains exactly the state the inline capture-thread block used to
    update: waterfall/wf_db rows, wf_db_seq, signal, last_mag, and the
    primary dongle's signal history + pass peak attribution."""
    import numpy as np
    entry = state.sdrs.get(did)
    if entry is None:
        return
    primary = entry.get('primary')
    fft_phase = 0
    last_history_append = 0.0
    fft_error_log_at = 0.0
    while not entry.get('closed'):
        batch = None
        with entry['wfq_lock']:
            if entry['wfq']:
                batch = entry['wfq'].popleft()
        if batch is None:
            time.sleep(0.004)
            continue
        now_ts = time.time()
        sat_mode = entry.get('sat_mode') or 'meteor'
        try:
            fft_indices, fft_phase = fft_offsets(
                len(batch) // FFT_SIZE, FFT_EVERY, fft_phase)
            for k in fft_indices:
                window = _get_fft_window()
                windowed = batch[k * FFT_SIZE:(k + 1) * FFT_SIZE] * window
                fft_result = np.fft.fftshift(np.fft.fft(windowed))
                magnitude = np.abs(fft_result)
                center = len(magnitude) // 2
                # signal metric: ~+/-18.75 kHz around the tracked
                # carrier (constant Hz width, so signal peaks stay
                # comparable across SDR_RATE changes)
                half = max(1, round(18750 / (SDR_RATE / FFT_SIZE)))
                band = float(magnitude[center-half:center+half].mean())
                with entry['lock']:
                    entry['signal'] = band
                    # Raw (pre-normalization) row for the scanner
                    # (scan.py): peak/floor detection and the
                    # recorded-bandwidth fit need true magnitudes;
                    # the waterfall row below is display-scaled
                    entry['last_mag'] = magnitude.astype(np.float32)
                    entry['last_mag_ts'] = now_ts
                if primary:
                    with state.signal_lock:
                        state.signal_strength = band
                        if entry['is_recording']:
                            # peak attribution follows the dongle's
                            # tracking mode — each mode's pass log
                            # gets its own track's peak
                            state.mode_pass_peak[sat_mode] = max(
                                state.mode_pass_peak[sat_mode], band)
                        if now_ts - last_history_append >= 1.0:
                            last_history_append = now_ts
                            state.signal_history.append(band)
                # Linear magnitude row for the WebSocket feed (uint16,
                # |X|*2): the browser converts to dBFS + color, so the
                # per-bin log10 stays off the server. Full scale: a
                # +/-127.5 sine, Hann-windowed, peaks at
                # sum(window)/2 = 0.25 * FFT_SIZE of |X| (saturates u2).
                lin_row = np.minimum(magnitude * 2.0, 65535.0) \
                    .astype('<u2').tobytes()
                with entry['lock']:
                    entry['wf_db'].append(lin_row)
                    entry['wf_db_seq'] += 1
                    if _wf_row_hook is not None:
                        try:
                            _wf_row_hook(entry['wf_db_seq'], lin_row)
                        except Exception:
                            pass
                    mm = entry.get('manual_meta')
                    if mm is not None:
                        mm['wf'].append(lin_row)
        except Exception as e:
            error_ts = time.monotonic()
            if error_ts - fft_error_log_at >= 10:
                fft_error_log_at = error_ts
                state.log_console(
                    f"Waterfall FFT failed (dongle {did}): {e}",
                    "warn")

def _ensure_wf_thread(did):
    """Start the dongle's waterfall FFT thread if it is not running
    (idempotent: called from every sdr_capture_thread start/reconnect;
    the thread exits with the entry's 'closed' flag on removal)."""
    entry = state.sdrs[did]
    t = entry.get('wf_thread')
    if t is not None and t.is_alive():
        return
    t = threading.Thread(target=_wf_thread, args=(did,),
                         daemon=True, name=f'wf-{did}')
    t.start()
    entry['wf_thread'] = t

def sdr_capture_thread(did):
    """Capture loop for one dongle (a remote rtl_tcp server): IQ stream →
    FM demod + live audio; WAV recording during passes (every dongle
    records its own file). The waterfall/signal FFT rows are computed on
    the dongle's own _wf_thread (see _wf_enqueue). Reconnects with backoff
    while the server is unreachable; exits when the dongle is removed."""
    import numpy as np
    entry = state.sdrs[did]
    primary = entry['primary']
    _ensure_wf_thread(did)
    os.makedirs(LOGDIR, exist_ok=True)
    os.makedirs(RECORD_LOCAL_DIR, exist_ok=True)
    # This dongle's own DSP chain state — demod filters, rotator and NCO
    # phases must not be shared across the concurrently demodulating threads
    dst = new_state()
    restart_backoff = 5.0
    # Recording failures (disk full, permissions) must not take the receiver
    # down: the WAV open is retried at most every WAV_RETRY_SECS
    wav_retry_at = 0.0

    def set_primary_recording(path):
        if primary:
            with state.status_lock:
                state.current_wav = None
                state.current_wav_path = path
                state.is_recording = path is not None

    def close_wav():
        """Finish this dongle's current WAV (pass end, band or pass switch)."""
        wav, path = entry['wav'], entry['wav_path']
        iq = entry['iq']
        entry['wav'] = None
        entry['wav_path'] = None
        entry['iq'] = None
        entry['is_recording'] = False
        set_primary_recording(None)
        if iq is not None:
            try:
                iq.close()
            except Exception:
                pass
        if wav is None:
            return
        try:
            wav.close()
            state.log_console(f"🎬 Recording stopped (dongle {did}): {path}")
        except Exception as e:
            state.log_console(f"WAV close error (dongle {did}): {e}", "error")

    def open_wav(sat_name):
        """Start a WAV for sat_name; returns False (and arms the retry
        timer) if the file cannot be opened."""
        nonlocal wav_retry_at
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        suffix = "" if primary else f"_{did.replace(':', '-')}"
        path = os.path.join(RECORD_LOCAL_DIR, f"{sat_short_name(sat_name)}_{timestamp}{suffix}.wav")
        # Never overwrite: a WAV split and reopened within the same second
        # (fast A -> B -> A pass switch) gets the same timestamp
        n = 1
        while os.path.exists(path):
            n += 1
            path = os.path.join(RECORD_LOCAL_DIR, f"{sat_short_name(sat_name)}_{timestamp}-{n}{suffix}.wav")
        try:
            wav = wave.open(path, 'wb')
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(AUDIO_RATE)
        except Exception as e:
            wav_retry_at = time.time() + WAV_RETRY_SECS
            state.log_console(f"Cannot open recording {path} (dongle {did}): {e} — retrying in {WAV_RETRY_SECS:.0f}s", "error")
            return False
        entry['wav'] = wav
        entry['wav_path'] = path
        entry['is_recording'] = True
        # Digital modes (LRPT) on this frequency also capture the raw
        # IQ baseband next to the audio — the demod audio cannot carry them
        entry['iq'] = None
        if tuned_freq in IQ_RECORD_FREQS:
            iq_path = path[:-len('.wav')] + '.iq.u8'
            try:
                entry['iq'] = open(iq_path, 'wb', buffering=1 << 20)
                state.log_console(f"📡 IQ recording started (dongle {did}): {iq_path}")
            except Exception as e:
                state.log_console(f"IQ recording could not start (dongle {did}): {e}", "warn")
        set_primary_recording(path)
        state.log_console(f"🎬 Recording started (dongle {did}): {path}")
        return True

    def open_manual_rec(freq_hz):
        """Start the dashboard Record button's raw-IQ capture: the
        UNTOUCHED uint8 IQ stream (pre offset-shift, pre Doppler -
        the true RF baseband as the dongle sampled it) is written to
        RECORD_LOCAL_DIR/manual/, wrapped into an analysis zip (raw IQ +
        description.json + waterfall.png) when it finishes."""
        manual_dir = os.path.join(RECORD_LOCAL_DIR, "manual")
        os.makedirs(manual_dir, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        base = os.path.join(manual_dir, "Manual_%.4fMHz_%s"
                            % (freq_hz / 1e6, timestamp))
        n = 1
        while os.path.exists(base + ".iq.u8"):
            n += 1
            base = os.path.join(manual_dir, "Manual_%.4fMHz_%s-%d"
                                % (freq_hz / 1e6, timestamp, n))
        try:
            f = open(base + ".iq.u8", "wb", buffering=1 << 20)
        except Exception as e:
            state.log_console(f"Manual raw recording could not start (dongle {did}): {e}", "warn")
            return False
        mode = state.manual_dongle_mode.get(did)
        if mode is None:
            mode = 'am' if AIRBAND[0] <= freq_hz <= AIRBAND[1] else 'fm'
        entry['manual_iq'] = f
        entry['manual_zip'] = None
        entry['manual_meta'] = {
            "base": base,
            "start_ts": time.time(),
            "start_utc": datetime.now(timezone.utc).isoformat(),
            "freq_hz": freq_hz,
            "correction": entry.get('correction', 0),
            "mode": mode,
            "bw_hz": state.manual_dongle_bw.get(did),
            "gain_db": gain_db,
            "bytes": 0,
            "wf": deque(maxlen=600),
        }
        entry['manual_rec_start'] = entry['manual_meta']['start_ts']
        state.log_console(f"⏺ Manual raw recording started (dongle {did}): "
                          f"{os.path.basename(base)} "
                          f"({MANUAL_REC_MAX_SECS:.0f} s cap, zip on stop)")
        return True

    def finalize_manual_rec():
        """Close the manual raw-IQ capture, write description.json and
        the waterfall PNG, then build the analysis zip in a background
        thread (the STORED payload can be hundreds of MB - the capture
        loop must not wait for it). entry['manual_zip'] points at the
        finished zip; the dashboard auto-downloads it when it appears."""
        f = entry.pop('manual_iq', None)
        meta = entry.pop('manual_meta', None)
        entry.pop('manual_rec_start', None)
        if f is None or meta is None:
            return
        try:
            f.close()
        except Exception:
            pass
        base = meta['base']
        iq_path = base + '.iq.u8'
        rows = (np.frombuffer(b"".join(meta['wf']), dtype='<u2')
                .reshape(-1, FFT_SIZE)
                if len(meta['wf']) else
                np.zeros((0, FFT_SIZE), dtype='<u2'))
        png_path = None
        if len(rows) >= 8:
            try:
                from PIL import Image
                hi = float(rows.max())
                lo = hi / 1000.0                  # 60 dB window, linear domain
                img = np.clip((rows - lo) * (255.0 / max(1.0, hi - lo)),
                              0, 255).astype(np.uint8)
                Image.fromarray(img[::-1], mode='L').save(base + '.png')
                png_path = base + '.png'
            except Exception as e:
                state.log_console(f"Waterfall PNG skipped (dongle {did}): {e}", "warn")
        desc = {
            "recording": os.path.basename(base),
            "description": "Raw RTL-SDR baseband captured by the "
                           "prawnceiver station for offline / AI "
                           "signal analysis",
            "start_utc": meta['start_utc'],
            "stop_utc": datetime.now(timezone.utc).isoformat(),
            "duration_s": round(time.time() - meta['start_ts'], 2),
            "how_to_read": (
                "raw_iq.u8 is the untouched dongle stream: interleaved "
                "unsigned 8-bit I/Q pairs, DC level 127.5, "
                f"{SDR_RATE} complex samples/s. The stream is centered "
                "on tuner_freq_hz (the displayed center_freq_hz plus "
                "the offset tuning and the calibration correction): "
                "the dongle's LO/DC spike sits at 0 Hz, the displayed "
                "center at -offset_tuning_hz. analysis.json lists "
                "absolute RF frequencies on that convention."),
            "preflight": ("analysis.json - the server-side pre-flight "
                          "analysis (averaged spectrum, detected emitters "
                          "with modulation and decoded codes): read this "
                          "first, the raw IQ only for deep dives"),
            "format": {
                "file": "raw_iq.u8",
                "encoding": "interleaved unsigned 8-bit I/Q",
                "dc_level": 127.5,
                "sample_rate_hz": SDR_RATE,
                "bytes": meta['bytes'],
                "complex_samples": meta['bytes'] // 2,
            },
            "radio": {
                "center_freq_hz": meta['freq_hz'],
                "center_freq_mhz": round(meta['freq_hz'] / 1e6, 6),
                "tuner_freq_hz": int(meta['freq_hz'] + SDR_OFFSET_HZ
                                     + meta['correction']),
                "offset_tuning_hz": SDR_OFFSET_HZ,
                "frequency_correction_hz": meta['correction'],
                "capture_span_hz": SDR_RATE,
                "selected_bandwidth_hz": meta['bw_hz'],
                "selected_bandwidth_note": ("demod low-pass chosen on "
                                            "the dashboard (null = mode "
                                            "default); the raw capture "
                                            "always spans capture_span_hz"),
                "demod_mode": meta['mode'],
                "gain_db": meta['gain_db'],
                "doppler_note": "the raw stream is pre-Doppler: "
                                "hardware correction is never applied, "
                                "software Doppler only touches the demod path",
            },
            "dongle": {
                "id": did,
                "label": entry['label'],
                "tuner": entry['tuner'],
                "usb_name": entry.get('usb_name'),
                "usb_serial": entry.get('usb_serial'),
                "primary": primary,
                "source": 'usb(rtl_sdr)' if entry.get('usb_idx') is not None else 'rtl_tcp',
                "host": entry['host'], "port": entry['port'],
            },
            "station": {
                "name": "prawnceiver",
                "lat": LAT, "lon": LON,
            },
            "signal": {
                "waterfall_png": "waterfall.png" if png_path else None,
                "waterfall_rows": len(rows),
                "waterfall_note": "the last dBFS FFT rows of the "
                                  "recording, 60 dB window, newest at top",
                "peak_dbfs": round(float(rows.max()) / 10.0, 1) if len(rows) else None,
                "mean_dbfs": round(float(rows.mean()) / 10.0, 1) if len(rows) else None,
            },
        }
        try:
            with open(base + '.json', 'w', encoding='utf-8') as jf:
                json.dump(desc, jf, indent=2)
        except Exception as e:
            state.log_console(f"description.json write failed (dongle {did}): {e}", "warn")

        def _build_zip(base=base, iq_path=iq_path, png_path=png_path,
                      tune_hz=meta['freq_hz'],
                      corr_hz=meta['correction']):
            # Server-side pre-flight analysis first: the spectrum,
            # the emitters and pre-decoded codes let an analyst (or
            # an AI) start from a small JSON instead of crunching
            # the raw file - same thread, before the zip, so the
            # capture loop never waits for either
            apath = base + '.analysis.json'
            try:
                from ..analysis.iqscan import analyze_recording
                # The raw stream is centered on the TUNER frequency,
                # not the displayed tune: pass center + offset +
                # correction so analysis.json lists absolute RF
                analysis = analyze_recording(
                    iq_path,
                    int(tune_hz + SDR_OFFSET_HZ + corr_hz), SDR_RATE)
                with open(apath, 'w', encoding='utf-8') as jf:
                    json.dump(analysis, jf, indent=1)
            except Exception as e:
                apath = None
                state.log_console(f"Pre-flight analysis skipped (dongle {did}): {e}", "warn")
            try:
                zpath = base + '.zip'
                # STORED, not deflated: like the station backup,
                # the IQ payload does not compress and the wait
                # would be pure CPU
                with zipfile.ZipFile(zpath, 'w', zipfile.ZIP_STORED) as z:
                    z.write(iq_path, arcname='raw_iq.u8')
                    z.write(base + '.json', arcname='description.json')
                    if apath:
                        z.write(apath, arcname='analysis.json')
                    if png_path:
                        z.write(png_path, arcname='waterfall.png')
                entry['manual_zip'] = '/manual/' + os.path.basename(zpath)
                state.log_console(f"📦 Manual raw recording ready (dongle {did}): "
                                  f"{os.path.basename(zpath)} "
                                  f"({os.path.getsize(zpath) / 1e6:.1f} MB)")
            except Exception as e:
                state.log_console(f"Manual recording zip failed (dongle {did}): {e}", "error")
        threading.Thread(target=_build_zip, daemon=True).start()

    while True:
        if entry.get('closed'):
            close_wav()
            finalize_manual_rec()
            return
        if entry.get('ais') or entry.get('orbcomm') or entry.get('aprs') or \
                entry.get('pocsag') or entry.get('adsb') or entry.get('ism') \
                or entry.get('acars') or entry.get('dab'):
            # AIS, Orbcomm or POCSAG was switched on from the dashboard after this
            # thread started: hand the dongle over to the supervisor's
            # dedicated capture thread for the new role
            close_wav()
            finalize_manual_rec()
            return
        if entry.get('paused'):
            # Paused from the dashboard (pause/play button): two dongles
            # recording at once overload the dongle host's shared USB bus
            # - stop streaming and free the bandwidth. The supervisor
            # restarts this thread when the dongle is played again.
            close_wav()
            finalize_manual_rec()
            return
        run_started = time.time()
        run_failed = False
        sock = None
        try:
            # This dongle's satellite tracking mode decides which
            # scheduler track (Meteor or ISS) it follows: connect tunes
            # to that mode's park/pass frequency (see the snapshot below)
            with state.status_lock:
                sat_mode = entry.get('sat_mode') or 'meteor'
                tuned_freq = state.manual_dongle_freq.get(did,
                                                          state.mode_freq[sat_mode])
            correction = tuning_correction(tuned_freq, did)
            # shown in the dongle cards' tuning infobox
            entry['correction'], entry['correction_src'] = correction_info(tuned_freq, did)
            freq_str = f"{tuned_freq + SDR_OFFSET_HZ + correction}"
            # Fixed tuner gain (per dongle, see calibration.SDR_DONGLE_GAIN):
            # manual gain mode + gain in tenths of dB over the control
            # protocol — the rtl_tcp CLI parses -g as an int, so fractional
            # gain steps like the R820T's 29.7 dB must go through the socket
            gain_db = dongle_gain_db(did)
            # Direct sampling only below the tuner's 24 MHz floor — that
            # is the only band where it is meaningful. Gating on the
            # tuned frequency (not just the persisted flag) keeps the
            # daemon from staying locked in Q-ADC direct mode when the
            # dongle switches to a dedicated role or a satellite pass
            # (all VHF/UHF): the reconnect then sends 0x09=0 and the
            # tuner takes over again (2026-11-11 bug report)
            # Blog V4/V4L receive HF natively via their upconverter and
            # yield NO results in direct sampling mode (rtl-sdr.com V4L
            # guide) — never send 0x09=2 to them
            v4l = 'Blog V4' in (entry.get('usb_name') or '')
            direct = (bool(entry.get('direct_sample'))
                      and tuned_freq < 24_000_000
                      and not v4l)
            if entry.get('usb_idx') is not None and not direct:
                # Local USB dongle: rtl_sdr streams raw u8 IQ on stdout.
                # It cannot be retuned while running — a band switch
                # breaks the read loop and respawns it at the new
                # frequency (Doppler stays software-rotated either way)
                proc = _spawn_rtl_sdr(entry, tuned_freq + SDR_OFFSET_HZ + correction, gain_db)
                entry['tuned_hz'] = tuned_freq
                if proc is None:
                    raise RuntimeError('rtl_sdr not available on this host')
                entry['proc'] = proc
                entry['connected'] = True
                entry['tuner'] = 'USB (rtl_sdr)'
                entry['last_data'] = time.time()
                state.log_console(f"Connected to USB dongle {did} (device {entry['usb_idx']}, rtl_sdr), tuned {freq_str}Hz (offset +{SDR_OFFSET_HZ + correction}Hz, DC spike displaced), gain={gain_db or 'auto'}dB")
                reader = _IQReader(_PipeRecv(proc.stdout), IQ_BLOCK)
            else:
                if entry.get('usb_idx') is not None:
                    # Direct sampling on a local USB dongle: the rtl_sdr
                    # CLI has no direct-sampling flag, so run a private
                    # rtl_tcp on 127.0.0.1 and drive it over the control
                    # protocol (command 0x09) like the remote dongles
                    spawned = _spawn_local_rtl_tcp(entry)
                    if spawned is None:
                        raise RuntimeError('rtl_tcp not available for direct sampling on this host')
                    proc, lport = spawned
                    entry['proc'] = proc
                    host, port = '127.0.0.1', lport
                else:
                    host, port = entry['host'], entry['port']
                sock, tuner_type, gain_count = _rtl_tcp_connect(
                    host, port, gain_db, direct=direct,
                    # re-assert only when ON: off is the daemon default, and
                    # sending 0x0e=0 on every connect would needlessly add a
                    # command to the reconnect path
                    bias_tee=True if entry.get('bias_tee') else None)
                # Explicit tune on connect: the rtl_tcp daemon serves
                # whatever frequency it last held — normally this
                # dongle's previous session (a plain reconnect), but
                # after a role switch (dashboard AIS button) the AIS
                # thread left it on the 162 MHz AIS band
                _rtl_tcp_set(sock, RTL_TCP_SET_FREQ, tuned_freq + SDR_OFFSET_HZ + correction)
                entry['tuned_hz'] = tuned_freq
                entry['sock'] = sock
                entry['connected'] = True
                # Remote dongles carry no USB identity of their own — ask
                # the prawntenna manager which model serves this port (once)
                if not entry.get('usb_name') and entry.get('usb_idx') is None:
                    ident = _manager_dongle_name(entry['host'], entry['port'])
                    if ident:
                        entry['usb_name'], entry['usb_serial'] = ident
                # Same for the antenna hardware — polled at connect too, in
                # case the manager only came up after registration
                if entry.get('usb_idx') is None \
                        and not entry.get('antenna_form') \
                        and entry.get('antenna_tuned_mhz') is None:
                    form, tuned = _manager_dongle_antenna(entry['host'],
                                                          entry['port'])
                    if form is not None:
                        entry['antenna_form'] = form
                    if tuned is not None:
                        entry['antenna_tuned_mhz'] = tuned
                # Tuner label: the rtl_tcp handshake reports the R820T id
                # even for the Blog V4L (its R828S masquerades as R820T on
                # I2C), so the V4/V4L models are recognized by USB product
                # string instead
                model = entry.get('usb_name') or ''
                if 'V4L' in model:
                    chip = 'R828S (Blog V4L)'
                elif 'Blog V4' in model:
                    chip = 'R828D (Blog V4)'
                else:
                    chip = TUNER_NAMES.get(tuner_type, f'rtl_tcp type {tuner_type}')
                entry['tuner'] = chip + (' + DIRECT Q-ADC' if direct else '')
                entry['last_data'] = time.time()
                src = f"USB dongle {did} via local rtl_tcp :{lport}" if entry.get('usb_idx') is not None else f"rtl_tcp {did}"
                if primary:
                    state.log_console(f"Connected to {src} (primary, tuner {entry['tuner']}, {gain_count} gain steps), tuned {freq_str}Hz (offset +{SDR_OFFSET_HZ + correction}Hz, DC spike displaced), gain={gain_db or 'auto'}dB")
                else:
                    state.log_console(f"Connected to {src} (dongle, tuner {entry['tuner']}), tuned {freq_str}Hz")
                reader = _IQReader(sock, IQ_BLOCK)
            record_name = None

            while True:
                # A remove/role-switch/pause can land while this thread was
                # in its reconnect backoff (the socket close missed it)
                # — without this check the thread would reconnect as
                # a ghost and hold the dongle forever
                if entry.get('closed') or entry.get('paused') or entry.get('ais') or entry.get('orbcomm') or entry.get('aprs') or \
                entry.get('pocsag') or entry.get('adsb') or entry.get('ism') or entry.get('acars') or entry.get('dab'):
                    break
                raw = reader.read_batch(CAPTURE_BATCH)
                if raw is None:
                    state.log_console(f"IQ stream ended (dongle {did}), reconnecting...", "warn")
                    run_failed = True
                    break
                if entry['iq'] is not None:
                    try:
                        entry['iq'].write(raw)
                    except Exception as e:
                        state.log_console(f"IQ write error (dongle {did}): {e} — stopping the IQ capture", "error")
                        try: entry['iq'].close()
                        except Exception: pass
                        entry['iq'] = None
                miq = entry.get('manual_iq')
                if miq is not None:
                    try:
                        miq.write(raw)
                        entry['manual_meta']['bytes'] += len(raw)
                    except Exception as e:
                        state.log_console(f"Manual IQ write error (dongle {did}): {e} — finalizing", "error")
                        finalize_manual_rec()
                now_ts = time.time()
                entry['last_data'] = now_ts

                # One consistent snapshot of the scheduler's state per block.
                # Reading the frequency, satellite name and pass flag in
                # separate lock sections let a pass switch land between
                # them — the WAV then got the NEW satellite's name while the
                # dongle stayed on the OLD frequency, and the retune test
                # below never fired again for that pass.
                # Per tracking mode (meteor / iss): this dongle follows its
                # own mode's track — frequency, pass name, Doppler — so two
                # dongles in different modes can record two overlapping
                # passes at once. The mode itself is read outside the lock:
                # set_dongle_sat_mode only flips it between captures and a
                # mid-block flip just means the next block sees it.
                sat_mode = entry.get('sat_mode') or 'meteor'
                with state.status_lock:
                    override = did in state.manual_dongle_freq
                    freq_now = state.manual_dongle_freq.get(did, state.mode_freq[sat_mode])
                    sat_now = state.mode_sat_name[sat_mode]
                    pass_active = state.mode_pass[sat_mode] is not None
                    rec_paused = state.recordings_paused
                    dop_hz = state.mode_doppler_hz[sat_mode]
                    dop_freq = state.mode_doppler_freq_hz[sat_mode]
                    bw_hz = state.manual_dongle_bw.get(did)
                    manual_rec = did in state.manual_recording

                # Cancel the DC spike (LO leakage at 0 Hz) in software before
                # anything else — gr-correctiq-style, so it never reaches the
                # waterfall or the demod (the offset below only displaces it).
                # Shared by waterfall FFT and demod.
                c = iq_to_complex(raw)
                c = dc_remove(c, dst)   # no-op when config DC_REMOVE is False
                # Offset-shift the baseband once: satellite to 0 Hz, residual
                # DC displaced to +SDR_OFFSET_HZ. Shared by waterfall FFT and demod.
                c = frequency_shift(c, SDR_OFFSET_HZ, SDR_RATE, dst)

                # Live Doppler correction (scheduler-computed during passes):
                # rotate the satellite's Doppler-drifted carrier into the demod
                # center in software. Applied only while THIS dongle's current
                # tune (tuned_freq — not the frequency it started on) is near
                # the tracked satellite's frequency; otherwise the NCO runs at
                # 0 Hz, which keeps its phase instead of dropping it.
                if abs(tuned_freq - dop_freq) >= DOPPLER_APPLY_RANGE_HZ:
                    dop_hz = 0
                c = doppler_shift(c, dop_hz, SDR_RATE, dst)

                # Hand the shifted batch to the dongle's waterfall FFT
                # thread (rows, signal, history) — the capture loop stays
                # free for demodulation and the recording writes.
                _wf_enqueue(entry, c)

                # Retune when this dongle's target frequency changes (idle
                # park -> pass band, e.g. 137 MHz -> 437 MHz ISS; a manual
                # override set or cleared): one rtl_tcp command on the open
                # stream — the tuner re-locks in milliseconds and the IQ
                # keeps flowing, so there is no restart gap and the live
                # audio does not cut out. A running WAV is closed first so
                # one file never spans two bands. A pass switch between two
                # satellites SHARING a frequency (Meteor-M 2-3 / 2-4 at
                # 137.9125) needs no
                # retune, but the WAV is closed and reopened all the same so
                # one file never spans two passes.
                # Name for a (re)opened WAV: the tracked satellite during a
                # pass this dongle actually follows; otherwise — a manual
                # recording (dashboard Record button) or a dongle parked on
                # the operator's override frequency — the tune itself, so a
                # file is never named for a satellite this dongle is not
                # receiving (and never collides with pass attribution).
                if pass_active and not override:
                    rec_name = sat_now
                elif entry['is_recording']:
                    rec_name = f"Manual {freq_now / 1e6:.4f} MHz"
                else:
                    rec_name = None
                switch_band = freq_now != tuned_freq
                switch_sat = entry['is_recording'] and rec_name != record_name
                if switch_band or switch_sat:
                    if entry['is_recording']:
                        close_wav()
                    if switch_band:
                        if entry.get('manual_iq') is not None:
                            # a raw file must never span two tunes
                            with state.status_lock:
                                state.manual_recording.pop(did, None)
                            finalize_manual_rec()
                            # same rule for the demodulated-audio WAV
                            state.audio_rec_stop(did)
                            state.transcribe_set(did, False)
                        if entry.get('usb_idx') is not None and not direct:
                            # rtl_sdr cannot retune live: break to the
                            # reconnect loop, which respawns it on the
                            # new frequency (the running WAV is closed
                            # above, exactly like the rtl_tcp path).
                            # In direct-sampling mode the source is a
                            # local rtl_tcp, which retunes live below.
                            if primary:
                                state.log_console(f"Retuning (restart): {tuned_freq} Hz -> {freq_now} Hz ({sat_now})")
                            break
                        new_corr = tuning_correction(freq_now, did)
                        _rtl_tcp_set(sock, RTL_TCP_SET_FREQ, freq_now + SDR_OFFSET_HZ + new_corr)
                        entry['tuned_hz'] = freq_now
                        entry['correction'], entry['correction_src'] = correction_info(freq_now, did)
                        if primary:
                            state.log_console(f"Retuning (live): {tuned_freq} Hz -> {freq_now} Hz ({sat_now})")
                        tuned_freq = freq_now
                    elif primary:
                        state.log_console(f"Recording switch on the same frequency: {record_name} -> {rec_name}")
                    record_name = None

                # Record to WAV during passes — every dongle records its own
                # file (suffixed with its id); the primary additionally
                # mirrors its state into the legacy globals used by the
                # status/handler/scheduler. A dongle with a manual frequency
                # override is parked on the operator's frequency — an
                # automatic pass recording would fill a satellite-named WAV
                # with the wrong band. The dashboard's global pause
                # (rec_paused) skips the automatic WAV entirely: mid-pass it
                # closes a running file within one block, and no new one
                # opens until it is cleared.
                should_record = pass_active and not override and not rec_paused
                if should_record and not entry['is_recording']:
                    if now_ts >= wav_retry_at and open_wav(rec_name):
                        record_name = rec_name
                elif not should_record and entry['is_recording']:
                    close_wav()

                # Manual raw-IQ recording (dashboard Record button): the
                # UNTOUCHED uint8 IQ stream of the current tune, with its
                # own open/close independent of the pass WAV machinery —
                # no audio WAV, the analysis zip replaces it. Works while
                # paused and on an overridden frequency (the operator
                # asked by hand); a retune finalizes it (see switch_band
                # above), and the MANUAL_REC_MAX_SECS cap stops a
                # forgotten recording from filling the disk.
                if manual_rec and entry.get('manual_iq') is None:
                    open_manual_rec(freq_now)
                elif not manual_rec and entry.get('manual_iq') is not None:
                    finalize_manual_rec()
                elif entry.get('manual_meta') is not None \
                        and now_ts - entry['manual_meta']['start_ts'] >= MANUAL_REC_MAX_SECS:
                    with state.status_lock:
                        state.manual_recording.pop(did, None)
                    state.log_console(f"⏺ Manual raw recording reached the "
                                      f"{MANUAL_REC_MAX_SECS:.0f} s cap (dongle {did}) — finalizing")
                    finalize_manual_rec()

                # Demodulate the batch (every dongle: each feeds its own
                # live audio ring and its own WAV) — mode dispatch shared
                # with the dedicated decode roles, see live_audio_demod.
                audio = live_audio_demod(entry, did, c, freq_now, dst)
                if audio:
                    state.push_live_audio(entry, audio)
                    if entry['wav'] is not None:
                        try:
                            entry['wav'].writeframes(audio)
                        except Exception as e:
                            # Disk full etc.: stop this file instead of
                            # logging 469 errors/s; the open is retried
                            # after WAV_RETRY_SECS while the pass lasts
                            state.log_console(f"WAV write error (dongle {did}): {e} — closing {entry['wav_path']}", "error")
                            close_wav()
                            wav_retry_at = now_ts + WAV_RETRY_SECS

        except Exception as e:
            run_failed = True
            if not entry.get('closed') and not entry.get('ais') \
                    and not entry.get('orbcomm') and not entry.get('paused') \
                    and not entry.get('pocsag') and not entry.get('adsb') \
                    and not entry.get('ism') and not entry.get('acars') \
                    and not entry.get('dab'):   # a removed/role-switched/paused dongle's socket is
                state.log_console(f"SDR thread error (dongle {did}): {e}", "error")  # closed under the thread — not an error
        entry['connected'] = False
        entry['sock'] = None
        if sock is not None:
            try: sock.close()
            except Exception: pass
        _kill_rtl_sdr(entry.pop('proc', None))
        close_wav()
        finalize_manual_rec()
        state.audio_rec_stop(did)
        state.transcribe_set(did, False)
        if entry.get('closed') or entry.get('ais') or entry.get('orbcomm') \
                or entry.get('aprs') or entry.get('pocsag') or entry.get('adsb') \
                or entry.get('ism') or entry.get('acars') or entry.get('dab') \
                or entry.get('paused'):
            # a removed/role-switched/paused dongle never reconnects;
            # a dongle removed mid-backoff also needs its WAV closed here
            close_wav()
            return
        # A failed run on a remote dongle: ask the prawntenna manager to
        # republish it if its rtl_tcp is gone (see _manager_republish) —
        # the manager kills a wedged rtl_tcp but never restarts it, so
        # without this the retry loop below hammers a dead port forever.
        if run_failed and entry.get('usb_idx') is None:
            _manager_republish(entry['host'], entry['port'])
        # Backoff when the rtl_tcp server stays unreachable (daemon down,
        # host off, network drop): 5 s doubling up to 15 s, reset after a
        # stable run. A republished rtl_tcp is up within seconds, so
        # retrying more slowly than that only adds dead air.
        if time.time() - run_started >= 30:
            restart_backoff = 5.0
        else:
            restart_backoff = min(restart_backoff * 2, 15.0)
        time.sleep(restart_backoff)
