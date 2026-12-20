"""Tests for the bridge. They run against the simulated mixer in tmremote.demo,
so they need no hardware:

    python3 -m unittest discover -s tests
"""
import http.client
import json
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

from tmremote import __version__, curves, discover, model, protocol as P, runner      # noqa: E402
from tmremote.demo import DemoMixer                              # noqa: E402
from tmremote.link import MixerLink, default_client_name, safe_client_name    # noqa: E402
from tmremote.server import WebUI                                # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')


def wait_for(condition, timeout=8.0, what='condition'):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError('timed out waiting for ' + what)


def online(link):
    return link.status['state'] == 'online' and link.status['access'] != 'unknown'


class ProtocolTest(unittest.TestCase):

    def test_param_set_bytes(self):
        # In 4 fader on a real TouchMix-16 is 0x021E; 0.75 is what the app sends for 0 dB
        msg = P.param_set([(0x021E, 0.75)])
        self.assertEqual(msg, struct.pack('<HHH', 5, 1, 20) + struct.pack('<IH', 1, 8)
                         + struct.pack('<HHf', 0x021E, 0, 0.75))
        self.assertEqual(P.parse_param_set(msg[6:]), [(0x021E, 0, 0.75)])

    def test_param_set_refuses_large_messages(self):
        # a 196-entry message rebooted a real mixer
        with self.assertRaises(ValueError):
            P.param_set([(i, 0.0) for i in range(P.MAX_ENTRIES + 1)])
        with self.assertRaises(ValueError):
            P.param_set([])

    def test_hello_round_trip(self):
        msg = P.hello('WebRemote-Pi', 'MicroX16-AndroidTablet')
        kind, payload = P.Splitter().feed(msg)[0]
        self.assertEqual(kind, P.HELLO)
        self.assertEqual(P.parse_hello(payload), ('WebRemote-Pi', 'MicroX16-AndroidTablet'))

    def test_poll_is_the_52_byte_message_from_the_captures(self):
        msg = P.poll(7)
        self.assertEqual(len(msg), 52)
        self.assertEqual(struct.unpack_from('<HHHI', msg), (6, 1, 52, 7))

    def test_splitter_handles_any_segmentation(self):
        stream = P.hello('a', 'b') + P.param_set([(1, 0.5), (2, 1.0)]) + P.poll(1)
        for size in (1, 2, 5, 7, 64, len(stream)):
            splitter, out = P.Splitter(), []
            for i in range(0, len(stream), size):
                out += splitter.feed(stream[i:i + size])
            self.assertEqual([kind for kind, _ in out], [P.HELLO, P.PARAM_SET, P.POLL_REQ], size)

    def test_splitter_rejects_garbage(self):
        with self.assertRaises(P.ProtocolError):
            P.Splitter().feed(b'\x01\x00\x03\x00\x02\x00')


class CurveTest(unittest.TestCase):

    def test_fader_law(self):
        f = curves.FADER
        self.assertEqual(f.from_norm(0), -55)
        self.assertAlmostEqual(f.from_norm(1), 12)
        self.assertAlmostEqual(f.from_norm(0.7512), 0, places=2)
        self.assertAlmostEqual(f.from_norm(0.75), -0.06, places=2)   # what the app sends for unity
        self.assertEqual(f.to_norm(-80), 0)
        self.assertEqual(f.to_norm(40), 1)

    def test_measured_points(self):
        self.assertAlmostEqual(curves.curve_for('input', False, 'Comp', 'Ratio').from_norm(0.5), 4.47, places=2)
        attack = curves.curve_for('bus', False, 'Comp', 'Attack')
        self.assertAlmostEqual(attack.from_norm(0), 0)
        self.assertAlmostEqual(attack.from_norm(1), 25)
        self.assertAlmostEqual(curves.EQ_FREQ.from_norm(0.5), 632.46, places=1)

    def test_round_trip(self):
        tables = [('input', False), ('input', True), ('bus', False), ('fx', False), ('pb', False)]
        names = [('Control', 'Fader'), ('Control', 'Trim'), ('Control', 'Pan'), ('EQ', 'Freq'), ('EQ', 'Q'),
                 ('Comp', 'Ratio'), ('Comp', 'Attack'), ('Gate', 'Hold'), ('Hi-Cut', 'Freq'), ('GEQ', '1000 ')]
        checked = 0
        for kind, stereo in tables:
            for section, name in names:
                curve = curves.curve_for(kind, stereo, section, name.strip())
                if curve is None:
                    continue
                for x in (0.0, 0.1, 0.37, 0.5, 0.9, 1.0):
                    self.assertAlmostEqual(curve.to_norm(curve.from_norm(x)), x, places=6,
                                           msg='%s %s %s at %s' % (kind, section, name, x))
                    checked += 1
        self.assertGreater(checked, 100)

    def test_stereo_trim_differs(self):
        self.assertEqual(curves.curve_for('input', False, 'Control', 'Trim').lo, -15)
        self.assertEqual(curves.curve_for('input', True, 'Control', 'Trim').lo, 0)

    def test_unknown_controls_have_no_curve(self):
        # no curve means the bridge will never write it
        self.assertIsNone(curves.curve_for('input', False, 'Control', 'Phantom'))
        self.assertIsNone(curves.curve_for('input', False, 'Comp', 'Mode'))
        self.assertIsNone(curves.curve_for('bus', False, 'Speaker', 'Enable'))

    def test_clean_rejects_nan(self):
        with self.assertRaises(ValueError):
            curves.FADER.clean(float('nan'))
        self.assertEqual(curves.FADER.clean(7), 1.0)
        self.assertEqual(curves.SWITCH.clean(0.7), 1.0)


class ModelTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.demo = DemoMixer()
        cls.xml = cls.demo.config_xml()
        version, params = model.parse_config(cls.xml)
        cls.built = model.build(version, params)
        cls.channels = {c['key']: c for c in cls.built.layout['channels']}

    @classmethod
    def tearDownClass(cls):
        cls.demo.close()

    def test_channels_and_mixes(self):
        keys = list(self.channels)
        self.assertEqual(keys[:3], ['main', 'in1', 'in2'])
        for key in ('in16', 'st17', 'st19', 'pb', 'fx4', 'aux1', 'aux7', 'aux9', 'dca8', 'mg8', 'mgfx'):
            self.assertIn(key, self.channels)
        self.assertEqual([m['key'] for m in self.built.layout['mixes']],
                         ['main', 'aux1', 'aux2', 'aux3', 'aux4', 'aux5', 'aux6', 'aux7', 'aux9',
                          'fx1', 'fx2', 'fx3', 'fx4'])

    def test_values_are_normalized(self):
        in13 = self.channels['in13']
        self.assertEqual(in13['name'], 'Vox Lead')
        self.assertAlmostEqual(self.built.values[in13['strip']['f']], 0.7512, places=3)   # 0 dB
        self.assertEqual(self.built.values[self.channels['in16']['strip']['m']], 1.0)
        self.assertEqual(self.built.values[self.channels['in6']['strip']['p']], 0.2)      # L60
        for value in self.built.values.values():
            self.assertTrue(0.0 <= value <= 1.0)

    def test_send_mute_is_the_parameter_after_the_send(self):
        # the config labels the stereo aux mutes "AuxMute6" and "AuxMute7"
        sends = self.channels['in1']['sends']
        self.assertEqual(sends['aux7']['m'], sends['aux7']['l'] + 1)
        self.assertEqual(self.demo.params[sends['aux7']['m']]['name'], 'AuxMute6')
        self.assertEqual(self.demo.params[sends['aux6']['m']]['name'], 'AuxMute6')
        self.assertNotEqual(sends['aux6']['m'], sends['aux7']['m'])
        self.assertNotIn('m', sends['fx1'])

    def test_eq_bands(self):
        eq = [s for s in self.channels['in1']['sections'] if s['title'] == 'EQ'][0]
        groups = [c.get('g') for c in eq['controls']]
        for band in ('Band 1', 'Band 4', 'Low cut', 'High cut'):
            self.assertIn(band, groups)
        freqs = [c['i'] for c in eq['controls'] if c.get('g', '').startswith('Band') and c['l'] == 'Freq']
        self.assertEqual(len(freqs), 4)
        self.assertEqual(len(set(freqs)), 4)
        bus_eq = [s for s in self.channels['main']['sections'] if s['title'] == 'EQ'][0]
        self.assertEqual(len([c for c in bus_eq['controls'] if c['l'] == 'Gain']), 6)

    def test_main_has_no_cue_and_dca_is_fader_and_mute(self):
        self.assertNotIn('s', self.channels['main']['strip'])
        self.assertEqual(sorted(self.channels['dca1']['strip']), ['f', 'm'])
        self.assertEqual(sorted(self.channels['mg1']['strip']), ['m'])

    def test_unmapped_controls_are_not_exposed(self):
        phantom = self.demo.find('In 1', 'Control', 'Phantom')
        self.assertNotIn(phantom, self.built.curves)
        self.assertNotIn(str(phantom), self.built.layout['ctl'])

    def test_passwords_never_reach_the_layout(self):
        self.assertIn(b'demo-wifi-secret', self.xml)
        blob = json.dumps(self.built.layout) + json.dumps(self.built.values)
        self.assertNotIn('demo-wifi-secret', blob)
        self.assertNotIn('demo-secret', blob)

    def test_redacted_dump(self):
        dumped = model.redact_config(self.xml)
        self.assertNotIn(b'demo-wifi-secret', dumped)
        self.assertNotIn(b'demo-secret', dumped)
        self.assertNotIn(b'DEMO0000', dumped)        # serial number: global block text is removed wholesale
        self.assertIn(b'Vox Lead', dumped)
        self.assertEqual(len(model.parse_config(dumped)[1]), len(model.parse_config(self.xml)[1]))

    def test_access_flags(self):
        self.assertEqual(model.parse_access(self.demo.settings_xml()), {'All': True, 'Main Mix': False, 'Aux 1': False})
        self.demo.access = 'none'
        try:
            self.assertFalse(any(model.parse_access(self.demo.settings_xml()).values()))
        finally:
            self.demo.access = 'all'

    def test_unreadable_value_is_skipped_not_guessed(self):
        xml = self.xml.replace(b'name="Fader" value="-3"', b'name="Fader" value="n/a"', 1)
        self.assertNotEqual(xml, self.xml)
        built = model.build(*model.parse_config(xml))
        in1 = [c for c in built.layout['channels'] if c['key'] == 'in1'][0]
        self.assertNotIn('f', in1['strip'])
        self.assertEqual(len(built.skipped), 1)


