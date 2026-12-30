"""Turns the mixer's own config file into what the web UI needs.

On every connection the mixer sends NH<n>-config.xml: every parameter with
its name, its index (the ID used on the wire) and its current value in real
units. Nothing here hard-codes an index; controls are found by name, so the
layout follows whatever mixer and firmware is on the other end.

The config also holds the mixer's Wi-Fi and security passwords in plain text.
Only the controls listed in the layout ever leave this module.
"""
import re
import xml.etree.ElementTree as ET
from collections import OrderedDict

from . import curves

GROUP_ORDER = ['in', 'st', 'fx', 'aux', 'dca']
GROUP_TITLES = {'in': 'Inputs', 'st': 'Stereo', 'fx': 'FX', 'aux': 'Aux', 'dca': 'DCA'}


class Param:
    __slots__ = ('index', 'top', 'section', 'name', 'type', 'value', 'text', 'block')

    def __init__(self, index, top, section, name, type_, value, text, block=None):
        self.index, self.top, self.section, self.name = index, top, section, name
        self.type, self.value, self.text = type_, value, text
        self.block = block         # (Type, Instance) of the top-level block it is in, or None


def _block_of(el):
    """The mixer's own numbers for a top-level block: (Type, Instance), each
    0 to 255, or None when the file does not give them."""
    try:
        block = int(el.get('Type')), int(el.get('Instance'))
    except (TypeError, ValueError):
        return None
    return block if all(0 <= n <= 255 for n in block) else None


def parse_config(xml_bytes):
    """Return (firmware_version, [Param sorted by index])."""
    root = ET.fromstring(xml_bytes)
    params = []

    def walk(el, path, block):
        for child in el:
            if child.tag == 'Parameter':
                try:
                    index = int(child.get('Index'))
                except (TypeError, ValueError):
                    continue
                params.append(Param(index, path[0] if path else '', ' > '.join(path[1:]),
                                    (child.get('name') or '').strip(), child.get('Type'),
                                    child.get('value'), child.get('text'), block))
            else:
                walk(child, path + [child.get('Name') or child.tag], block if path else _block_of(child))

    walk(root, [], None)
    params.sort(key=lambda p: p.index)
    return root.get('Version') or '', params


PRIVATE_BLOCKS = ('Global', 'Security', 'Auth')


def _named_like_a_password(name):
    name = name.lower()
    return 'password' in name or 'passwd' in name or name.endswith(' pw')


def value_stays_private(top, name):
    """True for a parameter whose value the log must not record when the
    mixer reports it: everything in the security and device-access blocks,
    and anything named like a password."""
    return top in ('Security', 'Auth') or _named_like_a_password(name)


def redact_config(xml_bytes):
    """The config for --dump-config, with the secrets taken out: every text
    field of the global, security and device-access blocks (passwords, network
    names, serial number, device names), anything named like a password, and
    the text of anything named after a device, wherever it is (a real config
    names the device that last used the analyser, outside those blocks).
    Channel, preset and user-button names stay: they are what the file is for."""
    root = ET.fromstring(xml_bytes)
    for block in root:
        private = (block.get('Name') or block.tag) in PRIVATE_BLOCKS
        for el in block.iter('Parameter'):
            name = (el.get('name') or '').lower()
            secret = _named_like_a_password(name)
            if secret or ((private or 'device' in name) and el.get('text') is not None):
                el.set('text', 'REDACTED')
            if secret:
                el.set('value', '0')
    return ET.tostring(root, encoding='utf-8')


def parse_access(xml_bytes):
    """Access flags from this client's settings file: {'All': bool, 'Main Mix': bool, ...}."""
    root = ET.fromstring(xml_bytes)
    flags = OrderedDict()
    for effect in root.iter('Effect'):
        if effect.get('Name') != 'Access':
            continue
        for p in effect.iter('Parameter'):
            name = (p.get('name') or '').strip()
            if not name or name in ('Device Type', 'Locked', 'Security Settings'):
                continue
            try:
                on = float(p.get('value') or 0) != 0
            except ValueError:
                on = False
            flags[name] = flags.get(name, False) or on
    return flags


