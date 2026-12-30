"""A simulated TouchMix-16 for trying the UI without a mixer, and for tests.

It speaks the same TCP protocol as the real thing as far as that is known:
greets first, sends a zlib-compressed config in 1012-byte chunks, then the
client's access settings, answers polls and applies parameter changes. The
parameter names and layout mirror a real TouchMix-16 config (firmware 3.0);
the index numbers are made up, which is fine because the bridge looks every
control up by name.

It is only as good as the notes it was written from. It proves the bridge
and the UI work together; it cannot prove they match a real mixer.
"""
import math
import re
import socket
import struct
import threading
import time
import zlib
from xml.sax.saxutils import quoteattr

from . import curves, model, protocol as P

GEQ_BANDS = ['31.2 ', '39.3 ', '49.6 ', '62.5 ', '78.7 ', '99.2 ', '125  ', '157  ', '198  ', '250  ',
             '314  ', '396  ', '500  ', '629  ', '793  ', '1000 ', '1259 ', '1587 ', '2000 ', '2519 ',
             '3174 ', '4000 ', '5039 ', '6349 ', '8000 ', '10k1', '12k7', '16k']

INPUT_NAMES = ['Kick', 'Snare', 'Hat', 'Tom 1', 'Tom 2', 'OH L', 'OH R', 'Bass', 'Gtr 1', 'Gtr 2',
               'Keys', 'Acoustic', 'Vox Lead', 'Vox 2', 'Vox 3', '']
INPUT_FADERS = [-3, -5, -12, -8, -8, -15, -15, -4, -9, -10, -11, -14, 0, -6, -7, -55]
AUX_NAMES = ['Wedge 1', 'Wedge 2', 'Wedge 3', 'Drum Mon', '', '', 'IEM Lead', 'IEM Keys']
FX_NAMES = ['Lush Reverb', 'Dense Reverb', 'Delay', 'Chorus']


def _filter(name, freq, on=0):
    """A filter block. As on the real mixer, FxEnbl is on in every one of
    them; BndEnbl is the filter's switch."""
    return (name, [('FxEnbl', 1, 1), ('BndEnbl', 14, on), ('Freq', 7, freq), ('Gain', 3, 0),
                   ('Q', 8, 0.7), ('Type', 13, 0)])


def _eq(freqs):
    params = [('FxEnbl', 1, 1)]
    for f in freqs:
        params += [('BndEnbl', 14, 1), ('Freq', 7, f), ('Gain', 3, 0), ('Q', 8, 1), ('Type', 13, 0)]
    return ('EQ', params)


ANTI_FB_FREQS = [20, 53.65, 143.94, 386.14, 1035.9, 2779, 7455.2, 20000]


def _anti_feedback():
    """The anti-feedback filters of an output, as a real TouchMix-16 has them
    when nobody has used them: in, with eight filters that cut nothing."""
    params = [('Next', 221, 0), ('Reset', 161, 0), ('Simple', 220, 0), ('Rta Channel Select', 33, 1),
              ('State', 177, 0), ('Pink Level', 41, -30), ('Depth', 20, 80), ('Width', 233, 17.3),
              ('FxEnbl', 1, 1)]
    for f in ANTI_FB_FREQS:
        params += [('BndEnbl', 14, 1), ('Freq', 7, f), ('Gain', 3, 0), ('Q', 8, 12), ('Type', 13, 4)]
    return ('Anti FB', params)


def _comp(with_makeup):
    params = [('Mode', 16, 0), ('Compression', 160, 0), ('Thresh', 26, -10), ('Ratio', 27, 6)]
    if with_makeup:
        params.append(('Makeup Gain', 3, 0))
    return ('Comp', params + [('Enable', 1, 0), ('Attack', 24, 10), ('Release', 25, 200),
                              ('Auto', 39, 0), ('Knee', 136, 0)])


