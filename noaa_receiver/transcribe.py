"""Live transcription: stream a dongle's demodulated audio to a speech-
to-text backend and publish transcript lines for the dashboard.

Backend: Mistral's realtime transcription API by default (WSS + Bearer
key; send {"type":"input_audio.append","audio":<base64 s16 mono PCM>}
chunks of ~100 ms at real-time pace, receive {"type":"transcript"}
events). A self-hosted Voxtral service later only means pointing
TRANSCRIBER_URL at it — the protocol is the pluggable part.

Architecture (mirrors the manual audio recording):
- The audio tap runs in the MASTER process only: state.push_live_audio
  calls state.transcribe_hook (registered below on import) for every
  demodulated PCM block; workers forward their PCM to the master via
  frame 6, so the master sees every dongle's audio exactly once.
- The per-dongle flag (state.transcribing) is pushed to workers via the
  cfg frame so live_audio_demod force-demods even with no listeners
  (dedicated roles demodulate only for listeners/recording/transcribing).
- Sessions are plain threads with a minimal stdlib RFC 6455 client
  (no new pip dependencies on the station).

Imported by app.py/handler.py (master entry points) — NOT by radio.py,
so worker processes never register the hook (state.is_worker guards
too, belt and braces).
"""
import base64
import hashlib
import json
import os
import queue
import socket
import ssl
import struct
import threading
import time

import numpy as np

from . import state
from .config import (MISTRAL_API_KEY, TRANSCRIBER_MODEL, TRANSCRIBER_URL,
                     TRANSCRIBE_CHUNK_MS, TRANSCRIBE_GATE_RMS,
                     TRANSCRIBE_INPUT_RATE, TRANSCRIBE_LANGUAGE)

CHUNK_BYTES = TRANSCRIBE_INPUT_RATE * 2 * TRANSCRIBE_CHUNK_MS // 1000
_WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


def configured():
    """True when a backend can be reached: an API key for the Mistral
    cloud, or any non-Mistral URL (self-hosted services may need none)."""
    return bool(MISTRAL_API_KEY) or 'api.mistral.ai' not in TRANSCRIBER_URL


# ---------------------------------------------------------------- audio
_TAPS = None


def _lowpass_taps():
    """Windowed-sinc anti-alias low-pass (cutoff 7.2 kHz at 48 kHz)."""
    global _TAPS
    if _TAPS is None:
        n = 25
        fc = 7200.0 / 48000.0
        k = np.arange(n) - (n - 1) / 2.0
        h = 2 * fc * np.sinc(2 * fc * k) * np.hamming(n)
        _TAPS = (h / h.sum()).astype(np.float32)
    return _TAPS


def resample_to_16k(pcm):
    """48 kHz s16 mono bytes -> 16 kHz s16 mono bytes: FIR low-pass then
    decimate by 3 (the station's AUDIO_RATE is 48 kHz, the backend wants
    16 kHz). Block-edge effects are negligible for speech."""
    x = np.frombuffer(pcm, dtype='<i2').astype(np.float32)
    if x.size < 64:
        return b''
    y = np.convolve(x, _lowpass_taps(), mode='same')[::3]
    return np.clip(y, -32768, 32767).astype('<i2').tobytes()


def _rms(pcm):
    x = np.frombuffer(pcm, dtype='<i2').astype(np.float32)
    return float(np.sqrt(np.mean(x * x))) if x.size else 0.0


