"""Shared mutable state, locks, and ring buffers.

Other modules access this state as `state.foo` (attribute access on this
module object), which avoids `global` declarations entirely.
"""
import os
import threading
import time
from collections import deque
from datetime import datetime

from .config import (AUDIO_REC_MAX_SECS, ISS_SSTV_HZ, METEOR_LRPT_HZ,
                     WATERFALL_ROWS)

# State
waterfall_buffer = deque(maxlen=WATERFALL_ROWS)
waterfall_lock = threading.Lock()
# Per-dongle state, keyed by dongle id "host:port" (a remote rtl_tcp
# server; see radio.py). Filled by radio.add_dongle. The primary dongle's
# entry aliases the legacy globals above; the others get their own buffers.
# All dongles tune the same frequency.
sdrs = {}
# Id ("host:port") of the primary dongle (live audio, WAV recording),
# decided once at startup from calibration.PRIMARY_DONGLE.
primary_dongle = None
signal_strength = 0.0
pass_signal_peak = 0.0
signal_lock = threading.Lock()
signal_history = deque(maxlen=300)  # 5 min at 1 Hz

# Live audio (FM demodulated): every dongle entry owns a ring
# {'data': [...], 'base': int, 'total': int, 'cond': Condition} created by
# radio.add_dongle, fed by its capture thread and served by
# /live.wav?d=<dongle id>.
LIVE_AUDIO_CHUNKS = 2048  # ~4s of live audio retained

# Forwarding hooks, set only inside per-dongle worker processes
# (noaa_receiver.sdr.worker): they ship log lines / live audio to the
# master process instead of (only) the local buffers. None in the master.
log_hook = None
audio_hook = None
# True only inside a per-dongle worker process (set by sdr/worker.py).
# The worker forwards live audio to the master via audio_hook and must
# NOT write the manual audio recording itself — the WAV file is opened
# and written in the MASTER process (audio_rec_files below), which sees
# every PCM block through its own push_live_audio call (frame-6 handler).
is_worker = False

def push_live_audio(entry, pcm):
    """Append a demodulated PCM block to a dongle entry's live audio ring.
    In the master process this also feeds the dongle's manual AUDIO
    recording (dashboard "Record Audio" button) — the single choke point
    every capture thread (satellite + all dedicated decode roles) funnels
    through, in whichever process owns the capture loop. Workers skip the
    write (is_worker): they forward the PCM to the master via audio_hook,
    and the master's own push_live_audio call records it there."""
    if not is_worker:
        try:
            audio_rec_feed(entry.get('id'), pcm)
        except Exception:
            pass
        if transcribe_hook is not None:
            try:
                transcribe_hook(entry.get('id'), pcm)
            except Exception:
                pass
    ring = entry['la']
    with ring['cond']:
        ring['data'].append(pcm)
        ring['total'] += 1
        if len(ring['data']) > LIVE_AUDIO_CHUNKS:
            drop = len(ring['data']) - LIVE_AUDIO_CHUNKS
            del ring['data'][:drop]
            ring['base'] += drop
        ring['cond'].notify_all()
    if audio_hook is not None:
        try:
            audio_hook(pcm)
        except Exception:
            pass

def audio_rec_feed(did, pcm):
    """Write one demodulated PCM block to the dongle's manual audio
    recording WAV, if one is active. Master process only (see
    push_live_audio): the handle lives in audio_rec_files[did], opened by
    radio.set_manual_audio_recording when the button is pressed. Enforces
    the AUDIO_REC_MAX_SECS cap so a forgotten recording cannot fill the
    disk; a write error stops the recording instead of logging one error
    per block."""
    if not did or not pcm:
        return
    with status_lock:
        rec = audio_rec_files.get(did)
        active = did in manual_audio_recording
    if rec is None:
        return
    if not active:
        audio_rec_stop(did)
        return
    if time.time() - rec['start_ts'] >= AUDIO_REC_MAX_SECS:
        log_console(f"🎙 Audio recording reached the {AUDIO_REC_MAX_SECS:.0f} s cap "
                    f"(dongle {did}) — stopping", "warn")
        audio_rec_stop(did)
        return
    try:
        rec['wav'].writeframes(pcm)
    except Exception as e:
        log_console(f"Audio recording write error (dongle {did}): {e} — stopping", "error")
        audio_rec_stop(did)

def audio_rec_stop(did):
    """Stop the dongle's manual audio recording: close the WAV (finalizing
    its header), clear the flag, log the duration. Idempotent and safe in
    any process — inside a worker there is no file handle, so only the
    worker's local flag copy is cleared, silently (the master closes its
    own file when it learns about the stop via the retune/status paths).
    Logs only when a file was actually open."""
    with status_lock:
        rec = audio_rec_files.pop(did, None)
        was_active = manual_audio_recording.pop(did, None) is not None
    if rec is not None:
        try:
            rec['wav'].close()
            dur = time.time() - rec['start_ts']
            audio_rec_done[did] = os.path.basename(rec['path'])
            log_console(f"🎙 Audio recording stopped (dongle {did}): "
                        f"{rec['path']} ({dur:.0f}s)")
        except Exception as e:
            log_console(f"Audio WAV close error (dongle {did}): {e}", "error")

