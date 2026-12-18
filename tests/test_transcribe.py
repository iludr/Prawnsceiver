"""Live transcription pipeline: resampler, chunker, silence gate, AGC,
the minimal WSS client, and the full tap -> session -> transcript-ring
path, all against a MOCK backend speaking the real Mistral realtime
protocol (session.created / session.update / input_audio.append /
transcription.text.delta / input_audio.end / transcription.done — no
API key needed).

Run: python3 -u tests/test_transcribe.py (needs numpy; uses TCP ports 1398/1399/1400)
"""
import base64
import hashlib
import json
import os
import socket
import struct
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

import numpy as np

_tmp = os.environ.get("PRAWN_DB_FILE")
os.environ.setdefault("PRAWN_DB_FILE", os.path.join(
    __import__('tempfile').mkdtemp(), "station.db"))

from noaa_receiver import state
from noaa_receiver import transcribe

PORT = 1398
PORT2 = 1399
PORT3 = 1400
GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
DID = "testhost:1299"
DELTAS = ("hello tower,", " CrabArk one")


def wait_for(cond, what, timeout=8.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return
        time.sleep(0.05)
    raise AssertionError(f'timeout waiting for {what}')


def rms(pcm):
    x = np.frombuffer(pcm, dtype='<i2').astype(np.float32)
    return float(np.sqrt(np.mean(x * x))) if x.size else 0.0


# ---------------------------------------------------------- mock backend
class MockBackend:
    """Speaks the Mistral realtime protocol on plain ws://: HTTP upgrade,
    greets with session.created, answers session.update with
    session.updated, emits transcription.text.delta pieces on the first
    input_audio.append and transcription.done on input_audio.end."""

    def __init__(self, port=PORT, error_on_update=False):
        self.port = port
        self.error_on_update = error_on_update
        self.received_audio = []
        self.msg_types = []           # client message types, in order
        self.update_payload = None
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(('127.0.0.1', port))
        self.sock.listen(2)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _read(self, conn, n, buf):
        while len(buf) < n:
            chunk = conn.recv(4096)
            if not chunk:
                raise IOError('closed')
            buf += chunk
        return buf[:n], buf[n:]

    def _send_ev(self, conn, obj):
        payload = json.dumps(obj).encode()
        ln = len(payload)
        if ln <= 125:
            hdr = struct.pack('!BB', 0x81, ln)
        elif ln <= 0xFFFF:
            hdr = struct.pack('!BBH', 0x81, 126, ln)
        else:
            hdr = struct.pack('!BBQ', 0x81, 127, ln)
        conn.sendall(hdr + payload)   # server frames are not masked

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            try:
                self._serve_conn(conn)
            except (IOError, socket.timeout, OSError):
                pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

    def _serve_conn(self, conn):
        conn.settimeout(15)
        buf = b''
        while b'\r\n\r\n' not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                raise IOError('closed')
            buf += chunk
        head, buf = buf.split(b'\r\n\r\n', 1)
        key = [l.split(b':', 1)[1].strip() for l in head.split(b'\r\n')
               if l.lower().startswith(b'sec-websocket-key')][0].decode()
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        conn.sendall((
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            "Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + "\r\n\r\n"
        ).encode())
        self._send_ev(conn, {"type": "session.created",
                             "session": {"audio_format": {
                                 "encoding": "pcm_s16le", "sample_rate": 16000}}})
        sent_deltas = False
        while True:
            hdr, buf = self._read(conn, 2, buf)
            b1, b2 = hdr
            opcode, ln = b1 & 0x0F, b2 & 0x7F
            if ln == 126:
                raw, buf = self._read(conn, 2, buf)
                ln = struct.unpack('!H', raw)[0]
            elif ln == 127:
                raw, buf = self._read(conn, 8, buf)
                ln = struct.unpack('!Q', raw)[0]
            mask = b''
            if b2 & 0x80:
                mask, buf = self._read(conn, 4, buf)
            payload, buf = self._read(conn, ln, buf) if ln else (b'', buf)
            if mask:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            if opcode == 8:
                return
            if opcode != 1:
                continue
            msg = json.loads(payload.decode())
            mtype = msg.get('type')
            self.msg_types.append(mtype)
            if mtype == 'session.update':
                self.update_payload = msg.get('session')
                if self.error_on_update:
                    self._send_ev(conn, {"type": "error",
                                         "error": {"message": "bad setting",
                                                   "code": "invalid"}})
                else:
                    self._send_ev(conn, {"type": "session.updated",
                                         "session": msg.get('session')})
            elif mtype == 'input_audio.append':
                self.received_audio.append(base64.b64decode(msg['audio']))
                if not sent_deltas:
                    sent_deltas = True
                    for d in DELTAS:
                        self._send_ev(conn, {"type": "transcription.text.delta",
                                             "text": d})
            elif mtype == 'input_audio.end':
                self._send_ev(conn, {"type": "transcription.done",
                                     "text": ''.join(DELTAS), "language": "en",
                                     "model": "mock", "usage": {}})

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


# ------------------------------------------------------------- 1 resampler
sr = 48000
t = np.arange(sr // 2) / sr                      # 0.5 s of 1 kHz sine
sine = (np.sin(2 * np.pi * 1000 * t) * 10000).astype('<i2')
out = transcribe.resample_to_16k(sine.tobytes())
x = np.frombuffer(out, dtype='<i2')
assert x.size == 8000, x.size                    # 0.5 s at 16 kHz
s = np.sign(x)
s = s[s != 0]                                    # ignore exact-zero samples
crossings = int(np.sum(np.diff(s) != 0))
assert 950 <= crossings <= 1050, crossings       # 0.5 s of 1 kHz -> ~1000 crossings
print("1 resample 48k->16k (length + frequency preserved): OK")

# ------------------------------------------------------------- 2 WS client
mock = MockBackend()
ws = transcribe.WSClient(f"ws://127.0.0.1:{PORT}/realtime?model=test",
                         headers={'Authorization': 'Bearer test'})
msg = ws.recv_text(timeout=5)
ev = json.loads(msg)
assert ev.get('type') == 'session.created', ev   # greeting first
ws.send_text(json.dumps({"type": "session.update",
                         "session": {"audio_format": {"encoding": "pcm_s16le",
                                                      "sample_rate": 16000}}}))
ev = json.loads(ws.recv_text(timeout=5))
assert ev.get('type') == 'session.updated', ev
ws.send_text(json.dumps({"type": "input_audio.append",
                         "audio": base64.b64encode(b'\x01\x02' * 1600).decode()}))
ev = json.loads(ws.recv_text(timeout=5))
assert ev.get('type') == 'transcription.text.delta' and 'hello tower' in ev.get('text', ''), ev
wait_for(lambda: len(mock.received_audio) == 1, 'mock received the audio chunk')
assert mock.received_audio[0] == b'\x01\x02' * 1600
ws.send_text(json.dumps({"type": "input_audio.end"}))
# drain events until the done flush (the second delta may still be in flight)
seen = set()
for _ in range(10):
    ev = json.loads(ws.recv_text(timeout=5))
    seen.add(ev.get('type'))
    if ev.get('type') == 'transcription.done':
        assert 'CrabArk one' in ev.get('text', ''), ev
        break
else:
    raise AssertionError(f'no transcription.done, saw {seen}')
assert 'transcription.text.delta' in seen, seen
ws.close()
print("2 WSS client handshake + masked frames + realtime event flow: OK")

# ------------------------------------------------- 3 full pipeline (tap)
mock2 = MockBackend(PORT2)      # fresh mock: one connection, scripted events
entry = {'id': DID, 'tuned_hz': None,
         'la': {'data': [], 'base': 0, 'total': 0, 'cond': threading.Condition()}}
state.sdrs[DID] = entry

transcribe.TRANSCRIBER_URL = f"ws://127.0.0.1:{PORT2}/realtime"
transcribe.MISTRAL_API_KEY = 'test-key'
transcribe.TRANSCRIBE_GATE_RMS = 80
transcribe.TRANSCRIBE_TARGET_RMS = 2000
transcribe.TRANSCRIBE_MAX_GAIN = 12.0
transcribe.TRANSCRIBE_DELAY_MS = 480
transcribe.TRANSCRIBE_LINE_GAP_S = 2.5
assert transcribe.configured() is True

state.transcribe_set(DID, True)
assert DID in state.transcribing
wait_for(lambda: DID in transcribe._sessions, 'session registered')
wait_for(lambda: 'session.update' in mock2.msg_types, 'session.update sent')
# the sender waits for session.created before sending the update, so the
# status must already read 'live' here; no audio has passed the gate yet
st = transcribe.session_status(DID)
assert st and st['state'] == 'live', st
assert st['audio'] is False, st

# loud audio (RMS ~7000): passes the gate, AGC leaves it unchanged
loud = (np.sin(2 * np.pi * 440 * np.arange(24000) / 48000) * 10000).astype('<i2').tobytes()
state.push_live_audio(entry, loud)               # 0.5 s -> 5 chunks of 100 ms
wait_for(lambda: len(mock2.received_audio) >= 5, 'backend received audio via the tap')
wait_for(lambda: (transcribe.session_status(DID) or {}).get('audio') is True,
         'status reports audio flowing')
for chunk in mock2.received_audio:
    assert len(chunk) == transcribe.CHUNK_BYTES == 3200, len(chunk)
    assert 5000 < rms(chunk) < 9000, rms(chunk)   # loud: not boosted
# session.update MUST precede the first audio append (settings lock)
assert mock2.msg_types.index('session.update') < mock2.msg_types.index('input_audio.append'), mock2.msg_types
upd = mock2.update_payload or {}
assert upd.get('audio_format') == {'encoding': 'pcm_s16le', 'sample_rate': 16000}, upd
assert upd.get('target_streaming_delay_ms') == 480, upd

# deltas accumulate into ONE growing partial line (mutated in place)
wait_for(lambda: len(state.transcript_buffer) >= 1, 'transcript line in the ring')
wait_for(lambda: 'CrabArk one' in state.transcript_buffer[-1]['text'], 'both deltas merged')
lines = [l for l in state.transcript_buffer if l['did'] == DID]
assert len(lines) == 1, lines
assert lines[0]['text'] == 'hello tower, CrabArk one' and lines[0]['final'] is False, lines[0]

# quiet-but-audible audio (RMS ~106 > gate 80): AGC boosts toward 2000
mock2.received_audio.clear()
quietish = (np.sin(2 * np.pi * 440 * np.arange(24000) / 48000) * 150).astype('<i2').tobytes()
state.push_live_audio(entry, quietish)
wait_for(lambda: len(mock2.received_audio) >= 5, 'AGC-boosted chunks received')
for chunk in mock2.received_audio:
    assert rms(chunk) > 600, rms(chunk)           # ~106 * 12 (gain cap) ~ 1270
print("3 tap -> resample -> gate -> AGC -> backend -> delta ring: OK")

# ------------------------------------------------- 4 silence gate blocks
mock2.received_audio.clear()
quiet = np.zeros(24000, dtype='<i2').tobytes()   # 0.5 s of digital silence
state.push_live_audio(entry, quiet)
time.sleep(1.0)
assert not mock2.received_audio, "silence must not be sent to the backend"
print("4 silence gate: OK")

# ------------------------------------------------- 5 audio gap finalizes
transcribe.TRANSCRIBE_LINE_GAP_S = 0.4
state.push_live_audio(entry, quiet)               # gap since last audio > 0.4 s
wait_for(lambda: [l for l in state.transcript_buffer if l['did'] == DID][0]['final'],
         'partial line finalized after the audio pause')
print("5 audio-pause finalizes the caption line: OK")

# ------------------------------------------------- 6 stop flushes (end->done)
state.transcribe_set(DID, False)
assert DID not in state.transcribing
wait_for(lambda: DID not in transcribe._sessions, 'session removed')
assert transcribe.session_status(DID) is None
wait_for(lambda: 'input_audio.end' in mock2.msg_types, 'input_audio.end flushed on stop')
lines = [l for l in state.transcript_buffer if l['did'] == DID]
assert len(lines) == 1, lines                     # done must not duplicate the line
assert lines[0]['final'] is True, lines[0]
print("6 stop -> input_audio.end -> transcription.done (no duplicate line): OK")

# ------------------------------------------------- 7 error status surfaces
mock3 = MockBackend(PORT3, error_on_update=True)
DID2 = "testhost:1400"
transcribe.TRANSCRIBER_URL = f"ws://127.0.0.1:{PORT3}/realtime"
state.transcribe_set(DID2, True)
wait_for(lambda: (transcribe.session_status(DID2) or {}).get('state') == 'error',
         'backend error event surfaces in the session status')
st = transcribe.session_status(DID2)
assert 'bad setting' in st['detail'], st
state.transcribe_set(DID2, False)
wait_for(lambda: DID2 not in transcribe._sessions, 'error session removed')
assert transcribe.session_status(DID2) is None
mock3.close()
print("7 backend error event -> status 'error' with detail: OK")

# ------------------------------------------------- 8 configured() logic
transcribe.MISTRAL_API_KEY = ''
transcribe.TRANSCRIBER_URL = "wss://api.mistral.ai/v1/audio/transcriptions/realtime"
assert transcribe.configured() is False
transcribe.TRANSCRIBER_URL = "ws://192.168.1.50:8090/realtime"
assert transcribe.configured() is True           # self-hosted needs no key
print("8 configured() cloud/self-hosted logic: OK")

mock.close()
mock2.close()
print("ALL TRANSCRIBE TESTS PASSED")
os._exit(0)