def classify(top):
    """Describe a top-level block of the config, or None if the UI ignores it."""
    m = re.match(r'^In (\d+)$', top)
    if m:
        return dict(key='in' + m.group(1), kind='input', group='in', label=m.group(1), order=int(m.group(1)))
    m = re.match(r'^Stereo In (\d+)/(\d+)$', top)
    if m:
        return dict(key='st' + m.group(1), kind='input', stereo=True, group='st',
                    label='%s/%s' % m.groups(), order=int(m.group(1)))
    if top == '2-Trk PB':
        return dict(key='pb', kind='pb', group='st', label='Playback', order=1000)
    if top == '2-Trk Rec':
        return dict(key='rec', kind='rec', group='st', label='2-Trk Rec', order=1001)
    if top == 'Main':
        return dict(key='main', kind='bus', group='main', label='Main', order=0)
    m = re.match(r'^Aux (\d+)(?:/(\d+))?$', top)
    if m:
        return dict(key='aux' + m.group(1), kind='bus', group='aux', label=top, order=int(m.group(1)),
                    send='AuxSend' + top[4:], stereo=bool(m.group(2)))
    m = re.match(r'^FX (\d+)$', top)
    if m:
        return dict(key='fx' + m.group(1), kind='fx', group='fx', label=top, order=int(m.group(1)),
                    send='FXSend' + m.group(1))
    m = re.match(r'^DCA (\d+)$', top)
    if m:
        return dict(key='dca' + m.group(1), kind='dca', group='dca', label=top, order=int(m.group(1)))
    m = re.match(r'^Mute (\d+)$', top)
    if m:
        return dict(key='mg' + m.group(1), kind='mutegroup', group='dca', label='Mute Grp ' + m.group(1),
                    order=100 + int(m.group(1)))
    if top == 'FX Mute':
        return dict(key='mgfx', kind='mutegroup', group='dca', label='FX Mute', order=200)
    return None


class Layout:
    """layout: JSON-able description of channels, mixes and controls.
    values: {param_id: normalized value}. curves: {param_id: Curve} of what
    the page may change. shown: {param_id: Curve} of what it only displays."""

    def __init__(self):
        self.layout = {}
        self.values = {}
        self.curves = {}
        self.shown = {}            # switches the page shows the state of and never writes
        self.names = {}            # every parameter: {param_id: (block, effect, name)}, for the log
        self.skipped = []          # controls whose stored value could not be read
        self.blocks = {}           # the mixer's own numbers: {(Type, Instance): name of that top-level block}
        self.ids = {}              # {channel key: (Type, Instance)} of the channels the page shows
        self.stereo = {}           # {channel key: True} where the mixer's settings say "Is stereo"


# The lights on a channel strip, after the mixer's own: (label, colour class,
# section, parameter name). A light follows a switch. Where that switch is one
# of the page's controls the light uses it; the playback source and the
# anti-feedback switch are not, so they are watched only.
LIGHTS = {
    'input': [('48', 'ph', 'Control', 'Phantom'), ('G', 'dyn', 'Gate', 'Enable'),
              ('C', 'dyn', 'Comp', 'Enable'), ('PB', 'pb', 'Control', 'Source')],
    # AF: QSC's manual has it as "the Anti-feedback Filter is engaged", and the
    # screen of those filters has one "Filters In/Out" button. That is taken to
    # be FxEnbl of the block, as with the EQ. The one settings file there is
    # could not show it (on in every output); a real TouchMix-16 did: the
    # light follows the mixer on Main and on the auxes (0.1.7).
    'bus': [('L', 'dyn', 'Comp', 'Enable'), ('AF', 'dyn', 'Anti FB', 'FxEnbl')],
}