class LinkTest(unittest.TestCase):

    def setUp(self):
        self.demo = DemoMixer()
        self.link = MixerLink(host=self.demo.host, port=self.demo.port, client_name='Test-Client')
        self.link.start()
        self.addCleanup(self.demo.close)
        self.addCleanup(self.link.stop)

    def channel(self, key):
        return [c for c in self.link.layout.layout['channels'] if c['key'] == key][0]

    def test_handshake_and_state(self):
        wait_for(lambda: online(self.link), what='link online')
        status = self.link.status
        self.assertEqual(status['mixer']['name'], 'Demo TouchMix')
        self.assertEqual(status['mixer']['model'], 'MicroX16')
        self.assertEqual(status['access'], 'all')
        hello = [p for k, p in self.demo.received if k == P.HELLO][0]
        self.assertEqual(P.parse_hello(hello), ('Test-Client', 'MicroX16-AndroidTablet'))

    def test_write_reaches_the_mixer_in_real_units(self):
        wait_for(lambda: online(self.link))
        strip = self.channel('in4')['strip']
        self.assertEqual(self.link.set([(strip['f'], 0.7512), (strip['m'], 1)], 'me'), 'ok')
        wait_for(lambda: self.demo.value('In 4', 'Control', 'Mute') == 1, what='mute at the mixer')
        self.assertAlmostEqual(self.demo.value('In 4', 'Control', 'Fader'), 0.0, places=2)

    def test_values_are_clamped_and_unknown_ids_dropped(self):
        wait_for(lambda: online(self.link))
        fader = self.channel('in4')['strip']['f']
        phantom = self.demo.find('In 4', 'Control', 'Phantom')
        self.link.set([(fader, 9.0), (phantom, 1.0), (60000, 1.0), (fader + 0, float('nan'))], 'me')
        wait_for(lambda: self.link.debug['sets_sent'] >= 1)
        time.sleep(0.1)
        self.assertAlmostEqual(self.demo.value('In 4', 'Control', 'Fader'), 12.0, places=3)
        self.assertEqual(self.demo.value('In 4', 'Control', 'Phantom'), 0)
        sent = [pid for k, p in self.demo.received if k == P.PARAM_SET for pid, _, _ in P.parse_param_set(p)]
        self.assertEqual(sent, [fader])

    def test_large_changes_are_split_into_small_messages(self):
        wait_for(lambda: online(self.link))
        geq = [s for s in self.channel('main')['sections'] if s['title'] == 'GEQ'][0]
        ids = [c['i'] for c in geq['controls']] + [self.channel('in%d' % n)['strip']['f'] for n in range(1, 17)]
        self.assertGreater(len(ids), 40)
        self.link.set([(i, 0.25) for i in ids], 'me')
        wait_for(lambda: sum(len(P.parse_param_set(p)) for k, p in self.demo.received if k == P.PARAM_SET) == len(ids),
                 what='all changes sent')
        sizes = [len(P.parse_param_set(p)) for k, p in self.demo.received if k == P.PARAM_SET]
        self.assertLessEqual(max(sizes), P.MAX_ENTRIES)
        self.assertGreaterEqual(len(sizes), 3)

    def test_rapid_moves_of_one_fader_are_merged(self):
        wait_for(lambda: online(self.link))
        fader = self.channel('in2')['strip']['f']
        for i in range(200):
            self.link.set([(fader, i / 199.0)], 'me')
        wait_for(lambda: abs(self.demo.value('In 2', 'Control', 'Fader') - 12.0) < 0.01, what='final value')
        messages = [p for k, p in self.demo.received if k == P.PARAM_SET]
        self.assertLess(len(messages), 50)          # not 200

    def test_change_on_the_mixer_reaches_subscribers(self):
        wait_for(lambda: online(self.link))
        sub, first = self.link.subscribe()
        self.assertEqual(first[0], 'init')
        self.assertIsNotNone(json.loads(first[1])['layout'])
        fader = self.channel('in9')['strip']['f']
        self.demo.push(fader, 0.33)
        event, data = sub.q.get(timeout=3)
        self.assertEqual(event, 'set')
        self.assertEqual(json.loads(data), {'v': {str(fader): 0.33}, 'src': None})
        self.assertEqual(self.link.layout.values[fader], 0.33)

    def test_own_change_is_tagged_with_its_source(self):
        wait_for(lambda: online(self.link))
        sub, _ = self.link.subscribe()
        mute = self.channel('in3')['strip']['m']
        self.link.set([(mute, 1)], 'tablet-a')
        self.assertEqual(json.loads(sub.q.get(timeout=3)[1]), {'v': {str(mute): 1.0}, 'src': 'tablet-a'})

    def test_reload_reads_back_what_was_written(self):
        wait_for(lambda: online(self.link))
        fader = self.channel('in7')['strip']['f']
        self.link.set([(fader, 0.6)], 'me')
        wait_for(lambda: self.link.debug['sets_sent'] >= 1)
        time.sleep(0.1)
        self.link.reconnect()
        wait_for(lambda: not online(self.link), what='session dropped')
        wait_for(lambda: online(self.link), what='link back online')
        self.assertAlmostEqual(self.link.layout.values[fader], 0.6, places=4)

    def test_recovers_when_the_mixer_restarts(self):
        wait_for(lambda: online(self.link))
        port = self.demo.port
        self.demo.close()
        wait_for(lambda: self.link.status['state'] == 'searching', what='link noticing the mixer is gone')
        self.assertEqual(self.link.set([(1, 0.5)], 'me'), 'offline')
        self.demo = DemoMixer(port=port)
        self.addCleanup(self.demo.close)
        wait_for(lambda: online(self.link), timeout=12, what='link back online')

    def test_changes_made_while_offline_are_never_replayed(self):
        wait_for(lambda: online(self.link))
        fader = self.channel('in5')['strip']['f']
        port = self.demo.port
        self.demo.close()
        wait_for(lambda: self.link.status['state'] == 'searching')
        self.link.set([(fader, 1.0)], 'me')
        self.demo = DemoMixer(port=port)
        self.addCleanup(self.demo.close)
        wait_for(lambda: online(self.link), timeout=12)
        time.sleep(0.3)
        self.assertEqual([k for k, _ in self.demo.received if k == P.PARAM_SET], [])
        self.assertEqual(self.demo.value('In 5', 'Control', 'Fader'), -8)


