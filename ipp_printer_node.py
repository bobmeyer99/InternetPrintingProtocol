'''IPP printers: protocol helpers and the printer node.

Talks IPP (RFC 8010/8011, PWG 5100.13) over HTTP with Get-Printer-Attributes.
Read-only: the plugin never prints and never changes anything on a printer.
Settings, discovery and polling live in ipp_manager.py.
'''
import ipaddress
import json
import re
import socket
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests
import udi_interface

LOGGER = udi_interface.LOGGER

MDNS_TYPES = ('_ipp._tcp', '_ipps._tcp', '_printer._tcp', '_pdl-datastream._tcp')
IPP_PATHS = ('/ipp/print', '/ipp/printer', '/ipp', '/printer', '/')
IPP_PORT = 631
LOW_PCT = 10        # a supply or paper tray at or below this percent counts as low
MAX_SCAN = 1024     # never scan more addresses than this in one network

REQUESTED = (
    'printer-state', 'printer-state-reasons', 'printer-state-message',
    'printer-is-accepting-jobs', 'queued-job-count',
    'marker-names', 'marker-types', 'marker-levels', 'marker-low-levels',
    'marker-high-levels', 'marker-colors', 'printer-input-tray',
    'printer-alert-description', 'printer-make-and-model', 'printer-name',
    'printer-info', 'printer-uuid', 'printer-dns-sd-name',
)

SUPPLY_LOW = ('toner-low', 'marker-supply-low', 'developer-low')
SUPPLY_EMPTY = ('toner-empty', 'marker-supply-empty', 'developer-empty')
PAPER_LOW = ('media-low',)
PAPER_EMPTY = ('media-empty', 'media-needed')
DOOR = ('door-open', 'cover-open', 'interlock-open')
JAM = ('media-jam',)
WASTE = ('marker-waste-almost-full', 'marker-waste-full')
OFFLINE = ('offline', 'shutdown')
KNOWN = set(SUPPLY_LOW + SUPPLY_EMPTY + PAPER_LOW + PAPER_EMPTY + DOOR + JAM + WASTE + OFFLINE)


# ----------------------------------------------------------------------------
# IPP encode / decode
# ----------------------------------------------------------------------------
def _attr(tag, name, value):
    n = name.encode('utf-8')
    v = value.encode('utf-8')
    return struct.pack('>BH', tag, len(n)) + n + struct.pack('>H', len(v)) + v


def build_request(uri, rid=1, requested=REQUESTED):
    '''IPP 2.0 Get-Printer-Attributes (operation 0x000B) for the named attributes.'''
    body = struct.pack('>BBHI', 2, 0, 0x000B, rid) + bytes([1])
    body += _attr(0x47, 'attributes-charset', 'utf-8')
    body += _attr(0x48, 'attributes-natural-language', 'en')
    body += _attr(0x45, 'printer-uri', uri)
    for i, a in enumerate(requested):
        body += _attr(0x44, 'requested-attributes' if i == 0 else '', a)
    return body + bytes([3])


def _dec(tag, v):
    if tag in (0x21, 0x23):
        return struct.unpack('>i', v)[0] if len(v) == 4 else None
    if tag == 0x22:
        return bool(v[0]) if v else False
    if tag == 0x33 and len(v) == 8:
        return struct.unpack('>ii', v)
    if tag == 0x32 and len(v) == 9:
        return struct.unpack('>iib', v)
    if tag in (0x10, 0x12, 0x13, 0x34, 0x37):
        return None          # out-of-band values and collection delimiters
    if tag == 0x31:
        return v.hex()
    return v.decode('utf-8', 'replace')


def parse_response(data):
    '''Returns (status_code, {attribute: [values]}) for the printer-attributes group.'''
    if len(data) < 9:
        raise ValueError('short IPP reply')
    status = struct.unpack('>H', data[2:4])[0]
    n = len(data)
    i = 8
    group = None
    cur = None
    out = {}
    while i < n:
        t = data[i]
        i += 1
        if t == 0x03:
            break
        if t <= 0x05:
            group = t
            cur = None
            continue
        if i + 2 > n:
            raise ValueError('truncated IPP reply')
        nl = struct.unpack('>H', data[i:i + 2])[0]
        i += 2
        name = data[i:i + nl].decode('utf-8', 'replace')
        i += nl
        if i + 2 > n:
            raise ValueError('truncated IPP reply')
        vl = struct.unpack('>H', data[i:i + 2])[0]
        i += 2
        if i + vl > n:
            raise ValueError('truncated IPP reply')
        v = data[i:i + vl]
        i += vl
        if group != 4:
            continue
        if nl:
            cur = name
            out[cur] = []
        if cur is None:
            continue
        out[cur].append(_dec(t, v))
    return status, out