# ------------------------------------------------------- minimal WSS client
class WSClient:
    """Minimal RFC 6455 client for the transcription backend: HTTP
    upgrade (ws:// and wss://), masked client text frames, server frame
    parsing with ping/pong and close. No external dependencies."""

    def __init__(self, url, headers=None, timeout=10.0):
        assert url.startswith(('ws://', 'wss://')), url
        scheme, rest = url.split('://', 1)
        hostport, _, path = rest.partition('/')
        path = '/' + path
        host, _, port = hostport.partition(':')
        port = int(port) if port else (443 if scheme == 'wss' else 80)
        self.sock = socket.create_connection((host, port), timeout=timeout)
        if scheme == 'wss':
            ctx = ssl.create_default_context()
            self.sock = ctx.wrap_socket(self.sock, server_hostname=host)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {path} HTTP/1.1\r\nHost: {hostport}\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n")
        for k, v in (headers or {}).items():
            req += f"{k}: {v}\r\n"
        self.sock.sendall(req.encode() + b"\r\n")
        resp = b''
        while b'\r\n\r\n' not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise IOError('WS handshake: connection closed')
            resp += chunk
            if len(resp) > 65536:
                raise IOError('WS handshake: oversized response')
        status = resp.split(b'\r\n', 1)[0]
        if b' 101 ' not in status:
            raise IOError('WS upgrade refused: ' + status.decode(errors='replace'))
        # verify the accept key (catches proxies speaking plain HTTP)
        accept = base64.b64encode(hashlib.sha1(
            (key + _WS_GUID).encode()).digest())
        if accept not in resp:
            raise IOError('WS handshake: bad Sec-WebSocket-Accept')
        self.buf = resp.split(b'\r\n\r\n', 1)[1]

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self.buf)))
            if not chunk:
                raise IOError('WS connection closed')
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _send_frame(self, opcode, payload):
        mask = os.urandom(4)                      # client frames MUST be masked
        ln = len(payload)
        if ln <= 125:
            hdr = struct.pack('!BB', 0x80 | opcode, 0x80 | ln)
        elif ln <= 0xFFFF:
            hdr = struct.pack('!BBH', 0x80 | opcode, 0x80 | 126, ln)
        else:
            hdr = struct.pack('!BBQ', 0x80 | opcode, 0x80 | 127, ln)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(hdr + mask + masked)

    def send_text(self, text):
        self._send_frame(1, text.encode())

    def recv_text(self, timeout=None):
        """One complete text message (assembles continuations); answers
        pings; returns None on close. Raises socket.timeout on timeout."""
        if timeout is not None:
            self.sock.settimeout(timeout)
        parts = []
        while True:
            b1, b2 = self._read(2)
            fin, opcode = b1 & 0x80, b1 & 0x0F
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack('!H', self._read(2))[0]
            elif ln == 127:
                ln = struct.unpack('!Q', self._read(8))[0]
            mask = self._read(4) if b2 & 0x80 else None
            payload = self._read(ln) if ln else b''
            if mask:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            if opcode == 9:                       # ping -> pong
                self._send_frame(10, payload)
                continue
            if opcode == 8:                       # close
                return None
            if opcode in (1, 0):                  # text / continuation
                parts.append(payload)
                if fin:
                    return b''.join(parts).decode(errors='replace')
            # binary frames from the backend are unexpected: skip

    def close(self):
        try:
            self._send_frame(8, b'')
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