def _sends(n, fx=True):
    """The send block. Mirrors the real config, including its mislabelled
    mutes after the two stereo aux sends."""
    out = []
    for i in range(1, 7):
        level = -10 if (n + i) % 3 == 0 else -55
        out += [('AuxSend%d' % i, 110, level), ('AuxMute%d' % i, 219, 0)]
    out += [('AuxSend7/8', 110, -6 if n % 4 == 1 else -55), ('AuxMute6', 219, 0),
            ('AuxSend9/10', 110, -55), ('AuxMute7', 219, 0)]
    out += [('AuxBalance%d' % i, 112, 0) for i in range(1, 6)]
    if fx:
        out += [('FXSend%d' % i, 111, -12 if (i == 1 and n in (2, 13, 14, 15)) else -55) for i in range(1, 5)]
    return out


def _groups():
    return ([('DCA Asn%d' % i, 113, 0) for i in range(1, 9)]
            + [('Mute Asn%d' % i, 114, 0) for i in range(1, 10)])


def build_blocks(name='Demo TouchMix'):
    """[(block name, [(effect name, [(param name, type, value[, text])])])].
    Each block also carries a late list, written after all main blocks so
    that sends get a separate index range as on the real mixer."""
    blocks = []

    def add(top, effects, late=()):
        blocks.append((top, effects, list(late)))

    add('Main', [
        ('Control', [('Fader', 41, 0), ('Gain', 3, 0), ('Mute', 2, 0), ('Solo', 31, 0), ('Is stereo', 107, 1),
                     ('Delay Time', 21, 0), ('Delay Enable', 176, 0), ('Name', 165, 0, 'Main L/R')]),
        _comp(False), _eq([80, 250, 800, 2500, 6000, 12000]),
        ('GEQ', [('FxEnbl', 1, 0), ('Deck', 18, 0)] + [(b, 3, 0) for b in GEQ_BANDS]),
        _anti_feedback(),
        _filter('Hi-Cut', 20000), _filter('Lo-Cut', 20),
    ], _groups())

    add('Global', [
        ('Misc Input', [('Wireless Strength', 194, 0.9), ('Mixer Selected Channel', 241, 0)]),
        ('Control', [('Serial Number', 157, 0, 'DEMO0000'), ('Version', 157, 0, '3.0.9551'),
                     ('Mixer Name', 157, 0, name), ('Network Password', 157, 0, 'demo-wifi-secret'),
                     ('Mixer Password', 157, 0, 'demo-secret')]),
    ])

    for n in range(1, 17):
        add('In %d' % n, [
            ('Control', [('Fader', 41, INPUT_FADERS[n - 1]), ('Mute', 2, 1 if n == 16 else 0), ('Phase', 9, 0),
                         ('Pan', 4, {6: -60, 7: 60, 9: -30, 10: 30}.get(n, 0)), ('Solo', 31, 0),
                         ('Link', 97, 0), ('Source', 12, 0), ('Tracking', 98, 0), ('Arm', 99, 0),
                         ('Phantom', 100, 1 if n in (3, 6, 7, 12) else 0),
                         ('Name', 165, 0, INPUT_NAMES[n - 1]),
                         ('Trim', 104, 0), ('Delay Time', 21, 0), ('Delay Enable', 176, 0)]),
            _filter('Hi-Cut', 20000), _filter('Lo-Cut', 100 if n > 8 else 40, on=1 if 8 < n < 16 else 0),
            ('Gate', [('Enable', 1, 1 if n in (1, 2, 4, 5) else 0), ('Thresh', 26, -40), ('Attack', 24, 1),
                      ('Release', 25, 200), ('Hold', 94, 50), ('Attenuation', 95, 40), ('Ratio', 27, 10)]),
            _comp(True), _eq([80, 400, 2000, 6000]),
            ('De-Esser', [('Enable', 1, 0), ('Amount', 3, 3), ('Frequency Tune', 7, 6000)]),
        ], _sends(n) + _groups())

    for a, b in ((17, 18), (19, 20)):
        add('Stereo In %d/%d' % (a, b), [
            ('Control', [('Fader', 41, -55), ('Mute', 2, 0), ('Width', 4, 100), ('Solo', 31, 0),
                         ('Trim', 104, 0), ('Source', 12, 0), ('Tracking', 98, 0), ('Arm', 99, 0),
                         ('Is stereo', 107, 1), ('Name', 165, 0, 'Laptop' if a == 17 else ''),
                         ('Delay Time', 21, 0), ('Delay Enable', 176, 0)]),
            _filter('Lo-Cut', 20), _filter('Hi-Cut', 20000),
            ('Gate', [('Enable', 1, 0), ('Thresh', 26, -40), ('Attack', 24, 1), ('Release', 25, 200),
                      ('Hold', 94, 50), ('Attenuation', 95, 40), ('Ratio', 27, 10)]),
            _comp(True), _eq([80, 400, 2000, 6000]),
        ], _sends(a) + _groups())

    for i, label in enumerate(['Aux 1', 'Aux 2', 'Aux 3', 'Aux 4', 'Aux 5', 'Aux 6', 'Aux 7/8', 'Aux 9/10']):
        effects = [
            ('Control', [('Fader', 41, 0 if i < 4 or i == 6 else -55), ('Gain', 3, 0), ('Mute', 2, 0),
                         ('Solo', 31, 0), ('Is stereo', 107, 1 if i >= 6 else 0), ('Delay Time', 21, 0),
                         ('Delay Enable', 176, 0), ('Pre/Post', 106, 0), ('Name', 165, 0, AUX_NAMES[i])]),
            _comp(False), _eq([80, 250, 800, 2500, 6000, 12000]),
        ]
        if i < 6:           # the stereo auxes have neither
            effects.append(('GEQ', [('FxEnbl', 1, 0), ('Deck', 18, 0)] + [(b, 3, 0) for b in GEQ_BANDS]))
            effects.append(_anti_feedback())
        effects += [_filter('Hi-Cut', 20000), _filter('Lo-Cut', 20)]
        add(label, effects, _groups())

    for n in range(1, 5):
        add('FX %d' % n, [
            ('Control', [('Fader', 41, -8 if n == 1 else -55), ('Mute', 2, 0), ('Width', 4, 100), ('Solo', 31, 0),
                         ('Is stereo', 107, 1), ('Name', 165, 0, FX_NAMES[n - 1]), ('Pre/Post', 106, 0)]),
            _filter('HPF', 20), _eq([200, 4000]),
        ], _sends(100 + n, fx=False) + _groups())

    add('2-Trk PB', [
        ('Control', [('Fader', 41, -55), ('Mute', 2, 0), ('Digital Trim', 104, 0), ('Solo', 31, 0),
                     ('Is stereo', 107, 1), ('Name', 165, 0, '')]),
        _filter('HPF', 20), _eq([200, 4000]),
    ], _sends(200) + _groups())

    add('2-Trk Rec', [('Control', [('Fader', 41, 0), ('Solo', 31, 0), ('2-Track Record Source', 33, 0),
                                   ('2-Track Arm', 99, 0), ('2-Track pre/post', 106, 1), ('Is stereo', 107, 1)])])

    for n in range(1, 9):
        add('DCA %d' % n, [('Control', [('Fader', 41, 0), ('Mute', 2, 0),
                                        ('Name', 165, 0, {1: 'Drums', 2: 'Vocals'}.get(n, ''))])])
    for n in range(1, 9):
        add('Mute %d' % n, [('Control', [('Mute', 2, 0), ('Name', 165, 0, 'Band' if n == 1 else '')])])
    add('FX Mute', [('Control', [('Mute', 2, 0), ('Name', 165, 0, '')])])
    # The analyser block names the device that used it last: a device name
    # outside the global, security and access blocks.
    add('Rta Local', [('Control', [('Enable', 1, 0), ('Used by device', 205, 0, 'Demo-Tablet')])])
    return blocks


