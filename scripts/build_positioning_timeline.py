"""Matched GT, RAWX, NAV-SAT and UWB timeline for the positioning scene."""
import argparse
import json
import math
from pathlib import Path
import struct

import numpy as np

ROOT = Path(__file__).resolve().parents[1]


def read_observations(path, lo, hi):
    """Read checksum-verified NAV-SAT and RAWX epochs in a GPS time-of-week interval."""
    data = path.read_bytes()
    nav, raw = {}, {}
    week = leap = None
    cursor = 0
    while True:
        i = data.find(b'\xb5\x62', cursor)
        if i < 0 or i + 8 > len(data):
            break
        msg_class, msg_id, length = struct.unpack_from('<BBH', data, i + 2)
        end = i + 6 + length
        cursor = end + 2
        if (msg_class, msg_id) not in ((1, 53), (2, 21)) or cursor > len(data):
            continue
        payload = data[i + 6:end]
        tow = (struct.unpack_from('<I', payload)[0] / 1000 if msg_id == 53
               else struct.unpack_from('<d', payload)[0])
        if not lo <= tow <= hi:
            continue
        a = b = 0
        for value in data[i + 2:end]:
            a = (a + value) & 255
            b = (b + a) & 255
        if data[end:cursor] != bytes((a, b)):
            continue
        if msg_id == 53:
            sats = []
            for j in range(payload[5]):
                gn, sv, cno, el, az, _, flags = struct.unpack_from('<BBBbhhI', payload, 8 + j * 12)
                eph, quality = bool(flags & (1 << 11)), flags & 7
                if 10 <= el <= 90 and 0 <= az <= 360 and (cno > 0 or eph):
                    sats.append(dict(id=f'{gn}-{sv}', gnss=gn, sv=sv, az=az, el=el, cno=cno,
                                     eph=eph, orbit_source=(flags >> 8) & 7, quality=quality,
                                     nlos_candidate=eph and cno == 0 and quality <= 1))
            nav[round(tow)] = sats
        else:
            _, week, leap, count = struct.unpack_from('<dHbB', payload)
            ranges = {}
            for j in range(count):
                offset = 16 + j * 32
                distance = struct.unpack_from('<d', payload, offset)[0]
                if payload[offset + 30] & 1 and math.isfinite(distance) and 1e6 < distance < 5e7:
                    gn, sv = payload[offset + 20:offset + 22]
                    ranges.setdefault(f'{gn}-{sv}', round(distance, 3))
            raw[round(tow)] = ranges
    if week is None or not nav:
        raise ValueError(f'Missing RAWX or NAV-SAT epochs in {path.name} for {lo}–{hi}')
    return nav, raw, 315964800 + week * 604800 - leap


def build_timeline(uwb, ubx):
    nav, raw, base = read_observations(ubx, 374500, 374810)
    sample_times = np.array([sample[0] for sample in uwb['samples']])
    frames = []
    for tow, sats in sorted(nav.items()):
        utc = base + tow
        elapsed = utc - uwb['start_unix_s']
        if not 0 <= elapsed <= uwb['duration_s']:
            continue
        k = int(np.argmin(abs(sample_times - elapsed)))
        nearest = uwb['samples'][k]
        ranges = nearest[1:] if abs(nearest[0] - elapsed) < .55 else [None] * len(uwb['ids'])
        for sat in sats:
            sat['pseudorange_m'] = raw.get(tow, {}).get(sat['id'])
        frames.append(dict(utc=utc, t=round(elapsed, 3), position=uwb['positions'][k][:2],
                           satellites=sats, ranges=ranges))
    return dict(
        frames=frames, anchor=uwb['mapped_node'], anchors=uwb['mapped_nodes'], uwb_ids=uwb['ids'],
        source='2026-08-13 Honda UBX + bag + honda_2 RTK/INS',
        red_rule='NAV-SAT ephAvail = 1, elevation >= 10 deg, C/N0 = 0 and qualityInd <= 1. NLOS candidate, not verified blockage.',
        satellite_radius='display only; positions use receiver-reported azimuth/elevation',
        documentation='https://content.u-blox.com/sites/default/files/documents/u-blox-F9-HPG-1.51_InterfaceDescription_UBXDOC-963802114-13124.pdf',
    )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ubx', type=Path, default=Path(
        '/media/quintinumi/T9_4T/bag/2026-8-13/honda/2026_8_13_14_53_17.ubx'))
    args = parser.parse_args()
    uwb = json.loads((ROOT / 'assets/data/uwb.json').read_text())
    result = build_timeline(uwb, args.ubx)
    (ROOT / 'assets/data/positioning-timeline.json').write_text(json.dumps(result, separators=(',', ':')))
