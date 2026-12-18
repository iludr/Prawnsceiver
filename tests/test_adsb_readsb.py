"""Tests for noaa_receiver.decoding.adsb_readsb: per-dongle readsb
instances (rtl_tcp bridge -> readsb stdin -> Beast port -> consumer).

Run: .venv/bin/python -u tests/test_adsb_readsb.py (needs numpy + readsb).
Asserts:

- Beast stream parsing (0x1A escaping, short/long frames, resync)
- per-dongle Beast port allocation (deterministic, skips busy ports)
- is_readsb_dongle gating (config flag, readsb binary present)
- _wanted_dongles (role/paused/closed filtering)
- end-to-end: a fake rtl_tcp server streaming a synthetic Mode S frame
  -> _spawn_instance feeder -> real readsb process -> Beast output ->
  consumer thread -> the aircraft lands in state.adsb_aircrafts
"""
import os
import socket
import struct
import sys
import threading
import time

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

import tempfile  # noqa: E402
os.environ.setdefault("PRAWN_DB_FILE",
                     os.path.join(tempfile.mkdtemp(), "station.db"))
from noaa_receiver import config, state                     # noqa: E402
from noaa_receiver.decoding import adsb, adsb_readsb        # noqa: E402
from noaa_receiver.decoding.adsb import hex_to_bits, ppm_modulate  # noqa: E402
from noaa_receiver.config import SDR_RATE                   # noqa: E402

# --- 1. Beast parsing: escaping, short/long frames, resync ---
a, b = socket.socketpair()
frames_out = []
def _collect():
    try:
        frames_out.extend(adsb_readsb.beast_frames(b))
    except OSError:
        pass                    # socket closed at the end of the test
t = threading.Thread(target=_collect, daemon=True)
t.start()
# Beast type '3' (long, 21 payload bytes): 6 MLAT + 1 signal + 14 Mode S;
# embed an escaped 0x1A in the payload
payload = bytes(range(6)) + bytes([0x7F]) + bytes([0x8D, 0x1A, 0x40]) + bytes(11)
wire = bytes([0x1A, ord('3')])
for byte in payload:
    wire += bytes([0x1A, 0x1A]) if byte == 0x1A else bytes([byte])
short = bytes(range(6)) + bytes([0x55]) + b'\xDE\xAD\xBE\xEF\x00\x11\x22'
wire2 = bytes([0x1A, ord('2')]) + short
junk = b'\x00\xFF'              # resync: stray bytes before the frame
a.sendall(junk + wire + wire2)
time.sleep(0.5)
a.close()
t.join(timeout=3)
assert frames_out[0] == payload[7:21], frames_out[0].hex()
assert frames_out[1] == short[7:14], frames_out[1].hex()
print("1. beast_frames (escape/resync/short/long): ok",
      frames_out[0].hex(), frames_out[1].hex())

# --- 2. per-dongle Beast port allocation ---
p1 = adsb_readsb.beast_port_for("192.168.3.245:1236")
assert p1 == adsb_readsb.BEAST_PORT_BASE + 236, p1
hold = socket.socket()
hold.bind((adsb_readsb.BEAST_BIND, p1))
hold.listen(1)
p2 = adsb_readsb.beast_port_for("192.168.3.245:1236")
assert p2 == p1 + 1000, (p1, p2)      # busy port bumped
hold.close()
assert adsb_readsb.beast_port_for("192.168.3.245:1236") == p1
print("2. beast_port_for (deterministic + busy-bump): ok", p1, p2)

# --- 3. is_readsb_dongle gating ---
assert adsb_readsb.is_readsb_dongle("192.168.3.245:1236")
old = config.ADSB_VIA_READSB
config.ADSB_VIA_READSB = False
assert not adsb_readsb.is_readsb_dongle("192.168.3.245:1236")
config.ADSB_VIA_READSB = old
old_avail = adsb_readsb.readsb_available
adsb_readsb.readsb_available = lambda: False
assert not adsb_readsb.is_readsb_dongle("192.168.3.245:1236")
adsb_readsb.readsb_available = old_avail
print("3. is_readsb_dongle (config flag + binary): ok")

# --- 4. _wanted_dongles filtering ---
state.sdrs.clear()
state.sdrs["h:1"] = {"adsb": True, "paused": False, "closed": False}
state.sdrs["h:2"] = {"adsb": True, "paused": True, "closed": False}
state.sdrs["h:3"] = {"adsb": False, "paused": False, "closed": False}
state.sdrs["h:4"] = {"adsb": True, "paused": False, "closed": True}
assert adsb_readsb._wanted_dongles() == {"h:1"}
state.sdrs.clear()
print("4. _wanted_dongles (adsb && !paused && !closed): ok")

# --- 5. end-to-end: fake rtl_tcp -> feeder -> real readsb -> Beast -> consumer ---
# Uses the real 1090 MHz NFS capture (readsb's demod does not accept the
# synthetic PPM from ppm_modulate, but decodes real u8 IQ fine).
REC = "/mnt/nfs/prawnceiver/recordings/manual/Manual_1090.0000MHz_20261025_161204.iq.u8"
if not adsb_readsb.readsb_available():
    print("5. readsb binary missing — skipped")
elif not os.path.exists(REC):
    print("5. 1090 MHz NFS recording missing — skipped")
else:
    with open(REC, "rb") as f:
        stream = f.read(60 * 1024 * 1024)          # 25 s of RF at 2.4 Msps

    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    rtl_port = srv.getsockname()[1]
    did = f"127.0.0.1:{rtl_port}"
    stop_srv = threading.Event()

    def fake_rtl_tcp():
        conn, _ = srv.accept()
        conn.sendall(b"RTL0" + struct.pack(">II", 5, 0))   # handshake
        try:
            conn.recv(5)                                       # tune command
            i = 0
            while not stop_srv.is_set():
                conn.sendall(stream[i:i + 262144])
                i = (i + 262144) % len(stream)
                time.sleep(0.02)
        except OSError:
            pass
        finally:
            conn.close()

    threading.Thread(target=fake_rtl_tcp, daemon=True).start()

    state.sdrs.clear()
    state.sdrs[did] = {"adsb": True, "paused": False, "closed": False}
    state.adsb_aircrafts.clear()
    state.adsb_aircrafts_all.clear()

    inst = adsb_readsb._spawn_instance(did)
    cstop = threading.Event()
    cstats = {"frames": 0, "bad": 0, "last_frame": 0.0, "dongle": did}
    ct = threading.Thread(target=adsb_readsb.readsb_consumer_thread,
                          args=(did, cstop, cstats), daemon=True)
    ct.start()

    deadline = time.time() + 40
    while time.time() < deadline and not state.adsb_aircrafts:
        time.sleep(0.5)
    assert state.adsb_aircrafts, f"no aircraft decoded (stats={cstats})"
    assert cstats["frames"] > 0, cstats
    icao = sorted(state.adsb_aircrafts)[0]
    print(f"5. end-to-end fake rtl_tcp -> readsb -> Beast -> consumer: ok "
          f"({len(state.adsb_aircrafts)} aircraft, e.g. {icao}, "
          f"frames={cstats['frames']}, bad={cstats['bad']})")

    cstop.set()
    ct.join(timeout=5)
    adsb_readsb._stop_instance(did)
    stop_srv.set()
    srv.close()
    state.sdrs.clear()

print("... all OK")
os._exit(0)