# Debug console ring buffer (served at /console)
console_buffer = deque(maxlen=100)
console_lock = threading.Lock()

def log_console(msg, level="info"):
    """Log a message to the /console debug page (and stdout)."""
    line = {
        "time": datetime.now().strftime("%H:%M:%S"),
        "level": level,
        "msg": str(msg),
    }
    with console_lock:
        console_buffer.append(line)
    if log_hook is not None:
        try:
            log_hook(line["msg"], level)
        except Exception:
            pass
    line_str = f"[{line['time']}] [{level}] {msg}"
    try:
        print(line_str)
    except UnicodeEncodeError:
        # Console can't render the message (e.g. emoji on a non-UTF-8 terminal)
        print(line_str.encode('ascii', 'backslashreplace').decode('ascii'))
# Manual tune (FM radio test): while set, the scheduler must not retune or
# record - the operator controls the frequency from the dashboard.
manual_frequency = None
# Per-dongle manual frequency override (dongle id -> Hz): a dongle with an
# entry tunes there instead of the shared current_frequency (e.g. to compare
# receive quality at a slightly different center). Cleared per dongle.
manual_dongle_freq = {}
# Per-dongle manual demod bandwidth override (dongle id -> Hz, the IQ low-pass
# cutoff ahead of the FM discriminator): defines what ends up in the WAV and
# the live audio. None/auto = mode default (full band on broadcast FM,
# 22 kHz on satellite modes). Cleared per dongle.
manual_dongle_bw = {}
# Per-dongle manual demod mode override (dongle id -> 'am'/'usb'/
# 'lsb'/'cw'/'fm'): what the capture thread demodulates into the
# live audio and WAV. No entry = auto: FM everywhere except the
# airband voice segment (118-137 MHz), which demodulates AM.
manual_dongle_mode = {}
# Manual recording (dashboard Record button on a dongle card, dongle id ->
# True): while set, that dongle's capture thread records its current tune
# to WAV outside passes too. Named after the tune ("Manual_<freq>_MHz"), so
# the file is never attributed to a satellite pass. Cleared per dongle.
manual_recording = {}
# Manual AUDIO recording (dashboard "Record Audio" button, dongle id ->
# start timestamp): while set, the demodulated audio (the same PCM that
# feeds the live audio ring) is written to a standalone WAV file. Unlike
# manual_recording (raw IQ), this captures only the decoded sound with
# the currently configured demodulator/bandwidth and works in EVERY role.
# The flag is pushed to the worker via the cfg frame (so live_audio_demod
# demodulates even with no listeners); the WAV handle itself lives in the
# MASTER process only — audio_rec_files[did] = {"wav": ..., "path": ...,
# "start_ts": ..., "tuned_hz": ...} — written via push_live_audio.
manual_audio_recording = {}
audio_rec_files = {}
# Last FINISHED audio recording per dongle (basename of the WAV) — set by
# audio_rec_stop, exposed via dongles.json so the dashboard auto-downloads
# the file as soon as a recording ends (same pattern as manual_zip).
audio_rec_done = {}
# ---- Live transcription (dashboard "Transcribe" toggle) ----
# Flag per dongle (did -> start ts), pushed to workers via the cfg frame
# so live_audio_demod force-demods with no listeners (dedicated roles).
# The audio tap and the backend sessions run in the MASTER only:
# transcribe_hook (did, pcm) is set by transcribe.py on import there,
# transcribe_control (did, on) starts/stops backend sessions. Both are
# None inside worker processes.
transcribing = {}
transcribe_tuned = {}     # did -> tuned_hz when the session started (retune stop)
transcribe_hook = None
transcribe_control = None
transcript_buffer = deque(maxlen=300)   # {time, did, text, final} lines
transcript_lock = threading.Lock()

def transcribe_set(did, on):
    """Set/clear a dongle's transcription flag and start/stop the backend
    session. Safe in any process: inside a worker transcribe_control is
    None, so only the local flag copy changes (it gates demod there); the
    master's session is stopped via its own retune/worker-gone paths."""
    with status_lock:
        if on:
            transcribing[did] = time.time()
        else:
            transcribing.pop(did, None)
            transcribe_tuned.pop(did, None)
    if transcribe_control is not None:
        try:
            transcribe_control(did, on)
        except Exception:
            pass

