"""Tests for the bridge. They run against the simulated mixer in tmremote.demo,
so they need no hardware:

    python3 -m unittest discover -s tests
"""
import collections
import errno
import http.client
import json
import logging
import math
import os
import queue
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

from tmremote import __version__, curves, discover, model, names, protocol as P, runner      # noqa: E402
from tmremote.demo import DemoMixer                              # noqa: E402
from tmremote import link as link_module                         # noqa: E402
from tmremote.link import MixerLink, Subscriber, default_client_name, safe_client_name    # noqa: E402
from tmremote.server import WebUI                                # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')

# No test asks around on the network this computer happens to be on: a test that is about
# that search says which addresses there are.
REAL_OWN_NETWORKS = discover.own_networks
discover.own_networks = lambda: []


def wait_for(condition, timeout=8.0, what='condition'):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError('timed out waiting for ' + what)


def online(link):
    return link.status['state'] == 'online' and link.status['access'] != 'unknown'


def dns_name(labels):
    return b''.join(bytes([len(raw)]) + raw for raw in (label.encode('utf-8') for label in labels)) + b'\0'


def dns_record(labels, rtype, rdata):
    return dns_name(labels) + struct.pack('>HHIH', rtype, 1, 120, len(rdata)) + rdata


class FakeResponder:
    """The mDNS responder of a device, as far as a question sent straight to it goes.

    style 'full' answers the service question with everything at once, as responders usually do;
    'bare' only names the service and has to be asked for the port; 'mute' says nothing."""
    SERVICE = ('_ds2inet', '_tcp', 'local')

    def __init__(self, port, style='full', instance='Band TouchMix'):
        self.mixer_port, self.style = port, style
        self.instance = (instance,) + self.SERVICE
        self.questions = []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(('127.0.0.1', 0))
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def close(self):
        self.sock.close()
        self.thread.join(2)

    def records(self, labels, rtype):
        host = ('mixer', 'local')
        ptr = dns_record(self.SERVICE, 12, dns_name(self.instance))
        srv = dns_record(self.instance, 33, struct.pack('>HHH', 0, 0, self.mixer_port) + dns_name(host))
        text = b''.join(bytes([len(item)]) + item for item in (b'ProtocolVersion=1', b'DeviceType=MicroX16'))
        txt = dns_record(self.instance, 16, text)
        a = dns_record(host, 1, socket.inet_aton('127.0.0.1'))
        if self.style == 'mute':
            return []
        if rtype == 12 and labels == self.SERVICE:
            return [ptr] if self.style == 'bare' else [ptr, srv, txt, a]
        if labels == self.instance:
            return {33: [srv, a], 16: [txt]}.get(rtype, [])
        return []

    def serve(self):
        while True:
            try:
                data, sender = self.sock.recvfrom(2048)
                ident = struct.unpack_from('>H', data)[0]
                labels, pos = discover._labels(data, 12)
                rtype = struct.unpack_from('>H', data, pos)[0]
                self.questions.append((tuple(labels), rtype, sender[1]))
                records = self.records(tuple(labels), rtype)
                if records:
                    self.sock.sendto(struct.pack('>HHHHHH', ident, 0x8400, 0, len(records), 0, 0)
                                     + b''.join(records), sender)
            except OSError:
                return


