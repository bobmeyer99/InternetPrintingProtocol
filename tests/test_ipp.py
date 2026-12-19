import json
import os
import struct
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ipp_printer_node as ipp  # noqa: E402
import ipp_manager as mm  # noqa: E402


def enc(tag, name, val):
    n = name.encode()
    return struct.pack('>BH', tag, len(n)) + n + struct.pack('>H', len(val)) + val


def i32(n):
    return struct.pack('>i', n)


def multi(tag, name, vals):
    '''One attribute with several values: only the first carries the name.'''
    return [(tag, name if i == 0 else '', v) for i, v in enumerate(vals)]


def reply(items, status=0, extra_group5=()):
    b = struct.pack('>BBHI', 2, 0, status, 1) + bytes([1])
    b += enc(0x47, 'attributes-charset', b'utf-8') + enc(0x48, 'attributes-natural-language', b'en')
    b += bytes([4])
    for it in items:
        b += enc(*it)
    if extra_group5:
        b += bytes([5])
        for it in extra_group5:
            b += enc(*it)
    return b + bytes([3])


UUID = 'urn:uuid:e3248000-80ce-11db-8000-f0a654d37564'
TRAY = (b'type=other;mediafeed=279400;mediaxfeed=215900;maxcapacity=250;level=-3;status=0;'
        b'name=AUTO;index=1;unit=sheets;')

BROTHER = [
    (0x23, 'printer-state', i32(3)),
    (0x44, 'printer-state-reasons', b'none'),
    (0x41, 'printer-alert-description', b'Sleep'),
    (0x22, 'printer-is-accepting-jobs', bytes([1])),
    (0x21, 'queued-job-count', i32(0)),
    (0x42, 'marker-names', b'BK'),
    (0x44, 'marker-types', b'toner'),
    (0x21, 'marker-levels', i32(50)),
    (0x21, 'marker-low-levels', i32(16)),
    (0x21, 'marker-high-levels', i32(100)),
    (0x41, 'marker-colors', b'#000000'),
    (0x45, 'printer-uuid', UUID.encode()),
    (0x41, 'printer-dns-sd-name', b'Brother HL-L2325DW'),
    (0x41, 'printer-make-and-model', b'Brother HL-L2325DW'),
    (0x30, 'printer-input-tray', TRAY),
    (0x34, 'media-col-ready', b''),
    (0x4a, '', b'media-size'), (0x34, '', b''), (0x4a, '', b'x-dimension'), (0x21, '', i32(21590)),
    (0x37, '', b''), (0x37, '', b''),
]


def attrs_of(items, **kw):
    status, attrs = ipp.parse_response(reply(items, **kw))
    assert status < 0x100
    return attrs


def replace(items, name, new):
    out = [it for it in items if it[1] != name]
    return out + new


class TestProtocol(unittest.TestCase):
    def test_request_encoding(self):
        b = ipp.build_request('ipp://1.2.3.4:631/ipp/print', rid=7, requested=('a-one', 'b-two'))
        self.assertEqual(b[:8], struct.pack('>BBHI', 2, 0, 0x000B, 7))
        self.assertEqual(b[8], 1)
        self.assertEqual(b[-1], 3)
        self.assertIn(b'printer-uri', b)
        self.assertIn(b'ipp://1.2.3.4:631/ipp/print', b)
        # second requested value has an empty name (additional value of the same attribute)
        tail = enc(0x44, 'requested-attributes', b'a-one') + enc(0x44, '', b'b-two') + bytes([3])
        self.assertTrue(b.endswith(tail))

    def test_parse_brother_like(self):
        a = attrs_of(BROTHER)
        self.assertEqual(a['printer-state'], [3])
        self.assertEqual(a['marker-levels'], [50])
        self.assertEqual(a['printer-is-accepting-jobs'], [True])
        self.assertTrue(ipp.is_printer(a))
        # collection members did not become top-level attributes
        self.assertNotIn('x-dimension', a)
        self.assertNotIn('media-size', a)

    def test_unsupported_group_ignored_and_errors(self):
        a = attrs_of(BROTHER, extra_group5=[(0x10, 'bogus-attribute', b'')])
        self.assertNotIn('bogus-attribute', a)
        with self.assertRaises(ValueError):
            ipp.parse_response(reply(BROTHER)[:-30])
        with self.assertRaises(ValueError):
            ipp.parse_response(b'abc')

    def test_identity(self):
        ident = ipp.identity(attrs_of(BROTHER))
        self.assertEqual(ident['uuid'], 'e3248000-80ce-11db-8000-f0a654d37564')
        self.assertEqual(ident['name'], 'Brother HL-L2325DW')