def transcript_push(did, text, final=False):
    """Append one transcript line to the ring the WS 'transcript' topic
    and the dashboard panel read."""
    if not text:
        return
    line = {"time": datetime.now().strftime("%H:%M:%S"), "did": did,
            "text": text, "final": bool(final)}
    with transcript_lock:
        transcript_buffer.append(line)


def transcript_delta(did, text):
    """Append a streaming text delta (transcription.text.delta) to the
    dongle's open caption line — the newest line of this did when it is
    still partial — or start a new partial line. The line is mutated in
    place so the next WS broadcast shows the growing caption."""
    if not text:
        return
    with transcript_lock:
        if transcript_buffer:
            last = transcript_buffer[-1]
            if last['did'] == did and not last['final']:
                last['text'] += text
                return
        transcript_buffer.append(
            {"time": datetime.now().strftime("%H:%M:%S"), "did": did,
             "text": text, "final": False})


def transcript_finalize(did):
    """Mark the dongle's open (partial) caption line final; no-op when
    there is none. Returns True when a line was finalized."""
    with transcript_lock:
        for line in reversed(transcript_buffer):
            if line['did'] == did:
                if line['final']:
                    return False
                line['final'] = True
                return True
    return False
# Two satellite tracking modes (2026-10-25: they replace the single
# auto-tracking mode). Every dongle carries a sat_mode ('meteor' or 'iss')
# and follows ONLY the passes of that satellite family: the scheduler runs
# one independent track per mode (own pass window, frequency, Doppler and
# signal peak below), so a Meteor dongle and an ISS dongle can receive
# two overlapping passes at once.
SAT_MODES = ('meteor', 'iss')
# Per-mode tracking state, keyed by SAT_MODES entry. mode_pass holds the
# running pass dict (None when idle); mode_freq is the mode's tune (park
# frequency while idle); mode_pass_peak is the recording signal peak the
# pass log gets at set.
mode_pass = {m: None for m in SAT_MODES}
mode_freq = {'meteor': METEOR_LRPT_HZ, 'iss': ISS_SSTV_HZ}
mode_sat_name = {m: 'idle' for m in SAT_MODES}
mode_pass_peak = {m: 0.0 for m in SAT_MODES}
# Live Doppler correction per mode (scheduler-computed, applied by the
# capture threads of the dongles tracking that mode).
mode_doppler_hz = {m: 0 for m in SAT_MODES}
mode_doppler_freq_hz = {m: 0 for m in SAT_MODES}

# Legacy single-track view, maintained by the scheduler as a SUMMARY of
# the per-mode tracks (the Meteor track when active, else the ISS track,
# else idle; a manual station tune always wins). status.json, /track.json
# and the manual-tune endpoints read these; the capture threads read the
# per-mode fields above instead.
doppler_hz = 0
doppler_freq_hz = 0
current_frequency = METEOR_LRPT_HZ  # idle park: the Meteor LRPT band
current_sat_name = "idle"
is_recording = False
is_pass_active = False
# Global recording pause (dashboard switch): while set, the capture threads
# do not open WAV/IQ files during passes — an already-running WAV is closed
# within one IQ block. Tracking, waterfall, Doppler and live audio keep
# running, so reception quality can be judged without collecting garbage.
recordings_paused = False
# Per-dongle frequency scan (dongle id -> state dict, see scan.py): set while a
# scan sweeps a dongle's override and after it parks on a find, so the
# dashboard can show live progress and the result.
scans = {}
current_wav = None
current_wav_path = None
# Legacy single-track signal peak: mirrored by the scheduler from the
# summary track's mode_pass_peak (per-mode peaks live above).
# Bases (recording filename without extension) with a decode running
# right now - synchronous decodes (SSTV) and background SatDump runs
# register here (see decoding/decode.py). The recording archiver
# (archive.py) never moves a family while its base is in this set.
decodes_active = set()
upcoming_passes = []
current_pass = None
last_tle_refresh = 0
# Manual TLE sync requested via /sync_tle: the scheduler's outer loop picks
# this up within its 10 s tick and refetches + re-predicts passes
tle_sync_requested = False
# TLE fetch progress, exposed via status.json for the dashboard progress bar
tle_progress = {"active": False, "done": 0, "total": 0, "current": None}
status_lock = threading.Lock()

# AIS ship traffic (Danube vessels; see noaa_receiver/decoding/ais.py): filled by
# the AIS capture thread when a dongle is dedicated via
# calibration.AIS_DONGLE. ais_ships maps MMSI -> ship dict (name,
# position, speed, course, ... last_seen); ais_nmea keeps the most recent
# raw !AIVDM sentences for the dashboard's raw feed.
ais_ships = {}
# Every ship EVER received (persistent across restarts, saved to
# AIS_SHIPS_FILE by ais.py; each entry carries the last
# AIS_RECENT_MSGS decoded messages in "recent"). Never pruned.
ais_ships_all = {}
ais_lock = threading.Lock()
ais_nmea = deque(maxlen=60)
ais_channels = {}    # 'A'/'B' -> per-channel stats (frames, bad, floor)
ais_enabled = False
ais_dongle = None