class SilentDevice:
    """Stands in for the socket module inside tmremote.discover, and makes 127.0.0.1 behave like a
    device that says nothing at all on a port it does not serve, instead of refusing it.

    Such ports are sent to a listening socket whose queue is full: the system drops further
    connection attempts to it without a word."""

    def __init__(self, serves):
        self.serves = set(serves)
        self.hole = socket.socket()
        self.hole.bind(('127.0.0.1', 0))
        self.hole.listen(0)
        self.fill = []
        for _ in range(3):
            caller = socket.socket()
            caller.setblocking(False)
            caller.connect_ex(self.hole.getsockname())
            self.fill.append(caller)
        time.sleep(0.2)

    def close(self):
        for sock in self.fill + [self.hole]:
            sock.close()

    def __getattr__(self, name):
        return getattr(socket, name)

    def route(self, address):
        return address if address[1] in self.serves else self.hole.getsockname()

    def socket(self, *args, **kwargs):
        device = self

        class Routed(socket.socket):
            def connect_ex(self, address):
                return super().connect_ex(device.route(address))

        return Routed(*args, **kwargs)

    def create_connection(self, address, timeout=None):
        return socket.create_connection(self.route(address), timeout)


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

    def test_poll_for_inputs_9_to_16_differs_only_in_the_input_numbers(self):
        first, second = P.poll(7), P.poll(7, P.METER_BANKS[1])
        self.assertEqual(first, P.poll(7, range(1, 9)))
        self.assertEqual(first[14:], bytes.fromhex('03000a000300' + ''.join('00%02x0100' % n for n in range(8))))
        self.assertEqual(second[14:], bytes.fromhex('03000a000300' + ''.join('00%02x0100' % n for n in range(8, 16))))
        self.assertEqual((len(second), second[:20]), (52, first[:20]))
        self.assertEqual(P.parse_poll_request(second[6:]), (7, list(range(9, 17))))

    def test_meter_request_names_eight_inputs_and_none_past_16(self):
        # nothing else has been seen to work on a real mixer
        for inputs in (range(1, 8), range(1, 10), range(10, 18), range(0, 8), [], [1.0] * 8):
            with self.assertRaises(ValueError, msg=inputs):
                P.poll(1, inputs)

    def test_poll_reply_is_main_left_and_right_and_a_level_for_each_input(self):
        levels = [0.5, 0.25] + [n / 16 for n in range(8)]
        payload = struct.pack('<IH10f', 77, 40, *levels)
        self.assertEqual(len(payload), 46)
        self.assertEqual(P.parse_poll_reply(payload), (77, levels))
        # whole levels only, and nothing past the size the reply states
        self.assertEqual(P.parse_poll_reply(payload[:-1]), (77, levels[:-1]))
        self.assertEqual(P.parse_poll_reply(payload + b'\x01\x02\x03\x04\x05'), (77, levels))
        self.assertEqual(P.parse_poll_reply(struct.pack('<IH', 3, 0)), (3, []))
        with self.assertRaises(P.ProtocolError):
            P.parse_poll_reply(b'\x01\x00\x00\x00\x28')

    def test_poll_reply_as_versions_before_0_1_8_misread_it(self):
        # A real TouchMix-16 with a signal on input 2 only. Earlier versions took the levels to
        # start two bytes late, and showed -6.901515719015995e+28 in third place for this reply:
        # the lower half of input 2's level, read as the upper half of a number.
        level = struct.unpack('<f', bytes.fromhex('5fef803e'))[0]
        payload = struct.pack('<IH10f', 9, 40, 0, 0, 0, level, 0, 0, 0, 0, 0, 0)
        self.assertEqual(struct.unpack_from('<9f', payload, 8)[2], -6.901515719015995e+28)
        seq, levels = P.parse_poll_reply(payload)
        self.assertEqual(levels[3], level)
        self.assertAlmostEqual(level, 0.2518, places=4)
        self.assertEqual(P.meter_level(level), 0.252)

    def test_levels_as_the_page_gets_them(self):
        # places on the mixer's meter, to a thousandth; nothing below none
        self.assertEqual([P.meter_level(v) for v in (1.0, 0.7762, 0.0104, 2.0, 1e-5)], [1.0, 0.776, 0.01, 2.0, 0.0])
        self.assertEqual([P.meter_level(v) for v in (0.0, -0.0, -1.0, float('nan'))], [0.0] * 4)

    def test_the_mixer_s_meter_as_a_real_one_was_read(self):
        # What the page showed (0.1.8, as 20 * log10 of the level) against a TouchMix-16's own
        # meter: its first segment lit, lit to its 0 mark, to its last yellow segment, clipping.
        # The meter lights the nearest whole number of its segments.
        def lit(shown):
            return int(10 ** (shown / 20) * P.METER_SEGMENTS + 0.5)
        self.assertEqual([lit(shown) for shown in (-40.0, -39.6, -2.2, -0.2, 0.0)],
                         [0, 1, P.METER_ZERO, P.METER_SEGMENTS - 1, P.METER_SEGMENTS])
        self.assertEqual((P.METER_SEGMENTS, P.METER_ZERO), (48, 37))

    def test_the_meter_in_decibels_as_a_real_one_was_measured(self):
        # A TouchMix-16's Main fader held against its meter: the fader's marks, and how far up the
        # meter (in percent of its height) each one stands. 2 % of the meter to a decibel.
        read = ((10, 96.6), (5, 86.8), (0, 76.6), (-10, 56.6), (-20, 36.6), (-30, 16.6))
        for db, percent in read:
            self.assertLess(abs(P.meter_db(percent / 100) - db), 0.3, (db, percent))
            self.assertLess(abs(100 * P.meter_place(db) - percent), 0.6, (db, percent))
        self.assertEqual(P.METER_DB, 50.0)
        self.assertEqual(P.meter_db(P.METER_ZERO / P.METER_SEGMENTS), 0.0)
        # the meter ends: -40 on the fader stood at its very bottom
        self.assertEqual([P.meter_place(db) for db in (-38.6, -40, -200, 11.5, 12, 99)], [0.0, 0.0, 0.0, 1.0, 1.0, 1.0])
        for db in (-38, -20.5, -3, 0, 4.2, 11):
            self.assertAlmostEqual(P.meter_db(P.meter_place(db)), db, places=9)

    def test_a_level_clips_when_it_lights_the_meter_s_last_segment(self):
        self.assertEqual([P.meter_clips(v) for v in (1.0, 0.99, 0.9897, 2.0)], [True] * 4)
        self.assertEqual([P.meter_clips(v) for v in (0.989, 0.9772, 0.5, 0.0, -1.0)], [False] * 5)

    def test_clip_notices_as_a_real_mixer_sent_them(self):
        # A TouchMix-16, unasked, at the moment its input 1 clipped: first this,
        first = bytes.fromhex('99999999 0800 ff000100 ff010200')
        self.assertEqual(P.parse_clip_notice(first), [(0xFF, 0, 1, 0), (0xFF, 1, 2, 0)])
        # then three times this, 80 ms apart.
        later = bytes.fromhex('99999999 1000 ff000100 ff000200 ff010200 ff020200')
        entries = P.parse_clip_notice(later)
        self.assertEqual(entries, [(0xFF, 0, 1, 0), (0xFF, 0, 2, 0), (0xFF, 1, 2, 0), (0xFF, 2, 2, 0)])
        # an input is named as a poll asks for it, with ff in front; the others are Aux 1 to 3
        self.assertEqual([P.clipped_input(entry) for entry in entries], [1, None, None, None])
        self.assertEqual([P.clipped_block(entry) for entry in entries], [(1, 0), (2, 0), (2, 1), (2, 2)])
        self.assertEqual([P.clipped_input(entry) for entry in ((0xFF, 15, 1, 0), (0xFF, 16, 1, 0), (0, 3, 1, 0),
                                                               (0xFF, 3, 1, 1))], [16, None, None, None])
        self.assertEqual(P.parse_clip_notice(struct.pack('<IH', P.CLIP_NOTICE, 0)), [])
        # and this came at the start of the session: not a clip notice, whatever it is
        self.assertIsNone(P.parse_clip_notice(bytes.fromhex('aaaaaaaa 7000') + bytes(112)))
        for not_one in (b'', first[:5], struct.pack('<IH10f', 7, 40, *[0.5] * 10), first[:-1], first + b'\0'):
            self.assertIsNone(P.parse_clip_notice(not_one), not_one)
        # the simulator's own
        (kind, payload), = P.Splitter().feed(P.clip_notice(entries))
        self.assertEqual((kind, payload), (P.POLL_RESP, later))

    def test_a_clip_notice_names_blocks_of_the_settings_file(self):
        # A TouchMix-16 sent this 19 times in 1.5 s, while Main's level stood at the top of the
        # meter on both sides. Its settings file has Main as <Channel Type="3" Instance="0">.
        entries = P.parse_clip_notice(bytes.fromhex('99999999 0800 ff000300 ff000300'))
        self.assertEqual([P.clipped_block(entry) for entry in entries], [(3, 0), (3, 0)])
        self.assertEqual([P.clipped_input(entry) for entry in entries], [None, None])
        # an entry that asks for a level is not one that names a clip, nor is one with something at its end
        self.assertEqual([P.clipped_block(entry) for entry in ((0, 0, 3, 0), (10, 0, 15, 0), (0xFF, 0, 3, 1))],
                         [None, None, None])

    def test_a_level_is_asked_for_by_the_numbers_of_its_block_in_the_settings_file(self):
        # The official app's third request, as Touchmix-Revive recorded it. A TouchMix-16 has
        # 2-Trk PB as <Channel Type="15" Instance="0">, and it is stereo: left and right.
        self.assertEqual(P.block_entries((15, 0), stereo=True), [(0, 0, 15, 0), (10, 0, 15, 0)])
        self.assertEqual(P.entries_request(P.block_entries((15, 0), stereo=True)),
                         bytes.fromhex('03000a000300 00000f00 0a000f00'))
        # An input is Type 1 and its Instance counts from 0: the entries of the app's first request.
        self.assertEqual(P.block_entries((1, 4)), [(0, 4, 1, 0)])
        self.assertEqual(P.input_entries([5, 16]), [(0, 4, 1, 0), (0, 15, 1, 0)])
        for bank in P.METER_BANKS:
            self.assertEqual(P.poll_entries(7, P.input_entries(bank)), P.poll(7, bank))

        message = P.poll_entries(9, P.block_entries((2, 5)) + P.block_entries((16, 1), stereo=True))
        (kind, payload), = P.Splitter().feed(message)
        self.assertEqual((kind, len(message)), (P.POLL_REQ, 6 + 8 + 6 + 12))
        self.assertEqual(P.parse_poll_entries(payload), (9, [(0, 5, 2, 0), (0, 1, 16, 0), (10, 1, 16, 0)]))
        self.assertEqual(P.parse_poll_request(payload), (9, [None, None, None]))
        # never more at once than the app asks for, and nothing but four small numbers to an entry
        for entries in ([], [(0, 0, 1, 0)] * 9, [(0, 0, 1)], [(0, 0, 256, 0)], [(0, -1, 1, 0)], [(0, 0, 1.0, 0)]):
            with self.assertRaises(ValueError, msg=entries):
                P.entries_request(entries)
        for block in ((256, 0), (1, -1), (1.0, 0)):
            with self.assertRaises(ValueError, msg=block):
                P.block_entries(block)

    def test_an_action_s_numbers_are_read_without_its_text(self):
        payload = struct.pack('<HfIH', 28, 1.0, 0x00010002, 6) + b'secret'
        self.assertEqual(P.parse_action(payload), (28, 1.0, 0x00010002, 6))
        self.assertEqual(P.parse_action(payload[:12]), (28, 1.0, 0x00010002, 6))
        with self.assertRaises(P.ProtocolError):
            P.parse_action(payload[:11])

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
        self.assertIsNone(curves.curve_for('input', False, 'Control', 'Arm'))
        self.assertEqual(curves.curve_for('input', False, 'Control', 'Phantom'), curves.SWITCH)
        self.assertIsNone(curves.curve_for('input', True, 'Control', 'Source'))
        self.assertIsNone(curves.curve_for('input', False, 'Comp', 'Mode'))
        self.assertIsNone(curves.curve_for('bus', False, 'Speaker', 'Enable'))

    def test_a_filter_has_one_switch(self):
        # In a real mixer's settings FxEnbl is on in every filter, used or not;
        # BndEnbl is the filter's on/off. FxEnbl has no curve, so it is never written.
        for kind, section in (('input', 'Lo-Cut'), ('input', 'Hi-Cut'), ('bus', 'Lo-Cut'), ('bus', 'Hi-Cut'),
                              ('fx', 'HPF'), ('pb', 'HPF')):
            self.assertIs(curves.curve_for(kind, False, section, 'BndEnbl'), curves.SWITCH, (kind, section))
            self.assertIsNone(curves.curve_for(kind, False, section, 'FxEnbl'), (kind, section))
        for kind in ('input', 'bus', 'fx', 'pb'):
            self.assertIs(curves.curve_for(kind, False, 'EQ', 'BndEnbl'), curves.SWITCH, kind)
            self.assertIs(curves.curve_for(kind, False, 'EQ', 'FxEnbl'), curves.SWITCH, kind)    # "EQ in"
        self.assertIsNone(curves.curve_for('dca', False, 'EQ', 'BndEnbl'))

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

    def test_every_channel_keeps_the_numbers_the_mixer_gives_its_block(self):
        # as a real TouchMix-16 (firmware 3.0) has them in its settings file
        ids = self.built.ids
        self.assertEqual([ids[key] for key in ('main', 'in1', 'in16', 'st17', 'st19', 'pb', 'rec')],
                         [(3, 0), (1, 0), (1, 15), (14, 0), (14, 1), (15, 0), (18, 0)])
        self.assertEqual([ids[key] for key in ('aux1', 'aux6', 'aux7', 'aux9', 'fx1', 'fx4', 'dca8', 'mgfx')],
                         [(2, 0), (2, 5), (16, 0), (16, 1), (8, 0), (8, 3), (7, 7), (12, 8)])
        self.assertEqual(sorted(ids), sorted(self.channels))
        blocks = self.built.blocks
        self.assertEqual([blocks[block] for block in ((3, 0), (1, 11), (2, 0), (16, 0), (15, 0), (13, 0), (5, 0))],
                         ['Main', 'In 12', 'Aux 1', 'Aux 7/8', '2-Trk PB', 'Global', 'Rta Local'])
        # which of them have a left and a right is the mixer's own word as well
        self.assertEqual(sorted(key for key, two in self.built.stereo.items() if two),
                         sorted(['main', 'st17', 'st19', 'pb', 'rec', 'aux7', 'aux9', 'fx1', 'fx2', 'fx3', 'fx4']))

    def test_a_settings_file_without_block_numbers_still_loads(self):
        xml = re.sub(rb'<Channel Type="\d+" Instance="\d+"', b'<Channel', self.xml)
        built = model.build(*model.parse_config(xml))
        self.assertEqual((built.ids, built.blocks), ({}, {}))
        self.assertEqual(len(built.layout['channels']), len(self.channels))
        for odd in (b'Type="x" Instance="0"', b'Type="1" Instance="300"', b'Type="-1" Instance="0"'):
            xml = self.xml.replace(b'<Channel Type="1" Instance="0"', b'<Channel ' + odd)
            built = model.build(*model.parse_config(xml))
            self.assertNotIn('in1', built.ids, odd)
            self.assertEqual(built.ids['in2'], (1, 1))
        # two blocks that claim the same numbers: the first one has them
        xml = self.xml.replace(b'<Channel Type="1" Instance="1" ', b'<Channel Type="1" Instance="0" ')
        built = model.build(*model.parse_config(xml))
        self.assertEqual(built.ids['in1'], (1, 0))
        self.assertNotIn('in2', built.ids)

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

    def test_an_aux_or_fx_mix_leaves_whole_groups_of_strips_out(self):
        # The page shows a mix other than Main as the sends to it, so a channel with no send to that mix has
        # no strip there. For whole groups of them the bottom bar keeps a dimmed button that says where they
        # are, and it goes by this: which groups have a send to which kind of mix.
        def groups_in(mix):
            return {ch['group'] for ch in self.channels.values() if mix in ch.get('sends', {})}
        every = [g['key'] for g in self.built.layout['groups']]
        self.assertEqual(every, ['in', 'st', 'fx', 'aux', 'dca'])
        # the bar has a place for every group that has strips at all
        self.assertEqual({ch['group'] for ch in self.channels.values()} - {'main'}, set(every))
        mixes = {mix['key']: mix['kind'] for mix in self.built.layout['mixes']}
        self.assertEqual(sorted(set(mixes.values())), ['aux', 'fx', 'main'])
        for key, kind in mixes.items():
            if kind == 'aux':                 # the FX returns go to the auxes; aux masters and DCAs do not
                self.assertEqual(groups_in(key), {'in', 'st', 'fx'}, key)
            elif kind == 'fx':                # and nothing but inputs feeds an effect
                self.assertEqual(groups_in(key), {'in', 'st'}, key)
        # 2-Trk Rec is in no mix but Main, yet its group has other strips there
        self.assertEqual(self.channels['rec']['sends'], {})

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

    def test_filters_and_bands_can_be_switched_on_every_kind_of_channel(self):
        for key, top, filters, bands in (
                ('in1', 'In 1', (('Low cut', 'Lo-Cut'), ('High cut', 'Hi-Cut')), 4),
                ('st17', 'Stereo In 17/18', (('Low cut', 'Lo-Cut'), ('High cut', 'Hi-Cut')), 4),
                ('main', 'Main', (('Low cut', 'Lo-Cut'), ('High cut', 'Hi-Cut')), 6),
                ('aux1', 'Aux 1', (('Low cut', 'Lo-Cut'), ('High cut', 'Hi-Cut')), 6),
                ('aux7', 'Aux 7/8', (('Low cut', 'Lo-Cut'), ('High cut', 'Hi-Cut')), 6),
                ('fx1', 'FX 1', (('Low cut', 'HPF'),), 2),
                ('pb', '2-Trk PB', (('Low cut', 'HPF'),), 2)):
            controls = [s for s in self.channels[key]['sections'] if s['title'] == 'EQ'][0]['controls']
            for group, section in filters:
                card = [c for c in controls if c.get('g') == group]
                self.assertEqual([c['l'] for c in card], ['Filter on', 'Freq'], (key, group))
                self.assertEqual(card[0]['i'], self.demo.find(top, section, 'BndEnbl'), (key, group))
                self.assertEqual(card[1]['i'], self.demo.find(top, section, 'Freq'), (key, group))
                # the block's other switch is not offered, so it cannot be written
                self.assertNotIn(self.demo.find(top, section, 'FxEnbl'), self.built.curves, (key, group))
            on = [c['i'] for c in controls if c['l'] == 'Band on']
            self.assertEqual(on, [self.demo.find(top, 'EQ', 'BndEnbl', n) for n in range(bands)], key)

    def test_two_track_record_is_a_fader_and_a_cue_button(self):
        keys = list(self.channels)
        self.assertEqual(keys[keys.index('pb') + 1], 'rec')
        rec = self.channels['rec']
        self.assertEqual((rec['label'], rec['group'], rec['sections'], rec['sends']), ('2-Trk Rec', 'st', [], {}))
        self.assertEqual(rec['strip'], {'f': self.demo.find('2-Trk Rec', 'Control', 'Fader'),
                                        's': self.demo.find('2-Trk Rec', 'Control', 'Solo')})
        # its recording controls are not understood, so they are not offered
        for name in ('2-Track Arm', '2-Track Record Source', '2-Track pre/post'):
            pid = self.demo.find('2-Trk Rec', 'Control', name)
            self.assertNotIn(pid, self.built.curves)
            self.assertNotIn(pid, self.built.shown)

    def test_strip_lights_follow_the_mixers_own(self):
        def lights(key):
            return [(light['l'], light['i']) for light in self.channels[key]['lights']]
        find = self.demo.find
        self.assertEqual(lights('in3'), [('48', find('In 3', 'Control', 'Phantom')), ('G', find('In 3', 'Gate', 'Enable')),
                                         ('C', find('In 3', 'Comp', 'Enable')), ('PB', find('In 3', 'Control', 'Source'))])
        self.assertEqual([label for label, _ in lights('st17')], ['G', 'C', 'PB'])    # no phantom power there
        self.assertEqual(lights('aux1'), [('L', find('Aux 1', 'Comp', 'Enable')),
                                          ('AF', find('Aux 1', 'Anti FB', 'FxEnbl'))])
        self.assertEqual(lights('main'), [('L', find('Main', 'Comp', 'Enable')),
                                          ('AF', find('Main', 'Anti FB', 'FxEnbl'))])
        for key in ('aux7', 'aux9'):                   # the stereo auxes have no anti-feedback filters
            self.assertEqual([label for label, _ in lights(key)], ['L'], key)
        for key in ('fx1', 'pb', 'rec', 'dca1', 'mg1'):
            self.assertEqual(lights(key), [], key)
        # every light has a value from the start
        for ch in self.channels.values():
            for light in ch['lights']:
                self.assertIn(self.built.values[light['i']], (0.0, 1.0))
        self.assertEqual(self.built.values[find('In 3', 'Control', 'Phantom')], 1.0)
        self.assertEqual(self.built.values[find('In 4', 'Control', 'Phantom')], 0.0)

    def test_playback_is_shown_but_cannot_be_written(self):
        for top in ('In 1', 'In 16', 'Stereo In 17/18'):
            pid = self.demo.find(top, 'Control', 'Source')
            self.assertIn(pid, self.built.shown)
            self.assertNotIn(pid, self.built.curves)           # what the bridge writes
            self.assertNotIn(str(pid), self.built.layout['ctl'])  # what the page can send

    def test_anti_feedback_is_shown_on_the_outputs_that_have_it_and_cannot_be_written(self):
        tops = ['Main'] + ['Aux %d' % n for n in range(1, 7)]
        for top in tops:
            pid = self.demo.find(top, 'Anti FB', 'FxEnbl')
            self.assertIn(pid, self.built.shown, top)
            self.assertEqual(self.built.values[pid], 1.0, top)     # in, as a mixer has it from the start
            self.assertNotIn(pid, self.built.curves, top)
            self.assertNotIn(str(pid), self.built.layout['ctl'], top)
        # nothing else of those filters is used: not their bands, not the wizard's switches
        anti = [pid for pid, (top, section, name) in self.built.names.items() if section == 'Anti FB']
        self.assertEqual(len(anti), 7 * 49)
        self.assertEqual(sorted(set(anti) & (set(self.built.curves) | set(self.built.shown))),
                         sorted(self.demo.find(top, 'Anti FB', 'FxEnbl') for top in tops))
        # and the EQ's own switches are still the EQ's
        eq = [s for s in self.channels['main']['sections'] if s['title'] == 'EQ'][0]['controls']
        self.assertEqual([c['i'] for c in eq if c['l'] == 'EQ in'], [self.demo.find('Main', 'EQ', 'FxEnbl')])

    def test_phantom_power_is_a_switch_the_page_asks_twice_about(self):
        guarded = []
        for ch in self.channels.values():
            for section in ch['sections']:
                for control in section['controls']:
                    if 'ask' in control:
                        guarded.append((ch['key'], section['title'], control.get('g'), control['l'], control['ask']))
        self.assertEqual(guarded, [('in%d' % n, 'Channel', 'Microphone', 'Phantom power (48 V)', '48 V')
                                   for n in range(1, 17)])
        for n in (1, 16):
            pid = self.demo.find('In %d' % n, 'Control', 'Phantom')
            self.assertEqual(self.built.curves[pid], curves.SWITCH)
            self.assertNotIn(pid, self.built.shown)
            self.assertIn(str(pid), self.built.layout['ctl'])
            # the strip's light and the switch are the same parameter
            self.assertEqual([l['i'] for l in self.channels['in%d' % n]['lights'] if l['l'] == '48'], [pid])
        # it is not on a strip, and nothing else is guarded
        for ch in self.channels.values():
            self.assertNotIn(self.demo.find('In 1', 'Control', 'Phantom'), ch['strip'].values())
        # gate and compressor lights use the page's own controls
        self.assertIn(self.demo.find('In 1', 'Gate', 'Enable'), self.built.curves)
        self.assertNotIn(self.demo.find('In 1', 'Gate', 'Enable'), self.built.shown)
        self.assertFalse(set(self.built.shown) & set(self.built.curves))

    def test_main_has_no_cue_and_dca_is_fader_and_mute(self):
        self.assertNotIn('s', self.channels['main']['strip'])
        self.assertEqual(sorted(self.channels['dca1']['strip']), ['f', 'm'])
        self.assertEqual(sorted(self.channels['mg1']['strip']), ['m'])

    def test_unmapped_controls_are_not_exposed(self):
        arm = self.demo.find('In 1', 'Control', 'Arm')
        self.assertNotIn(arm, self.built.curves)
        self.assertNotIn(arm, self.built.shown)
        self.assertNotIn(str(arm), self.built.layout['ctl'])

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
        self.assertIn(b'Demo-Tablet', self.xml)      # a device name outside the private blocks,
        self.assertNotIn(b'Demo-Tablet', dumped)     # as in a real mixer's config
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
        self.addCleanup(self.link.stop, 3.0)        # and wait: a link that is still ending writes to the log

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

    def test_an_output_filter_is_switched_on_and_its_other_switch_is_left_alone(self):
        wait_for(lambda: online(self.link))
        eq = [s for s in self.channel('aux2')['sections'] if s['title'] == 'EQ'][0]['controls']
        switch = [c['i'] for c in eq if c.get('g') == 'High cut' and c['l'] == 'Filter on'][0]
        other = self.demo.find('Aux 2', 'Hi-Cut', 'FxEnbl')
        self.assertEqual(self.demo.value('Aux 2', 'Hi-Cut', 'BndEnbl'), 0)
        self.link.set([(switch, 1), (other, 0)], 'me')
        wait_for(lambda: self.demo.value('Aux 2', 'Hi-Cut', 'BndEnbl') == 1, what='high cut on at the mixer')
        self.assertEqual(self.demo.value('Aux 2', 'Hi-Cut', 'FxEnbl'), 1)
        sent = [pid for k, p in self.demo.received if k == P.PARAM_SET for pid, _, _ in P.parse_param_set(p)]
        self.assertEqual(sent, [switch])

    def test_phantom_power_follows_the_mixer_and_the_page_can_switch_it(self):
        wait_for(lambda: online(self.link))
        phantom = self.demo.find('In 9', 'Control', 'Phantom')
        self.assertEqual([l['i'] for l in self.channel('in9')['lights'] if l['l'] == '48'], [phantom])
        sub, first = self.link.subscribe()
        self.assertEqual(json.loads(first[1])['values'][str(phantom)], 0.0)
        self.demo.push(phantom, 1.0)
        event, data = sub.get(timeout=3)
        self.assertEqual((event, json.loads(data)['v']), ('set', {str(phantom): 1.0}))
        self.assertEqual(self.link.debug['unknown_ids'].get(phantom, 0), 0)
        # off from the page: one entry for that parameter, a plain 0, and nothing else
        self.link.set([(phantom, 0.0)], 'me')
        wait_for(lambda: self.demo.value('In 9', 'Control', 'Phantom') == 0, what='phantom power off at the mixer')
        self.link.set([(phantom, 0.7)], 'me')          # a switch is on or off, whatever was asked for
        wait_for(lambda: self.demo.value('In 9', 'Control', 'Phantom') == 1, what='phantom power on at the mixer')
        sent = [(pid, value) for k, p in self.demo.received if k == P.PARAM_SET
                for pid, _, value in P.parse_param_set(p)]
        self.assertEqual(sent, [(phantom, 0.0), (phantom, 1.0)])
        for n in range(1, 17):                         # and no other channel's was touched
            self.assertEqual(self.demo.value('In %d' % n, 'Control', 'Phantom'),
                             1 if n in (3, 6, 7, 9, 12) else 0, n)

    def test_the_anti_feedback_light_follows_the_mixer_and_the_page_cannot_switch_it(self):
        wait_for(lambda: online(self.link))
        switch = self.demo.find('Main', 'Anti FB', 'FxEnbl')
        self.assertEqual([l['i'] for l in self.channel('main')['lights'] if l['l'] == 'AF'], [switch])
        sub, first = self.link.subscribe()
        self.assertEqual(json.loads(first[1])['values'][str(switch)], 1.0)
        self.demo.push(switch, 0.0)
        event, data = sub.get(timeout=3)
        self.assertEqual((event, json.loads(data)['v']), ('set', {str(switch): 0.0}))
        self.assertEqual(self.link.debug['unknown_ids'].get(switch, 0), 0)
        fader = self.channel('main')['strip']['f']
        self.link.set([(switch, 1.0), (fader, 0.5)], 'me')
        wait_for(lambda: self.link.debug['sets_sent'] >= 1)
        time.sleep(0.1)
        sent = [pid for k, p in self.demo.received if k == P.PARAM_SET for pid, _, _ in P.parse_param_set(p)]
        self.assertEqual(sent, [fader])
        self.assertEqual(self.demo.value('Main', 'Anti FB', 'FxEnbl'), 0.0)

    def test_the_playback_source_cannot_be_switched_from_the_page(self):
        wait_for(lambda: online(self.link))
        source = self.demo.find('In 9', 'Control', 'Source')
        self.demo.push(source, 1.0)
        wait_for(lambda: self.link.layout.values[source] == 1.0, what='the light')
        fader = self.channel('in9')['strip']['f']
        self.link.set([(source, 0.0), (fader, 0.5)], 'me')
        wait_for(lambda: self.link.debug['sets_sent'] >= 1)
        time.sleep(0.1)
        sent = [pid for k, p in self.demo.received if k == P.PARAM_SET for pid, _, _ in P.parse_param_set(p)]
        self.assertEqual(sent, [fader])
        self.assertEqual(self.demo.value('In 9', 'Control', 'Source'), 1.0)
        self.assertEqual(self.link.layout.values[source], 1.0)

    def test_what_the_mixer_reports_for_an_unused_parameter_reaches_the_log(self):
        wait_for(lambda: online(self.link))
        mode = self.demo.find('In 2', 'Comp', 'Mode')
        with self.assertLogs('tmremote', level='DEBUG') as logs:
            self.demo.push(mode, 0.5)
            wait_for(lambda: any('heard from the mixer' in r.getMessage() for r in logs.records), timeout=6,
                     what='the line in the log')
        line = [r.getMessage() for r in logs.records if 'heard from the mixer' in r.getMessage()][0]
        self.assertEqual(line, 'heard from the mixer, not used by the page: %d In 2 > Comp > Mode = 0.5' % mode)

    def test_two_track_record_fader_reaches_the_mixer(self):
        wait_for(lambda: online(self.link))
        strip = self.channel('rec')['strip']
        self.link.set([(strip['f'], 0.7512), (strip['s'], 1)], 'me')
        wait_for(lambda: self.demo.value('2-Trk Rec', 'Control', 'Solo') == 1, what='cue at the mixer')
        self.assertAlmostEqual(self.demo.value('2-Trk Rec', 'Control', 'Fader'), 0.0, places=2)

    def test_values_are_clamped_and_unknown_ids_dropped(self):
        wait_for(lambda: online(self.link))
        fader = self.channel('in4')['strip']['f']
        arm = self.demo.find('In 4', 'Control', 'Arm')
        self.link.set([(fader, 9.0), (arm, 1.0), (60000, 1.0), (fader + 0, float('nan'))], 'me')
        wait_for(lambda: self.link.debug['sets_sent'] >= 1)
        time.sleep(0.1)
        self.assertAlmostEqual(self.demo.value('In 4', 'Control', 'Fader'), 12.0, places=3)
        self.assertEqual(self.demo.value('In 4', 'Control', 'Arm'), 0)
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
        event, data = sub.get(timeout=3)
        self.assertEqual(event, 'set')
        self.assertEqual(json.loads(data), {'v': {str(fader): 0.33}, 'src': None})
        self.assertEqual(self.link.layout.values[fader], 0.33)

    def test_own_change_is_tagged_with_its_source(self):
        wait_for(lambda: online(self.link))
        sub, _ = self.link.subscribe()
        mute = self.channel('in3')['strip']['m']
        self.link.set([(mute, 1)], 'tablet-a')
        self.assertEqual(json.loads(sub.get(timeout=3)[1]), {'v': {str(mute): 1.0}, 'src': 'tablet-a'})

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