def build(version, params):
    out = Layout()
    curve_specs, curve_index, control_curves = [], {}, {}

    blocks = OrderedDict()         # top -> {section: [Param]}
    by_index = {}
    for p in params:
        blocks.setdefault(p.top, OrderedDict()).setdefault(p.section, []).append(p)
        by_index[p.index] = p
        out.names[p.index] = (p.top, p.section, p.name)      # names only: no values, no text
        if p.block is not None:
            out.blocks.setdefault(p.block, p.top)

    def text_of(top, section, name):
        for p in blocks.get(top, {}).get(section, []):
            if p.name == name:
                return (p.text or '').strip()
        return ''

    def register(p, info):
        """Make a parameter controllable. Returns its ID, or None when its
        scaling is unknown or its stored value cannot be read."""
        if p is None:
            return None
        if p.index in out.curves:
            return p.index
        curve = curves.curve_for(info['kind'], info.get('stereo', False), p.section, p.name)
        if curve is None:
            return None
        try:
            value = curve.to_norm(p.value)
        except (TypeError, ValueError):
            out.skipped.append('%s > %s > %s = %r' % (p.top, p.section, p.name, p.value))
            return None
        key = curve.key()
        if key not in curve_index:
            curve_index[key] = len(curve_specs)
            curve_specs.append(curve.spec())
        out.curves[p.index] = curve
        out.values[p.index] = round(value, 5)
        control_curves[str(p.index)] = curve_index[key]
        return p.index

    def watch(p):
        """Follow a switch for display. It gets no curve, so the bridge
        never writes it. Returns its ID, or None when it cannot be read."""
        if p is None:
            return None
        if p.index not in out.curves and p.index not in out.shown:
            try:
                value = curves.SWITCH.to_norm(p.value)
            except (TypeError, ValueError):
                return None
            out.shown[p.index] = curves.SWITCH
            out.values[p.index] = value
        return p.index

    channels, mixes = [], []

    for top, sections in blocks.items():
        info = classify(top)
        if info is None:
            continue

        def find(section, name, nth=0, _sections=sections):
            hits = [p for p in _sections.get(section, []) if p.name == name]
            return hits[nth] if nth < len(hits) else None

        def ctl(section, name, label, nth=0, group='', _info=info):
            pid = register(find(section, name, nth), _info)
            if pid is None:
                return None
            c = {'i': pid, 'l': label}
            if group:
                c['g'] = group
            ask = GUARDED.get((_info['kind'], section, name))
            if ask:
                c['ask'] = ask
            return c

        ch = {'key': info['key'], 'kind': info['kind'], 'group': info['group'], 'label': info['label'],
              'name': text_of(top, 'Control', 'Name'), 'order': info['order']}

        # The mixer's own numbers for this channel, which is how its meter is
        # asked for, and whether it has two sides.
        first = next((p for plist in sections.values() for p in plist), None)
        if first is not None and first.block is not None and out.blocks.get(first.block) == top:
            out.ids[info['key']] = first.block
        is_stereo = find('Control', 'Is stereo')
        try:
            out.stereo[info['key']] = float(is_stereo.value) >= 0.5 if is_stereo is not None \
                else bool(info.get('stereo'))
        except (TypeError, ValueError):
            out.stereo[info['key']] = bool(info.get('stereo'))

        strip = {}
        for short, name in (('f', 'Fader'), ('m', 'Mute'), ('s', 'Solo'), ('p', 'Pan')):
            if name == 'Solo' and info['key'] == 'main':
                continue             # Main has a Solo parameter; what it does is unknown
            pid = register(find('Control', name), info)
            if pid is not None:
                strip[short] = pid
        ch['strip'] = strip

        # Sends. The mute that belongs to a send is the parameter right after
        # it: the config's own names are unreliable here (the mutes of the
        # stereo auxes are labelled "AuxMute6" and "AuxMute7").
        sends, send_controls = OrderedDict(), []
        for p in sections.get('Control', []):
            m = re.match(r'^(AuxSend|FXSend)(\d+)(?:/\d+)?$', p.name)
            if not m:
                continue
            level = register(p, info)
            if level is None:
                continue
            mix_key = ('aux' if m.group(1) == 'AuxSend' else 'fx') + m.group(2)
            entry = {'l': level}
            nxt = by_index.get(p.index + 1)
            if nxt is not None and nxt.top == top and nxt.name.startswith('AuxMute'):
                mute = register(nxt, info)
                if mute is not None:
                    entry['m'] = mute
            sends[mix_key] = entry
            c = {'i': level, 'l': ('Aux ' if m.group(1) == 'AuxSend' else 'FX ') + p.name[len(m.group(1)):]}
            if 'm' in entry:
                c['m'] = entry['m']
            send_controls.append(c)
        ch['sends'] = sends

        ch['sections'] = _sections(info, sections, ctl, send_controls)
        lights = []
        for label, colour, section, name in LIGHTS.get(info['kind'], ()):
            pid = watch(find(section, name))
            if pid is not None:
                lights.append({'l': label, 'c': colour, 'i': pid})
        ch['lights'] = lights
        channels.append(ch)

        if info['key'] == 'main':
            mixes.append({'key': 'main', 'label': 'Main', 'kind': 'main', 'order': -1})
        elif 'send' in info:
            mixes.append({'key': info['key'], 'label': info['label'], 'kind': info['group'],
                          'order': info['order'] + (100 if info['group'] == 'fx' else 0)})

    group_rank = {g: i for i, g in enumerate(GROUP_ORDER)}
    channels.sort(key=lambda c: (group_rank.get(c['group'], -1), c['order']))
    mixes.sort(key=lambda m: m['order'])
    for item in channels + mixes:
        del item['order']

    out.layout = {
        'mixer': {'name': text_of('Global', 'Control', 'Mixer Name'), 'firmware': version},
        'curves': curve_specs,
        'ctl': control_curves,
        'channels': channels,
        'mixes': mixes,
        'groups': [{'key': g, 'title': GROUP_TITLES[g]} for g in GROUP_ORDER],
    }
    return out


