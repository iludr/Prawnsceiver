"""readsb-backed ADS-B for EVERY dongle in the ADS-B role.

When a dongle is switched to the ADS-B role, prawnceiver does NOT run its
own envelope demodulator on that dongle's raw IQ. Instead it spawns one
readsb process per ADS-B dongle and bridges the dongle's rtl_tcp endpoint
into readsb's stdin from here (an in-process rtl_tcp client — the VM has
no rtl_tcp binary, and this readsb build has no rtltcp device type):

    dongle host:port --rtl_tcp--> [feeder thread] --UC8 stdin--> readsb
    readsb --net-bo-port--> [consumer thread] --> adsb.parse_frame/handle_message

readsb is the better decoder (proper Mode S handling, CRC filtering,
better weak-signal performance); prawnceiver keeps its UI/DB/API. The
rtl_tcp client slot is held by our feeder, so the dongle's worker leaves
it free (is_readsb_dongle). Each readsb instance gets its own Beast output
port (beast_port_for), so several ADS-B dongles can run at once.

The feeder also tunes the daemon to exactly 1090.000 MHz on connect
(rtl_tcp command 0x01): rtl_tcp serves whatever frequency its daemon last
held, and readsb expects the 1090 MHz signal centered in its input.

The consumer threads run in the MASTER (not in per-dongle workers):
adsb.handle_message is the single writer for the registry/DB and in
worker mode the worker's copy of it is patched to forward to the master
anyway.

If the readsb binary is missing (or config.ADSB_VIA_READSB is off),
is_readsb_dongle() is False and the homegrown adsb_capture_thread is used
as a fallback.
"""
import os
import shutil
import socket
import struct
import subprocess
import threading
import time

from .. import config, state
from . import adsb

READSB_BIN = shutil.which("readsb") or "/usr/bin/readsb"
BEAST_BIND = "127.0.0.1"
BEAST_PORT_BASE = 39000     # per-dongle Beast out port: base + rtl_tcp port % 1000
RTL_TCP_SET_FREQ = 0x01     # rtl_tcp command: tune (same value as radio's)

# Beast frame: 0x1A <type> <payload>, 0x1A escaped as 0x1A 0x1A.
# Type '2' = 6-byte MLAT + 1-byte signal + 7-byte Mode S short,
# type '3' = 6 + 1 + 14-byte Mode S long.
_BEAST_LEN = {'1': 2, '2': 14, '3': 21, '4': 2}


def readsb_available():
    return os.path.exists(READSB_BIN)


def is_readsb_dongle(did):
    """True when this dongle's ADS-B role is served by readsb — with
    ADSB_VIA_READSB on (the default) that is every dongle in the ADS-B
    role; the worker must then leave the dongle's rtl_tcp slot to our
    feeder."""
    return bool(getattr(config, "ADSB_VIA_READSB", True)) and readsb_available()


def consumer_alive(did):
    """True while a Beast consumer thread for this readsb-backed dongle
    is running in the master — i.e. readsb is actually feeding it, so the
    dongle counts as connected even though no capture thread of ours
    holds it."""
    with _consumers_lock:
        c = _consumers.get(did)
        return c is not None and c["thread"].is_alive()


# ---------- per-dongle readsb instance (process + rtl_tcp feeder) ----------

_instances = {}          # did -> {"proc", "beast_port", "stop", "feeder"}
_instances_lock = threading.Lock()
_next_start = {}         # did -> earliest time a respawn is allowed (backoff)


def beast_port_for(did):
    """Deterministic per-dongle Beast output port (39000 + rtl_tcp port
    mod 1000), bumped past ports that are busy."""
    try:
        p = int(did.rsplit(":", 1)[1])
    except (ValueError, IndexError):
        p = 0
    port = BEAST_PORT_BASE + p % 1000
    for _ in range(20):
        s = socket.socket()
        try:
            s.bind((BEAST_BIND, port))
            s.close()
            return port
        except OSError:
            port += 1000
        finally:
            s.close()
    return port


