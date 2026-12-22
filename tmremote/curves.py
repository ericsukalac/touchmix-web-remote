"""Value scaling: the wire carries 0..1, the mixer's config stores real units.

Every range below comes from the measurements published in Touchmix-Revive
(docs/PROTOCOL.md, "Value scaling"), taken on a TouchMix-16 with firmware
3.0.9551. Entries marked "inferred" were not measured on that channel type;
they share a parameter type code with a control that was.

A settings file from a second TouchMix-16 (same firmware) has every stored
value inside these ranges. That is no proof of a range, only no evidence
against one.
"""
import math


class Curve:
    """kind: 'fader', 'switch', 'lin' (lo + (hi-lo)*x), 'exp' (lo*(hi/lo)^x)
    or 'expoff' (an exponential that starts at lo: lo + (hi-lo)*(r^x-1)/(r-1))."""

    __slots__ = ('kind', 'lo', 'hi', 'unit', 'ratio')

    def __init__(self, kind, lo=0.0, hi=1.0, unit='', ratio=None):
        self.kind, self.lo, self.hi, self.unit, self.ratio = kind, float(lo), float(hi), unit, ratio

    def from_norm(self, x):
        x = clamp01(x)
        if self.kind == 'fader':
            return self.lo + (self.hi - self.lo) * x ** FADER_EXP
        if self.kind == 'switch':
            return 1.0 if x >= 0.5 else 0.0
        if self.kind == 'exp':
            return self.lo * (self.hi / self.lo) ** x
        if self.kind == 'expoff':
            return self.lo + (self.hi - self.lo) * (self.ratio ** x - 1) / (self.ratio - 1)
        return self.lo + (self.hi - self.lo) * x

    def to_norm(self, value):
        v = float(value)
        if v != v:
            raise ValueError('not a number')
        if self.kind == 'fader':
            if v <= self.lo:
                return 0.0
            if v >= self.hi:
                return 1.0
            return ((v - self.lo) / (self.hi - self.lo)) ** (1.0 / FADER_EXP)
        if self.kind == 'switch':
            return 1.0 if v >= 0.5 else 0.0
        v = min(max(v, self.lo), self.hi)
        if self.kind == 'exp':
            return clamp01(math.log(v / self.lo) / math.log(self.hi / self.lo))
        if self.kind == 'expoff':
            return clamp01(math.log(1 + (v - self.lo) * (self.ratio - 1) / (self.hi - self.lo))
                           / math.log(self.ratio))
        return clamp01((v - self.lo) / (self.hi - self.lo))

    def clean(self, x):
        """A wire value that is safe to send for this control."""
        x = clamp01(x)
        if self.kind == 'switch':
            return 1.0 if x >= 0.5 else 0.0
        return x

    def spec(self):
        d = {'k': self.kind, 'lo': self.lo, 'hi': self.hi, 'u': self.unit}
        if self.ratio is not None:
            d['r'] = self.ratio
        return d

    def key(self):
        return (self.kind, self.lo, self.hi, self.unit, self.ratio)


def clamp01(x):
    x = float(x)
    if x != x:
        raise ValueError('not a number')
    return min(1.0, max(0.0, x))


# dB = 67 * x^0.69 - 55. x = 0 is off (the config stores -55), 0.7512 is 0 dB,
# 1 is +12 dB. Same law on every fader and every aux / FX send.
FADER_EXP = 0.69
FADER = Curve('fader', -55, 12, 'dB')
SWITCH = Curve('switch')
PAN = Curve('lin', -100, 100, 'pan')
WIDTH = Curve('lin', -100, 100, '')
EQ_FREQ = Curve('exp', 20, 20000, 'Hz')
EQ_GAIN = Curve('lin', -15, 15, 'dB')
EQ_Q = Curve('exp', 0.4, 4, '')
LOW_CUT = Curve('exp', 20, 2000, 'Hz')
DELAY = Curve('lin', 0, 100, 'ms')
THRESH = Curve('lin', -60, 0, 'dB')

# (section, name) -> curve. A name ending in '*' matches by prefix; '#' matches
# a name that starts with a digit (the graphic EQ band sliders).
#
# A filter block (Lo-Cut, Hi-Cut, HPF) has two switches, FxEnbl and BndEnbl.
# In a real mixer's settings FxEnbl is on in every filter of every channel,
# also where the filter is plainly not in effect (a 120 Hz low cut on Main);
# BndEnbl is the one that differs between channels. So BndEnbl is taken as the
# filter's on/off, and FxEnbl has no curve: it is never written.
_COMMON = {
    ('Control', 'Fader'): FADER,
    ('Control', 'Mute'): SWITCH,
    ('Control', 'Solo'): SWITCH,
    ('Control', 'DCA Asn*'): SWITCH,
    ('Control', 'Mute Asn*'): SWITCH,
    ('EQ', 'FxEnbl'): SWITCH,
    ('EQ', 'BndEnbl'): SWITCH,                            # measured on inputs; inferred elsewhere
    ('EQ', 'Freq'): EQ_FREQ,
    ('EQ', 'Gain'): EQ_GAIN,
    ('EQ', 'Q'): EQ_Q,
}

_SENDS = {
    ('Control', 'AuxSend*'): FADER,
    ('Control', 'FXSend*'): FADER,
    ('Control', 'AuxMute*'): SWITCH,
    ('Control', 'AuxBalance*'): PAN,
}