def block_numbers(top):
    """The Type and Instance a real TouchMix-16 (firmware 3.0) gives a block
    of this name in its settings file. The mixer's meters go by these."""
    for pattern, kind, instance in (
            (r'In (\d+)$', 1, lambda n: n - 1), (r'Aux (\d+)$', 2, lambda n: n - 1), (r'Main$', 3, None),
            (r'Rta Local$', 5, None), (r'DCA (\d+)$', 7, lambda n: n - 1), (r'FX (\d+)$', 8, lambda n: n - 1),
            (r'Mute (\d+)$', 12, lambda n: n - 1), (r'FX Mute$', 12, lambda n: 8), (r'Global$', 13, None),
            (r'Stereo In (\d+)/\d+$', 14, lambda n: (n - 17) // 2), (r'2-Trk PB$', 15, None),
            (r'Aux (\d+)/\d+$', 16, lambda n: (n - 7) // 2), (r'2-Trk Rec$', 18, None)):
        m = re.match(pattern, top)
        if m:
            return kind, instance(int(m.group(1)) if m.groups() else 0) if instance else 0
    raise ValueError('no numbers known for a block named %r' % top)


SETTINGS = '''<?xml version="1.0" encoding="UTF-8"?>
<DQData Version="1">
  <Data>
    <EffectList>
      <Effect Type="49" Instance="0" Version="0" Name="Access">
        <Parameter Type="191" Instance="0" name="All" value="{all}" Index="3552"/>
        <Parameter Type="191" Instance="1" name="Security Settings" value="0" Index="3553"/>
        <Parameter Type="191" Instance="2" name="Main Mix" value="{main}" Index="3554"/>
        <Parameter Type="191" Instance="3" name="Aux 1" value="{aux1}" Index="3555"/>
        <Parameter Type="191" Instance="11" name="Locked" value="0" Index="3563"/>
        <Parameter Type="193" Instance="0" name="Device Type" value="0" Index="3572" text="AndroidTablet"/>
      </Effect>
    </EffectList>
  </Data>
</DQData>
'''


class DemoMixer:
    """access: 'all', 'none' or 'aux1' (a monitor-mix-only device).
    lively: a band is playing, so the meters move, and now and then the
    snare is hit hard enough to clip.
    meters: which inputs it reports levels for; a real TouchMix-16 does for
    all sixteen.
    others: it also answers for the other channels, asked for by the numbers
    of their blocks. Whether a real mixer does is what --more-meters is
    there to find out."""

    def __init__(self, name='Demo TouchMix', access='all', host='127.0.0.1', port=0, lively=False,
                 meters=range(1, 17), others=True):
        self.name = name
        self.access = access
        self.lively = lively
        self.metered = frozenset(meters)
        self.others = others
        # What the meters read, where a test says so: input number -> level, 'main' -> (left, right),
        # the key of another channel ('st17', 'pb', 'fx1', 'aux1', ...) -> level, or (left, right)
        self.levels = {}
        self.polls = []                  # the inputs each poll asked for; None for an entry that asks for something else
        self.asked = []                  # the entries of each poll, as they came
        self.numbers = {}                # (Type, Instance) of a block -> the key of its channel
        self._started = time.monotonic()
        self._outputs = {}               # where the fader and mute of an output are, once looked up
        self.lock = threading.Lock()
        self.params = {}                 # index -> dict(top, section, name, type, value, text, curve)
        self.order = []                  # [(top, [(section, [index])])] in file order
        self.received = []               # (kind, payload) of everything clients sent
        self.clients = []                # connections that have said hello
        self._book = threading.Lock()    # guards the two sets below
        self._conns = set()              # every open connection
        self._threads = set()
        self._closed = False
        self._build()

        self.host, self.port = host, port
        self._listen()

    def _listen(self):
        srv = socket.socket()
        try:
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind((self.host, self.port))
            srv.listen()
        except OSError:
            srv.close()
            raise
        self.srv = srv
        self.host, self.port = srv.getsockname()
        self._spawn(self._accept, (srv,), 'demo-mixer')

    def _spawn(self, target, args, name):
        def work():
            try:
                target(*args)
            finally:
                with self._book:
                    self._threads.discard(threading.current_thread())
        thread = threading.Thread(target=work, name=name, daemon=True)
        with self._book:
            self._threads.add(thread)
        thread.start()

    def check(self):
        """True if the simulator still takes connections. If its listening
        socket has died (iOS takes them from a frozen app), open a new one on
        the same port."""
        if self._closed:
            return False
        try:
            socket.create_connection((self.host, self.port), timeout=1.0).close()
            return True
        except OSError:
            pass
        self._shut(self.srv)
        try:
            self._listen()
        except OSError:
            pass                       # the port is not free yet: the next check tries again
        return False

    @staticmethod
    def _shut(sock):
        try:
            sock.shutdown(socket.SHUT_RDWR)     # wakes a thread blocked on it; close alone does not
        except OSError:
            pass
        sock.close()

    # ------------------------------------------------------------ config

    def _build(self):
        blocks = build_blocks(self.name)
        index = 0
        tops = {}

        def place(top, section, entries):
            nonlocal index
            info = model.classify(top) or {}
            ids = []
            for entry in entries:
                pname, ptype, value = entry[:3]
                curve = curves.curve_for(info.get('kind'), info.get('stereo', False), section, pname.strip()) \
                    if info else None
                self.params[index] = dict(top=top, section=section, name=pname, type=ptype, value=value,
                                          text=entry[3] if len(entry) > 3 else None, curve=curve)
                ids.append(index)
                index += 1
            return ids

        for top, effects, _late in blocks:
            sections = [(section, place(top, section, entries)) for section, entries in effects]
            tops[top] = sections
            self.order.append((top, sections))
            info = model.classify(top)
            if info:
                self.numbers[block_numbers(top)] = info['key']
        for top, _effects, late in blocks:
            if late:
                # the send block belongs to the Control effect but sits in a later index range
                for section, ids in tops[top]:
                    if section == 'Control':
                        ids.extend(place(top, 'Control', late))

    def find(self, top, section, name, nth=0):
        """Index of a parameter, by name."""
        hits = [i for i, p in sorted(self.params.items())
                if (p['top'], p['section'], p['name'].strip()) == (top, section, name)]
        return hits[nth]

    def value(self, top, section, name, nth=0):
        return self.params[self.find(top, section, name, nth)]['value']

    def config_xml(self):
        out = ['<?xml version="1.0" encoding="UTF-8"?>', '<Config Version="3.0.9551" Name="UI">']
        with self.lock:
            for top, sections in self.order:
                out.append('  <Channel Type="%d" Instance="%d" Version="0" Name=%s>'
                           % (block_numbers(top) + (quoteattr(top),)))
                for section, ids in sections:
                    out.append('    <Effect Type="26" Instance="0" Version="0" Name=%s>' % quoteattr(section))
                    for i in ids:
                        p = self.params[i]
                        text = ' text=%s' % quoteattr(p['text']) if p['text'] is not None else ''
                        out.append('      <Parameter Type="%d" Instance="0" name=%s value="%s" Index="%d"%s/>'
                                   % (p['type'], quoteattr(p['name']), ('%.6f' % p['value']).rstrip('0').rstrip('.'),
                                      i, text))
                    out.append('    </Effect>')
                out.append('  </Channel>')
        out.append('</Config>')
        return '\n'.join(out).encode('utf-8')

    def settings_xml(self):
        return SETTINGS.format(all=int(self.access == 'all'), main=int(self.access == 'main'),
                               aux1=int(self.access == 'aux1')).encode('utf-8')

    # ------------------------------------------------------------ behaviour

    def apply(self, index, value):
        """A client wrote a normalized value. Stored in real units, like the mixer."""
        with self.lock:
            p = self.params.get(index)
            if p is None or p['curve'] is None:
                return
            p['value'] = struct.unpack('<f', struct.pack('<f', p['curve'].from_norm(value)))[0]

    def push(self, index, value, tag=0x45EF):
        """Move a control as if someone touched the mixer itself. That also
        works for what no client can change, such as phantom power."""
        self.apply(index, value)
        with self.lock:
            p = self.params.get(index)
            if p is not None and p['curve'] is None:
                p['value'] = value
        msg = P.frame(P.PARAM_SET, struct.pack('<IHHHf', 1, 8, index, tag, value))
        for c in list(self.clients):
            try:
                c.sendall(msg)
            except OSError:
                pass

    def name_clipped(self, entries):
        """Send every client a clip notice with these entries, as a real
        mixer does of its own accord: (0xff, k, 1, 0) names input k+1, and
        (0xff, Instance, Type, 0) the block with those numbers."""
        msg = P.clip_notice(entries)
        for c in list(self.clients):
            try:
                c.sendall(msg)
            except OSError:
                pass

    def close(self):
        """Stop listening, drop every client, and wait for the threads."""
        self._closed = True
        self._shut(self.srv)
        with self._book:
            conns, threads = list(self._conns), list(self._threads)
        for c in conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        deadline = time.monotonic() + 2.0
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(max(0.0, deadline - time.monotonic()))

    def _accept(self, srv):
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with self._book:
                self._conns.add(conn)
            self._spawn(self._serve, (conn,), 'demo-client')

    @staticmethod
    def _file(name, data, folder):
        packed = zlib.compress(data)
        fname = name.encode('ascii')
        out = P.frame(P.FILE, struct.pack('<IH', P.FILE_START, len(fname)) + fname)
        for offset in range(0, len(packed), 1012):
            chunk = packed[offset:offset + 1012]
            out += P.frame(P.FILE, struct.pack('<IH', offset, len(chunk)) + chunk)
        path = ('/usr/share/ds2i/%s/' % folder).encode('ascii') + fname
        return out + P.frame(P.FILE, struct.pack('<IH', P.FILE_END, len(path)) + path + b'\0' * 6)

    CLIPS = 2                # the input that clips now and then while the band plays: the snare
    CLIP_EVERY = 40.0        # seconds from one such clip to the next,
    CLIP_FIRST = 12.0        # the first this long after the start,
    CLIP_LASTS = 0.6         # and each for this long

    @staticmethod
    def _meter(db):
        """Where a signal `db` decibels from the meter's 0 mark stands on the
        meter: the scale measured on a real mixer, 2 % of the meter to a decibel."""
        return P.meter_place(db)

    STEREO = ('main', 'st17', 'st19', 'pb', 'rec', 'fx1', 'fx2', 'fx3', 'fx4', 'aux7', 'aux9')
    OUTPUTS = {'main': 'Main', 'rec': '2-Trk Rec', 'aux7': 'Aux 7/8', 'aux9': 'Aux 9/10'}

    def _output(self, key, t, quieter=5.0):
        """The level of an output while the band plays: after its fader and mute."""
        top = self.OUTPUTS.get(key) or 'Aux %s' % key[3:]
        if top not in self._outputs:
            mute = [i for i, p in self.params.items() if (p['top'], p['section'], p['name']) == (top, 'Control', 'Mute')]
            self._outputs[top] = self.find(top, 'Control', 'Fader'), (mute[0] if mute else None)
        with self.lock:
            fader, mute = (self.params[i]['value'] if i is not None else 0 for i in self._outputs[top])
        sides = (0, 1) if key in self.STEREO else (0,)
        if mute >= 0.5 or fader <= -55:
            return tuple(0.0 for _ in sides)
        shift = sum(ord(c) for c in key) % 7 if key != 'main' else 0
        return tuple(self._meter(fader - quieter + 4 * math.sin(t * 2.3 + side + shift)
                                 + 2 * math.sin(t * 7.1 + 2 * side + shift)) for side in sides)

    def level(self, source):
        """What a meter reads, as a place on the meter from 0 to 1: an input's
        (by number) before its fader and mute, Main's ('main') after them, or
        that of another channel, by its key. A stereo channel has two."""
        if source in self.levels:
            return self.levels[source]
        stereo = source in self.STEREO
        if not self.lively:
            return (0.0, 0.0) if stereo else 0.0
        t = time.monotonic() - self._started
        if source == 'main':
            return self._output('main', t)
        if isinstance(source, str):
            if source == 'st17':                 # a laptop playing along, before the channel's fader
                return tuple(self._meter(-14 + 6 * math.sin(t * 3.1 + side) * math.sin(t * 0.9 + 2 * side))
                             for side in (0, 1))
            if source == 'fx1':                  # the reverb the voices are sent to
                return tuple(self._meter(-24 + 8 * math.sin(t * 1.3 + side) + 3 * math.sin(t * 4.7 + side))
                             for side in (0, 1))
            if source == 'rec' or source.startswith('aux'):
                out = self._output(source, t, quieter=8.0 if source == 'rec' else 11.0)
                return out if stereo else out[0]
            return (0.0, 0.0) if stereo else 0.0     # nothing plays there
        if not 1 <= source <= len(INPUT_NAMES) or not INPUT_NAMES[source - 1]:
            return 0.0                   # nothing is plugged in there
        if source == self.CLIPS and (t - self.CLIP_FIRST) % self.CLIP_EVERY < self.CLIP_LASTS and t >= self.CLIP_FIRST:
            return 1.0
        beat = math.sin(t * (1.7 + 0.31 * (source % 5)) + source) * math.sin(t * 5.3 + 2.2 * source)
        return self._meter(-9 - 1.5 * (source % 4) + 13 * beat)

    def _other(self, entry):
        """The level an entry asks for that is not an input's: (which meter,
        Instance, Type, 0) of a block. Nothing for what this mixer does not
        have, which is how a real one answered for inputs it does not have."""
        which, instance, kind, last = entry
        key = self.numbers.get((kind, instance))
        if key is None or last != 0 or re.match(r'in\d+$', key):
            return 0.0
        level = self.level(key)
        sides = {P.METER_LEFT: 0, P.METER_RIGHT: 1} if isinstance(level, tuple) else {P.METER_LEFT: 0}
        if which not in sides:
            return 0.0
        return level[sides[which]] if isinstance(level, tuple) else level

    def _poll_reply(self, payload):
        """Main L/R and a level for each entry of the request, as a real mixer answers."""
        seq, entries = P.parse_poll_entries(payload)
        inputs = P.parse_poll_request(payload)[1]
        self.polls.append(inputs)
        self.asked.append(entries)
        if any(n is not None and n not in self.metered for n in inputs):
            return None                  # asked for something this mixer does not answer
        if not self.others and any(n is None for n in inputs):
            return None
        main = list(self.level('main'))
        levels = main + [self.level(n) if n is not None else self._other(entry) for n, entry in zip(inputs, entries)]
        reply = P.frame(P.POLL_RESP, struct.pack('<IH%df' % len(levels), seq, 4 * len(levels), *levels))
        clipping = set((P.METER_CLIPPED, entry[1], entry[2], 0)
                       for entry, level in zip(entries, levels[P.METER_FIXED:]) if P.meter_clips(level))
        # A real mixer names what clips in a message of its own, about as often as this, and Main
        # once for each side: its settings file has Main as Type 3.
        names = list(clipping) + [(P.METER_CLIPPED, 0, 3, 0) for side in main if P.meter_clips(side)]
        if names:
            reply += P.clip_notice(sorted(names, key=lambda e: (e[2], e[1])))
        return reply

    def _serve(self, conn):
        splitter = P.Splitter()
        greeted = False
        try:
            name = self.name.encode('utf-8')
            conn.sendall(P.frame(P.HELLO, struct.pack('<IHHHH', 1, 3, len(name), 0, len(name) + 8)
                                 + name + b'MicroX16'))
            while True:
                data = conn.recv(65536)
                if not data:
                    return
                for kind, payload in splitter.feed(data):
                    self.received.append((kind, payload))
                    if kind == P.HELLO and not greeted:
                        greeted = True
                        client = P.parse_hello(payload)[0]
                        self.clients.append(conn)
                        conn.sendall(P.frame(P.SESSION, b'\xb4\x9c\x01\x00\x00\x00')
                                     + P.frame(P.STATUS, struct.pack('<Hf', 0xCE, 0.99))
                                     + self._file('NH4-config.xml.dscomp', self.config_xml(), 'tmp')
                                     + self._file('%s.settings.dqx.dscomp' % client.upper(),
                                                  self.settings_xml(), 'user/settings'))
                    elif kind == P.POLL_REQ:
                        reply = self._poll_reply(payload)
                        if reply is not None:
                            conn.sendall(reply)
                    elif kind == P.PARAM_SET and self.access != 'none':
                        # like the real mixer, a client without access is ignored without an error
                        for pid, _tag, value in P.parse_param_set(payload):
                            self.apply(pid, value)
        except (OSError, P.ProtocolError):
            pass
        finally:
            if conn in self.clients:
                self.clients.remove(conn)
            with self._book:
                self._conns.discard(conn)
            conn.close()