def _recv_exact(sock, n):
    buf = b''
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def _feed_loop(did, inst):
    """Bridge the dongle's rtl_tcp endpoint into readsb's stdin: connect,
    skip the 12-byte handshake, tune the daemon to 1090.000 MHz, then pump
    raw UC8 bytes. Reconnects with backoff; exits when stop is set or
    readsb died."""
    host, port = did.rsplit(":", 1)
    backoff = 5.0
    while not inst["stop"].is_set():
        sock = None
        try:
            sock = socket.create_connection((host, int(port)), timeout=10)
            sock.settimeout(30)
            hdr = _recv_exact(sock, 12)
            if hdr is None or hdr[:4] != b"RTL0":
                raise OSError("bad rtl_tcp handshake")
            sock.sendall(bytes([RTL_TCP_SET_FREQ])
                         + struct.pack(">I", config.ADSB_CENTER_HZ))
            # readsb's rtl_tcp feeder tunes the daemon to ADSB_CENTER_HZ
            backoff = 5.0
            while not inst["stop"].is_set():
                data = sock.recv(65536)
                if not data:
                    raise OSError("rtl_tcp stream ended")
                inst["proc"].stdin.write(data)
                inst["proc"].stdin.flush()
        except (OSError, BrokenPipeError, ValueError) as ex:
            if not inst["stop"].is_set():
                state.log_console(f"readsb feed ({did}) interrupted: {ex}"
                                  " — reconnecting", "warn")
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
        if inst["stop"].is_set() or inst["proc"].poll() is not None:
            break
        time.sleep(backoff)
        backoff = min(backoff * 2, 30.0)


def _spawn_instance(did):
    """Start one readsb process for this dongle plus its rtl_tcp feeder."""
    beast = beast_port_for(did)
    cmd = [READSB_BIN,
           "--device-type", "ifile", "--ifile", "-", "--iformat", "UC8",
           "--quiet",
           "--net", "--net-bind-address", BEAST_BIND,
           "--net-bo-port", str(beast),
           "--net-ri-port", "0", "--net-ro-port", "0", "--net-sbs-port", "0",
           "--net-bi-port", "0", "--net-kinetic-port", "0"]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    inst = {"proc": proc, "beast_port": beast, "stop": threading.Event()}
    with _instances_lock:
        _instances[did] = inst
    t = threading.Thread(target=_feed_loop, args=(did, inst), daemon=True,
                         name=f'readsb-feed-{did}')
    inst["feeder"] = t
    t.start()
    state.log_console(f"✈️ readsb instance for dongle {did}: pid {proc.pid}, "
                      f"fed from rtl_tcp {did} (tuned 1090.0 MHz), "
                      f"Beast out on {BEAST_BIND}:{beast}")
    return inst


def _stop_instance(did):
    with _instances_lock:
        inst = _instances.pop(did, None)
    if inst is None:
        return
    inst["stop"].set()
    proc = inst["proc"]
    try:
        if proc.stdin:
            proc.stdin.close()
    except Exception:
        pass
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()


# ---------- Beast output consumer ----------