def _list(attrs, name):
    return [v for v in attrs.get(name, []) if v is not None]


def _first(attrs, name, default=None):
    for v in attrs.get(name, []):
        if v is not None:
            return v
    return default


def _int(s):
    try:
        return int(str(s).strip())
    except (TypeError, ValueError):
        return None


# ----------------------------------------------------------------------------
# Interpreting what a printer reports
# ----------------------------------------------------------------------------
def parse_reasons(values):
    '''{reason: severity}; the -report/-warning/-error suffix is split off (None if absent).'''
    out = {}
    for raw in values:
        r = str(raw).strip().lower()
        if not r or r == 'none':
            continue
        sev = None
        for suffix in ('report', 'warning', 'error'):
            if r.endswith('-' + suffix):
                sev = suffix
                r = r[:-(len(suffix) + 1)]
                break
        out[r] = sev
    return out


def colour_of(name, hexcolor):
    '''K, C, M or Y from a marker name (preferred) or its #rrggbb colour; None if unclear.'''
    for t in re.split('[^a-z]+', (name or '').lower()):
        if t in ('black', 'bk', 'k'):
            return 'K'
        if t in ('cyan', 'c'):
            return 'C'
        if t in ('magenta', 'm'):
            return 'M'
        if t in ('yellow', 'y'):
            return 'Y'
    m = re.match('#?([0-9a-fA-F]{2})([0-9a-fA-F]{2})([0-9a-fA-F]{2})', str(hexcolor or '').strip())
    if m:
        key = tuple(int(x, 16) >= 128 for x in m.groups())
        return {(False, False, False): 'K', (False, True, True): 'C',
                (True, False, True): 'M', (True, True, False): 'Y'}.get(key)
    return None


def parse_supplies(attrs):
    '''One dict per marker: colour, level (percent or None), low threshold, supply (toner/ink).'''
    names = _list(attrs, 'marker-names')
    types = _list(attrs, 'marker-types')
    levels = _list(attrs, 'marker-levels')
    lows = _list(attrs, 'marker-low-levels')
    highs = _list(attrs, 'marker-high-levels')
    colors = _list(attrs, 'marker-colors')
    out = []
    for i in range(max(len(names), len(types), len(levels))):
        typ = str(types[i]).lower() if i < len(types) else ''
        supply = (not typ) or (('toner' in typ or 'ink' in typ) and 'waste' not in typ)
        lvl = levels[i] if i < len(levels) else None
        low = lows[i] if i < len(lows) else None
        high = highs[i] if i < len(highs) else None
        if not isinstance(lvl, int) or lvl < 0:
            lvl = None
        if not isinstance(low, int) or low <= 0:
            low = None
        if isinstance(high, int) and high > 0 and high != 100:
            if lvl is not None:
                lvl = lvl * 100.0 / high
            if low is not None:
                low = low * 100.0 / high
        if lvl is not None:
            lvl = int(max(0, min(100, round(lvl))))
        name = str(names[i]) if i < len(names) else ''
        color = colors[i] if i < len(colors) else ''
        out.append({'name': name, 'supply': supply, 'level': lvl, 'low': low,
                    'color': colour_of(name, color)})
    return out


def _trays(attrs):
    out = []
    for s in _list(attrs, 'printer-input-tray'):
        d = {}
        for part in str(s).split(';'):
            k, _sep, v = part.partition('=')
            if k.strip():
                d[k.strip().lower()] = v.strip()
        out.append(d)
    return out


def paper_status(attrs, reasons):
    '''0 OK, 1 Low, 2 Empty. State reasons win; tray levels are used only when they are real.'''
    if any(r in PAPER_EMPTY for r in reasons):
        return 2
    if any(r in PAPER_LOW for r in reasons):
        return 1
    pcts = []
    for t in _trays(attrs):
        if 'manual' in t.get('type', '').lower():
            continue
        lvl = _int(t.get('level'))
        if lvl is None or lvl < 0:
            continue
        if t.get('unit', '').lower() == 'percent':
            pcts.append(lvl)
            continue
        cap = _int(t.get('maxcapacity'))
        if cap and cap > 0:
            pcts.append(lvl * 100.0 / cap)
        elif lvl == 0:
            pcts.append(0)
    if pcts:
        if all(p <= 0 for p in pcts):
            return 2
        if all(p <= LOW_PCT for p in pcts):
            return 1
    return 0


