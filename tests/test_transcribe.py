"""Live transcription pipeline: resampler, chunker, silence gate, the
minimal WSS client, and the full tap -> session -> transcript-ring path,
all against a MOCK backend speaking the Mistral realtime protocol
(no API key needed).

Run: python3 -u tests/test_transcribe.py (needs numpy; uses TCP port 1398)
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
GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
DID = "testhost:1299"


def wait_for(cond, what, timeout=8.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return
        time.sleep(0.05)
    raise AssertionError(f'timeout waiting for {what}')


# ---------------------------------------------------------- mock backend
class MockBackend:
    """Speaks the Mistral realtime protocol on plain ws://: HTTP upgrade,
    then reads masked client text frames (input_audio.append) and answers
    the first one with a transcript event."""

    def __init__(self, port=PORT):
        self.port = port
        self.received_audio = []
        self.transcript_sent = False
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(('127.0.0.1', port))
        self.sock.listen(1)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _read(self, conn, n, buf):
        while len(buf) < n:
            chunk = conn.recv(4096)
            if not chunk:
                raise IOError('closed')
            buf += chunk
        return buf[:n], buf[n:]

    def _serve(self):
        conn, _ = self.sock.accept()
        conn.settimeout(10)
        buf = b''
        while b'\r\n\r\n' not in buf:
            buf += conn.recv(4096)
        head, buf = buf.split(b'\r\n\r\n', 1)
        key = [l.split(b':', 1)[1].strip() for l in head.split(b'\r\n')
               if l.lower().startswith(b'sec-websocket-key')][0].decode()
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        conn.sendall((
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            "Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + "\r\n\r\n"
        ).encode())
        try:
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
                    break
                if opcode != 1:
                    continue
                msg = json.loads(payload.decode())
                if msg.get('type') == 'input_audio.append':
                    self.received_audio.append(base64.b64decode(msg['audio']))
                    if not self.transcript_sent:
                        self.transcript_sent = True
                        ev = json.dumps({"type": "transcript",
                                         "text": "hello tower, CrabArk one",
                                         "final": True}).encode()
                        assert len(ev) <= 125
                        conn.sendall(bytes([0x81, len(ev)]) + ev)
        except (IOError, socket.timeout, OSError):
            pass
        finally:
            conn.close()

    def close(self):
        self.sock.close()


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
ws.send_text(json.dumps({"type": "input_audio.append",
                         "audio": base64.b64encode(b'\x01\x02' * 1600).decode()}))
msg = ws.recv_text(timeout=5)
ev = json.loads(msg)
assert ev.get('type') == 'transcript' and 'hello tower' in ev.get('text', ''), ev
wait_for(lambda: len(mock.received_audio) == 1, 'mock received the audio chunk')
assert mock.received_audio[0] == b'\x01\x02' * 1600
ws.close()
print("2 WSS client handshake + masked frames + transcript event: OK")

# ------------------------------------------------- 3 full pipeline (tap)
mock2 = MockBackend(PORT2)      # fresh mock: one connection, one transcript
entry = {'id': DID, 'tuned_hz': None,
         'la': {'data': [], 'base': 0, 'total': 0, 'cond': threading.Condition()}}
state.sdrs[DID] = entry

transcribe.TRANSCRIBER_URL = f"ws://127.0.0.1:{PORT2}/realtime"
transcribe.MISTRAL_API_KEY = 'test-key'
transcribe.TRANSCRIBE_GATE_RMS = 250
assert transcribe.configured() is True

state.transcribe_set(DID, True)
assert DID in state.transcribing
wait_for(lambda: DID in transcribe._sessions, 'session registered')

loud = (np.sin(2 * np.pi * 440 * np.arange(24000) / 48000) * 10000).astype('<i2').tobytes()
state.push_live_audio(entry, loud)               # 0.5 s -> 5 chunks of 100 ms
wait_for(lambda: len(mock2.received_audio) >= 1, 'backend received audio via the tap')
for chunk in mock2.received_audio:
    assert len(chunk) == transcribe.CHUNK_BYTES == 3200, len(chunk)
wait_for(lambda: len(state.transcript_buffer) >= 1, 'transcript line in the ring')
line = state.transcript_buffer[-1]
assert line['did'] == DID and 'hello tower' in line['text'] and line['final'] is True, line
print("3 tap -> resample -> chunk -> backend -> transcript ring: OK")

# ------------------------------------------------- 4 silence gate blocks
mock2.received_audio.clear()
state.transcript_buffer.clear()
quiet = np.zeros(24000, dtype='<i2').tobytes()   # 0.5 s of digital silence
state.push_live_audio(entry, quiet)
time.sleep(1.0)
assert not mock2.received_audio, "silence must not be sent to the backend"
print("4 silence gate: OK")

# ------------------------------------------------- 5 stop tears down
state.transcribe_set(DID, False)
assert DID not in state.transcribing
wait_for(lambda: DID not in transcribe._sessions, 'session removed')
print("5 stop tears down the session: OK")

# ------------------------------------------------- 6 configured() logic
transcribe.MISTRAL_API_KEY = ''
transcribe.TRANSCRIBER_URL = "wss://api.mistral.ai/v1/audio/transcriptions/realtime"
assert transcribe.configured() is False
transcribe.TRANSCRIBER_URL = "ws://192.168.1.50:8090/realtime"
assert transcribe.configured() is True           # self-hosted needs no key
print("6 configured() cloud/self-hosted logic: OK")

mock.close()
mock2.close()
print("ALL TRANSCRIBE TESTS PASSED")
os._exit(0)