def beast_frames(sock):
    """Yield Mode S data bytes (7 short / 14 long) from a Beast stream.
    Raises OSError on connection loss; ValueError on an unknown frame
    type (stream cannot be resynced safely)."""
    while True:
        b = _recv_exact(sock, 1)
        if b is None:
            raise OSError("beast stream ended")
        if b[0] != 0x1A:
            continue                    # resync
        t = _recv_exact(sock, 1)
        if t is None:
            raise OSError("beast stream ended")
        typ = chr(t[0])
        ln = _BEAST_LEN.get(typ)
        if ln is None:
            raise ValueError(f"unknown beast frame type {typ!r}")
        # read until ln UNESCAPED bytes: 0x1A 0x1A on the wire is one 0x1A
        # payload byte (the length counts payload bytes, not wire bytes)
        out = bytearray()
        while len(out) < ln:
            c = _recv_exact(sock, 1)
            if c is None:
                raise OSError("beast stream ended")
            if c[0] == 0x1A:
                c2 = _recv_exact(sock, 1)
                if c2 is None:
                    raise OSError("beast stream ended")
                if c2[0] == 0x1A:
                    out.append(0x1A)
                else:
                    # a new frame started early: resync from its type byte
                    typ = chr(c2[0])
                    ln = _BEAST_LEN.get(typ)
                    if ln is None:
                        raise ValueError(f"unknown beast frame type {typ!r}")
                    out = bytearray()
            else:
                out.append(c[0])
        if typ == '2':
            yield bytes(out[7:14])      # short Mode S
        elif typ == '3':
            yield bytes(out[7:21])      # long Mode S


def _bytes_to_bits(data):
    bits = []
    for byte in data:
        for k in range(7, -1, -1):
            bits.append((byte >> k) & 1)
    return bits


def readsb_consumer_thread(did, stop, stats):
    """Consume one readsb instance's Beast output for a dongle in the
    ADS-B role: every frame goes through the same parse_frame/
    handle_message path as the homegrown demodulator. Runs in the master
    process. Reconnects with backoff; exits when stop is set or the
    dongle leaves the ADS-B role / is paused."""
    backoff = 5.0
    sock = None
    while not stop.is_set():
        e = state.sdrs.get(did)
        if e is None or e.get('closed') or not e.get('adsb') \
                or e.get('paused') or not is_readsb_dongle(did):
            break
        inst = _instances.get(did)
        if inst is None:
            time.sleep(1.0)
            continue
        try:
            sock = socket.create_connection(
                (BEAST_BIND, inst["beast_port"]), timeout=10)
            sock.settimeout(30)
            backoff = 5.0
            for data in beast_frames(sock):
                if stop.is_set():
                    break
                e = state.sdrs.get(did)
                if e is None or e.get('closed') or not e.get('adsb') \
                        or e.get('paused'):
                    break
                bits = _bytes_to_bits(data)
                d = adsb.parse_frame(bits)
                if d is None:
                    stats["bad"] += 1
                else:
                    d["hex"] = adsb.bits_to_hex(bits)
                    adsb.handle_message(d, stats)
                stats["last_frame"] = time.time()
        except (OSError, ValueError) as ex:
            if not stop.is_set():
                state.log_console(f"readsb feed ({did}) interrupted: {ex}"
                                  " — reconnecting", "warn")
        except Exception as ex:
            if not stop.is_set():
                state.log_console(f"readsb consumer error ({did}): {ex}",
                                  "error")
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
                sock = None
        if stop.is_set():
            break
        time.sleep(backoff)
        backoff = min(backoff * 2, 30.0)
    state.log_console(f"✈️ ADS-B readsb consumer for {did} stopped")


# ---------- master-side supervisor ----------

_consumers = {}          # did -> {"thread", "stop", "stats"}
_consumers_lock = threading.Lock()

# The legacy system readsb.service (single dongle via /etc/default/readsb)
# is superseded by the per-dongle instances — stop it once so it does not
# hold a dongle's rtl_tcp slot. Managed via sudo -n with the narrow
# sudoers rule (/etc/sudoers.d/prawnsdr-readsb: only start/stop/restart/
# is-active of readsb.service). NOTE: sudo matches the arguments exactly —
# always pass the full unit name readsb.service.
_SYSTEMCTL = "/usr/bin/systemctl"
_SUDO = ["sudo", "-n"] if os.path.exists("/usr/bin/sudo") else []
_legacy_service_stopped = False


def _readsb_ctl(verb):
    cmd = _SUDO + [_SYSTEMCTL, verb, "readsb.service"]
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=15)
    except Exception:
        try:
            return subprocess.run([_SYSTEMCTL, verb, "readsb.service"],
                                  capture_output=True, text=True, timeout=15)
        except Exception as e:
            state.log_console(f"readsb {verb} failed: {e}", "warn")
            return None