class TestInterpret(unittest.TestCase):
    def test_brother_asleep(self):
        r = ipp.interpret(attrs_of(BROTHER))
        self.assertEqual(r['state'], 4)
        self.assertEqual(r['text'], 'Sleep')
        self.assertFalse(r['printing'])
        self.assertFalse(r['low_toner'])
        self.assertFalse(r['low_paper'])
        self.assertEqual(r['err'], 0)
        self.assertEqual(r['paper'], 0)
        self.assertEqual(r['levels'], {'K': 50})
        self.assertEqual(r['jobs'], 0)
        self.assertTrue(r['accepting'])

    def test_idle_without_alert(self):
        items = replace(BROTHER, 'printer-alert-description', [])
        self.assertEqual(ipp.interpret(attrs_of(items))['state'], 1)

    def test_printing_and_stopped(self):
        r = ipp.interpret(attrs_of(replace(BROTHER, 'printer-state', [(0x23, 'printer-state', i32(4))])))
        self.assertEqual(r['state'], 2)
        self.assertTrue(r['printing'])
        r = ipp.interpret(attrs_of(replace(BROTHER, 'printer-state', [(0x23, 'printer-state', i32(5))])))
        self.assertEqual(r['state'], 3)

    def reasons(self, *rs):
        items = [it for it in BROTHER if it[1] != 'printer-state-reasons']
        new = multi(0x44, 'printer-state-reasons', [r.encode() for r in rs])
        return ipp.interpret(attrs_of(items + new))

    def test_reasons(self):
        r = self.reasons('toner-low-warning')
        self.assertTrue(r['low_toner'])
        self.assertEqual(r['err'], 1)
        r = self.reasons('toner-empty-error')
        self.assertTrue(r['low_toner'])
        self.assertEqual(r['err'], 2)
        r = self.reasons('media-jam-error')
        self.assertTrue(r['jam'])
        self.assertEqual(r['err'], 6)
        r = self.reasons('door-open')
        self.assertTrue(r['door_open'])
        self.assertEqual(r['err'], 5)
        r = self.reasons('media-low-report')
        self.assertTrue(r['low_paper'])
        self.assertEqual((r['paper'], r['err']), (1, 3))
        r = self.reasons('media-empty-error')
        self.assertEqual((r['paper'], r['err']), (2, 4))
        r = self.reasons('marker-waste-full-error')
        self.assertEqual(r['err'], 9)
        r = self.reasons('offline-report')
        self.assertEqual(r['err'], 7)
        r = self.reasons('fuser-over-temp-error')
        self.assertEqual(r['err'], 8)
        r = self.reasons('paused')
        self.assertEqual(r['err'], 0)

    def test_several_reasons_most_serious_wins(self):
        r = self.reasons('toner-low-warning', 'media-jam-error', 'door-open-error')
        self.assertTrue(r['jam'] and r['door_open'] and r['low_toner'])
        self.assertEqual(r['err'], 6)

    def test_low_level_from_numbers(self):
        items = replace(BROTHER, 'marker-levels', [(0x21, 'marker-levels', i32(15))])
        r = ipp.interpret(attrs_of(items))     # 15 <= low-level 16
        self.assertTrue(r['low_toner'])
        self.assertEqual(r['err'], 1)
        items = replace(BROTHER, 'marker-levels', [(0x21, 'marker-levels', i32(0))])
        r = ipp.interpret(attrs_of(items))
        self.assertEqual(r['err'], 2)
        items = [it for it in BROTHER if it[1] != 'marker-low-levels']
        items = replace(items, 'marker-levels', [(0x21, 'marker-levels', i32(10))])
        self.assertTrue(ipp.interpret(attrs_of(items))['low_toner'])    # default 10 percent

    def test_color_printer(self):
        markers = (('Black Toner', 'toner', 80, '#000000'),
                   ('Cyan Toner', 'toner', 60, '#00ffff'),
                   ('M', 'toner', -2, '#ff00ff'),
                   ('', 'toner', 5, '#ffff00'),
                   ('Waste Toner Box', 'waste-toner', 90, '#000000'))
        items = [it for it in BROTHER if not it[1].startswith('marker-')]
        items += multi(0x42, 'marker-names', [m[0].encode() for m in markers])
        items += multi(0x44, 'marker-types', [m[1].encode() for m in markers])
        items += multi(0x21, 'marker-levels', [i32(m[2]) for m in markers])
        items += multi(0x41, 'marker-colors', [m[3].encode() for m in markers])
        r = ipp.interpret(attrs_of(items))
        self.assertEqual(r['levels'], {'K': 80, 'C': 60, 'M': None, 'Y': 5})
        self.assertTrue(r['low_toner'])         # yellow at 5 percent
        self.assertEqual(r['err'], 1)

    def test_scaled_levels(self):
        items = replace(BROTHER, 'marker-levels', [(0x21, 'marker-levels', i32(500))])
        items = replace(items, 'marker-high-levels', [(0x21, 'marker-high-levels', i32(1000))])
        items = replace(items, 'marker-low-levels', [(0x21, 'marker-low-levels', i32(100))])
        r = ipp.interpret(attrs_of(items))
        self.assertEqual(r['levels'], {'K': 50})
        self.assertFalse(r['low_toner'])

    def test_paper_from_trays(self):
        def tray(level, cap=250, typ='sheetFeedAutoNonRemovableTray'):
            return ('type=%s;maxcapacity=%d;level=%d;unit=sheets;' % (typ, cap, level)).encode()
        base = [it for it in BROTHER if it[1] != 'printer-input-tray']
        r = ipp.interpret(attrs_of(base + [(0x30, 'printer-input-tray', tray(0))]))
        self.assertEqual(r['paper'], 2)
        r = ipp.interpret(attrs_of(base + [(0x30, 'printer-input-tray', tray(10))]))
        self.assertEqual(r['paper'], 1)
        r = ipp.interpret(attrs_of(base + [(0x30, 'printer-input-tray', tray(200))]))
        self.assertEqual(r['paper'], 0)
        # unknown level (-3) and an empty manual tray must not count
        r = ipp.interpret(attrs_of(base + [(0x30, 'printer-input-tray', tray(-3)),
                                           (0x30, '', tray(0, 1, 'sheetFeedManual'))]))
        self.assertEqual(r['paper'], 0)

    def test_not_accepting_and_jobs(self):
        items = replace(BROTHER, 'printer-is-accepting-jobs', [(0x22, 'printer-is-accepting-jobs', bytes([0]))])
        items = replace(items, 'queued-job-count', [(0x21, 'queued-job-count', i32(3))])
        r = ipp.interpret(attrs_of(items))
        self.assertFalse(r['accepting'])
        self.assertEqual(r['jobs'], 3)


