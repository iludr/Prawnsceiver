#!/usr/bin/env python3
"""Offline Orbcomm decode of a prawnceiver raw-IQ recording (u8 + sidecar).

Drives the repo's own Orbcomm demodulator (noaa_receiver.decoding.orbcomm:
2 sps RRC + Mueller-Mueller timing + Costas + differential-phase demod,
sync-anchored packet scan) over a recorded file instead of a live
rtl_tcp stream. Channels come from the recording's analysis.json
(emitters PLUS sparse_signals in the 137.0-138.0 MHz downlink band - the
2026-11-11 capture's four satellites were split across both lists, and
the DC/LO spike is skipped); each is demodulated at its measured
frequency, packets are deduped and printed with type + satellite id
and name (Sync packets) + parsed ephemeris (0x1F).

The file is memmapped and processed in ~0.5 s chunks, so RAM stays low
regardless of recording length (a whole-file load once OOM-rebooted
the analysis VM).

Usage:
  cd /home/prawnsdr/prawnceiver
  .venv/bin/python -u tools/iqband/orbcomm_decode.py <recording-base>
  e.g. ... /mnt/nfs/prawnceiver/recordings/manual/Manual_137.7137MHz_20261111_180528
"""
import os, sys, json, time
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..'))
from noaa_receiver.sdr.dsp import iq_to_complex, frequency_shift
from noaa_receiver.config import SDR_RATE, ORBCOMM_BAND_HZ
from noaa_receiver.decoding import orbcomm
from noaa_receiver.decoding.orbcomm import (new_channel_state, demod_batch,
                                             handle_packets, PACKET_TYPES,
                                             EPHEMERIS, parse_ephemeris,
                                             channel_label, sat_name)

FS = SDR_RATE
CHUNK = FS // 2          # 0.5 s per chunk: ~10 MB of complex64, bounded RAM