def identity(attrs):
    u = str(_first(attrs, 'printer-uuid', '') or '').strip().lower()
    if u.startswith('urn:uuid:'):
        u = u[9:]
    name = ''
    for k in ('printer-dns-sd-name', 'printer-make-and-model', 'printer-info', 'printer-name'):
        v = str(_first(attrs, k, '') or '').strip()
        if v:
            name = v
            break
    return {'uuid': u, 'name': name,
            'model': str(_first(attrs, 'printer-make-and-model', '') or '').strip()}


def interpret(attrs):
    '''Turn a Get-Printer-Attributes reply into the values the node shows.

    state: 1 Idle, 2 Printing, 3 Stopped, 4 Sleeping.
    err: 0 None, 1 Low Toner/Ink, 2 Out of Toner/Ink, 3 Low Paper, 4 Out of Paper,
    5 Door Open, 6 Paper Jam, 7 Offline, 8 Needs Attention, 9 Waste Full.
    levels: {colour: percent or None}; a colour is absent when the printer has no such marker.'''
    st = _first(attrs, 'printer-state')
    reasons = parse_reasons(_list(attrs, 'printer-state-reasons'))
    alerts = [str(a).strip() for a in _list(attrs, 'printer-alert-description') if str(a).strip()]
    msg = str(_first(attrs, 'printer-state-message', '') or '').strip()
    text = alerts[0] if alerts else msg
    sleeping = ('sleep' in (' '.join(alerts) + ' ' + msg).lower()
                or any('sleep' in r for r in reasons))
    if st == 5:
        state = 3
    elif st == 4:
        state = 2
    elif sleeping:
        state = 4
    else:
        state = 1
    levels = {}
    low = False
    empty = False
    for s in parse_supplies(attrs):
        if not s['supply']:
            continue
        lv = s['level']
        if s['color'] and s['color'] not in levels:
            levels[s['color']] = lv
        if lv is not None:
            thr = s['low'] if s['low'] is not None else LOW_PCT
            if lv == 0:
                empty = True
            elif lv <= thr:
                low = True
    low = low or any(r in SUPPLY_LOW for r in reasons)
    empty = empty or any(r in SUPPLY_EMPTY for r in reasons)
    paper = paper_status(attrs, reasons)
    door = any(r in DOOR for r in reasons)
    jam = any(r in JAM for r in reasons)
    waste = any(r in WASTE for r in reasons)
    offline = any(r in OFFLINE for r in reasons)
    attention = any(sev == 'error' and r not in KNOWN for r, sev in reasons.items())
    err = 0
    if jam:
        err = 6
    elif door:
        err = 5
    elif empty:
        err = 2
    elif paper == 2:
        err = 4
    elif waste:
        err = 9
    elif offline:
        err = 7
    elif attention:
        err = 8
    elif low:
        err = 1
    elif paper == 1:
        err = 3
    jobs = _first(attrs, 'queued-job-count')
    return {
        'state': state,
        'printing': st == 4,
        'text': text,
        'low_toner': low or empty,
        'low_paper': paper >= 1,
        'door_open': door,
        'jam': jam,
        'err': err,
        'paper': paper,
        'levels': levels,
        'jobs': jobs if isinstance(jobs, int) and jobs >= 0 else 0,
        'accepting': _first(attrs, 'printer-is-accepting-jobs') is not False,
    }


# ----------------------------------------------------------------------------
# Talking to a printer
# ----------------------------------------------------------------------------
def query(host, port=IPP_PORT, path='/ipp/print', scheme='ipp', timeout=5.0):
    '''One Get-Printer-Attributes request. Returns the attribute dict, or None on any failure.'''
    path = '/' + str(path or '').lstrip('/')
    uri = '%s://%s:%d%s' % (scheme, host, port, path)
    url = '%s://%s:%d%s' % ('https' if scheme == 'ipps' else 'http', host, port, path)
    try:
        if scheme == 'ipps':
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        r = requests.post(url, data=build_request(uri), timeout=timeout, verify=False,
                          headers={'Content-Type': 'application/ipp'})
        if r.status_code != 200:
            return None
        status, attrs = parse_response(r.content)
        if status >= 0x0100:
            return None
        return attrs
    except Exception as ex:
        LOGGER.debug('IPP %s: %s', uri, ex)
        return None


def is_printer(attrs):
    return bool(attrs) and ('printer-state' in attrs or 'printer-make-and-model' in attrs)


def probe(cand, timeout=4.0):
    '''Try the usual IPP paths on one candidate. Returns (path, attrs) or None.'''
    paths = []
    first = cand.get('path') or ''
    for p in ([first] if first else []) + list(IPP_PATHS):
        p = '/' + p.lstrip('/')
        if p not in paths:
            paths.append(p)
    for p in paths:
        attrs = query(cand['host'], cand['port'], p, cand['scheme'], timeout)
        if is_printer(attrs):
            return p, attrs
    return None


