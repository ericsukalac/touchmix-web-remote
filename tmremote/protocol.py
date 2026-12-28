"""Wire format of the TouchMix-8/16 Wi-Fi control protocol.

QSC publishes no specification. The format here follows the community
reverse-engineering notes in the Touchmix-Revive project
(https://github.com/PupaboiFuccmin/Touchmix-Revive, docs/PROTOCOL.md), which
were decoded from captures of the official Android app against a TouchMix-16
on firmware 3.0.9551.

Transport is TCP, everything is little-endian, and every message starts with
the same 6-byte header:

    u16 type, u16 subtype, u16 length (header included)
"""
import struct

HELLO = (1, 3)        # both ways: identity exchange, the mixer speaks first
SESSION = (2, 2)      # mixer -> client, meaning unknown
FILE = (3, 4)         # mixer -> client: chunked file transfer (config XML)
STATUS = (4, 2)       # mixer -> client: one unsolicited parameter value
PARAM_SET = (5, 1)    # both ways: parameter changes
POLL_REQ = (6, 1)     # client -> mixer: periodic request for meter levels
POLL_RESP = (7, 1)    # mixer -> client: the levels, with the request's sequence number

# The control port is chosen by the mixer and advertised over mDNS. This is
# the value seen most often, used only when discovery gives no answer.
FALLBACK_PORT = 42217

FILE_START = 0xFFFFFFFF
FILE_END = 0xFFFFFFFE

# One 196-entry message made a real mixer stop answering and reboot; messages
# of 16 entries have never caused trouble. Never send more than this at once.
MAX_ENTRIES = 16

_HEADER = struct.Struct('<HHH')
_HELLO = struct.Struct('<IHHHH')
_ENTRY = struct.Struct('<HHf')

# A poll asks for meter levels (worked out by Touchmix-Revive, see RESEARCH.md
# there, "Meters"). Its body is a 6-byte header and one 4-byte entry for each
# level wanted: (0, k, 1, 0) is the level of input k+1, before its fader and
# mute. The official app's 52-byte poll asks for inputs 1 to 8.
#
# Only two requests are ever sent: that one, and the same for inputs 9 to 16.
# Both have been answered by a real TouchMix-16; other entries have not been
# worked out, and a mixer is no place to try them.
METER_HEADER = bytes.fromhex('03000a000300')
METER_ENTRIES = 8             # entries in one request, as in the official app's
METER_INPUTS = 16             # the highest input that may be asked for
METER_BANKS = (tuple(range(1, 9)), tuple(range(9, 17)))
METER_FIXED = 2               # every reply starts with Main L and Main R

# A level is where that signal stands on the mixer's own meter: 0.0 with nothing
# lit, 1.0 with all of it. It is not an amplitude, which is what 0.1.8 took it
# for. QSC's meter has 48 segments and lights the nearest whole number of them:
# 37 green ones that end at its 0 mark, ten yellow ones, and a last one that
# means clipping and turns the whole meter red. Counted in a picture of QSC's
# app; a real TouchMix-16 read 0.010 with the first segment lit, 0.776 at the 0
# mark, 0.977 at the last yellow one and 1.0 when clipping, which fits.
METER_SEGMENTS = 48
METER_ZERO = 37               # segments up to the meter's 0 mark


def meter_request(inputs):
    """Poll body asking for the levels of these inputs (numbered from 1)."""
    inputs = tuple(inputs)
    if len(inputs) != METER_ENTRIES or not all(isinstance(n, int) and 1 <= n <= METER_INPUTS for n in inputs):
        raise ValueError('a meter request names %d inputs from 1 to %d, got %r'
                         % (METER_ENTRIES, METER_INPUTS, inputs))
    return METER_HEADER + b''.join(bytes((0, n - 1, 1, 0)) for n in inputs)


POLL_BODY = meter_request(METER_BANKS[0])     # the official app's request, byte for byte


class ProtocolError(Exception):
    pass


def frame(kind, payload):
    return _HEADER.pack(kind[0], kind[1], len(payload) + 6) + payload