def _compact(items):
    return [c for c in items if c]


# One EQ band, and one filter, as (parameter name, label). Each filter block
# (Lo-Cut, Hi-Cut, HPF) also has an FxEnbl switch; the page leaves it alone,
# see curves.py.
BAND = [('BndEnbl', 'Band on'), ('Freq', 'Freq'), ('Gain', 'Gain'), ('Q', 'Q')]

# Switches the page does not change at the first tap: it asks for a second
# one, with these words on the button. Phantom power puts 48 V on the
# microphone lines, which some microphones do not survive, and switching it
# either way with the channel open makes a loud pop.
GUARDED = {('input', 'Control', 'Phantom'): '48 V'}


def _bands(sections, ctl, names):
    """Controls of the EQ bands. Every band repeats the same parameter names,
    so band n is the nth occurrence of each."""
    count = sum(1 for p in sections.get('EQ', []) if p.name == 'Freq')
    out = []
    for band in range(count):
        group = 'Band %d' % (band + 1)
        for name, label in names:
            out.append(ctl('EQ', name, label, band, group))
    return out


def _groups_section(sections, ctl):
    items = []
    for p in sections.get('Control', []):
        m = re.match(r'^(DCA|Mute) Asn(\d+)$', p.name)
        if m:
            label = ('DCA ' if m.group(1) == 'DCA' else 'Mute Grp ') + m.group(2)
            items.append(ctl('Control', p.name, label))
    return {'title': 'Groups', 'layout': 'toggles', 'controls': _compact(items)}


