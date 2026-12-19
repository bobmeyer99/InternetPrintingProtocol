"""Settings, remembered printers, discovery and polling for the IPP Printers plugin.

Hand-added helper module (not a node class, so it is not part of the scaffold tool's
node_classes).  ipp_printer_node.py holds the IPP protocol helpers and the node.
"""
import hashlib
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from ipp_printer_node import (IPP_PORT, LOGGER, MDNS_TYPES, PrinterNode, _truthy, extract_mdns,
                              identity, interpret, is_printer, parse_targets, probe, query,
                              scan_open, scan_targets)


class Manager:
    def __init__(self, ctl):
        self.ctl = ctl
        self.poly = ctl.poly
        self.lock = threading.RLock()
        self.auto_add = True
        self.scan_on = True
        self.scan_nets = ''
        self.extras_raw = ''
        self.extras = []
        self.ignore = []
        self.started = False
        self.printers = {}     # pid -> {name, ip, port, path, scheme, addr, manual}
        self.nodes = {}
        self.misses = {}
        self.discovering = False
        self.last_disc = 0.0
        self.state_path = os.path.join(getattr(ctl, 'persist_dir', '.'), 'printers.json')
        self._load()

    # -- persistence ---------------------------------------------------------
    def _load(self):
        try:
            with open(self.state_path) as f:
                data = json.load(f)
            for pid, p in (data.get('printers') or {}).items():
                if all(k in p for k in ('name', 'ip', 'port', 'path', 'scheme', 'addr')):
                    self.printers[pid] = p
        except Exception:
            self.printers = {}

    def _save(self):
        try:
            with open(self.state_path, 'w') as f:
                json.dump({'printers': self.printers}, f)
        except Exception as ex:
            LOGGER.error('Could not save the printer list: %s', ex)

    def _notice(self):
        try:
            with self.lock:
                n = len(self.printers)
            if n:
                self.poly.Notices.delete('none')
            else:
                self.poly.Notices['none'] = ('No printers found yet. Press Discover, or type a '
                                             'printer address in the printers setting.')
        except Exception:
            pass

    # -- events --------------------------------------------------------------
    def on_params(self, params):
        with self.lock:
            self.auto_add = _truthy(params.get('auto_add'), True)
            self.scan_on = _truthy(params.get('scan_network'), True)
            self.scan_nets = str(params.get('scan_networks') or '').strip()
            ign = str(params.get('ignore') or '').replace(chr(10), ',').replace(';', ',')
            self.ignore = [x.strip().lower() for x in ign.split(',') if x.strip()]
            raw = str(params.get('printers') or '').strip()
            changed = raw != self.extras_raw
            self.extras_raw = raw
            self.extras = parse_targets(raw)
            started = self.started
        if started and changed and self.extras:
            self.discover_async(force=True)

    def on_start(self):
        with self.lock:
            self.started = True
            for pid in list(self.printers):
                self._ensure_node(pid)
        self._notice()
        threading.Thread(target=self._start_run, daemon=True).start()

    def _start_run(self):
        self.poll_fast()
        self.discover_run(force=True)

    def on_discover(self):
        self.discover_async(force=True)

    # -- nodes ---------------------------------------------------------------
    def _ensure_node(self, pid):
        if pid in self.nodes or not self.started or pid not in self.printers:
            return
        p = self.printers[pid]
        node = PrinterNode(self.poly, self.ctl.address, self.poly.getValidAddress(p['addr']),
                           self.poly.getValidName(p['name']), self, pid)
        self.poly.addNode(node)
        self.nodes[pid] = node

    def _ignored(self, name, ip, pid):
        n = (name or '').lower()
        for t in self.ignore:
            if t == ip or t == pid.lower() or t in n:
                return True
        return False

    def _unique_name(self, name, ip):
        used = {p['name'] for p in self.printers.values()}
        if name in used:
            name = '%s %s' % (name, ip.split('.')[-1])
        return name

    def _register(self, cand, path, attrs):
        """A verified printer: add it, or refresh the address of one already known."""
        ident = identity(attrs)
        ip = cand['host']
        pid = ident['uuid'] or 'ip-' + ip
        with self.lock:
            if pid not in self.printers and ident['uuid']:
                for opid, op in self.printers.items():
                    if op['ip'] == ip:
                        pid = opid
                        break
            p = self.printers.get(pid)
            if p is not None:
                old = (p['ip'], p['port'], p['path'], p['scheme'])
                p.update(ip=ip, port=cand['port'], path=path, scheme=cand['scheme'])
                if cand.get('manual'):
                    p['manual'] = True
                self.misses[pid] = 0
                if old != (ip, cand['port'], path, cand['scheme']):
                    LOGGER.warning('Printer %s moved: %s -> %s', p['name'], old[0], ip)
                    self._save()
            else:
                name = ident['name'] or 'Printer ' + ip
                if not cand.get('manual'):
                    if not self.auto_add:
                        LOGGER.info('Found %s at %s but auto_add is off; not adding', name, ip)
                        return
                    if self._ignored(name, ip, pid):
                        LOGGER.info('Found %s at %s but it is in the ignore list', name, ip)
                        return
                name = self._unique_name(name, ip)
                addr = 'p' + hashlib.sha1(pid.encode('utf-8')).hexdigest()[:10]
                self.printers[pid] = {'name': name, 'ip': ip, 'port': cand['port'], 'path': path,
                                      'scheme': cand['scheme'], 'addr': addr,
                                      'manual': bool(cand.get('manual'))}
                self.misses[pid] = 0
                self._save()
                LOGGER.info('Added printer %s at %s', name, ip)
            self._ensure_node(pid)
            node = self.nodes.get(pid)
        if node is not None:
            node.apply(interpret(attrs))

    # -- discovery -----------------------------------------------------------
    def discover_async(self, force=False):
        threading.Thread(target=self.discover_run, args=(force,), daemon=True).start()

    def discover_run(self, force=False):
        now = time.time()
        with self.lock:
            if self.discovering:
                return
            if not force and now - self.last_disc < 60:
                return
            self.discovering = True
            self.last_disc = now
            scan_on = self.scan_on
            nets = self.scan_nets
            cands = [dict(c) for c in self.extras]
        try:
            self._search_mdns()
            if scan_on:
                hosts = scan_targets(nets)
                for ip in scan_open(hosts):
                    cands.append({'host': ip, 'port': IPP_PORT, 'path': '', 'scheme': 'ipp',
                                  'manual': False})
            LOGGER.info('Discovery: %d candidate address(es) to check', len(cands))
            self._check(cands)
        except Exception:
            LOGGER.exception('Discovery failed')
        finally:
            with self.lock:
                self.discovering = False
        self._notice()

    def _search_mdns(self):
        fn = getattr(self.ctl, 'search_mdns', None)
        if fn is None:
            return
        # The exact form the platform wants (full '_ipp._tcp' or '_ipp' + 'tcp') is not
        # confirmed, so ask both ways; duplicate answers are merged by address.
        for t in MDNS_TYPES:
            base, _sep, proto = t.rpartition('.')
            for args in ((t, None, None), (base, None, proto.lstrip('_'))):
                try:
                    fn(*args)
                except Exception as ex:
                    LOGGER.error('search_mdns%s failed: %s', args, ex)

    def _check(self, cands):
        """Verify candidates with a real IPP request; register the ones that answer."""
        with self.lock:
            online = {p['ip'] for pid, p in self.printers.items()
                      if pid in self.nodes and self.misses.get(pid, 0) == 0}
        seen = set()
        todo = []
        for c in cands:
            key = (c['host'], c['port'])
            if key in seen or c['host'] in online:
                continue
            seen.add(key)
            todo.append(c)
        if not todo:
            return
        with ThreadPoolExecutor(max_workers=8) as ex:
            for c, res in zip(todo, ex.map(probe, todo)):
                if res:
                    self._register(c, res[0], res[1])

    def on_mdns(self, results):
        try:
            LOGGER.debug('mDNS results: %s', json.dumps(results, default=str)[:2000])
            cands = extract_mdns(results)
        except Exception:
            LOGGER.exception('Could not read mDNS results')
            return
        if not cands:
            return
        LOGGER.info('mDNS: printer candidate(s): %s', [c['host'] for c in cands])
        threading.Thread(target=self._check, args=(cands,), daemon=True).start()

    # -- polling -------------------------------------------------------------
    def poll_fast(self):
        with self.lock:
            if not self.started:
                return
            pids = list(self.printers)
        if not pids:
            return
        with ThreadPoolExecutor(max_workers=min(8, len(pids))) as ex:
            list(ex.map(self.poll_one, pids))

    def poll_slow(self):
        with self.lock:
            if not self.started:
                return
        self.discover_async(force=False)

    def poll_one(self, pid):
        with self.lock:
            p = self.printers.get(pid)
            node = self.nodes.get(pid)
            p = dict(p) if p else None
        if not p:
            return
        attrs = query(p['ip'], p['port'], p['path'], p['scheme'], timeout=5.0)
        if not is_printer(attrs):
            with self.lock:
                n = self.misses.get(pid, 0) + 1
                self.misses[pid] = n
            LOGGER.warning('Printer %s at %s did not answer (%d)', p['name'], p['ip'], n)
            if n >= 2 and node is not None:
                node.set_offline()
            if n >= 5 and n % 5 == 0:
                self.discover_async(force=False)
            return
        with self.lock:
            self.misses[pid] = 0
        if node is not None:
            node.apply(interpret(attrs))


_MGR_LOCK = threading.Lock()


def get_mgr(ctl):
    """One Manager per controller, created on first use."""
    with _MGR_LOCK:
        m = getattr(ctl, '_ipp_mgr', None)
        if m is None:
            m = Manager(ctl)
            ctl._ipp_mgr = m
        return m