# Orbcomm satellite traffic (see noaa_receiver/decoding/orbcomm.py): a dongle
# switched to the Orbcomm mode tunes to config.ORBCOMM_CENTER_HZ and
# decodes every satellite it finds in the 137.0-138.0 MHz band.
# orbcomm_channels maps a per-dongle channel key -> stats dict (frequency,
# Doppler, packet counters, satellite ID and position from its Sync/
# Ephemeris packets); orbcomm_packets keeps the most recent decoded
# packets for the dashboard's live feed.
orbcomm_lock = threading.Lock()
orbcomm_enabled = False
orbcomm_dongle = None
orbcomm_channels = {}
orbcomm_packets = deque(maxlen=60)

# APRS ham packet traffic (see noaa_receiver/decoding/aprs.py): a dongle
# switched to the APRS role tunes to config.APRS_FREQ_HZ (144.800 MHz),
# or to config.ISS_APRS_FREQ_HZ (145.825 MHz, the ISS digipeater) when
# its aprs_iss flag is set, and decodes Bell 202 AFSK AX.25 UI frames.
# aprs_stations maps callsign -> newest info (this-run registry);
# aprs_stations_all is the persistent every-station-ever registry
# (aprs_stations table); aprs_packets keeps the most recent frames
# for the dashboard's live feed; aprs_freq_hz is the frequency the
# running demodulator is tuned to.
aprs_lock = threading.Lock()
aprs_enabled = False
aprs_dongle = None
aprs_freq_hz = 0
aprs_stations = {}
aprs_stations_all = {}
aprs_packets = deque(maxlen=60)
aprs_stats = {}       # frames / bad / floor of the running demodulator

# POCSAG paging (see noaa_receiver/decoding/pocsag.py): a dongle in
# the POCSAG role tunes to config.PAGING_CENTER_HZ and decodes every
# paging channel in the 2.4 MHz capture. pocsag_channels maps kHz ->
# live channel status, pocsag_pages keeps the most recent decoded
# pages (the newest 100 are restored from the pocsag_messages log at
# startup).
pocsag_lock = threading.Lock()
pocsag_enabled = False
pocsag_dongle = None
pocsag_channels = {}
pocsag_pages = deque(maxlen=100)

# ISM sensor telemetry (see noaa_receiver/decoding/ism.py): a dongle in
# the ISM role tunes to config.ISM_CENTER_HZ (433.92 MHz) and decodes
# the OOK telemetry of the cheap thermo-hygrometers in the band
# (Nexus/Rubicson family). ism_sensors maps (proto, id, channel) ->
# latest reading; ism_packets keeps the most recent decoded packets
# for the dashboard's live feed.
ism_lock = threading.Lock()
ism_enabled = False
ism_dongle = None
ism_sensors = {}
ism_packets = deque(maxlen=100)

# ACARS aircraft datalink (see noaa_receiver/decoding/acars.py): a dongle
# in the ACARS role tunes to config.ACARS_CENTER_HZ (136.900 MHz) and
# decodes the 2400 bps MSK messages. acars_aircraft maps registration ->
# latest message summary; acars_messages keeps the most recent decoded
# messages for the page's live feed.
acars_lock = threading.Lock()
acars_enabled = False
acars_dongle = None
acars_aircraft = {}
acars_messages = deque(maxlen=100)

# DAB+ broadcast radio (see noaa_receiver/decoding/dab.py): a dongle in
# the DAB+ role runs welle-cli (welle.io's CLI receiver) in web mode
# against the dongle's rtl_tcp stream; dab_channel is the tuned DAB
# block, persisted with the role in the dongles table.
dab_lock = threading.Lock()
dab_enabled = False
dab_dongle = None
dab_channel = '5C'

# ADS-B aircraft traffic (see noaa_receiver/decoding/adsb.py): a dongle
# in the ADS-B role tunes to 1090 MHz and decodes Mode S extended
# squitters. adsb_aircrafts maps ICAO hex -> aircraft dict (callsign,
# position, altitude, speed, ...); adsb_aircrafts_all is the persistent
# every-aircraft-ever registry (adsb_aircrafts table); adsb_raw keeps
# the most recent frame hex strings for the raw feed.
adsb_lock = threading.Lock()
adsb_enabled = False
adsb_dongle = None
adsb_aircrafts = {}
adsb_aircrafts_all = {}
adsb_raw = deque(maxlen=60)
adsb_stats = {}       # frames / bad / floor of the running demodulator