# ----------------------------------------------------------------------------
# Finding printers
# ----------------------------------------------------------------------------
def _truthy(v, default=True):
    if v is None or str(v).strip() == '':
        return default
    return str(v).strip().lower() not in ('no', 'false', '0', 'off', 'n')


def parse_targets(text):
    '''Typed printer addresses: ip, ip:port, ip/path or ipp://ip:port/path, comma separated.'''
    out = []
    raw = str(text or '').replace(chr(10), ',').replace(';', ',')
    for tok in raw.split(','):
        tok = tok.strip()
        if not tok:
            continue
        m = re.match('^(?:(ipps?)://)?([A-Za-z0-9._-]+)(?::([0-9]+))?(/[^ ]*)?$', tok)
        if not m:
            LOGGER.warning('Ignoring printer address that cannot be read: %s', tok)
            continue
        out.append({'host': m.group(2), 'port': int(m.group(3) or IPP_PORT),
                    'path': m.group(4) or '', 'scheme': m.group(1) or 'ipp', 'manual': True})
    return out


def local_net():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(('192.0.2.1', 9))
            ip = s.getsockname()[0]
        finally:
            s.close()
        return ipaddress.ip_network(ip + '/24', strict=False)
    except Exception:
        return None


def scan_targets(spec, own=None):
    '''Host addresses to scan: the listed CIDR ranges, or the eisy's own /24.'''
    nets = []
    for tok in str(spec or '').replace(';', ',').replace(' ', ',').split(','):
        if not tok.strip():
            continue
        try:
            nets.append(ipaddress.ip_network(tok.strip(), strict=False))
        except ValueError:
            LOGGER.warning('Ignoring scan network that cannot be read: %s', tok)
    if not nets:
        n = own or local_net()
        if n:
            nets.append(n)
    hosts = []
    for n in nets:
        if n.version != 4:
            continue
        if n.num_addresses > MAX_SCAN:
            LOGGER.warning('Scan network %s is too large (limit %d addresses); skipped', n, MAX_SCAN)
            continue
        hosts.extend(str(h) for h in n.hosts())
    return hosts


def scan_open(hosts, port=IPP_PORT, timeout=0.7, workers=64):
    '''Addresses that accept a TCP connection on the printing port.'''
    def one(ip):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect((ip, port))
            return ip
        except OSError:
            return None
        finally:
            s.close()
    if not hosts:
        return []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return [ip for ip in ex.map(one, hosts) if ip]


_IP_RE = re.compile('(?:[0-9]{1,3}[.]){3}[0-9]{1,3}')
_WORDS = ('_ipp', 'printer', 'pdl-datastream', 'airprint')


def _ips(text):
    out = []
    for m in _IP_RE.findall(text):
        parts = [int(x) for x in m.split('.')]
        if any(p > 255 for p in parts):
            continue
        if parts[0] in (0, 127) or (parts[0] == 169 and parts[1] == 254):
            continue
        if m not in out:
            out.append(m)
    return out


def _ips_of(obj, text):
    if isinstance(obj, dict):
        for k in ('addresses', 'address', 'ip', 'ipv4', 'host_ip'):
            if k in obj:
                found = _ips(json.dumps(obj[k], default=str))
                if found:
                    return found
    return _ips(text)


def _stype(obj):
    for k in ('service_type', 'type', 'service', 'stype'):
        if isinstance(obj.get(k), str):
            return obj[k].lower()
    return ''


def _add_candidate(obj, text, ips, out):
    stype = _stype(obj)
    is_ipp = stype.startswith('_ipp')
    port, scheme, path = IPP_PORT, 'ipp', ''
    if is_ipp:
        scheme = 'ipps' if stype.startswith('_ipps') else 'ipp'
        p = obj.get('port')
        if isinstance(p, int) and 0 < p < 65536:
            port = p
        txt = obj.get('txt')
        if isinstance(txt, dict) and isinstance(txt.get('rp'), str) and txt['rp'].strip('/'):
            path = '/' + txt['rp'].strip('/')
    out.append({'host': ips[0], 'port': port, 'path': path, 'scheme': scheme,
                'manual': False, 'ipp': is_ipp})