def _stop_legacy_service_once():
    global _legacy_service_stopped
    if _legacy_service_stopped:
        return
    _legacy_service_stopped = True
    r = _readsb_ctl("is-active")
    if r is not None and r.stdout.strip() == "active":
        _readsb_ctl("stop")
        state.log_console("legacy readsb.service stopped — prawnceiver now "
                          "runs one readsb instance per ADS-B dongle")


def _wanted_dongles():
    """Dongles that should be readsb-fed right now: in the ADS-B role,
    not paused, not closed."""
    return {did for did, e in state.sdrs.items()
            if e.get('adsb') and not e.get('closed')
            and not e.get('paused') and is_readsb_dongle(did)}


def readsb_supervisor():
    """Master loop: for every dongle currently in the ADS-B role (and not
    paused), keep one readsb instance + Beast consumer alive and mark
    ADS-B enabled. Started from radio.sdr_thread."""
    _stop_legacy_service_once()
    while True:
        try:
            wanted = _wanted_dongles()
            now = time.time()
            with _instances_lock:
                stale = [did for did in _instances
                         if did not in wanted or did not in state.sdrs]
                died = []
                to_spawn = []
                for did in wanted:
                    inst = _instances.get(did)
                    if inst is not None and inst["proc"].poll() is not None:
                        # readsb died (e.g. dongle host down) — respawn
                        # with backoff
                        died.append(did)
                        _next_start[did] = now + 10.0
                        inst = None
                    if inst is None and now >= _next_start.get(did, 0.0):
                        to_spawn.append(did)
            for did in stale:
                _stop_instance(did)
                _next_start.pop(did, None)
            for did in died:
                _stop_instance(did)
            for did in to_spawn:
                _spawn_instance(did)
                # readsb's rtl_tcp feeder tunes the daemon to exactly
                # ADSB_CENTER_HZ on connect — that is the actual tuned freq
                e = state.sdrs.get(did)
                if e is not None:
                    e['tuned_hz'] = config.ADSB_CENTER_HZ
            with _consumers_lock:
                for did in list(_consumers):
                    if did not in wanted or did not in state.sdrs:
                        c = _consumers.pop(did)
                        c["stop"].set()
                for did in wanted:
                    if did not in _consumers:
                        stop = threading.Event()
                        stats = {"frames": 0, "bad": 0, "last_frame": 0.0}
                        t = threading.Thread(
                            target=readsb_consumer_thread,
                            args=(did, stop, stats),
                            daemon=True, name=f'readsb-{did}')
                        _consumers[did] = {"thread": t, "stop": stop,
                                           "stats": stats}
                        t.start()
                # drop consumers whose thread died
                for did in [d for d, c in _consumers.items()
                            if not c["thread"].is_alive()]:
                    c = _consumers.pop(did)
                    c["stop"].set()
                snapshot = [(d, dict(c["stats"])) for d, c in _consumers.items()]
            with state.adsb_lock:
                if wanted:
                    state.adsb_enabled = True
                    state.adsb_dongle = sorted(wanted)[0]
                    state.adsb_stats = {
                        "frames": sum(s["frames"] for _, s in snapshot),
                        "bad": sum(s["bad"] for _, s in snapshot),
                        "last_frame": max((s["last_frame"] for _, s in snapshot),
                                          default=0.0),
                        "floor": None,
                        "src": "readsb",
                        "dongles": sorted(wanted),
                    }
                elif state.adsb_dongle is not None \
                        and is_readsb_dongle(state.adsb_dongle):
                    # nothing readsb-backed active: clear the flag only if
                    # it was ours (a homegrown ADS-B dongle may own it)
                    state.adsb_enabled = False
                    state.adsb_dongle = None
        except Exception as e:
            state.log_console(f"readsb supervisor error: {e}", "error")
        time.sleep(2.0)