class SubscriberTest(unittest.TestCase):

    def test_events_come_in_order_and_before_the_levels(self):
        sub = Subscriber()
        sub.put_levels('{"in1":-3.0}')
        sub.put(('set', 'a'))
        sub.put(('set', 'b'))
        self.assertEqual([sub.get(0.1) for _ in range(3)], [('set', 'a'), ('set', 'b'), ('meters', '{"in1":-3.0}')])
        with self.assertRaises(queue.Empty):
            sub.get(0.05)

    def test_levels_do_not_queue_up(self):
        sub = Subscriber()
        for n in range(5000):
            sub.put_levels('{"in1":%d}' % -n)
        self.assertEqual(sub.get(0.1), ('meters', '{"in1":-4999}'))
        with self.assertRaises(queue.Empty):
            sub.get(0.05)

    def test_a_browser_that_stopped_reading_is_told_to_start_over(self):
        sub = Subscriber()
        while sub.put(('set', 'x')):
            pass
        sub.put_levels('{}')
        sub.end()
        self.assertIsNone(sub.get(0.1))
        with self.assertRaises(queue.Empty):
            sub.get(0.05)

    def test_a_waiting_reader_is_woken(self):
        sub, got = Subscriber(), []
        reader = threading.Thread(target=lambda: got.append(sub.get(5)), daemon=True)
        reader.start()
        time.sleep(0.05)
        sub.put_levels('{}')
        reader.join(2)
        self.assertEqual(got, [('meters', '{}')])


class MeterTest(unittest.TestCase):

    SILENT = 0.0

    def start(self, demo=None, **options):
        self.demo = demo or DemoMixer()
        self.link = MixerLink(host=self.demo.host, port=self.demo.port, client_name='Test-Client', **options)
        self.link.start()
        self.addCleanup(self.demo.close)
        self.addCleanup(self.link.stop, 3.0)
        wait_for(lambda: online(self.link), what='link online')

    def asked_for(self, bank):
        return sum(1 for inputs in list(self.demo.polls) if inputs == list(P.METER_BANKS[bank]))

    def test_levels_reach_the_page_as_places_on_the_mixer_s_meter(self):
        demo = DemoMixer()
        demo.levels.update({'main': (1.0, 0.7762), 3: 0.97724, 12: 0.0104})
        self.start(demo)
        wait_for(lambda: len(self.link.levels) == 17, what='levels of Main and sixteen inputs')
        expected = dict({'in%d' % n: self.SILENT for n in range(1, 17)}, main=[1.0, 0.776], in3=0.977, in12=0.01)
        self.assertEqual(self.link.levels, expected)

        sub, first = self.link.subscribe()
        snapshot = json.loads(first[1])
        self.assertEqual(snapshot['meters'], expected)
        self.assertEqual(snapshot['metered'], dict({'in%d' % n: 1 for n in range(1, 17)}, main=2))
        self.assertEqual(snapshot['meter'], {'segments': 48, 'zero': 37, 'db': 50.0})
        self.assertEqual(snapshot['clips'], ['main'])           # Main's left side stands at the top
        demo.levels[5] = 0.5
        event, data = sub.get(timeout=3)
        self.assertEqual((event, json.loads(data)), ('meters', dict(expected, in5=0.5)))
        with self.assertRaises(queue.Empty):
            sub.get(timeout=0.5)            # nothing changes, so nothing is sent: a light that is on stays on

    def test_both_halves_of_the_inputs_are_asked_for_in_turn_with_the_app_s_own_message(self):
        self.start()
        wait_for(lambda: self.asked_for(1) >= 3, what='polls for inputs 9 to 16')
        polls = list(self.demo.polls)
        self.assertTrue(all(inputs in (list(range(1, 9)), list(range(9, 17))) for inputs in polls), polls)
        later = polls[polls.index(list(range(9, 17))):]
        self.assertTrue(all(a != b for a, b in zip(later, later[1:])), later)
        sent = [payload for kind, payload in list(self.demo.received) if kind == P.POLL_REQ]
        self.assertEqual({len(payload) for payload in sent}, {46})          # 52 bytes with the header
        with self.link.lock:
            self.assertEqual(self.link._banks(), (0, 1))
            layout, self.link.layout = self.link.layout, None
            try:
                # until the mixer's settings are in, only what the official app asks
                self.assertEqual(self.link._banks(), (0,))
            finally:
                self.link.layout = layout
        info = self.link.debug_info()['meters']
        self.assertEqual(info['inputs_9_to_16'], 'asked for')
        # the other channels are asked for only on request, and a page need not say what it shows
        self.assertIn('--more-meters', info['other_channels'])
        self.assertIs(json.loads(self.link.subscribe()[1][1])['view'], False)
        self.assertEqual({entries[0][2] for entries in list(self.demo.asked)}, {1})
        self.assertEqual(info['replies_not_understood'], 0)
        self.assertEqual(list(info['reply_sizes']), ['46'])
        self.assertTrue(info['last_reply'].startswith('46 bytes: '), info['last_reply'])

    def test_a_mixer_that_does_not_answer_for_inputs_9_to_16_is_asked_no_more(self):
        demo = DemoMixer(meters=range(1, 9))
        demo.levels[2] = 0.5
        with mock.patch.object(link_module, 'POLL_INTERVAL', 0.01), self.assertLogs('tmremote', 'WARNING') as logs:
            self.start(demo)
            wait_for(lambda: self.link._more_off, what='giving up on inputs 9 to 16')
        self.assertIn('levels of inputs 9 to 16: the mixer gave no usable answer to 20 requests', logs.output[0])
        self.assertEqual(self.asked_for(1), link_module.METER_GIVE_UP)
        time.sleep(0.5)
        self.assertEqual(self.asked_for(1), link_module.METER_GIVE_UP)
        self.assertTrue(online(self.link))
        wait_for(lambda: self.link.levels.get('in2') == 0.5, what='inputs 1 to 8 still metered')
        self.assertNotIn('in9', self.link.levels)
        sub, first = self.link.subscribe()
        self.assertEqual(sorted(json.loads(first[1])['metered']), sorted(['main'] + ['in%d' % n for n in range(1, 9)]))
        self.assertIn('no longer asked for', self.link.debug_info()['meters']['inputs_9_to_16'])

    def test_a_mixer_that_hangs_up_when_asked_for_inputs_9_to_16_is_asked_no_more(self):
        class Touchy(DemoMixer):
            def _poll_reply(self, payload):
                if P.parse_poll_request(payload)[1][0] > 8:
                    self.polls.append(P.parse_poll_request(payload)[1])
                    raise OSError('that was too much for it')
                return super()._poll_reply(payload)

        with self.assertLogs('tmremote', 'WARNING') as logs:
            self.start(Touchy())
            wait_for(lambda: self.link._more_off, what='giving up on inputs 9 to 16')
            wait_for(lambda: online(self.link) and self.link._answered[0] > 5, timeout=12, what='link back online')
        self.assertTrue(any('the connection ended before the mixer answered one' in line for line in logs.output))
        self.assertLessEqual(self.asked_for(1), 2)
        asked = self.asked_for(1)
        time.sleep(0.6)
        self.assertEqual(self.asked_for(1), asked)
        self.assertTrue(online(self.link))

    def test_started_without_meters_it_asks_what_it_always_asked_and_shows_none(self):
        demo = DemoMixer()
        demo.levels.update({'main': (1.0, 1.0), 1: 0.5, 9: 0.5})
        self.start(demo, meters=False)
        wait_for(lambda: self.asked_for(0) >= 6, what='polls')
        self.assertEqual(self.asked_for(1), 0)
        self.assertEqual(self.link.levels, {})
        sub, first = self.link.subscribe()
        snapshot = json.loads(first[1])
        self.assertEqual((snapshot['metered'], snapshot['meters']), ({}, {}))
        with self.assertRaises(queue.Empty):
            sub.get(timeout=0.4)
        self.assertIn('--no-meters', self.link.debug_info()['meters']['inputs_9_to_16'])

    def test_a_reply_that_cannot_be_read_costs_nothing_and_is_kept_for_the_connection_panel(self):
        class Odd(DemoMixer):
            reply = struct.pack('<IH', 0, 40) + struct.pack('<10f', 0, 0, float('nan'), 1e31, -3, *[0] * 5)

            def _poll_reply(self, payload):
                self.polls.append(P.parse_poll_request(payload)[1])
                return P.frame(P.POLL_RESP, payload[:4] + self.reply[4:])

        demo = Odd()
        with mock.patch.object(link_module, 'POLL_INTERVAL', 0.01):
            self.start(demo)
            wait_for(lambda: self.link._more_off, what='giving up on inputs 9 to 16')
        self.assertTrue(online(self.link))
        self.assertEqual(self.link.levels, {})
        info = json.loads(json.dumps(self.link.debug_info(), allow_nan=False))['meters']
        self.assertEqual(info['replies_not_understood'], self.link.debug['poll_odd'])
        self.assertRegex(info['last_reply_not_understood'],
                         r'^46 bytes: [0-9a-f]{8} 2800 00000000 00000000 0000c07f [0-9a-f]{8} 000040c0( 00000000){5}$')
        self.assertIn('no longer asked for', info['inputs_9_to_16'])
        # short ones too: a reply with no room for its own header, and one with nothing in it
        for reply in (b'\x01\x02\x03', struct.pack('<IH', 0, 0)):
            before = self.link.debug['poll_odd']
            Odd.reply = b'\0\0\0\0' + reply[4:]
            wait_for(lambda: self.link.debug['poll_odd'] >= before + 3, what='more odd replies')
        self.assertTrue(online(self.link))

    def test_levels_go_when_the_mixer_does(self):
        demo = DemoMixer()
        demo.levels.update({'main': (0.5, 0.5), 4: 0.25})
        self.start(demo)
        wait_for(lambda: self.link.levels.get('in4') == 0.25, what='level')
        sub, _ = self.link.subscribe()
        demo.close()
        wait_for(lambda: self.link.status['state'] == 'searching', what='link noticing the mixer is gone')
        self.assertEqual(self.link.levels, {})
        events = []
        try:
            while True:
                events.append(sub.get(timeout=0.3))
        except queue.Empty:
            pass
        self.assertIn(('meters', '{}'), events)

    def test_a_mixer_with_eight_inputs_is_asked_for_those_only(self):
        self.start()
        with self.link.lock:
            self.link._inputs = frozenset(range(1, 9))
        before = self.asked_for(1)
        time.sleep(0.5)
        self.assertLessEqual(self.asked_for(1) - before, 1)
        self.assertEqual(self.link.debug_info()['meters']['inputs_9_to_16'], 'not asked for: the mixer has no such inputs')

    def test_the_log_notes_the_highest_levels(self):
        demo = DemoMixer()
        demo.levels.update({'main': (0.5, 0.25), 2: 0.1, 10: 1.0})
        self.start(demo)
        wait_for(lambda: len(self.link._peaks) == 3, what='levels')
        demo.levels[2] = 0.01
        wait_for(lambda: self.link.levels.get('in2') == 0.01, what='lower level')
        with self.assertLogs('tmremote', 'DEBUG') as logs:
            self.link._tell_levels()
        self.assertEqual(logs.output, ["DEBUG:tmremote:levels on the mixer's meter (0 nothing lit, 0.771 its 0 mark, "
                                       '1 clipping), the highest since the last such line: '
                                       'main 0.500/0.250, in2 0.100, in10 1.000'])
        wait_for(lambda: len(self.link._peaks) == 2, what='levels again')
        with self.assertLogs('tmremote', 'DEBUG') as logs:
            self.link._tell_levels()
        # input 2 is below the meter's first segment now, which is no signal
        self.assertTrue(logs.output[0].endswith('line: main 0.500/0.250, in10 1.000'), logs.output)

    OTHERS = ('st17', 'st19', 'pb', 'rec', 'fx1', 'fx2', 'fx3', 'fx4',
              'aux1', 'aux2', 'aux3', 'aux4', 'aux5', 'aux6', 'aux7', 'aux9')
    STEREO = ('st17', 'st19', 'pb', 'rec', 'fx1', 'fx2', 'fx3', 'fx4', 'aux7', 'aux9')
    # the requests --more-meters adds for a TouchMix-16, by the Type of their first entry
    REQUESTS = {14: 'Stereo In 17/18, Stereo In 19/20, 2-Trk PB, 2-Trk Rec', 8: 'FX 1, FX 2, FX 3, FX 4',
                2: 'Aux 1, Aux 2, Aux 3, Aux 4, Aux 5, Aux 6, Aux 7/8', 16: 'Aux 9/10'}

    def sent(self, polls):
        """What the next `polls` polls ask for: a count for each Type of first entry (1: inputs)."""
        del self.demo.asked[:]
        wait_for(lambda: len(self.demo.asked) >= polls, what='%d polls' % polls)
        return collections.Counter(entries[0][2] for entries in list(self.demo.asked)[:polls])

    def test_more_meters_asks_for_the_other_channels_by_the_numbers_of_their_blocks(self):
        demo = DemoMixer()
        demo.levels.update({'main': (0.5, 0.25), 3: 0.75, 'st17': (0.5, 0.25), 'pb': (0.125, 0.0), 'rec': (0.875, 0.875),
                            'fx2': (0.0, 0.375), 'aux3': 0.625, 'aux7': (0.25, 0.5)})
        with self.assertLogs('tmremote', 'INFO') as logs:
            self.start(demo, more_meters=True)
            wait_for(lambda: len(self.link.levels) == 17 + len(self.OTHERS), what='levels of every channel')
        expected = dict({'in%d' % n: 0.0 for n in range(1, 17)}, main=[0.5, 0.25], in3=0.75)
        expected.update({key: [0.0, 0.0] if key in self.STEREO else 0.0 for key in self.OTHERS})
        expected.update(st17=[0.5, 0.25], pb=[0.125, 0.0], rec=[0.875, 0.875], fx2=[0.0, 0.375], aux3=0.625,
                        aux7=[0.25, 0.5])
        self.assertEqual(self.link.levels, expected)

        # what went to the mixer: the two requests for the inputs as ever, and four more
        stereo = lambda kind, instance: [(0, instance, kind, 0), (10, instance, kind, 0)]       # noqa: E731
        self.assertEqual({tuple(entries) for entries in list(demo.asked)}, {
            tuple((0, n, 1, 0) for n in range(8)), tuple((0, n, 1, 0) for n in range(8, 16)),
            tuple(stereo(14, 0) + stereo(14, 1) + stereo(15, 0) + stereo(18, 0)),
            tuple(stereo(8, 0) + stereo(8, 1) + stereo(8, 2) + stereo(8, 3)),
            tuple([(0, n, 2, 0) for n in range(6)] + stereo(16, 0)),
            tuple(stereo(16, 1))})
        sent = [payload for kind, payload in list(demo.received) if kind == P.POLL_REQ]
        self.assertEqual({len(payload) for payload in sent}, {46, 22})          # none longer than the app's own
        said = [record.getMessage() for record in logs.records]
        self.assertIn('--more-meters: also asking for the levels of ' + '; '.join(self.REQUESTS.values()), said)
        for title in self.REQUESTS.values():
            self.assertIn('the mixer answers for more levels (--more-meters): ' + title, said)

        snapshot = json.loads(self.link.subscribe()[1][1])
        self.assertEqual(snapshot['metered'], dict({'in%d' % n: 1 for n in range(1, 17)}, main=2,
                                                   **{key: 2 if key in self.STEREO else 1 for key in self.OTHERS}))
        self.assertIs(snapshot['view'], True)
        info = self.link.debug_info()['meters']
        self.assertEqual([(entry['channels'], entry['state'], entry['left_out']) for entry in info['other_channels']],
                         [(title, 'asked for', {}) for title in self.REQUESTS.values()])
        self.assertTrue(all(entry['answered_this_session'] for entry in info['other_channels']))
        self.assertEqual((info['on_the_pages_now'], info['replies_not_understood']), ('no page has said', 0))

        # the log's line of highest levels has them all, in the order of the page
        with self.assertLogs('tmremote', 'DEBUG') as logs:
            self.link._tell_levels()
        self.assertTrue(logs.output[0].endswith(
            'line: main 0.500/0.250, in3 0.750, st17 0.500/0.250, pb 0.125/0.000, rec 0.875/0.875, '
            'fx2 0.000/0.375, aux3 0.625, aux7 0.250/0.500'), logs.output)

    def test_what_a_page_shows_is_asked_for_often_and_the_rest_now_and_then(self):
        with mock.patch.object(link_module, 'POLL_INTERVAL', 0.01):
            self.start(more_meters=True)
            wait_for(lambda: len(self.link.levels) == 17 + len(self.OTHERS), what='levels of every channel')
            # no page has said what it shows: every other poll is for the inputs, the rest take turns
            sent = self.sent(160)
            self.assertTrue(78 <= sent[1] <= 82, sent)
            self.assertTrue(all(17 <= sent[kind] <= 23 for kind in self.REQUESTS), sent)

            # a page that shows an FX return: that request often, the other three now and then
            self.assertEqual(self.link.set_view('page', ['in1', 'fx2', 'nonsense']), ['fx2', 'in1'])
            sent = self.sent(160)
            self.assertTrue(78 <= sent[1] <= 82, sent)
            self.assertTrue(sent[8] >= 66 and all(1 <= sent[kind] <= 6 for kind in (14, 2, 16)), sent)
            self.assertEqual(self.link.debug_info()['meters']['on_the_pages_now'], ['in1', 'fx2'])

            # a second page shows the aux outputs: both of their requests, and that of the first page
            self.link.set_view('other', ['aux1', 'aux9'])
            sent = self.sent(160)
            self.assertTrue(all(20 <= sent[kind] <= 30 for kind in (8, 2, 16)) and 1 <= sent[14] <= 12, sent)

            # pages that show inputs only: the inputs nearly all the time
            self.link.set_view('other', [])
            self.link.set_view('page', ['in1', 'in2', 'main'])
            sent = self.sent(160)
            self.assertTrue(sent[1] >= 146 and all(1 <= sent[kind] <= 4 for kind in self.REQUESTS), sent)

            # a page that has stopped saying is taken to be gone
            with mock.patch.object(link_module, 'VIEW_KEPT', 0.0):
                time.sleep(0.05)
                with self.link.lock:
                    self.assertIsNone(self.link._shown())
            self.assertEqual(self.link._views, {})
        self.assertTrue(online(self.link))

    def test_a_mixer_that_does_not_answer_for_the_other_channels_is_asked_no_more(self):
        demo = DemoMixer(others=False)
        demo.levels[2] = 0.5
        with mock.patch.object(link_module, 'POLL_INTERVAL', 0.01), self.assertLogs('tmremote', 'WARNING') as logs:
            self.start(demo, more_meters=True)
            wait_for(lambda: self.link._extras and all(extra.off for extra in self.link._extras),
                     what='giving up on the four requests')
        said = [line.split('tmremote:', 1)[1] for line in logs.output]
        self.assertEqual(sorted(said), sorted(
            'levels of %s (--more-meters): the mixer gave no usable answer to 20 requests. '
            'Not asking for them again in this run' % title for title in self.REQUESTS.values()))
        asked = collections.Counter(entries[0][2] for entries in list(demo.asked))
        self.assertEqual({kind: asked[kind] for kind in self.REQUESTS},
                         {kind: link_module.METER_GIVE_UP for kind in self.REQUESTS})
        time.sleep(0.4)
        asked = collections.Counter(entries[0][2] for entries in list(demo.asked))
        self.assertEqual({asked[kind] for kind in self.REQUESTS}, {link_module.METER_GIVE_UP})
        # the inputs are none the worse for it
        self.assertTrue(online(self.link))
        wait_for(lambda: self.link.levels.get('in2') == 0.5 and 'in9' in self.link.levels, what='levels of the inputs')
        snapshot = json.loads(self.link.subscribe()[1][1])
        self.assertEqual(sorted(snapshot['metered']), sorted(['main'] + ['in%d' % n for n in range(1, 17)]))
        self.assertIs(snapshot['view'], False)
        self.assertIsNone(self.link._more_off)
        info = self.link.debug_info()['meters']['other_channels']
        self.assertTrue(all(entry['state'].startswith('no longer asked for: ') for entry in info), info)

        # and that holds for the rest of the run, also after the mixer's settings are loaded again
        self.link.reconnect()
        wait_for(lambda: self.link.status['state'] != 'online', what='link dropping the session')
        wait_for(lambda: online(self.link) and self.link._answered[1] > 5, timeout=15, what='link back online')
        self.assertTrue(len(self.link._extras) == 4 and all(extra.off for extra in self.link._extras))
        asked = collections.Counter(entries[0][2] for entries in list(demo.asked))
        self.assertEqual({asked[kind] for kind in self.REQUESTS}, {link_module.METER_GIVE_UP})

    def test_a_mixer_that_hangs_up_when_asked_for_the_other_channels_is_asked_no_more(self):
        class Touchy(DemoMixer):
            def _poll_reply(self, payload):
                if P.parse_poll_request(payload)[1][0] is None:
                    self.asked.append(P.parse_poll_entries(payload)[1])
                    raise OSError('that was too much for it')
                return super()._poll_reply(payload)

        with mock.patch.object(link_module, 'RETRY_DELAY', 0.2), self.assertLogs('tmremote', 'WARNING') as logs:
            self.start(Touchy(), more_meters=True)
            wait_for(lambda: len(self.link._extras_off) == 4, timeout=30, what='giving up on the four requests')
            wait_for(lambda: online(self.link) and self.link._answered[1] > 5, timeout=15, what='link back online')
        gave_up = [line for line in logs.output if 'the connection ended before the mixer answered one' in line]
        self.assertEqual(len(gave_up), 4, logs.output)
        asked = collections.Counter(entries[0][2] for entries in list(self.demo.asked))
        self.assertEqual({kind: asked[kind] for kind in self.REQUESTS}, {kind: 1 for kind in self.REQUESTS})
        time.sleep(0.6)
        self.assertEqual(sum(1 for entries in list(self.demo.asked) if entries[0][2] != 1), 4)
        self.assertTrue(online(self.link))
        self.assertIsNone(self.link._more_off)              # the inputs were not at fault

    def test_an_answer_that_is_no_place_on_a_meter_takes_that_meter_away(self):
        demo = DemoMixer()
        demo.levels.update({'st17': (3e30, 0.25), 'aux2': -1.0, 'fx1': (float('nan'), 0.5), 'aux9': (0.5, -2.0),
                            'aux3': 0.5, 'pb': (1.5, 0.0)})
        with self.assertLogs('tmremote', 'WARNING') as logs:
            self.start(demo, more_meters=True)
            wait_for(lambda: len(self.link._left_out) == 4 and len(self.link.levels) == 17 + len(self.OTHERS) - 4,
                     what='the levels that are levels')
        said = [line.split('tmremote:', 1)[1] for line in logs.output]
        left_out = ' Its meter is left out in this run'
        self.assertEqual(sorted(said), sorted([
            'level of Stereo In 17/18 (--more-meters): the mixer answered 3e+30 and 0.25, which is no place on '
            'its meter.' + left_out,
            'level of Aux 2 (--more-meters): the mixer answered -1, which is no place on its meter.' + left_out,
            'level of FX 1 (--more-meters): the mixer answered nan and 0.5, which is no place on its meter.' + left_out,
            'level of Aux 9/10 (--more-meters): the mixer answered 0.5 and -2, which is no place on its meter.' + left_out,
            'levels of Aux 9/10 (--more-meters): none of its channels was answered with a level. '
            'Not asking for them again in this run']))
        levels = self.link.levels
        self.assertEqual(sorted(self.link._left_out), ['aux2', 'aux9', 'fx1', 'st17'])
        self.assertTrue(all(key not in levels for key in self.link._left_out), levels)
        # the channels beside them keep their meters, and one that reads above the top is a clip
        self.assertEqual((levels['aux3'], levels['pb'], levels['st19'], levels['fx2']), (0.5, [1.5, 0.0], [0.0, 0.0],
                                                                                         [0.0, 0.0]))
        snapshot = json.loads(self.link.subscribe()[1][1])
        self.assertEqual(sorted(snapshot['metered']), sorted(
            ['main'] + ['in%d' % n for n in range(1, 17)] + [key for key in self.OTHERS if key not in self.link._left_out]))
        self.assertEqual(snapshot['clips'], ['pb'])
        info = json.loads(json.dumps(self.link.debug_info(), allow_nan=False))['meters']
        self.assertEqual([sorted(entry['left_out']) for entry in info['other_channels']],
                         [['st17'], ['fx1'], ['aux2'], ['aux9']])
        self.assertEqual([entry['state'].split(':')[0] for entry in info['other_channels']],
                         ['asked for', 'asked for', 'asked for', 'no longer asked for'])
        self.assertTrue(online(self.link))

    def test_the_simulated_band_plays_only_when_asked_to(self):
        quiet, lively = DemoMixer(), DemoMixer(lively=True)
        self.addCleanup(quiet.close)
        self.addCleanup(lively.close)
        self.assertEqual((quiet.level('main'), quiet.level(1)), ((0.0, 0.0), 0.0))
        self.assertTrue(0 < lively.level(1) < 1 and all(0 < side < 1 for side in lively.level('main')))
        self.assertEqual(lively.level(16), 0.0)                 # nothing is plugged in there
        lively.apply(lively.find('Main', 'Control', 'Mute'), 1)
        self.assertEqual(lively.level('main'), (0.0, 0.0))      # Main's meter is after its mute; an input's is not
        self.assertGreater(lively.level(1), 0)
        reply = lively._poll_reply(P.poll(4, P.METER_BANKS[1])[6:])
        seq, levels = P.parse_poll_reply(reply[6:])
        self.assertEqual((seq, len(levels), levels[:2], levels[-1]), (4, 10, [0.0, 0.0], 0.0))
        self.assertTrue(all(math.isfinite(v) and 0 <= v < 1 for v in levels))
        # The other channels, asked for by the numbers of their blocks: a laptop on the first stereo
        # input, nothing on the second, the reverb, a monitor mix that is up and one that is down.
        ask = [(0, 0, 14, 0), (10, 0, 14, 0), (0, 1, 14, 0), (0, 0, 8, 0), (0, 0, 2, 0), (0, 4, 2, 0),
               (10, 0, 2, 0), (0, 7, 9, 0)]
        seq, levels = P.parse_poll_reply(lively._poll_reply(P.poll_entries(5, ask)[6:])[6:])
        self.assertEqual((seq, len(levels)), (5, 10))
        self.assertTrue(all(0 < v < 1 for v in levels[2:4] + levels[5:7]), levels)
        self.assertNotEqual(levels[2], levels[3])               # left and right
        # nothing plugged in; a fader that is down; no right side to a mono output; no such block
        self.assertEqual(levels[4:5] + levels[7:], [0.0, 0.0, 0.0, 0.0])
        self.assertEqual(quiet.level('st17'), (0.0, 0.0))
        self.assertEqual((quiet.level('aux1'), quiet.level('pb')), (0.0, (0.0, 0.0)))
        # the simulator's meter has the scale measured on a real one: 2 % of it to a decibel
        self.assertEqual([DemoMixer._meter(db) for db in (0, 22, 40, -74, -200)], [37 / 48, 1.0, 1.0, 0.0, 0.0])
        self.assertAlmostEqual(DemoMixer._meter(5), 37 / 48 + 0.1)
        self.assertAlmostEqual(DemoMixer._meter(-30), 37 / 48 - 0.6)

    def test_the_simulated_snare_clips_now_and_then_and_the_mixer_says_so(self):
        lively = DemoMixer(lively=True)
        self.addCleanup(lively.close)
        ask = P.poll(5, P.METER_BANKS[0])[6:]
        for age, clips in ((3.0, False), (DemoMixer.CLIP_FIRST + 0.2, True), (DemoMixer.CLIP_FIRST + 5, False),
                           (DemoMixer.CLIP_FIRST + DemoMixer.CLIP_EVERY + 0.2, True)):
            lively._started = time.monotonic() - age
            messages = P.Splitter().feed(lively._poll_reply(ask))
            self.assertEqual(lively.level(DemoMixer.CLIPS) == 1.0, clips, age)
            self.assertEqual(len(messages), 2 if clips else 1, age)
            self.assertEqual(P.parse_poll_reply(messages[0][1])[0], 5)
            if clips:
                self.assertEqual(P.parse_clip_notice(messages[1][1]), [(0xFF, DemoMixer.CLIPS - 1, 1, 0)])
        quiet = DemoMixer()
        self.addCleanup(quiet.close)
        quiet._started = time.monotonic() - DemoMixer.CLIP_FIRST - 0.2
        self.assertEqual(quiet.level(DemoMixer.CLIPS), 0.0)     # no band, no clip