class TestFinding(unittest.TestCase):
    MDNS = {'results': [
        {'service_type': '_ipp._tcp', 'instance': 'Brother HL-L2325DW', 'host': 'brw.local', 'port': 631,
         'addresses': ['192.168.0.140'], 'txt': {'rp': 'ipp/print', 'ty': 'Brother HL-L2325DW'}},
        {'service_type': '_pdl-datastream._tcp', 'instance': 'Brother HL-L2325DW', 'host': 'brw.local',
         'port': 9100, 'addresses': ['192.168.0.140'], 'txt': {'ty': 'Brother HL-L2325DW'}},
        {'service_type': '_printer._tcp', 'instance': 'Other', 'host': 'x.local', 'port': 515,
         'addresses': ['192.168.0.77'], 'txt': {}},
        {'service_type': '_http._tcp', 'instance': 'Camera', 'host': 'cam.local', 'port': 80,
         'addresses': ['192.168.0.50'], 'txt': {}},
    ]}

    def test_extract_mdns(self):
        c = ipp.extract_mdns(self.MDNS)
        by = {x['host']: x for x in c}
        self.assertEqual(set(by), {'192.168.0.140', '192.168.0.77'})
        self.assertEqual(by['192.168.0.140']['path'], '/ipp/print')
        self.assertEqual(by['192.168.0.140']['port'], 631)
        self.assertEqual(by['192.168.0.77']['port'], 631)      # LPD port is never used as IPP

    def test_extract_mdns_other_shapes(self):
        self.assertEqual(ipp.extract_mdns([]), [])
        self.assertEqual(ipp.extract_mdns({'command': 'bonjour', 'success': True, 'mdns': []}), [])
        c = ipp.extract_mdns({'mdns': [{'name': 'HP Printer _ipp._tcp', 'ip': '10.0.0.9'}]})
        self.assertEqual([x['host'] for x in c], ['10.0.0.9'])
        self.assertEqual(ipp.extract_mdns('garbage'), [])

    def test_parse_targets(self):
        t = ipp.parse_targets('192.168.0.5, 10.0.0.2:8631 ; ipps://10.0.0.3/ipp/print' + chr(10) + 'bad bad')
        self.assertEqual([(x['host'], x['port'], x['scheme'], x['path']) for x in t],
                         [('192.168.0.5', 631, 'ipp', ''), ('10.0.0.2', 8631, 'ipp', ''),
                          ('10.0.0.3', 631, 'ipps', '/ipp/print')])
        self.assertTrue(all(x['manual'] for x in t))
        self.assertEqual(ipp.parse_targets(''), [])
        self.assertEqual(ipp.parse_targets('http://x.y/z'), [])

    def test_scan_targets(self):
        self.assertEqual(ipp.scan_targets('10.0.0.0/30'), ['10.0.0.1', '10.0.0.2'])
        self.assertEqual(len(ipp.scan_targets('10.0.0.0/24, junk')), 254)
        self.assertEqual(ipp.scan_targets('10.0.0.0/16'), [])           # too large
        import ipaddress
        own = ipaddress.ip_network('192.168.7.0/24')
        self.assertEqual(len(ipp.scan_targets('', own=own)), 254)