def main():
    base = sys.argv[1].rstrip('/')
    meta = json.load(open(base + '.json'))
    iq = base + '.iq.u8'
    center = meta['radio']['center_freq_hz']
    tuner = meta['radio']['tuner_freq_hz']
    dur = os.path.getsize(iq) / 2 / FS
    print(f"recording {os.path.basename(base)}: {dur:.1f} s, center {center/1e6:.4f} MHz, "
          f"tuner {tuner/1e6:.4f} MHz")

    emitters = []
    apath = base + '.analysis.json'
    if os.path.exists(apath):
        a = json.load(open(apath))
        for e in a.get('emitters', []) + a.get('sparse_signals', []):
            f = e['abs_mhz'] * 1e6
            if not e.get('dc_or_lo_spike') and ORBCOMM_BAND_HZ[0] <= f <= ORBCOMM_BAND_HZ[1]:
                emitters.append(f)
    emitters = sorted(set(round(f, -2) for f in emitters))
    if not emitters:   # fall back: single band center
        emitters = [center]
    print("channels: " + ", ".join(f"{ef/1e6:.5f}" for ef in emitters))

    # Refine each channel to the actual carrier in the recording:
    # analysis.json frequencies can be ~1 kHz off, which is a large
    # residual carrier for the Costas loop (0.25 cycles/symbol) - the
    # live band detector is accurate to one FFT bin, the pre-analysis is
    # not. Power-weighted centroid of the spectrum (the SDPSK hump is
    # symmetric around the carrier; the peak bin is not) over the first
    # 2 s at full rate (the band spans +/-1 MHz around the tuner, so no
    # decimation), window +/-6 kHz around the nominal.
    mm0 = np.memmap(iq, dtype=np.uint8, mode='r')
    n0 = min(len(mm0) // 2, 2 * FS)
    c0 = iq_to_complex(bytes(mm0[:n0*2]))
    sp = np.abs(np.fft.fftshift(np.fft.fft(c0))) ** 2
    fr = np.fft.fftshift(np.fft.fftfreq(n0, 1/FS))
    refined = []
    for ef in emitters:
        bb = ef - tuner
        m = (fr > bb - 6000) & (fr < bb + 6000)
        w = sp[m]
        cent = float((w * fr[m]).sum() / w.sum())
        refined.append(tuner + cent)
        if abs(cent - bb) > 100:
            print(f"  refined {ef/1e6:.5f} -> {(tuner+cent)/1e6:.5f} MHz "
                  f"({(cent-bb)/1e3:+.2f} kHz)")
    emitters = refined

    # channel state takes the absolute RF freq; _demod_channels rotates raw baseband by shift_hz
    chans = []
    for ef in emitters:
        st = new_channel_state('offline', f"{ef/1e3:.0f}k", ef)
        # exact per-channel rotator for THIS recording: raw baseband has DC
        # at the tuner freq, so shift = tuner - channel (new_channel_state's
        # own shift_hz assumes display center == ORBCOMM_CENTER_HZ)
        st['shift_hz'] = int(tuner - ef)
        chans.append((ef, st))

    mm = np.memmap(iq, dtype=np.uint8, mode='r')
    n = len(mm) // 2
    packets = []
    t0 = time.time()
    k = 0
    while k + CHUNK <= n:
        c = iq_to_complex(bytes(mm[k*2:(k+CHUNK)*2]))
        for ef, st in chans:
            cc = frequency_shift(c, st['shift_hz'], FS, st)
            for data in demod_batch(cc, st):
                hexs = bytes(data).hex()
                if hexs in st['seen']:
                    continue
                st['seen'].append(hexs)
                packets.append((ef, data, st))
        k += CHUNK
        if (k // CHUNK) % 40 == 0:
            print(f"  ... {k/FS:.0f}/{dur:.0f} s, {len(packets)} packets "
                  f"({time.time()-t0:.0f}s wall)", flush=True)
    # tail
    if k < n:
        c = iq_to_complex(bytes(mm[k*2:n*2]))
        for ef, st in chans:
            cc = frequency_shift(c, st['shift_hz'], FS, st)
            for data in demod_batch(cc, st):
                hexs = bytes(data).hex()
                if hexs not in st['seen']:
                    st['seen'].append(hexs)
                    packets.append((ef, data, st))
    print(f"done in {time.time()-t0:.0f}s wall: {len(packets)} unique packets")

    by_type = {}
    for ef, data, st in packets:
        t = PACKET_TYPES.get(data[0], f"0x{data[0]:02x}")
        by_type[t] = by_type.get(t, 0) + 1
    print("by type: " + ", ".join(f"{k}: {v}" for k, v in sorted(by_type.items())))
    # per-channel summary: sat id/name, channel label, last ephemeris
    for ef, st in chans:
        cl = channel_label(ef)
        print(f"  {ef/1e6:.5f} MHz: {st['packets']} pkts, {st['bad']} bad, "
              f"sat={st['sat_id']} {st['sat_name'] or ''} "
              f"ch={cl['channel'] if cl else '-'}"
              + (f" lat={st['lat']} lon={st['lon']} alt={round(st['alt']/1000,1) if st['alt'] else '?'}km"
                 f" az={st['az']} el={st['el']} utc={st['utc_time']}" if st['lat'] else ""))
    for ef, data, st in packets[:40]:
        t = PACKET_TYPES.get(data[0], '?')
        line = f"  {ef/1e6:.5f} MHz {t:10s} {bytes(data).hex()}"
        if data[0] == 0x65:
            name, norad = sat_name(data[3])
            line += f"  sat_id=0x{data[3]:02x} {name or ''} frame={int.from_bytes(data[6:10],'little')}"
        if data[0] == EPHEMERIS:
            try:
                eph = parse_ephemeris(bytes(data))
                line += f"  eph={json.dumps(eph)[:200]}"
            except Exception as e:
                line += f"  eph parse err {e}"
        print(line)


if __name__ == '__main__':
    main()
