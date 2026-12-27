"""Read and safely edit Creality CFS material metadata over its LAN channel.

Only modifyMaterial is sent; callers must enforce application-level permissions,
print tracking and mapping checks immediately before invoking the write.
"""
import hashlib
import json
import math
import re
import time
from urllib.parse import urlsplit

from websockets.sync.client import connect as ws_connect


class CfsError(Exception):
    pass


def endpoint(moonraker_url):
    parsed = urlsplit(moonraker_url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        raise CfsError('Invalid Moonraker URL')
    host = parsed.hostname
    return f"ws://{'[' + host + ']' if ':' in host else host}:9999/"


def _read(ws, required, timeout=5):
    result = {}
    deadline = time.monotonic() + timeout
    while not required.issubset(result):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CfsError('Printer did not provide complete status')
        frame = ws.recv(timeout=remaining)
        if frame == 'heart_beat':
            ws.send('ok')
            continue
        try:
            value = json.loads(frame)
        except (ValueError, TypeError):
            continue
        if isinstance(value, dict):
            result.update(value)
    return result


def connect(url):
    return ws_connect(endpoint(url), proxy=None, open_timeout=5, close_timeout=2, max_size=2**20)


def snapshot(ws):
    ws.send(json.dumps({'method': 'get', 'params': {'boxsInfo': 1, 'reqMaterials': 1}}))
    return _read(ws, {'boxsInfo', 'retMaterials', 'deviceState', 'feedState', 'cfsConnect'})


def select(snapshot_data, slot):
    if not re.fullmatch(r'[1-4][A-D]', slot):
        raise CfsError('Unknown slot')
    boxes = snapshot_data.get('boxsInfo', {}).get('materialBoxs')
    if not isinstance(boxes, list):
        raise CfsError('Invalid box status')
    # App box numbers are physical firmware IDs; do not silently renumber.
    matches = [b for b in boxes if isinstance(b, dict) and type(b.get('id')) is int and b.get('id') == int(slot[0]) and type(b.get('type')) is int and b.get('type') == 0]
    if len(matches) != 1:
        raise CfsError('CFS box unavailable or ambiguous')
    box = matches[0]
    slots = box.get('materials')
    if not isinstance(slots, list):
        raise CfsError('CFS slots unavailable')
    matches = [s for s in slots if isinstance(s, dict) and type(s.get('id')) is int and s.get('id') == ord(slot[1]) - ord('A')]
    if len(matches) != 1:
        raise CfsError('CFS slot unavailable or ambiguous')
    return box, matches[0]


def editable(data, slot):
    box, material = select(data, slot)
    if data.get('deviceState') != 0 or isinstance(data.get('deviceState'), bool):
        raise CfsError('Printer is not confirmed idle')
    if data.get('feedState') not in (0, 3, 14) or isinstance(data.get('feedState'), bool):
        raise CfsError('Feeder state is unknown or moving')
    if data.get('cfsConnect') != 1 or isinstance(data.get('cfsConnect'), bool) or type(box.get('state')) is not int or box.get('state') != 1:
        raise CfsError('CFS is disconnected')
    if material.get('state') != 1 or isinstance(material.get('state'), bool):
        raise CfsError('Slot is empty, RFID protected, or unavailable')
    return material


def profiles(data):
    entries = data.get('retMaterials')
    if not isinstance(entries, list):
        raise CfsError('Material library unavailable')
    result = []
    for item in entries:
        try:
            base, kv = item['base'], item['kvParam']
            ident, vendor, kind, name = (base[k] for k in ('id', 'brand', 'meterialType', 'name'))
            low, high, pressure = float(base['minTemp']), float(base['maxTemp']), float(kv['pressure_advance'])
            if not all(isinstance(x, str) and x.strip() for x in (ident, vendor, kind, name)) or not all(math.isfinite(x) for x in (low, high, pressure)) or not (0 < low <= high <= 500 and 0 <= pressure <= 10):
                continue
            result.append({'rfid': ident, 'vendor': vendor, 'type': kind, 'name': name, 'minTemp': low, 'maxTemp': high, 'pressure': pressure})
        except (KeyError, TypeError, ValueError):
            continue
    return [p for p in result if sum(x['rfid'] == p['rfid'] for x in result) == 1]


def target(data, slot, profile_id, color):
    editable(data, slot)
    if not isinstance(color, str) or not re.fullmatch(r'#[0-9a-fA-F]{6}', color):
        raise CfsError('Spool color must be a single RGB color')
    found = [p for p in profiles(data) if p['rfid'] == profile_id]
    if len(found) != 1:
        raise CfsError('Material profile unavailable or ambiguous')
    return {'boxId': int(slot[0]), 'id': ord(slot[1]) - ord('A'), **found[0], 'color': '#0' + color[1:].lower()}


def matches(material, desired):
    for key in ('rfid', 'vendor', 'type', 'name', 'color', 'minTemp', 'maxTemp', 'pressure'):
        a, b = material.get(key), desired[key]
        if key in ('minTemp', 'maxTemp', 'pressure'):
            try:
                if not math.isclose(float(a), float(b), abs_tol=1e-7): return False
            except (ValueError, TypeError): return False
        elif str(a).lower() != str(b).lower(): return False
    return True


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def send(ws, desired):
    ws.send(json.dumps({'method': 'set', 'params': {'modifyMaterial': desired}}))