class FakePrinter(BaseHTTPRequestHandler):
    ok_path = '/ipp/printer'
    body = reply(BROTHER)

    def do_POST(self):
        self.rfile.read(int(self.headers.get('Content-Length', 0)))
        if self.path != self.ok_path:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header('Content-Type', 'application/ipp')
        self.send_header('Content-Length', str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *a):
        pass


class TestNetwork(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(('127.0.0.1', 0), FakePrinter)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_query_and_probe(self):
        self.assertIsNotNone(ipp.query('127.0.0.1', self.port, '/ipp/printer'))
        self.assertIsNone(ipp.query('127.0.0.1', self.port, '/nope'))
        res = ipp.probe({'host': '127.0.0.1', 'port': self.port, 'path': '', 'scheme': 'ipp'})
        self.assertEqual(res[0], '/ipp/printer')
        self.assertEqual(ipp.identity(res[1])['name'], 'Brother HL-L2325DW')

    def test_closed_port(self):
        self.assertIsNone(ipp.query('127.0.0.1', 1, '/ipp/print', timeout=1))
        self.assertIsNone(ipp.probe({'host': '127.0.0.1', 'port': 1, 'path': '', 'scheme': 'ipp'}, timeout=1))

    def test_scan_open(self):
        self.assertEqual(ipp.scan_open(['127.0.0.1'], port=self.port), ['127.0.0.1'])
        self.assertEqual(ipp.scan_open(['127.0.0.1'], port=1), [])
        self.assertEqual(ipp.scan_open([], port=1), [])


class FakeNode(ipp.PrinterNode):
    def setDriver(self, driver, value, *a, **k):
        self.__dict__.setdefault('vals', {})[driver] = (value, k.get('text'))


class TestManager(unittest.TestCase):
    def make(self, tmp):
        poly = MagicMock()
        poly.getValidAddress.side_effect = lambda a: a.lower()[:14]
        poly.getValidName.side_effect = lambda n: n
        ctl = SimpleNamespace(poly=poly, address='ctl', persist_dir=tmp)
        mgr = mm.Manager(ctl)
        mgr.started = True
        mgr.discover_async = MagicMock()
        return mgr, poly

    def cand(self, ip='192.168.0.140', manual=False):
        return {'host': ip, 'port': 631, 'path': '', 'scheme': 'ipp', 'manual': manual}

    def setUp(self):
        self.patch = patch.object(mm, 'PrinterNode', FakeNode)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def test_add_persist_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr, poly = self.make(tmp)
            mgr._register(self.cand(), '/ipp/print', attrs_of(BROTHER))
            self.assertEqual(len(mgr.printers), 1)
            node = list(mgr.nodes.values())[0]
            poly.addNode.assert_called_once()
            self.assertEqual(node.vals['ST'], (1, None))
            self.assertEqual(node.vals['PSTATE'], (4, 'Sleep'))
            self.assertEqual(node.vals['INK_K'], (50, None))
            self.assertEqual(node.vals['INK_C'], (-1, 'Not present'))
            self.assertEqual(node.vals['ACCEPTING'], (1, None))
            self.assertTrue(os.path.exists(os.path.join(tmp, 'printers.json')))
            mgr2, poly2 = self.make(tmp)
            self.assertEqual(list(mgr2.printers), list(mgr.printers))
            with mgr2.lock:
                for pid in list(mgr2.printers):
                    mgr2._ensure_node(pid)
            poly2.addNode.assert_called_once()

    def test_moved_printer_keeps_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr, poly = self.make(tmp)
            mgr._register(self.cand(), '/ipp/print', attrs_of(BROTHER))
            mgr._register(self.cand('192.168.0.200'), '/ipp/print', attrs_of(BROTHER))
            self.assertEqual(len(mgr.printers), 1)
            self.assertEqual(list(mgr.printers.values())[0]['ip'], '192.168.0.200')
            poly.addNode.assert_called_once()

    def test_auto_add_off_and_manual(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr, poly = self.make(tmp)
            mgr.on_params({'auto_add': 'no'})
            mgr._register(self.cand(), '/ipp/print', attrs_of(BROTHER))
            self.assertEqual(len(mgr.printers), 0)
            mgr._register(self.cand(manual=True), '/ipp/print', attrs_of(BROTHER))
            self.assertEqual(len(mgr.printers), 1)

    def test_ignore_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr, poly = self.make(tmp)
            mgr.on_params({'ignore': 'brother'})
            mgr._register(self.cand(), '/ipp/print', attrs_of(BROTHER))
            self.assertEqual(len(mgr.printers), 0)
            mgr.on_params({'ignore': '192.168.0.140'})
            mgr._register(self.cand(), '/ipp/print', attrs_of(BROTHER))
            self.assertEqual(len(mgr.printers), 0)
            mgr._register(self.cand(manual=True), '/ipp/print', attrs_of(BROTHER))
            self.assertEqual(len(mgr.printers), 1)

    def test_same_name_gets_suffix(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr, poly = self.make(tmp)
            other = replace(BROTHER, 'printer-uuid', [(0x45, 'printer-uuid', b'urn:uuid:11111111-2222-3333-4444-555555555555')])
            mgr._register(self.cand(), '/ipp/print', attrs_of(BROTHER))
            mgr._register(self.cand('192.168.0.141'), '/ipp/print', attrs_of(other))
            names = sorted(p['name'] for p in mgr.printers.values())
            self.assertEqual(names, ['Brother HL-L2325DW', 'Brother HL-L2325DW 141'])

    def test_offline_after_two_misses_then_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr, poly = self.make(tmp)
            mgr._register(self.cand(), '/ipp/print', attrs_of(BROTHER))
            pid = list(mgr.printers)[0]
            node = mgr.nodes[pid]
            with patch.object(mm, 'query', return_value=None):
                mgr.poll_one(pid)
                self.assertEqual(node.vals['ST'], (1, None))
                mgr.poll_one(pid)
                self.assertEqual(node.vals['ST'], (0, None))
                self.assertEqual(node.vals['PSTATE'], (0, 'Offline'))
            with patch.object(mm, 'query', return_value=attrs_of(BROTHER)):
                mgr.poll_one(pid)
            self.assertEqual(node.vals['ST'], (1, None))
            self.assertEqual(mgr.misses[pid], 0)

    def test_five_misses_trigger_rediscovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr, poly = self.make(tmp)
            mgr._register(self.cand(), '/ipp/print', attrs_of(BROTHER))
            pid = list(mgr.printers)[0]
            with patch.object(mm, 'query', return_value=None):
                for _ in range(5):
                    mgr.poll_one(pid)
            mgr.discover_async.assert_called()

    def test_check_registers_only_real_printers(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr, poly = self.make(tmp)
            good = self.cand('10.1.1.1')
            bad = self.cand('10.1.1.2')

            def fake_probe(c, timeout=4.0):
                return ('/ipp/print', attrs_of(BROTHER)) if c['host'] == '10.1.1.1' else None
            with patch.object(mm, 'probe', fake_probe):
                mgr._check([good, bad, dict(good)])
            self.assertEqual([p['ip'] for p in mgr.printers.values()], ['10.1.1.1'])

    def test_params(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr, poly = self.make(tmp)
            mgr.on_params({'printers': '10.0.0.5', 'auto_add': 'NO', 'scan_network': 'false',
                           'scan_networks': '10.0.0.0/24', 'ignore': 'a, b'})
            self.assertFalse(mgr.auto_add)
            self.assertFalse(mgr.scan_on)
            self.assertEqual(mgr.ignore, ['a', 'b'])
            self.assertEqual(mgr.extras[0]['host'], '10.0.0.5')
            mgr.discover_async.assert_called_once()
            mgr.on_params({})
            self.assertTrue(mgr.auto_add and mgr.scan_on)

    def test_mdns_event_starts_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr, poly = self.make(tmp)
            seen = []
            done = threading.Event()

            def fake_check(c):
                seen.extend(c)
                done.set()
            mgr._check = fake_check
            mgr.on_mdns(TestFinding.MDNS)
            self.assertTrue(done.wait(3))
            self.assertEqual(len(seen), 2)
            mgr.on_mdns({'command': 'bonjour', 'success': True, 'mdns': []})
            mgr.on_mdns(None)


if __name__ == '__main__':
    unittest.main()