class ClipLightTest(unittest.TestCase):
    """A clip light goes on when its channel clips, and stays on until a page
    clears it. Nothing about it is sent to the mixer."""

    def start(self, demo=None, **options):
        self.demo = demo or DemoMixer()
        self.link = MixerLink(host=self.demo.host, port=self.demo.port, client_name='Test-Client', **options)
        self.link.start()
        self.addCleanup(self.demo.close)
        self.addCleanup(self.link.stop, 3.0)
        wait_for(lambda: online(self.link), what='link online')
        wait_for(lambda: self.link._answered[0] and (self.link._answered[1] or not self.link.meters),
                 what='levels of all inputs')

    def lights(self):
        with self.link.lock:
            return self.link._clips_shown()

    def tell(self, message):
        """The mixer sends this of its own accord."""
        for client in list(self.demo.clients):
            client.sendall(message)

    def notices(self):
        return self.link.debug['clip_notices']

    def sent_by_the_bridge(self):
        return [kind for kind, _ in list(self.demo.received)]

    def test_a_level_at_the_top_of_the_meter_lights_it_until_it_is_cleared(self):
        self.start()
        sub, first = self.link.subscribe()
        self.assertEqual(json.loads(first[1])['clips'], [])
        self.demo.levels.update({3: 1.0, 12: 0.99, 5: 0.989, 'main': (0.5, 1.0)})
        wait_for(lambda: self.lights() == ['main', 'in3', 'in12'], what='three clip lights')
        events = []
        try:
            while True:
                events.append(sub.get(timeout=0.4))
        except queue.Empty:
            pass
        self.assertEqual(json.loads([data for event, data in events if event == 'clips'][-1]), ['main', 'in3', 'in12'])

        # the signal drops: the bars follow it, the lights stay
        self.demo.levels.update({3: 0.5, 12: 0.0, 'main': (0.5, 0.5)})
        wait_for(lambda: self.link.levels.get('in3') == 0.5 and self.link.levels.get('in12') == 0.0, what='lower levels')
        time.sleep(0.4)
        self.assertEqual(self.lights(), ['main', 'in3', 'in12'])
        self.assertEqual(self.link.debug_info()['meters']['clip_lights'], ['main', 'in3', 'in12'])

        self.assertEqual(self.link.clear_clips(['in3', 'in7', 'nonsense']), ['in3'])
        self.assertEqual(self.lights(), ['main', 'in12'])
        self.assertEqual(sub.get(timeout=2), ('clips', '["main","in12"]'))
        self.assertEqual(self.link.clear_clips(), ['main', 'in12'])
        self.assertEqual(self.link.clear_clips(), [])
        self.assertEqual(sub.get(timeout=2), ('clips', '[]'))
        time.sleep(0.4)
        self.assertEqual(self.lights(), [])
        # clearing is the page's own business: the mixer was sent polls and nothing else
        self.assertEqual(set(self.sent_by_the_bridge()) - {P.HELLO, P.POLL_REQ}, set())

    def test_a_channel_that_still_clips_gets_its_light_back(self):
        self.start()
        self.demo.levels[4] = 1.0
        wait_for(lambda: self.lights() == ['in4'], what='clip light')
        self.assertEqual(self.link.clear_clips(), ['in4'])
        wait_for(lambda: self.lights() == ['in4'], what='clip light again')

    def test_the_mixer_names_an_input_that_clipped_between_two_looks_at_the_levels(self):
        notice = P.clip_notice([(0xFF, 11, 1, 0), (0xFF, 0, 2, 0)])
        with mock.patch.object(link_module, 'CLIP_QUIET', 1.0):
            self.start()
            with self.assertLogs('tmremote', 'DEBUG') as logs:
                self.tell(notice)
                wait_for(lambda: self.lights() == ['in12'], what='clip light of the input the mixer named')
            # Aux 1 has clipped as well, the mixer says. It has no meter here, and so no light.
            self.assertEqual([line.split('tmremote:', 1)[1] for line in logs.output], [
                'the mixer names what has clipped: In 12, Aux 1 (14 bytes: 99999999 0800 ff0b0100 ff000200)',
                'clip light on: in12 (the mixer named it)'])
            self.assertEqual(self.link.levels['in12'], 0.0)

            # Cleared on the page while the mixer goes on naming it: the light stays out. A real
            # mixer sends the list for as long as the clip lasts, every 80 ms or so.
            self.assertEqual(self.link.clear_clips(), ['in12'])
            for n in (2, 3, 4):
                self.tell(notice)
                wait_for(lambda: self.notices() >= n, what='notice %d' % n)
                time.sleep(0.2)
            self.assertEqual(self.lights(), [])

            # the list changes: another input clips as well. Only that one is new.
            with self.assertLogs('tmremote', 'DEBUG') as logs:
                self.tell(P.clip_notice([(0xFF, 11, 1, 0), (0xFF, 1, 1, 0)]))
                wait_for(lambda: self.lights() == ['in2'], what='clip light of the second input')
            self.assertIn('the mixer names what has clipped: In 12, In 2 (14 bytes: 99999999 0800 ff0b0100 ff010100)',
                          logs.output[0])

            # the mixer falls silent, and the log says how long it went on
            with self.assertLogs('tmremote', 'DEBUG') as logs:
                wait_for(lambda: self.link._notice is None, what='end of the notices')
            self.assertRegex(logs.output[-1], r'the mixer has stopped naming what clipped: 5 messages in \d\.\d s, '
                                              r'the last 1\.\d s ago, with In 12, In 2$')

            # named again after the silence: it has clipped again
            self.tell(notice)
            wait_for(lambda: self.lights() == ['in2', 'in12'], what='clip light of input 12 again')
        info = self.link.debug_info()['meters']
        self.assertEqual((info['clip_notices'], info['last_clip_notice'], info['replies_not_understood']),
                         (6, '14 bytes: 99999999 0800 ff0b0100 ff000200', 0))
        self.assertEqual(set(self.sent_by_the_bridge()) - {P.HELLO, P.POLL_REQ}, set())

    # as a TouchMix-16 sent it when its Main clipped, with a stereo input and something unheard of added
    NAMES_MAIN = [(0xFF, 1, 14, 0), (0xFF, 0, 3, 0), (0xFF, 0, 3, 0), (0xFF, 9, 9, 0)]

    def test_the_mixer_names_main_once_for_each_side(self):
        self.start()
        with self.assertLogs('tmremote', 'DEBUG') as logs:
            self.tell(P.clip_notice(self.NAMES_MAIN))
            wait_for(lambda: self.lights() == ['main'], what="Main's clip light")
        self.assertEqual([line.split('tmremote:', 1)[1] for line in logs.output], [
            'the mixer names what has clipped: Stereo In 19/20, Main, Main, ff090900 (not worked out) '
            '(22 bytes: 99999999 1000 ff010e00 ff000300 ff000300 ff090900)',
            'clip light on: main (the mixer named it)'])
        self.assertEqual(self.link.levels['main'], [0.0, 0.0])
        self.assertEqual(self.link.clear_clips(), ['main'])

    def test_with_more_meters_the_other_channels_have_clip_lights_too(self):
        self.start(more_meters=True)
        wait_for(lambda: all(extra.answered for extra in self.link._extras), what='levels of every channel')
        self.demo.levels.update({'fx3': (0.25, 1.0), 'aux2': 0.99, 5: 1.0, 'aux9': (0.989, 0.5)})
        wait_for(lambda: self.lights() == ['in5', 'fx3', 'aux2'], what='three clip lights, in the order of the page')
        self.demo.levels.update({'fx3': (0.25, 0.5), 'aux2': 0.0, 5: 0.0})
        wait_for(lambda: self.link.levels.get('fx3') == [0.25, 0.5] and self.link.levels.get('aux2') == 0.0,
                 what='lower levels')
        time.sleep(0.6)                                     # the mixer has stopped naming them
        self.assertEqual(self.lights(), ['in5', 'fx3', 'aux2'])
        # a channel the mixer names gets its light though its level never showed the clip
        self.tell(P.clip_notice(self.NAMES_MAIN))
        wait_for(lambda: self.lights() == ['main', 'in5', 'st19', 'fx3', 'aux2'], what='lights of what the mixer named')
        self.assertEqual(self.link.levels['st19'], [0.0, 0.0])
        self.assertEqual(self.link.clear_clips(['fx3', 'st19']), ['st19', 'fx3'])
        self.assertEqual(self.link.clear_clips(), ['main', 'in5', 'aux2'])
        self.assertEqual(set(self.sent_by_the_bridge()) - {P.HELLO, P.POLL_REQ}, set())

    def test_notices_are_not_poll_replies_and_one_of_another_kind_is_only_logged(self):
        self.start()
        other = P.frame(P.POLL_RESP, bytes.fromhex('aaaaaaaa 7000') + bytes(112))
        answered = list(self.link._answered)
        with self.assertLogs('tmremote', 'DEBUG') as logs:
            for _ in range(link_module.ODD_LOGGED + 3):
                self.tell(other)
            self.tell(P.clip_notice([]))
            wait_for(lambda: self.notices() == 1, what='the empty clip notice')
        told = [line for line in logs.output if 'no poll asked for' in line]
        self.assertEqual(len(told), link_module.ODD_LOGGED)
        self.assertIn('message from the mixer that no poll asked for, numbered aaaaaaaa: 118 bytes: aaaaaaaa 7000 '
                      '00000000', told[0])
        self.assertTrue(any('the mixer names what has clipped: nothing: an empty list (6 bytes: 99999999 0000)' in line
                            for line in logs.output), logs.output)
        info = self.link.debug_info()['meters']
        self.assertEqual((info['other_unasked'], info['replies_not_understood'], info['clip_lights']),
                         (link_module.ODD_LOGGED + 3, 0, []))
        self.assertTrue(info['last_other_unasked'].startswith('118 bytes: aaaaaaaa 7000 '))
        self.assertTrue(online(self.link))
        wait_for(lambda: self.link._answered[0] > answered[0] + 3, what='levels still coming')

    def test_other_messages_are_logged_by_kind_and_number_never_by_their_text(self):
        self.start()
        action = struct.pack('<HfIH', 28, 1.0, 0x00010002, 12) + b'secret words'
        with self.assertLogs('tmremote', 'DEBUG') as logs:
            self.tell(P.frame((8, 3), action))
            self.tell(P.frame((9, 1), struct.pack('<HH', 7, 12) + b'secret words'))
            self.tell(P.frame((11, 2), bytes(range(20))))
            for _ in range(link_module.OTHER_LOGGED + 5):
                self.tell(P.frame((8, 3), struct.pack('<HfIH', 14, 0.0, 0, 0)))
            self.tell(P.frame((12, 1), b''))
            wait_for(lambda: self.link.debug['messages'][(12, 1)] == 1, what='the last message')
        lines = [line.split('tmremote:', 1)[1] for line in logs.output if 'not used by the page' in line]
        self.assertEqual(lines[:3], [
            'message 8.3 from the mixer, not used by the page: an action: code 28, value 1, number 0x00010002, '
            'text of 12 bytes (not logged), 24 bytes in all',
            'message 9.1 from the mixer, not used by the page: 16 bytes, a text value (not logged)',
            'message 11.2 from the mixer, not used by the page: 20 bytes: 000102030405060708090a0b0c0d0e0f ...'])
        self.assertEqual(sum(1 for line in lines if line.startswith('message 8.3 ')), link_module.OTHER_LOGGED)
        self.assertEqual(lines[-2], 'message 8.3 from the mixer, not used by the page: an action: code 14, value 0, '
                                    'number 0x00000000, text of 0 bytes (not logged), 12 bytes in all. '
                                    'No more of this kind in this session')
        self.assertEqual(lines[-1], 'message 12.1 from the mixer, not used by the page: 0 bytes: ')
        self.assertNotIn('secret', ''.join(logs.output))
        # the message that comes with every session is not worth a line
        self.assertEqual(self.link.debug['messages'][P.SESSION], 1)
        self.assertTrue(online(self.link))

    def test_without_meters_there_are_no_clip_lights(self):
        demo = DemoMixer()
        demo.levels.update({1: 1.0, 'main': (1.0, 1.0)})
        self.start(demo, meters=False)
        self.tell(P.clip_notice([(0xFF, 1, 1, 0)]))
        wait_for(lambda: self.notices() == 1, what='notice')
        time.sleep(0.3)
        self.assertEqual(self.lights(), [])
        self.assertEqual(self.link.clips, set())
        sub, first = self.link.subscribe()
        self.assertEqual(json.loads(first[1])['clips'], [])

    def test_the_lights_outlast_the_connection(self):
        self.start()
        self.demo.levels[6] = 1.0
        wait_for(lambda: self.lights() == ['in6'], what='clip light')
        self.demo.levels[6] = 0.2
        wait_for(lambda: self.link.levels.get('in6') == 0.2, what='lower level')
        sub, _ = self.link.subscribe()
        self.link.reconnect()
        wait_for(lambda: self.link.status['state'] != 'online', what='link dropping the session')
        wait_for(lambda: online(self.link), timeout=15, what='link back online')
        self.assertEqual(self.lights(), ['in6'])
        inits = []
        try:
            while True:
                event, data = sub.get(timeout=0.3)
                if event == 'init':
                    inits.append(json.loads(data))
        except queue.Empty:
            pass
        self.assertEqual(inits[-1]['clips'], ['in6'])           # the page is told again with the settings
        self.assertEqual(self.link.clear_clips(['in6']), ['in6'])