class ClientNameTest(unittest.TestCase):

    def test_names_have_no_punctuation(self):
        # QSC: apostrophes, dashes and commas in a device name cause errors on the mixer
        self.assertEqual(safe_client_name("Sam's iPad-2, stage"), 'SamsiPad2stage')
        self.assertRegex(default_client_name(), r'^WebRemote[A-Za-z0-9]*$')
        self.assertLessEqual(len(default_client_name()), 24)


class NoAccessTest(unittest.TestCase):

    def test_view_only_until_the_mixer_allows_the_client(self):
        demo = DemoMixer(access='none')
        link = MixerLink(host=demo.host, port=demo.port, client_name='New-Tablet')
        link.start()
        self.addCleanup(demo.close)
        self.addCleanup(link.stop)
        wait_for(lambda: online(link))
        self.assertEqual(link.status['access'], 'none')
        fader = [c for c in link.layout.layout['channels'] if c['key'] == 'in1'][0]['strip']['f']
        before = link.layout.values[fader]
        self.assertEqual(link.set([(fader, 1.0)], 'me'), 'noaccess')
        self.assertEqual(link.layout.values[fader], before)

        demo.access = 'aux1'                       # someone allows it on the mixer
        link.reconnect()
        wait_for(lambda: link.status['access'] == 'partial', what='access after reload')
        self.assertEqual(link.status['accessList'], ['Aux 1'])
        self.assertEqual(link.set([(fader, 1.0)], 'me'), 'ok')


class ServerTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.demo = DemoMixer()
        cls.link = MixerLink(host=cls.demo.host, port=cls.demo.port, client_name='Test-Client')
        cls.link.start()
        cls.web = WebUI('127.0.0.1', 0, cls.link)
        cls.port = cls.web.port
        cls.web.start()
        wait_for(lambda: online(cls.link))

    @classmethod
    def tearDownClass(cls):
        cls.web.stop()
        cls.link.stop(wait=3.0)
        cls.demo.close()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            return response.status, response.read()
        finally:
            conn.close()

    def post_set(self, changes, headers=None, cid='t'):
        body = json.dumps({'cid': cid, 'changes': changes})
        return self.request('POST', '/api/set', body, headers or {'Content-Type': 'application/json'})

    def events(self):
        """Open the event stream; returns (connection, next_event)."""
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        conn.request('GET', '/api/events')
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.addCleanup(conn.close)

        def next_event():
            event = data = None
            while True:
                line = response.readline().decode('utf-8').rstrip('\n')
                if line.startswith('event: '):
                    event = line[7:]
                elif line.startswith('data: '):
                    data = json.loads(line[6:])
                elif line == '' and event:
                    return event, data
        return conn, next_event

    def test_static_files(self):
        for path, marker in (('/', b'<!DOCTYPE html>'), ('/app.js', b'EventSource'), ('/style.css', b'.strip'),
                             ('/icon.png', b'\x89PNG'), ('/manifest.json', b'standalone')):
            status, body = self.request('GET', path)
            self.assertEqual(status, 200, path)
            self.assertIn(marker, body, path)
        self.assertEqual(self.request('GET', '/../link.py')[0], 404)
        self.assertEqual(self.request('GET', '/nope')[0], 404)

    def test_set_and_stream(self):
        _, next_event = self.events()
        event, data = next_event()
        self.assertEqual(event, 'init')
        self.assertEqual(data['status']['state'], 'online')
        fader = [c for c in data['layout']['channels'] if c['key'] == 'in11'][0]['strip']['f']
        self.assertEqual(self.post_set([[fader, 0.5]], cid='tablet-b'), (200, b'{"ok":true}'))
        event, data = next_event()
        self.assertEqual((event, data), ('set', {'v': {str(fader): 0.5}, 'src': 'tablet-b'}))
        wait_for(lambda: abs(self.demo.value('In 11', 'Control', 'Fader') - (-13.47)) < 0.01, what='mixer value')

    def test_writes_from_other_sites_are_refused(self):
        fader = [c for c in self.link.layout.layout['channels'] if c['key'] == 'in12'][0]['strip']['f']
        before = self.link.layout.values[fader]
        # a form on some other web page can only send these content types
        self.assertEqual(self.post_set([[fader, 1]], {'Content-Type': 'text/plain'})[0], 403)
        self.assertEqual(self.post_set([[fader, 1]], {'Content-Type': 'application/json',
                                                      'Origin': 'http://evil.example'})[0], 403)
        self.assertEqual(self.request('POST', '/api/reconnect', '{}', {'Content-Type': 'text/plain'})[0], 403)
        self.assertEqual(self.link.layout.values[fader], before)
        same = {'Content-Type': 'application/json', 'Origin': 'http://127.0.0.1:%d' % self.port}
        self.assertEqual(self.post_set([[fader, before]], same)[0], 200)

    def test_bad_requests(self):
        json_type = {'Content-Type': 'application/json'}
        self.assertEqual(self.request('POST', '/api/set', 'not json', json_type)[0], 400)
        self.assertEqual(self.request('POST', '/api/set', '{"changes": [["x", 1]]}', json_type)[0], 400)
        self.assertEqual(self.request('POST', '/api/set', '{}', json_type)[0], 400)
        self.assertEqual(self.request('POST', '/api/other', '{}', json_type)[0], 404)

    def test_debug_endpoint(self):
        status, body = self.request('GET', '/api/debug')
        info = json.loads(body)
        self.assertEqual(status, 200)
        self.assertGreater(info['controls'], 2000)
        self.assertNotIn(b'secret', body)