_INPUT = dict(_SENDS)
_INPUT.update({
    ('Control', 'Trim'): Curve('lin', -15, 15, 'dB'),
    ('Control', 'Pan'): PAN,
    ('Control', 'Width'): WIDTH,
    ('Control', 'Phase'): SWITCH,
    ('Control', 'Delay Time'): DELAY,
    ('Control', 'Delay Enable'): SWITCH,
    # Seen on a real TouchMix-16 to follow the 48 V button as a switch (0.1.5).
    # Writing it works there too (0.1.6). The page asks twice (model.GUARDED).
    ('Control', 'Phantom'): SWITCH,
    ('Lo-Cut', 'BndEnbl'): SWITCH,
    ('Lo-Cut', 'Freq'): LOW_CUT,
    ('Hi-Cut', 'BndEnbl'): SWITCH,
    ('Hi-Cut', 'Freq'): Curve('exp', 1000, 20000, 'Hz'),
    ('Gate', 'Enable'): SWITCH,
    ('Gate', 'Thresh'): THRESH,
    ('Gate', 'Attack'): Curve('exp', 0.5, 50, 'ms'),
    ('Gate', 'Release'): Curve('exp', 10, 2000, 'ms'),
    ('Gate', 'Hold'): Curve('exp', 10, 2000, 'ms'),
    ('Gate', 'Attenuation'): Curve('lin', 0, 100, 'dB'),
    ('Comp', 'Enable'): SWITCH,
    ('Comp', 'Thresh'): THRESH,
    ('Comp', 'Ratio'): Curve('exp', 1, 20, ':1'),
    ('Comp', 'Makeup Gain'): Curve('lin', 0, 20, 'dB'),
    ('Comp', 'Attack'): Curve('exp', 0.5, 50, 'ms'),
    ('Comp', 'Release'): Curve('exp', 50, 1000, 'ms'),
    ('De-Esser', 'Enable'): SWITCH,
    ('De-Esser', 'Amount'): Curve('lin', 0, 10, ''),
    ('De-Esser', 'Frequency Tune'): Curve('exp', 1000, 10000, 'Hz'),
})

_STEREO = {
    ('Control', 'Trim'): Curve('lin', 0, 12, 'dB'),      # not +-15 as on mono inputs
}

_BUS = {                                                  # Main and the aux outputs
    ('Control', 'Gain'): Curve('lin', -10, 20, 'dB'),
    ('Control', 'Delay Time'): DELAY,
    ('Lo-Cut', 'BndEnbl'): SWITCH,                        # inferred: same type code as on inputs
    ('Lo-Cut', 'Freq'): LOW_CUT,
    ('Hi-Cut', 'BndEnbl'): SWITCH,                        # inferred
    ('Hi-Cut', 'Freq'): Curve('exp', 50, 20000, 'Hz'),   # wider than on inputs
    ('Comp', 'Enable'): SWITCH,
    ('Comp', 'Thresh'): THRESH,
    ('Comp', 'Ratio'): Curve('exp', 5, 100, ':1'),       # not 1..20 as on inputs
    ('Comp', 'Attack'): Curve('expoff', 0, 25, 'ms', ratio=100),
    ('Comp', 'Release'): Curve('exp', 50, 1000, 'ms'),
    ('GEQ', 'FxEnbl'): SWITCH,
    ('GEQ', '#'): EQ_GAIN,
}

_FX = {                                                   # FX returns
    ('Control', 'Width'): WIDTH,
    ('Control', 'AuxSend*'): FADER,                       # inferred: same type code as input sends
    ('Control', 'AuxMute*'): SWITCH,                      # inferred
    ('Control', 'AuxBalance*'): PAN,
    ('HPF', 'BndEnbl'): SWITCH,                           # inferred
    ('HPF', 'Freq'): LOW_CUT,
}

_PLAYBACK = dict(_SENDS)                                  # sends inferred, as on FX returns
_PLAYBACK.update({
    ('Control', 'Digital Trim'): Curve('lin', -12, 0, 'dB'),
    ('HPF', 'BndEnbl'): SWITCH,                           # inferred
    ('HPF', 'Freq'): LOW_CUT,
})

# 'rec' is the 2-track record channel: a fader and a cue button, both inferred
# from their type codes, which are those of every other fader and cue button.
_TABLES = {'input': _INPUT, 'bus': _BUS, 'fx': _FX, 'pb': _PLAYBACK, 'rec': {}, 'dca': {}, 'mutegroup': {}}


def _lookup(table, section, name):
    hit = table.get((section, name))
    if hit:
        return hit
    if name[:1].isdigit() and (section, '#') in table:
        return table[(section, '#')]
    for (sec, pattern), curve in table.items():
        if sec == section and pattern.endswith('*') and name.startswith(pattern[:-1]):
            return curve
    return None


def curve_for(kind, stereo, section, name):
    """The curve of one control on a channel of the given kind, or None when
    its scaling is not known. Controls without a curve are never written."""
    if kind == 'mutegroup':
        return SWITCH if (section, name) == ('Control', 'Mute') else None
    if kind == 'dca':
        return {('Control', 'Fader'): FADER, ('Control', 'Mute'): SWITCH}.get((section, name))
    if kind == 'rec':
        return {('Control', 'Fader'): FADER, ('Control', 'Solo'): SWITCH}.get((section, name))
    if stereo:
        hit = _lookup(_STEREO, section, name)
        if hit:
            return hit
    return _lookup(_TABLES.get(kind, {}), section, name) or _lookup(_COMMON, section, name)