class HeardTest(unittest.TestCase):
    """The log gets what the mixer reports as it came, and for parameters the
    page does not use also their names: that is how a new control is worked out."""

    @classmethod
    def setUpClass(cls):
        cls.demo = DemoMixer()
        cls.xml = cls.demo.config_xml()

    @classmethod
    def tearDownClass(cls):
        cls.demo.close()

    def setUp(self):
        self.link = MixerLink(host='127.0.0.1', port=1, client_name='Test-Client')     # never started
        self.link.layout = model.build(*model.parse_config(self.xml))

    def told(self):
        with self.assertLogs('tmremote', level='DEBUG') as logs:
            self.link._tell_changes()
            logging.getLogger('tmremote').debug('end')       # assertLogs fails when nothing was logged
        return [record.getMessage() for record in logs.records][:-1]

    def test_an_unused_parameter_is_logged_by_name_with_its_values_in_order(self):
        mode = self.demo.find('In 2', 'Comp', 'Mode')
        self.assertNotIn(mode, self.link.layout.curves)
        self.link._incoming([(mode, 0.25), (mode, 0.25), (mode, 0.5)])
        self.assertEqual(self.told(), ['heard from the mixer, not used by the page: '
                                       '%d In 2 > Comp > Mode = 0.25 -> 0.5' % mode])
        self.assertEqual(self.told(), [])                    # told once
        self.assertEqual(self.link.debug['unknown_ids'][mode], 3)
        self.assertNotIn(mode, self.link.layout.values)      # and still not something the page gets

    def test_a_control_of_the_page_is_logged_as_the_mixer_sent_it(self):
        in4 = [c for c in self.link.layout.layout['channels'] if c['key'] == 'in4'][0]
        mute, phantom = in4['strip']['m'], self.demo.find('In 4', 'Control', 'Source')
        self.link._incoming([(mute, 0.7)])
        self.assertEqual(self.link.layout.values[mute], 1.0)           # what the page gets: a switch, on
        self.assertEqual(self.told(), ['from the mixer: 1 change to 1 control, ending at %d=0.7' % mute])
        self.link._incoming([(phantom, 1.0)])                          # shown only, but used
        self.assertEqual(self.told(), ['from the mixer: 1 change to 1 control, ending at %d=1' % phantom])

    def test_values_of_private_parameters_stay_out_of_the_log(self):
        password = self.demo.find('Global', 'Control', 'Network Password')
        self.link._incoming([(password, 0.123)])
        lines = self.told()
        self.assertEqual(lines, ['heard from the mixer, not used by the page: '
                                 '%d Global > Control > Network Password = not logged' % password])
        for top, name, private in (('Security', 'Hours', True), ('Auth', 'Device 0', True),
                                   ('Global', 'Infra PW', True), ('Global', 'Mixer Password', True),
                                   ('Global', 'Wireless Strength', False), ('In 1', 'Phantom', False)):
            self.assertEqual(model.value_stays_private(top, name), private, (top, name))
        # the names the log goes by carry no values and no text
        self.assertNotIn('demo-wifi-secret', repr(self.link.layout.names))
        self.assertEqual(self.link.layout.names[password], ('Global', 'Control', 'Network Password'))

    def test_long_runs_are_cut_and_a_busy_parameter_goes_quiet(self):
        mode = self.demo.find('In 2', 'Comp', 'Mode')
        self.link._incoming([(mode, step / 10.0) for step in range(10)])
        self.assertEqual(self.told(), ['heard from the mixer, not used by the page: %d In 2 > Comp > Mode = '
                                       '0 -> 0.1 -> 0.2 -> 0.3 -> 0.4 -> 0.5 ...' % mode])
        with mock.patch('tmremote.link.HEARD_LINES', 3):
            lines = []
            for window in range(6):
                self.link._incoming([(mode, window / 10.0)])
                lines.append(self.told())
        self.assertEqual([len(told) for told in lines], [1, 1, 0, 0, 0, 0])      # one line was used above
        self.assertTrue(lines[1][0].endswith('= 0.1 (changes often: not listed again)'), lines[1])
        # a new session starts the count again
        self.link._load_config(self.xml)
        self.link._incoming([(mode, 0.9)])
        self.assertEqual(len(self.told()), 1)

    def test_many_parameters_at_once_and_one_the_settings_do_not_list(self):
        self.link._incoming([(60000, 0.5)])
        self.assertEqual(self.told(), ['heard from the mixer, not used by the page: 60000 ? > ? > ? = 0.5'])
        unused = [self.demo.find('In %d' % n, 'Comp', 'Mode') for n in range(1, 13)]
        self.link._incoming([(pid, 1.0) for pid in unused])
        line = self.told()[0]
        self.assertEqual(line.count(' > Comp > Mode = 1'), 8)
        self.assertTrue(line.endswith(' and 4 more'), line)