def _walk(obj, out):
    if not isinstance(obj, (dict, list, tuple)):
        return False
    if isinstance(obj, dict) and _stype(obj):
        text = json.dumps(obj, default=str).lower()
        ips = _ips_of(obj, text)
        if ips and any(w in text for w in _WORDS):
            _add_candidate(obj, text, ips, out)
            return True
    children = list(obj.values()) if isinstance(obj, dict) else list(obj)
    found = False
    for ch in children:
        if _walk(ch, out):
            found = True
    if found or not isinstance(obj, dict):
        return found
    text = json.dumps(obj, default=str).lower()
    if not any(w in text for w in _WORDS):
        return False
    ips = _ips_of(obj, text)
    if not ips:
        return False
    _add_candidate(obj, text, ips, out)
    return True


def extract_mdns(results):
    '''Printer candidates (one per IPv4 address) from an mDNS result of unconfirmed shape.
    An _ipp entry, which carries the port and path, wins over a _printer/_pdl entry.'''
    found = []
    _walk(results, found)
    found.sort(key=lambda c: 0 if c['ipp'] else 1)
    out = []
    seen = set()
    for c in found:
        if c['host'] in seen:
            continue
        seen.add(c['host'])
        out.append({k: c[k] for k in ('host', 'port', 'path', 'scheme', 'manual')})
    return out


# ----------------------------------------------------------------------------
# Node
# ----------------------------------------------------------------------------
class PrinterNode(udi_interface.Node):
    id = 'printer'
    drivers = [
        {'driver': 'ST', 'value': 0, 'uom': 25},
        {'driver': 'PSTATE', 'value': 0, 'uom': 25},
        {'driver': 'PRINTING', 'value': 0, 'uom': 25},
        {'driver': 'LOW_TONER', 'value': 0, 'uom': 25},
        {'driver': 'LOW_PAPER', 'value': 0, 'uom': 25},
        {'driver': 'DOOR_OPEN', 'value': 0, 'uom': 25},
        {'driver': 'JAM', 'value': 0, 'uom': 25},
        {'driver': 'ERR', 'value': 0, 'uom': 25},
        {'driver': 'INK_K', 'value': -1, 'uom': 51},
        {'driver': 'INK_C', 'value': -1, 'uom': 51},
        {'driver': 'INK_M', 'value': -1, 'uom': 51},
        {'driver': 'INK_Y', 'value': -1, 'uom': 51},
        {'driver': 'PAPER', 'value': 0, 'uom': 25},
        {'driver': 'JOBS', 'value': 0, 'uom': 56},
        {'driver': 'ACCEPTING', 'value': 1, 'uom': 25},
    ]
    LEVEL_DRIVERS = (('K', 'INK_K'), ('C', 'INK_C'), ('M', 'INK_M'), ('Y', 'INK_Y'))

    def __init__(self, polyglot, primary, address, name, manager, pid):
        super().__init__(polyglot, primary, address, name)
        self.manager = manager
        self.pid = pid
        self._started = time.monotonic()
        self._last_force = float('-inf')

    def _force_due(self):
        now = time.monotonic()
        force = now - self._started < 120 or now - self._last_force >= 300
        if force:
            self._last_force = now
        return force

    def set_offline(self):
        force = self._force_due()
        self.setDriver('ST', 0, force=force)
        self.setDriver('PSTATE', 0, text='Offline', force=force)
        self.setDriver('PRINTING', 0, force=force)
        self._last_force = float('-inf')

    def apply(self, r):
        force = self._force_due()
        self.setDriver('ST', 1, force=force)
        self.setDriver('PSTATE', r['state'], text=r['text'] or None, force=force)
        self.setDriver('PRINTING', 1 if r['printing'] else 0, force=force)
        self.setDriver('LOW_TONER', 1 if r['low_toner'] else 0, force=force)
        self.setDriver('LOW_PAPER', 1 if r['low_paper'] else 0, force=force)
        self.setDriver('DOOR_OPEN', 1 if r['door_open'] else 0, force=force)
        self.setDriver('JAM', 1 if r['jam'] else 0, force=force)
        self.setDriver('ERR', r['err'], force=force)
        for colour, drv in self.LEVEL_DRIVERS:
            lv = r['levels'].get(colour)
            if lv is not None:
                self.setDriver(drv, lv, force=force)
            elif colour in r['levels']:
                self.setDriver(drv, -1, text='Unknown', force=force)
            else:
                self.setDriver(drv, -1, text='Not present', force=force)
        self.setDriver('PAPER', r['paper'], force=force)
        self.setDriver('JOBS', r['jobs'], force=force)
        self.setDriver('ACCEPTING', 1 if r['accepting'] else 0, force=force)

    def refresh(self, command=None):
        self._last_force = float('-inf')
        threading.Thread(target=self.manager.poll_one, args=(self.pid,), daemon=True).start()

    commands = {'REFRESH': refresh}