class Splitter:
    """Cuts a TCP byte stream into messages. A segment often holds several
    messages, and a message often spans segments."""

    def __init__(self):
        self._buf = bytearray()

    def feed(self, data):
        self._buf += data
        out = []
        while len(self._buf) >= 6:
            ty, sub, length = _HEADER.unpack_from(self._buf)
            if length < 6:
                raise ProtocolError('bad message length %d: stream out of sync' % length)
            if len(self._buf) < length:
                break
            out.append(((ty, sub), bytes(self._buf[6:length])))
            del self._buf[:length]
        return out


def hello(name, suffix):
    """Identity message. `name` is what the mixer files this client's access
    rights under; `suffix` is product plus client type, e.g.
    'MicroX16-AndroidTablet'."""
    n = name.encode('ascii', 'replace')
    s = suffix.encode('ascii', 'replace')
    return frame(HELLO, _HELLO.pack(1, 3, len(n), 0, len(n) + len(s)) + n + s)


def parse_hello(payload):
    """Return (name, suffix)."""
    if len(payload) < _HELLO.size:
        raise ProtocolError('short hello')
    _, _, name_len, _, total = _HELLO.unpack_from(payload)
    text = payload[_HELLO.size:_HELLO.size + total]
    return (text[:name_len].decode('utf-8', 'replace'),
            text[name_len:].decode('utf-8', 'replace'))


def param_set(entries):
    """entries: [(param_id, normalized_value)], at most MAX_ENTRIES."""
    if not 0 < len(entries) <= MAX_ENTRIES:
        raise ValueError('a param-set message carries 1..%d entries, got %d' % (MAX_ENTRIES, len(entries)))
    body = b''.join(_ENTRY.pack(pid, 0, value) for pid, value in entries)
    return frame(PARAM_SET, struct.pack('<IH', len(entries), len(body)) + body)


def parse_param_set(payload):
    """Return [(param_id, tag, value)]."""
    if len(payload) < 6:
        return []
    count = struct.unpack_from('<I', payload)[0]
    count = min(count, (len(payload) - 6) // _ENTRY.size)
    return [_ENTRY.unpack_from(payload, 6 + _ENTRY.size * i) for i in range(count)]


def parse_status(payload):
    """Return (param_id, value)."""
    if len(payload) < 6:
        raise ProtocolError('short status')
    return struct.unpack_from('<Hf', payload)


def poll(seq, inputs=METER_BANKS[0]):
    """The poll message asking for Main L/R and the levels of `inputs`."""
    body = meter_request(inputs)
    return frame(POLL_REQ, struct.pack('<II', seq & 0xFFFFFFFF, len(body) + 2) + body)


def parse_poll_request(payload):
    """Return (seq, [inputs]) of a poll, as the simulated mixer reads it. An
    entry that does not ask for an input's level is given as None."""
    if len(payload) < 8 + len(METER_HEADER):
        raise ProtocolError('short poll request')
    seq = struct.unpack_from('<I', payload)[0]
    entries = payload[8 + len(METER_HEADER):]
    inputs = []
    for at in range(0, len(entries) - 3, 4):
        a, k, b, c = entries[at:at + 4]
        inputs.append(k + 1 if (a, b, c) == (0, 1, 0) else None)
    return seq, inputs


def parse_poll_reply(payload):
    """Return (seq, [levels]): Main L, Main R, then one level for each entry
    of the request with that sequence number, in the request's order.

        u32 seq, u16 n_bytes, f32 level[n_bytes / 4]

    A level is a place on the mixer's meter, from 0.0 to 1.0: see
    METER_SEGMENTS. Bytes that do not make up a whole level are left out."""
    if len(payload) < 6:
        raise ProtocolError('short poll reply')
    seq, size = struct.unpack_from('<IH', payload)
    n = min(size, len(payload) - 6) // 4
    return seq, list(struct.unpack_from('<%df' % n, payload, 6))


def meter_level(level):
    """A level as the page gets it: to a thousandth of the meter, 0.0 for none."""
    return round(level, 3) if level > 0 else 0.0


def parse_file_chunk(payload):
    """Return (offset, data). offset is FILE_START (data = file name),
    FILE_END (data = path on the mixer), or a position in the file."""
    if len(payload) < 6:
        raise ProtocolError('short file chunk')
    offset, length = struct.unpack_from('<IH', payload)
    return offset, payload[6:6 + length]
