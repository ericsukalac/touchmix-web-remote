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
POLL_REQ = (6, 1)     # client -> mixer: periodic request (probably meters)
POLL_RESP = (7, 1)    # mixer -> client: reply, echoes the sequence number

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

# Request body the official app sends in its 52-byte poll message. What the
# entries select is not decoded; it is sent as captured.
POLL_BODY = bytes.fromhex('03000a000300' + ''.join('00%02x0100' % i for i in range(8)))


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


def poll(seq):
    return frame(POLL_REQ, struct.pack('<II', seq & 0xFFFFFFFF, len(POLL_BODY) + 2) + POLL_BODY)


def parse_poll_reply(payload):
    """Return (seq, [floats])."""
    if len(payload) < 8:
        raise ProtocolError('short poll reply')
    seq = struct.unpack_from('<I', payload)[0]
    n = (len(payload) - 8) // 4
    return seq, list(struct.unpack_from('<%df' % n, payload, 8))


def parse_file_chunk(payload):
    """Return (offset, data). offset is FILE_START (data = file name),
    FILE_END (data = path on the mixer), or a position in the file."""
    if len(payload) < 6:
        raise ProtocolError('short file chunk')
    offset, length = struct.unpack_from('<IH', payload)
    return offset, payload[6:6 + length]
