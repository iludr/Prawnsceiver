"""Manual AUDIO recording (dashboard "Record Audio" button): flag -> WAV
write via the push_live_audio choke point -> stop/cap/worker-guard.

Covers the master-process write path (state.audio_rec_feed), the
is_worker guard (worker processes forward PCM via audio_hook instead of
writing), the cap auto-stop, and set_manual_audio_recording start/stop.
Frame counts are read from finalized WAVs (mid-recording sizes are
unreliable — the wave writer buffers).

Run: python3 -u tests/test_audio_rec.py
"""
import os, sys, tempfile, wave

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

# Env MUST be set before the noaa_receiver import chain reads config.
_tmp = tempfile.mkdtemp()
os.environ.setdefault("PRAWN_DB_FILE", os.path.join(_tmp, "station.db"))
os.environ["PRAWN_RECORD_LOCAL_DIR"] = _tmp

from noaa_receiver import state
from noaa_receiver.sdr import radio

DID = "testhost:1299"
entry = radio._new_entry(DID, "testhost", 1299, primary=False)
state.sdrs[DID] = entry

PCM = b'\x01\x02' * 2400          # 2400 mono s16 frames = 4800 bytes


def audio_files():
    return sorted(f for f in os.listdir(_tmp) if f.startswith('Audio_'))


def frames(path):
    with wave.open(path, 'rb') as w:
        assert w.getframerate() == 48000, w.getframerate()
        assert w.getnchannels() == 1
        assert w.getsampwidth() == 2
        return w.getnframes()


# 1) no flag -> push_live_audio writes nothing
state.push_live_audio(entry, PCM)
assert not state.audio_rec_files and not audio_files(), "wrote without the flag"
print("1 idle push writes nothing: OK")

# 2) start via the radio API: flag set, WAV opened in the local dir;
#    a second start is idempotent (no second file)
assert radio.set_manual_audio_recording(DID, True) is True
assert DID in state.manual_audio_recording
rec = state.audio_rec_files[DID]
assert rec['path'].startswith(_tmp) and rec['path'].endswith('.wav')
assert radio.set_manual_audio_recording(DID, True) is True
assert len(audio_files()) == 1, "idempotent start must not open a second file"
print("2 start opens the WAV once: OK")

# 3) PCM through the live-audio choke point lands in the WAV; stop
#    finalizes it (header + frame count) and clears flag + handle
state.push_live_audio(entry, PCM)
state.push_live_audio(entry, PCM)
assert radio.set_manual_audio_recording(DID, False) is True
assert DID not in state.manual_audio_recording
assert DID not in state.audio_rec_files
assert frames(rec['path']) == 2 * 2400, frames(rec['path'])
# the finished file is published for the dashboard auto-download
assert state.audio_rec_done.get(DID) == os.path.basename(rec['path'])
print("3 push_live_audio feeds the WAV, stop finalizes + publishes: OK")

# 4) worker processes must NOT write (they forward via audio_hook):
#    a recording fed only while is_worker stays empty
assert radio.set_manual_audio_recording(DID, True) is True
rec2 = state.audio_rec_files[DID]
assert rec2['path'] != rec['path'], "new recording needs a new file"
state.is_worker = True
state.push_live_audio(entry, PCM)
state.is_worker = False
assert radio.set_manual_audio_recording(DID, False) is True
assert frames(rec2['path']) == 0, "worker push must not write the master's WAV"
print("4 is_worker guard: OK")

# 5) unknown dongle refused
assert radio.set_manual_audio_recording("nope:1", True) is False
print("5 unknown dongle refused: OK")

# 6) cap auto-stop: shrink the cap, restart, one block stops it
state.AUDIO_REC_MAX_SECS = 0
assert radio.set_manual_audio_recording(DID, True) is True
rec3 = state.audio_rec_files[DID]
state.push_live_audio(entry, PCM)
assert DID not in state.manual_audio_recording, "cap must auto-stop the recording"
assert DID not in state.audio_rec_files
assert frames(rec3['path']) == 0
assert state.audio_rec_done.get(DID) == os.path.basename(rec3['path']), "cap stop must publish the file too"
state.AUDIO_REC_MAX_SECS = 1800
print("6 cap auto-stop: OK")

# 7) audio_rec_stop is idempotent (retune/exit paths call it blindly)
state.audio_rec_stop(DID)
state.audio_rec_stop(DID)
print("7 idempotent stop: OK")

print("ALL AUDIO REC TESTS PASSED")
os._exit(0)