class FindWithoutMdnsTest(unittest.TestCase):
    """How the mixer is found on an iPad, where an app cannot send mDNS queries."""

    def setUp(self):
        self.demo = DemoMixer()
        self.addCleanup(self.demo.close)

    def test_probe_recognises_the_mixer(self):
        self.assertEqual(discover.probe('127.0.0.1', self.demo.port), ('mixer', ('Demo TouchMix', 'MicroX16')))

    def test_probe_tells_other_answers_apart(self):
        closed = socket.socket()
        closed.bind(('127.0.0.1', 0))
        port = closed.getsockname()[1]
        closed.close()
        self.assertEqual(discover.probe('127.0.0.1', port)[0], 'refused')

        other = socket.socket()                     # something that listens but is not a mixer
        other.bind(('127.0.0.1', 0))
        other.listen()
        self.addCleanup(other.close)

        def banner():
            try:
                conn, _ = other.accept()
                conn.sendall(b'SSH-2.0-OpenSSH_9.6\r\n')
                time.sleep(0.3)
                conn.close()
            except OSError:
                pass
        threading.Thread(target=banner, daemon=True).start()
        self.assertEqual(discover.probe('127.0.0.1', other.getsockname()[1], read_timeout=0.5)[0], 'open')

    def test_known_port_is_tried_first(self):
        self.assertEqual(discover.find_port('127.0.0.1', known=(self.demo.port,), scan=False), (self.demo.port, ''))

    def test_scan_finds_a_port_nobody_told_us(self):
        port = self.demo.port
        closed = socket.socket()
        closed.bind(('127.0.0.1', 0))
        stale = closed.getsockname()[1]
        closed.close()
        found = discover.find_port('127.0.0.1', known=(stale,), scan_range=(port - 40, port + 40))
        self.assertEqual(found, (port, ''))
        self.assertEqual(discover.find_port('127.0.0.1', known=(stale,), scan=False), (None, 'not found'))

    def test_unreachable_host_is_not_scanned(self):
        started = time.time()
        # 192.0.2.0/24 is reserved for documentation: nothing is there
        self.assertEqual(discover.find_port('192.0.2.1', known=(42217,)), (None, 'unreachable'))
        self.assertLess(time.time() - started, 5)

    def test_link_finds_the_mixer_from_its_address_alone(self):
        link = MixerLink(host='127.0.0.1', client_name='iPad')
        link.scan_range = (self.demo.port - 40, self.demo.port + 40)
        link.start()
        self.addCleanup(link.stop)
        wait_for(lambda: online(link), timeout=15, what='link online without mDNS or a port')
        self.assertEqual(link.status['mixer']['name'], 'Demo TouchMix')

    def test_fallback_address_is_used_when_discovery_finds_nothing(self):
        # what --ipad does: no address given, nothing answers mDNS, so try the usual place
        link = MixerLink(client_name='iPad', fallback_host='127.0.0.1')
        link.scan_range = (self.demo.port - 40, self.demo.port + 40)
        link.start()
        self.addCleanup(link.stop)
        wait_for(lambda: online(link), timeout=15, what='link online through the fallback address')

    def test_fruitless_scans_get_rarer_until_someone_asks(self):
        closed = socket.socket()
        closed.bind(('127.0.0.1', 0))
        free = closed.getsockname()[1]
        closed.close()
        link = MixerLink(client_name='iPad', fallback_host='127.0.0.1')
        link.scan_range = (free, free)                 # a "scan" of one port nobody listens on
        self.demo.close()
        pauses = []
        with mock.patch.object(discover, 'browse', return_value=[]):
            for _ in range(6):
                link._next_scan = 0.0
                self.assertEqual(link._find(), ('127.0.0.1', None))
                pauses.append(link._scan_pause)
        self.assertEqual(pauses, [60.0, 120.0, 240.0, 300.0, 300.0, 300.0])
        self.assertIn('--host', link.status['detail'])
        link.reconnect()
        self.assertEqual((link._next_scan, link._scan_pause), (0.0, 30.0))

    def test_discover_reports_a_mixer_found_by_its_address(self):
        out = subprocess.run([sys.executable, '-c',
                              'import sys; from tmremote import discover, __main__ as m\n'
                              'discover.KNOWN_PORTS = (%d,)\n'
                              'sys.exit(m.main(["--discover", "--host", "127.0.0.1"]))' % self.demo.port],
                             cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertRegex(out.stdout, r'127\.0\.0\.1\s+port %d\s+Demo TouchMix \(MicroX16\)' % self.demo.port)

    def test_link_says_why_when_nothing_is_there(self):
        link = MixerLink(host='192.0.2.1', client_name='iPad')
        link.start()
        self.addCleanup(link.stop)
        wait_for(lambda: 'Wi-Fi' in link.status['detail'], timeout=15, what='explanation')
        self.assertEqual(link.status['state'], 'searching')


class WebUITest(unittest.TestCase):

    def get(self, port):
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
        try:
            conn.request('GET', '/')
            return conn.getresponse().status
        except OSError:
            return None
        finally:
            conn.close()

    def test_reopens_a_dead_listening_socket(self):
        # what iOS does to a suspended app: the socket is gone when the app wakes up
        demo = DemoMixer()
        link = MixerLink(host=demo.host, port=demo.port, client_name='Test-Client')
        link.start()
        ui = WebUI('127.0.0.1', 0, link)
        threading.Thread(target=ui.serve_forever, daemon=True).start()
        self.addCleanup(demo.close)
        self.addCleanup(link.stop)
        self.addCleanup(ui.stop)
        wait_for(lambda: self.get(ui.port) == 200, what='web UI up')
        first = ui.server
        first.socket.close()
        wait_for(lambda: ui.server is not first and self.get(ui.port) == 200, timeout=10, what='web UI back on the same port')


    def test_check_notices_a_port_nobody_answers_on_and_reopens_it(self):
        demo = DemoMixer()
        link = MixerLink(host=demo.host, port=demo.port, client_name='Test-Client')
        ui = WebUI('127.0.0.1', 0, link)
        ui.start()
        self.addCleanup(demo.close)
        self.addCleanup(ui.stop)
        wait_for(lambda: self.get(ui.port) == 200, what='web UI up')
        self.assertTrue(ui.check())
        self.assertEqual(ui.page_hits, 1)
        # a listening socket that iOS took away gives no error; from outside it just does not answer
        free = socket.socket()
        free.bind(('127.0.0.1', 0))
        dead_port = free.getsockname()[1]
        free.close()
        first, ui.port = ui.server, dead_port
        self.assertFalse(ui.check())
        wait_for(lambda: ui.server is not first and ui.check(), timeout=10, what='a new listening socket')
        self.assertEqual(self.get(dead_port), 200)


class ThreadingTest(unittest.TestCase):

    def test_no_class_builds_on_the_thread_class(self):
        # threading.Thread has private attributes that differ per Python version (_stop up to 3.12,
        # _handle in 3.13). A subclass using such a name works on one version and fails on the next,
        # which is what stopped 0.1.1 on the iPad. Own a thread instead of being one.
        import inspect
        import pkgutil
        import tmremote
        found = []
        for info in pkgutil.iter_modules(tmremote.__path__):
            module = __import__('tmremote.' + info.name, fromlist=['x'])
            for name, cls in inspect.getmembers(module, inspect.isclass):
                if cls.__module__ == module.__name__ and issubclass(cls, threading.Thread):
                    found.append('%s.%s' % (info.name, name))
        self.assertEqual(found, [])


class RunnerTest(unittest.TestCase):
    """Stopping in one piece, also when the main loop is taken away, as a-Shell does on Ctrl-C."""

    def parts(self):
        demo = DemoMixer()
        link = MixerLink(host=demo.host, port=demo.port, client_name='Test-Client')
        web = WebUI('127.0.0.1', 0, link)
        link.start()
        web.start()
        wait_for(lambda: online(link), what='link online')
        return demo, link, web

    def refused(self, port):
        try:
            socket.create_connection(('127.0.0.1', port), timeout=1).close()
            return False
        except OSError:
            return True

    def test_lifeline_fires_only_when_the_beats_stop(self):
        fired = threading.Event()
        life = runner.Lifeline(fired.set, patience=0.4, interval=0.05)
        life.start()
        for _ in range(20):
            life.beat()
            time.sleep(0.03)
        self.assertFalse(fired.is_set())
        self.assertTrue(fired.wait(3), 'no alarm after the beats stopped')
        life.join(2)

        quiet = threading.Event()
        life = runner.Lifeline(quiet.set, patience=0.2, interval=0.05)
        life.start()
        life.release()                              # a normal end is not an alarm
        life.join(2)
        self.assertFalse(quiet.is_set())

    def test_stopping_leaves_no_thread_behind(self):
        before = set(threading.enumerate())
        demo, link, web = self.parts()
        stream = http.client.HTTPConnection('127.0.0.1', web.port, timeout=10)     # an open event stream
        stream.request('GET', '/api/events')
        self.assertEqual(stream.getresponse().status, 200)
        idle = socket.create_connection(('127.0.0.1', web.port))                    # a browser connection doing nothing
        self.addCleanup(stream.close)
        self.addCleanup(idle.close)

        stop = threading.Event()
        loop = threading.Thread(target=runner.run, args=(stop, link, web, demo))
        loop.start()
        time.sleep(0.6)
        self.assertTrue(loop.is_alive())
        started = time.time()
        stop.set()
        loop.join(10)
        self.assertFalse(loop.is_alive())
        self.assertLess(time.time() - started, 6)
        wait_for(lambda: not (set(threading.enumerate()) - before), timeout=5,
                 what='all threads gone, still there: %s' % sorted(t.name for t in set(threading.enumerate()) - before))
        self.assertTrue(self.refused(web.port))
        self.assertTrue(self.refused(demo.port))

    def test_bridge_stops_itself_when_the_main_loop_is_gone(self):
        class StallingStop:
            """The stop event of a main loop that, after a few rounds, never comes back from
            waiting: what the rest of the program sees when that thread is ended from outside."""
            def __init__(self):
                self.flag, self.rounds = threading.Event(), 0

            def wait(self, timeout):
                self.rounds += 1
                if self.rounds > 3:
                    self.flag.wait()
                    return True
                return self.flag.wait(timeout)

            def set(self):
                self.flag.set()

            def is_set(self):
                return self.flag.is_set()

        before = set(threading.enumerate())
        demo, link, web = self.parts()
        stop = StallingStop()
        with mock.patch.object(runner, 'ORPHANED_AFTER', 1.0), self.assertLogs('tmremote', level='WARNING') as logs:
            loop = threading.Thread(target=runner.run, args=(stop, link, web, demo))
            loop.start()
            wait_for(lambda: not link.is_alive(), timeout=8, what='link stopped by the lifeline')
            loop.join(5)
        self.assertIn('main loop has stopped', ' '.join(logs.output))
        self.assertTrue(self.refused(web.port))
        wait_for(lambda: not (set(threading.enumerate()) - before), timeout=5, what='all threads gone')

    def test_simulator_reopens_a_dead_listening_socket(self):
        demo = DemoMixer()
        self.addCleanup(demo.close)
        self.assertTrue(demo.check())
        port = demo.port
        demo._shut(demo.srv)                       # what iOS does to a frozen app
        self.assertFalse(demo.check())             # notices, and listens again
        self.assertTrue(demo.check())
        self.assertEqual(demo.port, port)
        self.assertEqual(discover.probe('127.0.0.1', port)[0], 'mixer')


class PackagingTest(unittest.TestCase):

    def start(self, command, cwd, env=None):
        full = dict(os.environ, PYTHONPATH=ROOT)
        full.update(env or {})
        proc = subprocess.Popen(command, cwd=cwd, env=full, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.terminate)
        lines = []

        def read():
            for line in proc.stdout:
                lines.append(line)
        threading.Thread(target=read, daemon=True).start()
        return proc, lines

    def url(self, lines):
        match = re.search(r'http://127\.0\.0\.1:(\d+)/', ''.join(lines))
        return int(match.group(1)) if match else None

    def folder(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return tmp.name

    def fake_browser(self, folder, loads_the_page):
        """A stand-in for a-Shell's `internalbrowser` command. Returns the environment to run with."""
        os.mkdir(os.path.join(folder, 'bin'))
        script = os.path.join(folder, 'bin', 'internalbrowser')
        with open(script, 'w') as f:
            f.write('#!/bin/sh\necho "$1" >> "$MARK"\n')
            if loads_the_page:
                f.write('exec "$PY" -c "import sys, urllib.request; '
                        'urllib.request.urlopen(sys.argv[1], timeout=5).read()" "$1"\n')
        os.chmod(script, 0o755)
        return {'PATH': os.path.join(folder, 'bin') + os.pathsep + os.environ.get('PATH', ''),
                'MARK': os.path.join(folder, 'opened'), 'PY': sys.executable}

    def test_single_file_build_runs_on_its_own(self):
        sys.path.insert(0, os.path.join(ROOT, 'tools'))
        import build_pyz
        with tempfile.TemporaryDirectory() as tmp:
            pyz = build_pyz.build(os.path.join(tmp, 'tmremote.pyz'))
            self.assertLess(pyz.stat().st_size, 200 * 1024)
            # -I: nothing but the file itself and the standard library can be imported
            _, lines = self.start([sys.executable, '-I', str(pyz), '--demo', '--bind', '127.0.0.1', '--http-port', '0'], tmp)
            wait_for(lambda: self.url(lines), what='address printed')
            for path, marker in (('/', b'<!DOCTYPE html>'), ('/app.js', b'EventSource'), ('/icon.png', b'PNG')):
                conn = http.client.HTTPConnection('127.0.0.1', self.url(lines), timeout=5)
                conn.request('GET', path)
                response = conn.getresponse()
                self.assertEqual(response.status, 200, path)
                self.assertIn(marker, response.read(), path)
                conn.close()

    def test_ipad_mode_moves_to_a_free_port_and_other_modes_say_so(self):
        busy = socket.socket()
        busy.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            busy.bind(('127.0.0.1', 8080))
        except OSError:
            pass                                  # something else already has it: just as good
        busy.listen()
        self.addCleanup(busy.close)
        _, lines = self.start([sys.executable, '-m', 'tmremote', '--demo', '--ipad'], self.folder())
        wait_for(lambda: self.url(lines), what='address printed')
        self.assertNotEqual(self.url(lines), 8080)
        proc, lines = self.start([sys.executable, '-m', 'tmremote', '--demo', '--bind', '127.0.0.1'], ROOT)
        wait_for(lambda: proc.poll() is not None, what='exit')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('Cannot listen on port 8080', ''.join(lines))

    def test_command_line_name_is_cleaned(self):
        _, lines = self.start([sys.executable, '-m', 'tmremote', '--demo', '--name', "Sam's-iPad",
                               '--bind', '127.0.0.1', '--http-port', '0'], ROOT)
        wait_for(lambda: 'appears on the mixer as "SamsiPad"' in ''.join(lines), what='cleaned name')
        self.assertIn('trouble with punctuation', ''.join(lines))

    def test_ipad_mode_serves_this_device_only_and_explains_itself(self):
        # on a desktop there is no a-Shell browser to open, so it must fall back to instructions
        _, lines = self.start([sys.executable, '-m', 'tmremote', '--demo', '--ipad', '--http-port', '0'],
                              self.folder())
        wait_for(lambda: 'Split View' in ''.join(lines), what='fallback instructions')
        out = ''.join(lines)
        self.assertIsNotNone(self.url(lines))
        self.assertEqual(re.findall(r'http://([0-9.]+):', out.split('This controller')[0]), ['127.0.0.1'])

    # a-Shell drops a request to open its browser unless it comes from the thread the command runs on
    OPEN_ON_WHICH_THREAD = (
        'import os, sys, threading\n'
        'from tmremote import __main__ as m\n'
        'real = os.system\n'
        'def system(command):\n'
        '    on_main = threading.current_thread() is threading.main_thread()\n'
        '    print("OPENED-ON-MAIN" if on_main else "OPENED-ON-OTHER", flush=True)\n'
        '    return real(command)\n'
        'os.system = system\n'
        'm.PAGE_WAIT = %s\n'
        'sys.exit(m.main(["--demo", "--ipad", "--http-port", "0"]))\n')

    def test_ipad_mode_opens_the_page_from_the_main_thread_and_stops_cleanly(self):
        folder = self.folder()
        proc, lines = self.start([sys.executable, '-c', self.OPEN_ON_WHICH_THREAD % '8.0'], folder,
                                 self.fake_browser(folder, loads_the_page=True))
        wait_for(lambda: 'the page is open' in ''.join(lines), what='page seen by the server')
        out = ''.join(lines)
        self.assertIn('OPENED-ON-MAIN', out)
        self.assertNotIn('OPENED-ON-OTHER', out)
        with open(os.path.join(folder, 'opened')) as f:
            self.assertEqual(f.read().strip(), 'http://127.0.0.1:%d/' % self.url(lines))

        proc.send_signal(signal.SIGINT)
        wait_for(lambda: proc.poll() is not None, what='exit after Ctrl-C')
        self.assertEqual(proc.returncode, 0)
        out = ''.join(lines)
        self.assertNotIn('Split View', out)
        self.assertNotIn('Traceback', out)

        with open(os.path.join(folder, 'tmremote.log')) as f:          # --ipad keeps a log by default
            log_text = f.read()
        self.assertIn('tmremote %s, Python' % __version__, log_text)
        self.assertIn('the page is open', log_text)
        self.assertIn('Demo mode', log_text)
        self.assertIn('bridge stopped', log_text)

    def test_ipad_mode_says_what_to_do_when_no_page_comes_up(self):
        # the command reports success and nothing happens: seen from outside, a-Shell does just that
        folder = self.folder()
        _, lines = self.start([sys.executable, '-c', self.OPEN_ON_WHICH_THREAD % '0.5'], folder,
                              self.fake_browser(folder, loads_the_page=False))
        wait_for(lambda: 'did not open by itself' in ''.join(lines), what='instructions after the wait')
        self.assertIn('Split View', ''.join(lines))
        self.assertTrue(os.path.exists(os.path.join(folder, 'opened')))

    def test_a_second_run_keeps_the_log_of_the_one_before(self):
        folder = self.folder()
        for _ in range(2):
            proc, lines = self.start([sys.executable, '-m', 'tmremote', '--demo', '--ipad', '--http-port', '0'], folder)
            wait_for(lambda: 'Split View' in ''.join(lines), what='started')
            proc.send_signal(signal.SIGINT)
            wait_for(lambda: proc.poll() is not None, what='exit')
        self.assertEqual(sorted(os.listdir(folder)), ['tmremote.log', 'tmremote.log.1'])


if __name__ == '__main__':
    unittest.main()