# ------------------------------------------------------------- sessions
class Session:
    """One dongle's backend session: sender thread pushes queued 100 ms
    chunks, receiver thread parses transcript events into the state ring.
    Reconnects with backoff while alive."""

    def __init__(self, did):
        self.did = did
        self.queue = queue.Queue(maxsize=64)      # ~6 s of audio backlog
        self.alive = True
        self.ws = None
        self.thread = threading.Thread(target=self._run, daemon=True,
                                       name=f'transcribe-{did}')

    def start(self):
        self.thread.start()

    def feed(self, chunk):
        try:
            self.queue.put_nowait(chunk)
        except queue.Full:
            pass                                  # backend slow: drop audio

    def stop(self):
        self.alive = False
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            pass
        if self.ws is not None:
            try:
                self.ws.close()
            except Exception:
                pass

    def _run(self):
        backoff = 1.0
        while self.alive:
            try:
                self._stream()
            except Exception as e:
                if self.alive:
                    state.log_console(
                        f"Transcription backend error (dongle {self.did}): {e} — retrying",
                        "warn")
            if self.alive:
                time.sleep(backoff)
                backoff = min(backoff * 2, 15.0)

    def _stream(self):
        sep = '&' if '?' in TRANSCRIBER_URL else '?'
        url = f"{TRANSCRIBER_URL}{sep}model={TRANSCRIBER_MODEL}"
        headers = {'Authorization': f'Bearer {MISTRAL_API_KEY}'} if MISTRAL_API_KEY else {}
        self.ws = WSClient(url, headers=headers)
        if TRANSCRIBE_LANGUAGE:
            self.ws.send_text(json.dumps({
                "type": "session.update",
                "session": {"language": TRANSCRIBE_LANGUAGE}}))
        rt = threading.Thread(target=self._recv_loop, daemon=True,
                              name=f'transcribe-recv-{self.did}')
        rt.start()
        while self.alive:
            try:
                item = self.queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            self.ws.send_text(json.dumps({
                "type": "input_audio.append",
                "audio": base64.b64encode(item).decode()}))

    def _recv_loop(self):
        while self.alive and self.ws is not None:
            try:
                msg = self.ws.recv_text(timeout=2.0)
            except socket.timeout:
                continue
            except Exception:
                break
            if msg is None:
                break
            try:
                ev = json.loads(msg)
            except ValueError:
                continue
            etype = ev.get('type')
            if etype == 'transcript':
                # defensive across schema drafts: text/delta, final/is_final
                text = ev.get('text') or ev.get('delta') or ev.get('transcript') or ''
                final = bool(ev.get('final') or ev.get('is_final'))
                state.transcript_push(self.did, text, final)
            elif etype == 'error':
                state.log_console(
                    f"Transcription backend error event (dongle {self.did}): "
                    f"{ev.get('message') or ev}", "warn")


# ------------------------------------------------------- tap + control
_sessions = {}
_sessions_lock = threading.Lock()
_pending = {}          # did -> bytearray of resampled, not-yet-chunked audio
_pending_lock = threading.Lock()


def feed(did, pcm48k):
    """Audio tap from state.push_live_audio (master only): resample,
    silence-gate, chunk to 100 ms and enqueue to the dongle's session."""
    if not did or not pcm48k or state.is_worker:
        return
    with state.status_lock:
        if did not in state.transcribing:
            return
    with _sessions_lock:
        sess = _sessions.get(did)
    if sess is None:
        return
    pcm16k = resample_to_16k(pcm48k)
    if not pcm16k:
        return
    with _pending_lock:
        buf = _pending.setdefault(did, bytearray())
        buf += pcm16k
        while len(buf) >= CHUNK_BYTES:
            chunk = bytes(buf[:CHUNK_BYTES])
            del buf[:CHUNK_BYTES]
            if TRANSCRIBE_GATE_RMS and _rms(chunk) < TRANSCRIBE_GATE_RMS:
                continue                       # silence/static: save API minutes
            sess.feed(chunk)


def _control(did, on):
    """state.transcribe_control implementation (master only)."""
    if on:
        with _sessions_lock:
            if did in _sessions:
                return
            sess = Session(did)
            _sessions[did] = sess
        entry = state.sdrs.get(did)
        state.transcribe_tuned[did] = entry.get('tuned_hz') if entry else None
        sess.start()
        state.log_console(f"📝 Live transcription started (dongle {did})")
    else:
        with _sessions_lock:
            sess = _sessions.pop(did, None)
        if sess is not None:
            sess.stop()
        with _pending_lock:
            _pending.pop(did, None)
        state.transcribe_tuned.pop(did, None)
        state.log_console(f"📝 Live transcription stopped (dongle {did})")


# Register the master-side hooks (None inside workers: they never import
# this module, and feed() double-checks state.is_worker anyway).
state.transcribe_hook = feed
state.transcribe_control = _control