def _sections(info, sections, ctl, send_controls):
    kind = info['kind']
    out = []

    if kind == 'input':
        out.append({'title': 'Channel', 'controls': _compact([
            ctl('Control', 'Trim', 'Digital trim'),
            ctl('Control', 'Pan', 'Pan'),
            ctl('Control', 'Width', 'Width'),
            ctl('Control', 'Phase', 'Polarity invert'),
            ctl('Control', 'Delay Enable', 'Delay'),
            ctl('Control', 'Delay Time', 'Delay time'),
            ctl('Control', 'Phantom', 'Phantom power (48 V)', group='Microphone'),
        ])})
        out.append({'title': 'EQ', 'controls': _compact(
            [ctl('EQ', 'FxEnbl', 'EQ in'),
             ctl('Lo-Cut', 'BndEnbl', 'Filter on', group='Low cut'),
             ctl('Lo-Cut', 'Freq', 'Freq', group='Low cut')]
            + _bands(sections, ctl, BAND)
            + [ctl('Hi-Cut', 'BndEnbl', 'Filter on', group='High cut'),
               ctl('Hi-Cut', 'Freq', 'Freq', group='High cut')])})
        out.append({'title': 'Gate', 'controls': _compact([
            ctl('Gate', 'Enable', 'Gate in'),
            ctl('Gate', 'Thresh', 'Threshold'),
            ctl('Gate', 'Attack', 'Attack'),
            ctl('Gate', 'Hold', 'Hold'),
            ctl('Gate', 'Release', 'Release'),
            ctl('Gate', 'Attenuation', 'Attenuation'),
        ])})
        out.append({'title': 'Comp', 'controls': _compact([
            ctl('Comp', 'Enable', 'Comp in'),
            ctl('Comp', 'Thresh', 'Threshold'),
            ctl('Comp', 'Ratio', 'Ratio'),
            ctl('Comp', 'Attack', 'Attack'),
            ctl('Comp', 'Release', 'Release'),
            ctl('Comp', 'Makeup Gain', 'Makeup gain'),
        ])})
        out.append({'title': 'De-Esser', 'controls': _compact([
            ctl('De-Esser', 'Enable', 'De-esser in'),
            ctl('De-Esser', 'Amount', 'Amount'),
            ctl('De-Esser', 'Frequency Tune', 'Frequency'),
        ])})
    elif kind == 'bus':
        out.append({'title': 'Output', 'controls': _compact([
            ctl('Control', 'Gain', 'Output gain'),
            ctl('Control', 'Delay Time', 'Delay time'),
        ])})
        out.append({'title': 'EQ', 'controls': _compact(
            [ctl('EQ', 'FxEnbl', 'EQ in'),
             ctl('Lo-Cut', 'BndEnbl', 'Filter on', group='Low cut'),
             ctl('Lo-Cut', 'Freq', 'Freq', group='Low cut')]
            + _bands(sections, ctl, BAND)
            + [ctl('Hi-Cut', 'BndEnbl', 'Filter on', group='High cut'),
               ctl('Hi-Cut', 'Freq', 'Freq', group='High cut')])})
        out.append({'title': 'Limiter', 'controls': _compact([
            ctl('Comp', 'Enable', 'Limiter in'),
            ctl('Comp', 'Thresh', 'Threshold'),
            ctl('Comp', 'Ratio', 'Ratio'),
            ctl('Comp', 'Attack', 'Attack'),
            ctl('Comp', 'Release', 'Release'),
        ])})
        geq = [ctl('GEQ', p.name, p.name.strip()) for p in sections.get('GEQ', []) if p.name[:1].isdigit()]
        if any(geq):
            out.append({'title': 'GEQ', 'layout': 'geq', 'enable': ctl('GEQ', 'FxEnbl', 'GEQ in'),
                        'controls': _compact(geq)})
    elif kind in ('fx', 'pb'):
        out.append({'title': 'Channel', 'controls': _compact([
            ctl('Control', 'Width', 'Width'),
            ctl('Control', 'Digital Trim', 'Digital trim'),
        ])})
        out.append({'title': 'EQ', 'controls': _compact(
            [ctl('EQ', 'FxEnbl', 'EQ in'),
             # the settings call it HPF; the mixer's own EQ screen says Low Cut here too
             ctl('HPF', 'BndEnbl', 'Filter on', group='Low cut'),
             ctl('HPF', 'Freq', 'Freq', group='Low cut')]
            + _bands(sections, ctl, BAND))})

    if send_controls:
        out.append({'title': 'Sends', 'controls': send_controls})
    if kind in ('input', 'bus', 'fx', 'pb'):
        out.append(_groups_section(sections, ctl))
    return [s for s in out if s['controls']]