class ClientNameTest(unittest.TestCase):

    def test_names_have_no_punctuation(self):
        # QSC: apostrophes, dashes and commas in a device name cause errors on the mixer
        self.assertEqual(safe_client_name("Sam's iPad-2, stage"), 'SamsiPad2stage')
        self.assertRegex(default_client_name(), r'^WebRemote[A-Za-z0-9]*$')
        self.assertLessEqual(len(default_client_name()), 24)

    MADE = r'^WebRemote[A-HJ-NP-Z2-9]{4}$'
    # the folder iOS gives an app, which is where a-Shell keeps a program's files
    APP_FOLDER = '/private/var/mobile/Containers/Data/Application/%s/Documents'

    def folder(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return tmp.name

    def kept(self, folder):
        with open(os.path.join(folder, names.NAME_FILE)) as f:
            return f.read()

    def test_a_device_with_no_name_of_its_own_gets_one_and_keeps_it(self):
        # every iPad calls itself "localhost" to a program in a-Shell, so that says nothing
        for host in ('localhost', '', 'localhost.localdomain', 'Localhost-2', 'iPad'):
            folder = self.folder()
            name, told = names.choose(folder=folder, hostname=host, places=())
            self.assertRegex(name, self.MADE, host)
            self.assertEqual(len(told), 1)
            self.assertIn('"%s"' % name, told[0])
            self.assertIn('Menu, Remote Control, Devices', told[0])
            self.assertEqual(self.kept(folder), name + '\n')
            # the next run has the same name, and nothing to say about it
            self.assertEqual(names.choose(folder=folder, hostname=host, places=()), (name, []))
        self.assertGreater(len({names.made_name(()) for _ in range(6)}), 1)        # drawn, where nothing else tells

    def test_the_same_ipad_gets_the_same_name_again(self):
        one = self.APP_FOLDER % '0A1B2C3D-1111-4222-8333-444455556666'
        other = self.APP_FOLDER % '0A1B2C3D-1111-4222-8333-444455556667'
        self.assertRegex(names.made_name([one]), self.MADE)
        self.assertEqual(names.made_name([one]), names.made_name(['/somewhere/else', one.lower()]))
        self.assertNotEqual(names.made_name([one]), names.made_name([other]))
        # so losing the file changes nothing
        first = names.choose(folder=self.folder(), hostname='localhost', places=[one])[0]
        self.assertEqual(names.choose(folder=self.folder(), hostname='localhost', places=[one])[0], first)
        # nothing of the folder's own number is in the name
        self.assertNotIn('0A1B', first)

    def test_a_computer_with_a_name_goes_by_it_as_before(self):
        folder = self.folder()
        self.assertEqual(names.choose(folder=folder, hostname='studio-pc.lan'), ('WebRemoteStudiopc', []))
        self.assertEqual(os.listdir(folder), [])                # nothing to keep: the name does not change
        self.assertEqual(names.choose(), (default_client_name(), []))
        # with nowhere to keep a name none is made up: the simulator's case
        self.assertEqual(names.choose(hostname='localhost'), ('WebRemoteLocalhost', []))

    def test_a_given_name_is_cleaned_kept_and_used_from_then_on(self):
        folder = self.folder()
        name, told = names.choose("Kim's iPad", folder, hostname='localhost')
        self.assertEqual(name, 'KimsiPad')
        self.assertEqual(len(told), 2)
        self.assertIn('trouble with punctuation', told[0])
        self.assertIn(names.NAME_FILE, told[1])
        self.assertEqual(self.kept(folder), 'KimsiPad\n')
        self.assertEqual(names.choose(folder=folder, hostname='localhost'), ('KimsiPad', []))
        self.assertEqual(names.choose('KimsiPad', folder, hostname='localhost'), ('KimsiPad', []))
        # a name with nothing usable in it changes nothing
        name, told = names.choose("'-,", folder, hostname='localhost')
        self.assertEqual((name, len(told)), ('KimsiPad', 1))
        # on a computer with a name of its own, too
        self.assertEqual(names.choose('FrontOfHouse', folder, hostname='studio-pc')[0], 'FrontOfHouse')
        self.assertEqual(names.choose(folder=folder, hostname='studio-pc'), ('FrontOfHouse', []))
        # with nowhere to keep it, it is used for this run
        self.assertEqual(names.choose('Stage', None), ('Stage', []))
        # what is in the file is cleaned like any name, and an empty file counts for nothing
        with open(os.path.join(folder, names.NAME_FILE), 'w') as f:
            f.write("  Sam's-iPad, stage and a great deal more than fits\n\n")
        self.assertEqual(names.choose(folder=folder, hostname='studio-pc')[0], 'SamsiPadstageandagreatde')
        with open(os.path.join(folder, names.NAME_FILE), 'w') as f:
            f.write('\n')
        self.assertEqual(names.choose(folder=folder, hostname='studio-pc'), ('WebRemoteStudiopc', []))

    def test_a_name_that_cannot_be_kept_is_not_made_up(self):
        # or the mixer's list of devices would get a new one with every run
        missing = os.path.join(self.folder(), 'gone')
        name, told = names.choose(folder=missing, hostname='localhost')
        self.assertEqual(name, 'WebRemoteLocalhost')
        self.assertEqual(len(told), 1)
        self.assertIn('--name', told[0])


class NoAccessTest(unittest.TestCase):

    def test_view_only_until_the_mixer_allows_the_client(self):
        demo = DemoMixer(access='none')
        link = MixerLink(host=demo.host, port=demo.port, client_name='New-Tablet')
        link.start()
        self.addCleanup(demo.close)
        self.addCleanup(link.stop, 3.0)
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

    def test_the_page_has_every_element_its_script_looks_up(self):
        # $('x') on an element that is not there stops the script where it stands: half a page.
        page = self.request('GET', '/')[1].decode('utf-8')
        script = self.request('GET', '/app.js')[1].decode('utf-8')
        there = set(re.findall(r'id="([A-Za-z0-9_-]+)"', page)) | set(re.findall(r"\.id = '([A-Za-z0-9_-]+)'", script))
        wanted = set(re.findall(r"\$\('([A-Za-z0-9_-]+)'\)", script))
        self.assertIn('note', wanted)
        self.assertIn('banks', wanted)
        self.assertEqual(sorted(wanted - there), [])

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

    def test_a_page_says_what_it_shows(self):
        json_type = {'Content-Type': 'application/json'}
        self.addCleanup(self.link._views.clear)
        status, body = self.request('POST', '/api/view', json.dumps({'cid': 'p1', 'keys': ['in3', 'main', 'what']}),
                                    json_type)
        self.assertEqual((status, json.loads(body)), (200, {'ok': True, 'keys': ['in3', 'main']}))
        self.request('POST', '/api/view', json.dumps({'cid': 'p2', 'keys': ['aux1']}), json_type)
        self.request('POST', '/api/view', json.dumps({'cid': 'p1', 'keys': ['in4']}), json_type)
        with self.link.lock:
            self.assertEqual(self.link._shown(), frozenset(['in4', 'aux1']))
        for body in ('not json', '{}', '[]', '{"cid": "p", "keys": "in1"}', '{"cid": 5, "keys": []}',
                     '{"cid": "", "keys": []}', '{"cid": "p", "keys": [1]}', '{"keys": ["in1"]}',
                     json.dumps({'cid': 'p', 'keys': ['in1'] * 200}), json.dumps({'cid': 'p' * 41, 'keys': []})):
            self.assertEqual(self.request('POST', '/api/view', body, json_type)[0], 400, body)
        body = json.dumps({'cid': 'p3', 'keys': ['in9']})
        self.assertEqual(self.request('POST', '/api/view', body, {'Content-Type': 'text/plain'})[0], 403)
        self.assertEqual(self.request('POST', '/api/view', body,
                                      {'Content-Type': 'application/json', 'Origin': 'http://evil.example'})[0], 403)
        with self.link.lock:
            self.assertEqual(self.link._shown(), frozenset(['in4', 'aux1']))
        # however many pages say so, only so many are kept
        for n in range(link_module.VIEWS_KEPT + 5):
            self.link.set_view('page%d' % n, ['in1'])
        self.assertEqual(len(self.link._views), link_module.VIEWS_KEPT)
        self.assertIn('page%d' % (link_module.VIEWS_KEPT + 4), self.link._views)

    def test_debug_endpoint(self):
        status, body = self.request('GET', '/api/debug')
        info = json.loads(body)
        self.assertEqual(status, 200)
        self.assertGreater(info['controls'], 2000)
        self.assertNotIn(b'secret', body)
        self.assertGreater(info['poll_replies'], 0)
        self.assertRegex(info['meters']['last_reply'], r'^46 bytes: [0-9a-f]{8} 2800( [0-9a-f]{8}){10}$')
        self.assertEqual(info['meters']['levels']['main'], [0.0, 0.0])
        self.assertEqual(info['meters']['levels_are'],
                         "places on the mixer's meter: 0 nothing lit, 0.771 its 0 mark, 1 clipping")

    def test_clip_lights_come_down_the_event_stream_and_a_page_puts_them_out(self):
        json_type = {'Content-Type': 'application/json'}

        def tidy():
            self.demo.levels.clear()
            wait_for(lambda: self.link.levels.get('in7') == 0.0 and self.link.levels.get('in9') == 0.0,
                     what='silence again')
            self.link.clear_clips()
        self.addCleanup(tidy)
        _, next_event = self.events()
        event, data = next_event()
        self.assertEqual((event, data['clips'], data['meter']), ('init', [], {'segments': 48, 'zero': 37, 'db': 50.0}))
        self.demo.levels.update({7: 1.0, 9: 1.0})
        seen = []
        while seen[-1:] != [('clips', ['in7', 'in9'])]:
            seen.append(next_event())
            self.assertLess(len(seen), 40, seen)
        self.demo.levels.update({7: 0.3, 9: 0.3})
        wait_for(lambda: self.link.levels.get('in7') == 0.3 and self.link.levels.get('in9') == 0.3, what='lower levels')

        status, body = self.request('POST', '/api/clips', '{"clear": ["in7", "in1"]}', json_type)
        self.assertEqual((status, json.loads(body)), (200, {'ok': True, 'cleared': ['in7']}))
        while seen[-1] != ('clips', ['in9']):
            seen.append(next_event())
            self.assertLess(len(seen), 80, seen)
        self.assertEqual(json.loads(self.request('GET', '/api/debug')[1])['meters']['clip_lights'], ['in9'])
        status, body = self.request('POST', '/api/clips', '{"clear": "all"}', json_type)
        self.assertEqual((status, json.loads(body)), (200, {'ok': True, 'cleared': ['in9']}))
        status, body = self.request('POST', '/api/clips', '{"clear": "all"}', json_type)
        self.assertEqual((status, json.loads(body)), (200, {'ok': True, 'cleared': []}))

    def test_clearing_clip_lights_is_refused_to_other_sites_and_to_nonsense(self):
        json_type = {'Content-Type': 'application/json'}
        with self.link.lock:
            self.link._set_clips({'in2'})
        self.addCleanup(self.link.clear_clips)
        for body in ('not json', '{}', '{"clear": 5}', '{"clear": [1, 2]}', '{"clear": "some"}', '{"clear": null}',
                     '[]', '"all"'):
            self.assertEqual(self.request('POST', '/api/clips', body, json_type)[0], 400, body)
        self.assertEqual(self.request('POST', '/api/clips', '{"clear": "all"}', {'Content-Type': 'text/plain'})[0], 403)
        self.assertEqual(self.request('POST', '/api/clips', '{"clear": "all"}',
                                      {'Content-Type': 'application/json', 'Origin': 'http://evil.example'})[0], 403)
        self.assertEqual(self.link.clips, {'in2'})
        self.assertEqual(self.request('POST', '/api/clips', '{"clear": []}', json_type),
                         (200, b'{"ok":true,"cleared":[]}'))
        self.assertEqual(self.link.clips, {'in2'})

    def test_levels_come_down_the_event_stream(self):
        _, next_event = self.events()
        self.assertEqual(next_event()[0], 'init')

        def silence():
            self.demo.levels.clear()
            wait_for(lambda: self.link.levels.get('in2') == 0.0, what='silence again')
        self.addCleanup(silence)
        self.demo.levels[2] = 0.5
        event, data = next_event()
        self.assertEqual(event, 'meters')
        self.assertEqual((data['in2'], data['in1'], data['main']), (0.5, 0.0, [0.0, 0.0]))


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

    def test_address_where_nothing_is_is_not_scanned(self):
        notes = []
        with mock.patch.object(discover, '_knock', return_value=('silent', None, 'no answer')), \
                mock.patch.object(discover, 'ping', return_value=(False, 'no answer')), \
                mock.patch.object(discover, 'sweep', side_effect=AssertionError('scanned')):
            self.assertEqual(discover.find_port('192.0.2.1', known=(42217,), note=notes.append),
                             (None, 'unreachable'))
        self.assertEqual(notes, ['port 42217 at 192.0.2.1: no answer', 'ping 192.0.2.1: no answer'])
        # when the connection cannot even be tried, say that instead: it is this device, not the mixer
        for answer in ((None, 'cannot be tried here'), (False, 'no way to that address from here')):
            with mock.patch.object(discover, '_knock', return_value=('failed', None, 'failed (no route)')), \
                    mock.patch.object(discover, 'ping', return_value=answer), \
                    mock.patch.object(discover, 'sweep', side_effect=AssertionError('scanned')):
                self.assertEqual(discover.find_port('192.0.2.1', known=(42217,)), (None, 'no route'))
        link = MixerLink(host='192.0.2.1', client_name='iPad')
        with mock.patch.object(discover, 'browse', return_value=[]), \
                mock.patch.object(discover, 'ask', return_value=[]), \
                mock.patch.object(discover, 'find_port', return_value=(None, 'no route')):
            link._find()
        self.assertIn('Local Network', link.status['detail'])

    def test_ping_asks_the_device(self):
        answer, words = discover.ping('127.0.0.1', timeout=0.5)
        self.assertIn(answer, (True, None), words)     # None where a program may not ping
        self.assertEqual(discover._checksum(b'\x08\x00\x00\x00\x12\x34\x00\x01'), 0xe5ca)

    def test_ping_reads_replies_the_way_an_ipad_delivers_them(self):
        # macOS and iOS hand a reply over with its IP header in front; Linux, where these tests run, without
        class FakeSocket:
            def __init__(self, replies):
                self.replies, self.sent = list(replies), []

            def sendto(self, packet, where):
                self.sent.append(packet)

            def settimeout(self, seconds):
                pass

            def recvfrom(self, size):
                if not self.replies:
                    raise socket.timeout()
                return self.replies.pop(0)

            def close(self):
                pass

        def header(source, options=b''):
            return struct.pack('>BBHHHBBH4s4s', 0x45 + len(options) // 4, 0, 0, 0, 0, 64, 1, 0,
                               socket.inet_aton(source), socket.inet_aton('192.0.2.9')) + options

        def ping(*replies):
            fake = FakeSocket(replies)
            names = ('AF_INET', 'SOCK_DGRAM', 'IPPROTO_ICMP', 'timeout')
            stand_in = mock.Mock(socket=lambda *args: fake, **{name: getattr(socket, name) for name in names})
            with mock.patch.object(discover, 'socket', stand_in):
                return discover.ping('192.0.2.1', timeout=0.05, tries=2)[0], fake.sent

        reply = struct.pack('>BBHHH', 0, 0, 0, 1, 1) + b'tmremote'
        error = struct.pack('>BBHHH', 3, 1, 0, 0, 0) + bytes(28)
        mixer, other = ('192.0.2.1', 0), ('192.0.2.7', 0)
        self.assertIs(ping((header('192.0.2.1') + reply, mixer))[0], True)
        self.assertIs(ping((header('192.0.2.1', b'\x01' * 8) + reply, mixer))[0], True)       # a longer header
        self.assertIs(ping((reply, mixer))[0], True)                                          # the Linux way
        self.assertIs(ping((header('192.0.2.7') + reply, other))[0], False)                   # someone else's
        self.assertIs(ping((header('192.0.2.1') + error, mixer))[0], False)                   # not a reply
        answer, sent = ping()
        self.assertIs(answer, False)
        self.assertEqual(len(sent), 2)
        self.assertEqual((sent[0][0], sent[0][1], discover._checksum(sent[0])), (8, 0, 0))    # a valid echo request

    def test_link_finds_the_mixer_from_its_address_alone(self):
        link = MixerLink(host='127.0.0.1', client_name='iPad')
        link.scan_range = (self.demo.port - 40, self.demo.port + 40)
        link.start()
        self.addCleanup(link.stop, 3.0)
        wait_for(lambda: online(link), timeout=15, what='link online without mDNS or a port')
        self.assertEqual(link.status['mixer']['name'], 'Demo TouchMix')

    def test_fallback_address_is_used_when_discovery_finds_nothing(self):
        # what --ipad does: no address given, nothing answers mDNS, so try the usual place
        link = MixerLink(client_name='iPad', fallback_host='127.0.0.1')
        link.scan_range = (self.demo.port - 40, self.demo.port + 40)
        link.start()
        self.addCleanup(link.stop, 3.0)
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
        with mock.patch.object(discover, 'browse', return_value=[]), mock.patch.object(discover, 'ask', return_value=[]):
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
        def nothing(ip, ports, **options):          # a search in which no port gave a sign of life
            ports = list(ports)
            return {'mixer': None, 'open': [], 'refused': 0, 'silent': len(ports), 'tried': len(ports),
                    'total': len(ports), 'errors': {}, 'at_once': 128, 'stopped': False}

        for given, expected, searched in (
                ({'host': '192.0.2.1'}, 'Is the mixer on, and is this device on the same network?', 1),
                ({'fallback_host': '192.0.2.1'}, "Is this device on the mixer's Wi-Fi?", 0)):
            link = MixerLink(client_name='iPad', **given)
            with mock.patch.object(discover, 'browse', return_value=[]), \
                    mock.patch.object(discover, 'local_addresses', return_value=['192.0.2.7']), \
                    mock.patch.object(discover, 'ask', return_value=[]), \
                    mock.patch.object(discover, '_knock', return_value=('silent', None, 'no answer')), \
                    mock.patch.object(discover, 'ping', return_value=(False, 'no answer')), \
                    mock.patch.object(discover, 'sweep', side_effect=nothing) as sweep, \
                    self.assertLogs('tmremote', level='INFO') as logs:
                self.assertEqual(link._find(), ('192.0.2.1', None))
                self.assertEqual(link._find(), ('192.0.2.1', None))
            self.assertEqual(link.status['state'], 'searching')
            self.assertEqual(link.status['detail'], 'nothing answers at 192.0.2.1. ' + expected)
            # An address someone gave is searched even so, once, then again only after a pause;
            # one that was only assumed is not.
            self.assertEqual(sweep.call_count, searched)
            # what the search found out is in the log, once, however often it is found again
            said = [r.getMessage() for r in logs.records]
            self.assertEqual(said[:4], ['192.0.2.1 did not answer when asked for its mixer service (mDNS)',
                                        'port 42217 at 192.0.2.1: no answer', 'port 54596 at 192.0.2.1: no answer',
                                        'ping 192.0.2.1: no answer'])
            self.assertEqual(len(said), 4 + 2 * searched, said)

    def test_search_shows_how_far_it_is(self):
        link = MixerLink(host='192.0.2.1', client_name='iPad')
        seen = []

        def find_port(host, progress=None, **options):
            for done in (0, 14116, 14117, 28233):
                progress(done, 28233)
                seen.append(link.status['detail'])
            return None, 'not found'

        with mock.patch.object(discover, 'browse', return_value=[]), \
                mock.patch.object(discover, 'ask', return_value=[]), \
                mock.patch.object(discover, 'find_port', side_effect=find_port) as search:
            link._find()
        self.assertEqual([re.search(r'(\d+)%', text).group(1) for text in seen], ['0', '49', '50', '100'])
        self.assertIn('Searching the ports of 192.0.2.1', seen[0])
        self.assertTrue(search.call_args[1]['wide'])        # an address someone gave is searched completely
        self.assertEqual(link.status['detail'], 'no TouchMix found at 192.0.2.1')


class AskTheDeviceTest(unittest.TestCase):
    """The discovery question sent to one address: what finds the mixer's port from an iPad."""

    def setUp(self):
        self.demo = DemoMixer()
        self.addCleanup(self.demo.close)

    def responder(self, **options):
        fake = FakeResponder(self.demo.port, **options)
        self.addCleanup(fake.close)
        return fake

    def test_answer_with_everything_in_it(self):
        fake = self.responder()
        self.assertEqual(discover.ask('127.0.0.1', port=fake.port),
                         [{'ip': '127.0.0.1', 'port': self.demo.port, 'name': 'Band TouchMix', 'model': 'MicroX16'}])
        self.assertEqual([q[:2] for q in fake.questions], [(('_ds2inet', '_tcp', 'local'), 12)])
        self.assertNotEqual(fake.questions[0][2], 5353)      # asked from an ordinary port, as an app must

    def test_answer_that_only_names_the_service_is_followed_up(self):
        fake = self.responder(style='bare', instance='Mix.16 (stage)')      # a dot inside the name
        self.assertEqual(discover.ask('127.0.0.1', port=fake.port),
                         [{'ip': '127.0.0.1', 'port': self.demo.port, 'name': 'Mix.16 (stage)', 'model': 'MicroX16'}])
        self.assertEqual(sorted(q[1] for q in fake.questions), [12, 16, 33])
        self.assertEqual(fake.questions[1][0], ('Mix.16 (stage)', '_ds2inet', '_tcp', 'local'))

    def test_no_answer(self):
        fake = self.responder(style='mute')
        started = time.time()
        self.assertEqual(discover.ask('127.0.0.1', timeout=0.3, tries=2, port=fake.port), [])
        self.assertLess(time.time() - started, 2)
        self.assertEqual(len(fake.questions), 2)
        closed = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        closed.bind(('127.0.0.1', 0))
        port = closed.getsockname()[1]
        closed.close()
        self.assertEqual(discover.ask('127.0.0.1', timeout=0.3, port=port), [])       # nobody listens there

    def test_link_takes_the_port_from_the_answer_without_searching(self):
        fake = self.responder()
        link = MixerLink(host='127.0.0.1', client_name='iPad')
        with mock.patch.object(discover, 'MDNS_PORT', fake.port), \
                mock.patch.object(discover, 'browse', return_value=[]), \
                mock.patch.object(discover, 'locate', side_effect=AssertionError('searched the ports')), \
                self.assertLogs('tmremote', level='INFO') as logs:
            link.start()
            self.addCleanup(link.stop, 3.0)
            wait_for(lambda: online(link), what='link online')
        self.assertIn('the mixer at 127.0.0.1 says its control port is %d' % self.demo.port,
                      [r.getMessage() for r in logs.records])

    def test_discover_command_asks_the_device(self):
        fake = self.responder()
        out = subprocess.run([sys.executable, '-c',
                              'import sys; from tmremote import discover, __main__ as m\n'
                              'discover.MDNS_PORT = %d\n'
                              'discover.locate = None\n'
                              'sys.exit(m.main(["--discover", "--ipad", "--host", "127.0.0.1"]))' % fake.port],
                             cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn('Asking 127.0.0.1 itself', out.stdout)
        self.assertRegex(out.stdout, r'127\.0\.0\.1\s+port %d\s+Band TouchMix \(MicroX16\)' % self.demo.port)


class AskAroundTest(unittest.TestCase):
    """Finding the mixer with no address given, where the question to everyone gets no answer, as
    on an iPad: the same question, put to each address of this device's own network in turn."""

    NETWORK = [('127.0.0.77', ['127.0.0.9', '127.0.0.1', '127.0.0.5'])]

    def setUp(self):
        self.demo = DemoMixer()
        self.addCleanup(self.demo.close)

    def responder(self, **options):
        fake = FakeResponder(self.demo.port, **options)
        self.addCleanup(fake.close)
        return fake

    def test_the_other_addresses_of_this_device_s_network(self):
        others = discover.neighbours('192.168.40.72')
        self.assertEqual((len(others), others[0], others[-1]), (253, '192.168.40.1', '192.168.40.254'))
        self.assertNotIn('192.168.40.72', others)
        # a network that is wider than that, as some mesh routers make it: the near addresses first
        wide = discover.neighbours('192.168.40.72', 22)
        self.assertEqual((len(wide), wide[:253], wide[-1]), (1021, others, '192.168.43.254'))
        self.assertEqual(len(discover.neighbours('10.0.0.5', 8)), 1021)             # and never more than that
        self.assertEqual(discover.neighbours('192.168.1.2', 30), ['192.168.1.1'])
        # only home and stage networks are asked
        for elsewhere in ('8.8.8.8', '172.32.0.1', '192.169.1.1', '169.254.3.4', '127.0.0.1', 'nonsense', ''):
            self.assertEqual(discover.neighbours(elsewhere), [], elsewhere)
        self.assertTrue(discover.private('172.16.4.4') and discover.private('10.9.8.7'))
        self.assertTrue(discover.same_network('192.168.1.1', '192.168.1.200'))
        self.assertFalse(discover.same_network('192.168.1.1', '192.168.40.72'))
        self.assertFalse(discover.same_network('192.168.1.1', 'nonsense'))
        with mock.patch.object(discover, 'local_addresses', return_value=['192.168.40.72', '8.8.4.4', '192.168.40.72']), \
                mock.patch.object(discover, '_prefix', return_value=None):
            self.assertEqual(REAL_OWN_NETWORKS(), [('192.168.40.72', others)])
        with mock.patch.object(discover, 'local_addresses', return_value=['192.168.40.72', '192.168.41.3']), \
                mock.patch.object(discover, '_prefix', return_value=22):
            self.assertEqual(REAL_OWN_NETWORKS(), [('192.168.40.72', wide)])       # one network, not two
        prefix = discover._prefix('127.0.0.1')              # as far as this system tells
        self.assertTrue(prefix is None or 1 <= prefix <= 32, prefix)

    def test_asking_each_address_finds_the_one_that_is_a_mixer(self):
        fake = self.responder()
        tally = discover.ask_around(self.NETWORK[0][1], port=fake.port)
        self.assertEqual(tally['mixers'],
                         [{'ip': '127.0.0.1', 'port': self.demo.port, 'name': 'Band TouchMix', 'model': 'MicroX16'}])
        self.assertIn(tally['asked'], (2, 3))               # the round ends with the first answer
        self.assertEqual(tally['failed'], 0)
        # nothing but the question for the mixer service went out, and from an ordinary port
        self.assertEqual({question[0] for question in fake.questions}, {('_ds2inet', '_tcp', 'local')})
        self.assertTrue(all(question[2] != 5353 for question in fake.questions))

    def test_asking_each_address_when_none_is_a_mixer(self):
        fake = self.responder(style='mute')
        started = time.time()
        addresses = ['127.0.0.%d' % n for n in range(1, 40)]
        tally = discover.ask_around(addresses, wait=0.3, port=fake.port)
        self.assertEqual((tally['mixers'], tally['asked'], tally['failed']), ([], 39, 0))
        self.assertLess(time.time() - started, 2)
        self.assertEqual(len(fake.questions), 1)            # the one address that has something on that port
        stop = threading.Event()
        stop.set()
        self.assertEqual(discover.ask_around(addresses, port=fake.port, stop=stop)['asked'], 0)

    def test_a_device_that_may_not_use_its_network_gives_up_early(self):
        class NoWay:
            def __init__(self, *args):
                pass

            def setblocking(self, flag):
                pass

            def sendto(self, data, where):
                raise OSError(errno.EHOSTUNREACH, 'No route to host')

            def recvfrom(self, size):
                raise BlockingIOError()

            def close(self):
                pass

        stand_in = mock.Mock(socket=NoWay, AF_INET=socket.AF_INET, SOCK_DGRAM=socket.SOCK_DGRAM)
        with mock.patch.object(discover, 'socket', stand_in):
            tally = discover.ask_around(discover.neighbours('192.168.40.72'))
        self.assertEqual((tally['mixers'], tally['asked'], tally['failed']), ([], 16, 16))
        self.assertIn('No route to host', tally['error'])

        link = MixerLink(client_name='iPad')
        with mock.patch.object(discover, 'browse', return_value=[]), \
                mock.patch.object(discover, 'own_networks', return_value=[('192.168.40.72', ['192.168.40.1'])]), \
                mock.patch.object(discover, 'ask_around', return_value=tally):
            self.assertIsNone(link._find())
        self.assertIn('Local Network', link._nowhere)

    def test_link_finds_the_mixer_with_no_address_given(self):
        fake = self.responder()
        link = MixerLink(client_name='iPad')
        with mock.patch.object(discover, 'MDNS_PORT', fake.port), \
                mock.patch.object(discover, 'browse', return_value=[]), \
                mock.patch.object(discover, 'own_networks', return_value=self.NETWORK), \
                mock.patch.object(discover, 'locate', side_effect=AssertionError('searched the ports')), \
                self.assertLogs('tmremote', level='INFO') as logs:
            link.start()
            self.addCleanup(link.stop, 3.0)
            wait_for(lambda: online(link), what='link online')
            self.assertIn('found the mixer at 127.0.0.1: it says its control port is %d' % self.demo.port,
                          [record.getMessage() for record in logs.records])
            self.assertEqual(link.status['mixer']['ip'], '127.0.0.1')

            # The next search starts at the address the mixer had: no need to ask everyone again.
            with mock.patch.object(discover, 'ask_around', side_effect=AssertionError('asked around')):
                self.assertEqual(link._find(), ('127.0.0.1', self.demo.port))

    def test_link_says_what_it_asked_when_no_mixer_answers(self):
        link = MixerLink(client_name='iPad')
        rounds = []

        def nobody(addresses, **options):
            rounds.append(list(addresses))
            return {'mixers': [], 'asked': len(addresses), 'failed': 0, 'error': ''}

        with mock.patch.object(discover, 'browse', return_value=[]), \
                mock.patch.object(discover, 'own_networks',
                                  return_value=[('192.168.40.72', ['192.168.40.1', '192.168.40.254'])]), \
                mock.patch.object(discover, 'ask_around', side_effect=nobody), \
                mock.patch.object(discover, 'ask', side_effect=AssertionError('asked an address nobody gave')), \
                mock.patch.object(discover, 'find_port', side_effect=AssertionError('searched ports')), \
                self.assertLogs('tmremote', level='INFO') as logs:
            pauses = []
            for _ in range(5):
                link._next_round = 0.0
                self.assertIsNone(link._find())
                pauses.append(link._round_pause)
            self.assertIsNone(link._find())                 # too soon for another round: nobody is asked
        self.assertEqual(rounds, [['192.168.40.1', '192.168.40.254']] * 5)
        self.assertEqual(pauses, [20.0, 40.0, 60.0, 60.0, 60.0])
        self.assertEqual(link._nowhere, 'no mixer answered on this network (192.168.40.1 to 192.168.40.254). '
                                        'Is the mixer on, and on the same Wi-Fi as this device? If you know its '
                                        'address, start again with --host and that address')
        # in the log once, however often it is found again
        self.assertEqual([record.getMessage() for record in logs.records],
                         ['asked 2 addresses (192.168.40.1 to 192.168.40.254) for the mixer service: none answered'])
        link.reconnect()                                    # someone taps "Check again"
        self.assertEqual((link._next_round, link._round_pause), (0.0, link_module.ROUND_PAUSE))

    def test_the_mixer_s_own_wifi_address_is_tried_only_from_a_device_that_may_be_on_it(self):
        # On a home network 192.168.1.1 is likely to be the router, and no business of this program.
        for mine, tried in ((['192.168.40.72'], False), (['192.168.1.23'], True), ([], True),
                            (['10.0.0.4', '192.168.1.9'], True)):
            link = MixerLink(client_name='iPad', fallback_host='192.168.1.1')
            with mock.patch.object(discover, 'browse', return_value=[]), \
                    mock.patch.object(discover, 'local_addresses', return_value=mine), \
                    mock.patch.object(discover, 'ask', return_value=[]) as ask, \
                    mock.patch.object(discover, 'find_port', return_value=(None, 'unreachable')) as find_port:
                self.assertEqual(link._find(), ('192.168.1.1', None) if tried else None, mine)
            self.assertEqual((ask.called, find_port.called), (tried, tried), mine)

    def test_discover_command_asks_around(self):
        fake = self.responder()
        out = subprocess.run([sys.executable, '-c',
                              'import sys; from tmremote import discover, __main__ as m\n'
                              'discover.MDNS_PORT = %d\n'
                              'discover.browse = lambda timeout=None: []\n'
                              'discover.own_networks = lambda: %r\n'
                              'discover.locate = None\n'
                              'sys.exit(m.main(["--discover", "--ipad"]))' % (fake.port, self.NETWORK)],
                             cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn('Asking each of the 3 other addresses of this network (127.0.0.9 to 127.0.0.5)', out.stdout)
        self.assertRegex(out.stdout, r'127\.0\.0\.1\s+port %d\s+Band TouchMix \(MicroX16\)' % self.demo.port)


@unittest.skipUnless(sys.platform.startswith('linux'), 'the stand-in for a silent device relies on Linux')
class SilentDeviceTest(unittest.TestCase):
    """A mixer that answers a ping but says nothing on a port it does not serve: what the first real
    TouchMix did. The search has to go on anyway, and cannot count on a refusal to move along."""

    def setUp(self):
        self.demo = DemoMixer()
        self.addCleanup(self.demo.close)
        self.device = SilentDevice(serves=[self.demo.port])
        self.addCleanup(self.device.close)
        self.around = (self.demo.port - 60, self.demo.port + 60)

    def locate(self, ping, **options):
        notes = []
        with mock.patch.object(discover, 'socket', self.device), \
                mock.patch.object(discover, 'ping', return_value=ping):
            found = discover.locate('127.0.0.1', known=(42217, 54596), note=notes.append, **options)
        return found, notes

    def test_stand_in_is_silent(self):
        with mock.patch.object(discover, 'socket', self.device):
            self.assertEqual(discover._knock('127.0.0.1', 42217, connect_timeout=0.3)[0], 'silent')
            self.assertEqual(discover.probe('127.0.0.1', 42217), ('unreachable', None))
            self.assertEqual(discover.probe('127.0.0.1', self.demo.port)[0], 'mixer')

    def test_mixer_is_found_though_no_other_port_answers(self):
        seen = []
        (mixer, reason), notes = self.locate((True, 'answered'), scan_range=self.around, parallel=40,
                                             progress=lambda done, total: seen.append((done, total)))
        self.assertEqual((mixer, reason),
                         ({'ip': '127.0.0.1', 'port': self.demo.port, 'name': 'Demo TouchMix', 'model': 'MicroX16'}, ''))
        self.assertEqual(notes[:4], ['port 42217 at 127.0.0.1: no answer', 'port 54596 at 127.0.0.1: no answer',
                                     'ping 127.0.0.1: answered', 'searching 121 ports at 127.0.0.1 for the mixer'])
        self.assertRegex(notes[4], r'^searched \d+ of 121 ports at 127\.0\.0\.1 in \d+ s, up to 40 at a time: '
                                   r'0 refused, \d+ gave no answer, a TouchMix on port %d$' % self.demo.port)
        self.assertTrue(seen and all(total == 121 for _, total in seen))

    def test_search_goes_on_where_ping_cannot_be_tried(self):
        (mixer, _), _ = self.locate((None, 'cannot be tried here'), scan_range=self.around, parallel=40)
        self.assertEqual(mixer['port'], self.demo.port)

    def test_no_search_when_it_does_not_answer_a_ping_either(self):
        with mock.patch.object(discover, 'sweep', side_effect=AssertionError('scanned')):
            self.assertEqual(self.locate((False, 'no answer'))[0], (None, 'unreachable'))

    def test_address_that_was_given_is_searched_whatever_the_ping_says(self):
        # the ping cannot be tried out on an iPad from here; it must not be able to call the search off
        with mock.patch.object(discover, 'EVERY_PORT', self.around):
            (mixer, reason), _ = self.locate((False, 'no answer'), scan_range=self.around, parallel=40, wide=True)
            self.assertEqual((mixer['port'], reason), (self.demo.port, ''))
            self.device.serves.clear()                      # and now the mixer is switched off
            found, notes = self.locate((False, 'no answer'), scan_range=self.around, parallel=60, wide=True)
        self.assertEqual(found, (None, 'silent'))
        # every port around the mixer's, but for the usual ones, which were tried before the search
        searched = 121 - sum(1 for port in (42217, 54596) if self.around[0] <= port <= self.around[1])
        self.assertRegex(notes[-1], r': 0 refused, %d gave no answer$' % searched)

    def test_ports_of_the_mixer_s_other_services_are_left_alone(self):
        tried = []

        def sweep(ip, ports, **options):
            tried.extend(ports)
            return {'mixer': None, 'open': [], 'refused': 0, 'silent': len(tried), 'tried': len(tried),
                    'total': len(tried), 'errors': {}, 'at_once': 1, 'stopped': False}

        with mock.patch.object(discover, 'sweep', side_effect=sweep):
            self.locate((True, 'answered'), wide=True)
        self.assertEqual(len(tried), 65535 - 1024 + 1 - 3)          # all but 12865 and the two tried first
        self.assertEqual(tried[0], 32768)                           # the likely range first
        self.assertFalse({22, 23, 12865, 42217, 54596} & set(tried))

    def test_port_outside_the_usual_range_is_found_when_the_address_was_given(self):
        low = self.demo.port + 5
        with mock.patch.object(discover, 'EVERY_PORT', (self.demo.port - 20, low + 30)):
            (mixer, reason), _ = self.locate((True, 'answered'), scan_range=(low, low + 30), parallel=40)
            self.assertEqual((mixer, reason), (None, 'not found'))
            (mixer, reason), notes = self.locate((True, 'answered'), scan_range=(low, low + 30), parallel=40, wide=True)
        self.assertEqual(mixer['port'], self.demo.port)
        self.assertIn('searching 56 ports at 127.0.0.1 for the mixer', notes)

    def test_search_stays_within_the_sockets_there_are(self):
        # an iPad app gets 256 open files in all; here even fewer, and the search asks for more
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        in_use = len(os.listdir('/proc/self/fd'))
        ports = [p for p in range(self.demo.port - 150, self.demo.port + 1)]
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (in_use + 24, hard))
            with mock.patch.object(discover, 'socket', self.device):
                tally = discover.sweep('127.0.0.1', ports, timeout=0.2, parallel=120)
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
        self.assertEqual(tally['mixer'], (self.demo.port, ('Demo TouchMix', 'MicroX16')))
        self.assertEqual((tally['tried'], dict(tally['errors'])), (151, {}))
        self.assertLessEqual(tally['at_once'], 24)          # it made do with what there was
        self.assertGreaterEqual(tally['at_once'], 8)

    def test_search_can_be_called_off(self):
        stop = threading.Event()
        threading.Timer(0.3, stop.set).start()
        started = time.time()
        with mock.patch.object(discover, 'socket', self.device):
            tally = discover.sweep('127.0.0.1', range(1024, 9000), timeout=5, parallel=20, stop=stop)
        self.assertLess(time.time() - started, 2)
        self.assertTrue(tally['stopped'])
        self.assertIsNone(tally['mixer'])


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
        self.addCleanup(link.stop, 3.0)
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


class TypedTest(unittest.TestCase):
    """Lines typed in the terminal while the bridge runs: a-Shell hands each one over on Return."""

    def pipe(self):
        read, write = os.pipe()
        stream = os.fdopen(read, 'rb', buffering=0)
        self.addCleanup(stream.close)
        return runner.Typed(stream), write

    def test_lines_come_whole_and_only_once(self):
        typed, write = self.pipe()
        self.addCleanup(os.close, write)
        self.assertEqual(typed.lines(), [])
        os.write(write, b'\n')
        self.assertEqual(typed.lines(), [''])                  # Return alone
        self.assertEqual(typed.lines(), [])
        os.write(write, b'q')
        self.assertEqual(typed.lines(), [])                    # typed, not entered yet
        os.write(write, b'\nstop\nha')
        self.assertEqual(typed.lines(), ['q', 'stop'])
        os.write(write, b'lf\n')
        self.assertEqual(typed.lines(), ['half'])

    def test_every_kind_of_line_end_counts_once(self):
        typed, write = self.pipe()
        self.addCleanup(os.close, write)
        os.write(write, b'a\r\nb\rc\n')
        self.assertEqual(typed.lines(), ['a', 'b', 'c'])
        os.write(write, b'd\r')                                # a line end that arrives in two pieces
        self.assertEqual(typed.lines(), ['d'])
        os.write(write, b'\ne\n')
        self.assertEqual(typed.lines(), ['e'])

    def test_ctrl_c_as_a_character_is_a_line_of_its_own(self):
        typed, write = self.pipe()
        self.addCleanup(os.close, write)
        os.write(write, b'one\nhalf typed\x03')
        self.assertEqual(typed.lines(), ['one', '\x03'])
        os.write(write, b'\n')
        self.assertEqual(typed.lines(), [''])

    def test_input_that_has_ended_or_never_was_gives_no_lines_and_no_error(self):
        typed, write = self.pipe()
        os.write(write, b'last\nunfinished')
        os.close(write)
        self.assertEqual(typed.lines(), ['last'])
        self.assertEqual(typed.lines(), [])
        for nothing in (None, object(), open(os.devnull, 'rb')):
            if hasattr(nothing, 'close'):
                self.addCleanup(nothing.close)
            self.assertEqual(runner.Typed(nothing).lines(), [])
        closed = open(os.devnull, 'rb')
        closed.close()
        self.assertEqual(runner.Typed(closed).lines(), [])

    def test_never_reads_from_something_else_that_took_the_input_s_place(self):
        # the input closed from outside, and its number handed to a connection opened afterwards
        read, write = os.pipe()
        os.close(write)
        stream = os.fdopen(read, 'rb', buffering=0)
        typed = runner.Typed(stream)
        number = stream.fileno()
        stream.close()
        ours, theirs = socket.socketpair()
        self.addCleanup(theirs.close)
        if ours.fileno() != number:
            os.dup2(ours.fileno(), number)
            ours.close()
            ours = socket.socket(fileno=number)
        self.addCleanup(ours.close)
        theirs.sendall(b'q\n')
        self.assertEqual(typed.lines(), [])
        self.assertEqual(typed.lines(), [])
        self.assertEqual(ours.recv(16), b'q\n')                 # still there for its real owner

    def test_a_long_line_without_an_end_is_not_kept_for_ever(self):
        typed, write = self.pipe()
        self.addCleanup(os.close, write)
        os.write(write, b'x' * 5000)
        self.assertEqual(typed.lines(), [])
        self.assertLessEqual(len(typed._buf), runner.MAX_TYPED)


class StoppingTest(unittest.TestCase):
    """The ways the main loop is told to stop, with stand-ins for the parts it stops."""

    class Part:
        def __init__(self, interrupt_first=False):
            self.stops, self.interrupt_first = 0, interrupt_first

        def stop(self, wait=0):
            self.stops += 1
            if self.interrupt_first and self.stops == 1:
                raise KeyboardInterrupt

        def reconnect(self):
            pass

        def check(self):
            return True

    def test_typed_lines_reach_the_caller_on_the_loop_s_own_thread(self):
        read, write = os.pipe()
        stream = os.fdopen(read, 'rb', buffering=0)
        self.addCleanup(stream.close)
        self.addCleanup(os.close, write)
        stop, seen = threading.Event(), []

        def on_line(line):
            seen.append((line, threading.current_thread()))
            if line == 'q':
                stop.set()

        link, web = self.Part(), self.Part()
        loop = threading.Thread(target=lambda: seen.append(runner.run(stop, link, web, typed=stream, on_line=on_line)))
        loop.start()
        os.write(write, b'\n')
        wait_for(lambda: len(seen) == 1, what='the first line')
        self.assertTrue(loop.is_alive())
        os.write(write, b'q\n')
        loop.join(5)
        self.assertFalse(loop.is_alive())
        self.assertEqual([item[0] for item in seen[:2]], ['', 'q'])
        self.assertTrue(all(item[1] is loop for item in seen[:2]))
        self.assertEqual(seen[2], 'stop')                       # what run() gave back
        self.assertEqual((link.stops, web.stops), (1, 1))

    def test_ctrl_c_during_the_stop_does_not_leave_it_half_done(self):
        class InterruptedWait:
            def wait(self, timeout):
                raise KeyboardInterrupt

            def set(self):
                pass

        web, link = self.Part(interrupt_first=True), self.Part()
        self.assertEqual(runner.run(InterruptedWait(), link, web), 'ctrl-c')
        self.assertEqual(web.stops, 2)                          # cut short once, then done again in full
        self.assertEqual(link.stops, 1)

    def test_second_way_to_notice_ctrl_c_is_given_back_when_done(self):
        if threading.current_thread() is not threading.main_thread():
            self.skipTest('needs the main thread')
        before = signal.set_wakeup_fd(-1)
        signal.set_wakeup_fd(before)
        ctrl_c = runner.CtrlC()
        try:
            self.assertTrue(ctrl_c.works, ctrl_c.problem)
            self.assertFalse(ctrl_c.pressed())
            os.write(ctrl_c._write, bytes([signal.SIGINT]))     # what Python's handler does on Ctrl-C
            self.assertTrue(ctrl_c.pressed())
            self.assertFalse(ctrl_c.pressed())
        finally:
            ctrl_c.close()
        after = signal.set_wakeup_fd(-1)
        signal.set_wakeup_fd(after)
        self.assertEqual(after, before)
        self.assertFalse(ctrl_c.pressed())

    def test_extras_that_fail_never_keep_the_bridge_from_running(self):
        # On the iPad none of this can be tried beforehand: whatever goes wrong with the keyboard
        # or with the second way to notice Ctrl-C, the main loop has to run as before.
        class BadInput:
            def fileno(self):
                raise RuntimeError('no such thing here')

        self.assertEqual(runner.Typed(BadInput()).lines(), [])
        with mock.patch.object(runner.signal, 'set_wakeup_fd', side_effect=RuntimeError('not here')):
            ctrl_c = runner.CtrlC()
        self.assertFalse(ctrl_c.works)
        self.assertEqual(ctrl_c.problem, 'not here')
        self.assertFalse(ctrl_c.pressed())
        ctrl_c.close()

        read, write = os.pipe()
        stream = os.fdopen(read, 'rb', buffering=0)
        self.addCleanup(stream.close)
        self.addCleanup(os.close, write)
        typed = runner.Typed(stream)
        os.write(write, b'x\n')
        with mock.patch.object(runner.select, 'select', side_effect=RuntimeError('broken')):
            self.assertEqual(typed.lines(), [])
        self.assertEqual(typed.lines(), [])                     # and it gave up for good

        read, write = os.pipe()
        stream = os.fdopen(read, 'rb', buffering=0)
        self.addCleanup(stream.close)
        self.addCleanup(os.close, write)
        stop, seen = threading.Event(), []

        def on_line(line):
            seen.append(line)
            if line == 'q':
                stop.set()
            raise RuntimeError('cannot do that')

        link, web = self.Part(), self.Part()
        with mock.patch.object(runner, 'CtrlC', side_effect=lambda: ctrl_c), \
                self.assertLogs('tmremote', level='ERROR') as logs:
            loop = threading.Thread(target=runner.run, args=(stop, link, web),
                                    kwargs={'typed': stream, 'on_line': on_line})
            loop.start()
            os.write(write, b'\n')
            wait_for(lambda: seen == [''], what='the first line')
            time.sleep(0.6)
            self.assertTrue(loop.is_alive())                    # the failure did not end the loop
            os.write(write, b'q\n')
            loop.join(5)
        self.assertFalse(loop.is_alive())
        self.assertEqual(seen, ['', 'q'])
        self.assertIn('could not act on what was typed', ' '.join(logs.output))

    def test_second_way_is_simply_off_where_python_does_not_allow_it(self):
        made = []
        thread = threading.Thread(target=lambda: made.append(runner.CtrlC()))
        thread.start()
        thread.join(5)
        self.assertFalse(made[0].works)
        self.assertIn('main thread', made[0].problem)
        self.assertFalse(made[0].pressed())
        made[0].close()


class PackagingTest(unittest.TestCase):

    def start(self, command, cwd, env=None, typing=False):
        """With `typing`, lines can be typed to the program through proc.stdin."""
        full = dict(os.environ, PYTHONPATH=ROOT)
        full.update(env or {})
        proc = subprocess.Popen(command, cwd=cwd, env=full, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.PIPE if typing else subprocess.DEVNULL, text=True)
        if typing:
            self.addCleanup(proc.stdin.close)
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

    def test_the_demo_has_moving_meters_and_no_meters_takes_them_away(self):
        def debug(lines):
            conn = http.client.HTTPConnection('127.0.0.1', self.url(lines), timeout=5)
            self.addCleanup(conn.close)
            conn.request('GET', '/api/debug')
            return json.loads(conn.getresponse().read())['meters']

        _, lines = self.start([sys.executable, '-m', 'tmremote', '--demo', '--bind', '127.0.0.1', '--http-port', '0'],
                              ROOT)
        wait_for(lambda: self.url(lines), what='address printed')
        wait_for(lambda: len(debug(lines)['levels']) == 17, what='levels')
        levels = debug(lines)['levels']
        self.assertTrue(0 < levels['in1'] < 1 and levels['in16'] == 0.0, levels)
        self.assertTrue(all(0 < side < 1 for side in levels['main']), levels)

        _, lines = self.start([sys.executable, '-m', 'tmremote', '--demo', '--no-meters', '--bind', '127.0.0.1',
                               '--http-port', '0'], ROOT)
        wait_for(lambda: self.url(lines), what='address printed')
        wait_for(lambda: debug(lines)['answered_this_session']['1-8'] > 5, what='polls answered')
        info = debug(lines)
        self.assertEqual((info['shown'], info['levels'], info['asked_this_session']['9-16']), (False, {}, 0))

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

    # a-Shell tells a program that the iPad is called "localhost", whatever its name is
    NAMELESS = ('import socket, sys\n'
                'from tmremote import __main__ as m\n'
                'socket.gethostname = lambda: "localhost"\n'
                'sys.exit(m.main(["--ipad", "--host", "127.0.0.1:%d", "--http-port", "0"] + sys.argv[1:]))\n')

    def test_an_ipad_goes_by_a_name_of_its_own_from_run_to_run(self):
        demo = DemoMixer()
        self.addCleanup(demo.close)
        folder = self.folder()

        def run(*more):
            before = sum(1 for kind, _ in list(demo.received) if kind == P.HELLO)
            proc, lines = self.start([sys.executable, '-c', self.NAMELESS % demo.port] + list(more), folder)
            wait_for(lambda: 'Split View' in ''.join(lines), what='started')
            wait_for(lambda: sum(1 for kind, _ in list(demo.received) if kind == P.HELLO) > before, what='hello')
            proc.send_signal(signal.SIGINT)
            wait_for(lambda: proc.poll() is not None, what='exit')
            out = ''.join(lines)
            return re.search(r'appears on the mixer as "(\w+)"', out).group(1), out

        first, out = run()
        self.assertRegex(first, r'^WebRemote[A-HJ-NP-Z2-9]{4}$')
        self.assertIn('Menu, Remote Control, Devices', out)         # a new name has to be allowed on the mixer
        with open(os.path.join(folder, 'tmremote-name.txt')) as f:
            self.assertEqual(f.read(), first + '\n')
        second, out = run()
        self.assertEqual(second, first)
        self.assertNotIn('Menu, Remote Control, Devices', out)
        third, out = run('--name', 'Kims-iPad')
        self.assertEqual(third, 'KimsiPad')
        self.assertIn('--name is not needed again', out)
        self.assertEqual(run()[0], 'KimsiPad')
        said = [P.parse_hello(payload)[0] for kind, payload in list(demo.received) if kind == P.HELLO]
        self.assertEqual(list(dict.fromkeys(said)), [first, 'KimsiPad'])    # what the mixer was told
        self.assertEqual(said.count(first), 2)

    def test_the_simulator_keeps_no_name(self):
        folder = self.folder()
        proc, lines = self.start([sys.executable, '-c', (self.NAMELESS % 1).replace('"--host", "127.0.0.1:1"', '"--demo"')],
                                 folder)
        wait_for(lambda: 'Split View' in ''.join(lines), what='started')
        self.assertIn('appears on the mixer as "WebRemoteLocalhost"', ''.join(lines))
        proc.send_signal(signal.SIGINT)
        wait_for(lambda: proc.poll() is not None, what='exit')
        self.assertEqual(os.listdir(folder), ['tmremote.log'])

    def test_more_meters_is_a_switch_and_the_demo_shows_what_it_does(self):
        def debug(lines):
            conn = http.client.HTTPConnection('127.0.0.1', self.url(lines), timeout=5)
            self.addCleanup(conn.close)
            conn.request('GET', '/api/debug')
            return json.loads(conn.getresponse().read())['meters']

        _, lines = self.start([sys.executable, '-m', 'tmremote', '--demo', '--more-meters', '--bind', '127.0.0.1',
                               '--http-port', '0'], ROOT)
        wait_for(lambda: self.url(lines), what='address printed')
        wait_for(lambda: len(debug(lines)['levels']) == 33, what='levels of every channel')
        self.assertIn('--more-meters: asking the mixer for the levels of its other channels as well', ''.join(lines))
        levels = debug(lines)['levels']
        self.assertTrue(all(0 < side < 1 for side in levels['st17'] + levels['fx1'] + levels['aux7']), levels)
        self.assertTrue(0 < levels['aux1'] < 1 and levels['aux5'] == 0.0 and levels['pb'] == [0.0, 0.0], levels)

    def test_ipad_mode_serves_this_device_only_and_explains_itself(self):
        # on a desktop there is no a-Shell browser to open, so it must fall back to instructions
        _, lines = self.start([sys.executable, '-m', 'tmremote', '--demo', '--ipad', '--http-port', '0'],
                              self.folder())
        wait_for(lambda: 'Split View' in ''.join(lines), what='fallback instructions')
        out = ''.join(lines)
        self.assertIsNotNone(self.url(lines))
        self.assertEqual(re.findall(r'http://([0-9.]+):', out.split('This controller')[0]), ['127.0.0.1'])
        self.assertIn('shows the mixer page again', out)
        self.assertIn('q, then Return', out)
        self.assertNotIn('Ctrl-C', out)                         # not known to work on an iPad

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

    def opened(self, folder):
        try:
            with open(os.path.join(folder, 'opened')) as f:
                return f.read().split()
        except OSError:
            return []

    def test_ipad_mode_return_shows_the_page_again_and_q_stops(self):
        folder = self.folder()
        proc, lines = self.start([sys.executable, '-c', self.OPEN_ON_WHICH_THREAD % '8.0'], folder,
                                 self.fake_browser(folder, loads_the_page=True), typing=True)
        wait_for(lambda: 'the page is open' in ''.join(lines), what='page seen by the server')
        url = 'http://127.0.0.1:%d/' % self.url(lines)
        self.assertEqual(self.opened(folder), [url])

        proc.stdin.write('\n')                                  # Return, in the terminal
        proc.stdin.flush()
        wait_for(lambda: self.opened(folder) == [url, url], what='the page asked for again')
        wait_for(lambda: ''.join(lines).count('the page is open') == 2, what='page fetched again')
        self.assertIsNone(proc.poll())

        proc.stdin.write('Q\n')
        proc.stdin.flush()
        wait_for(lambda: proc.poll() is not None, what='exit after q')
        self.assertEqual(proc.returncode, 0)
        out = ''.join(lines)
        self.assertEqual(out.count('OPENED-ON-MAIN'), 2)
        self.assertNotIn('OPENED-ON-OTHER', out)
        self.assertNotIn('Traceback', out)
        self.assertNotIn('Split View', out)
        self.assertTrue(out.rstrip().endswith('Stopped.'), out[-200:])
        with open(os.path.join(folder, 'tmremote.log')) as f:
            log_text = f.read()
        self.assertIn('bridge stopped', log_text)
        self.assertIn('ended by: stop', log_text)

    # Python's handler is called, as a-Shell does on Ctrl-C, and no KeyboardInterrupt comes of it
    NO_KEYBOARD_INTERRUPT = (
        'import signal, sys\n'
        'from tmremote import __main__ as m\n'
        'signal.signal(signal.SIGINT, lambda number, frame: None)\n'
        'sys.exit(m.main(["--demo", "--ipad", "--http-port", "0"]))\n')

    def test_ctrl_c_stops_cleanly_also_when_no_keyboard_interrupt_comes(self):
        folder = self.folder()
        proc, lines = self.start([sys.executable, '-c', self.NO_KEYBOARD_INTERRUPT], folder)
        wait_for(lambda: 'Split View' in ''.join(lines), what='started')
        proc.send_signal(signal.SIGINT)
        wait_for(lambda: proc.poll() is not None, what='exit after Ctrl-C')
        self.assertEqual(proc.returncode, 0)
        out = ''.join(lines)
        self.assertNotIn('Traceback', out)
        self.assertTrue(out.rstrip().endswith('Stopped.'), out[-200:])
        with open(os.path.join(folder, 'tmremote.log')) as f:
            log_text = f.read()
        self.assertIn('noticed the second way', log_text)
        self.assertIn('second way to notice Ctrl-C: ready', log_text)
        self.assertIn('bridge stopped', log_text)
        self.assertIn('ended by: ctrl-c', log_text)

    def test_log_sums_changes_up_instead_of_listing_every_request(self):
        folder = self.folder()
        proc, lines = self.start([sys.executable, '-m', 'tmremote', '--demo', '--ipad', '--http-port', '0'], folder)
        wait_for(lambda: 'Split View' in ''.join(lines), what='started')
        port = self.url(lines)

        def get(path):
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
            try:
                conn.request('GET', path)
                return conn.getresponse().read()
            finally:
                conn.close()

        def post(changes):
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
            try:
                conn.request('POST', '/api/set', json.dumps({'cid': 't', 'changes': changes}),
                             {'Content-Type': 'application/json'})
                response = conn.getresponse()
                response.read()
                return response.status
            finally:
                conn.close()

        wait_for(lambda: json.loads(get('/api/debug').decode()).get('status', {}).get('state') == 'online',
                 what='link online')
        fader = None
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            conn.request('GET', '/api/events')
            stream = conn.getresponse()
            while fader is None:
                line = stream.fp.readline().decode('utf-8')
                if line.startswith('data:') and '"channels"' in line:
                    layout = json.loads(line[5:])['layout']
                    fader = [c for c in layout['channels'] if c['key'] == 'in3'][0]['strip']['f']
        finally:
            conn.close()
        for step in range(40):
            self.assertEqual(post([[fader, 0.25 + step / 100.0]]), 200)
        self.assertEqual(post([['x', 1]]), 400)
        proc.send_signal(signal.SIGINT)
        wait_for(lambda: proc.poll() is not None, what='exit')
        with open(os.path.join(folder, 'tmremote.log')) as f:
            log_text = f.read()
        told = re.findall(r'from the page: (\d+) changes? to 1 control, ending at %d=([0-9.]+)' % fader, log_text)
        self.assertEqual(sum(int(count) for count, _ in told), 40, log_text[-1500:])
        self.assertEqual(told[-1][1], '0.64')
        self.assertEqual(log_text.count('POST /api/set'), 1)    # only the one that was turned down
        self.assertIn('"POST /api/set HTTP/1.1" 400', log_text)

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
