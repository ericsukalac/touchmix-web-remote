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
# Two requests are sent as a matter of course: that one, and the same for
# inputs 9 to 16. Both have been answered by a real TouchMix-16.
#
# What an entry is made of (0.1.11). The mixer's settings file numbers its
# blocks: <Channel Type="1" Instance="0" Name="In 1">, Type 2 for Aux 1 to 6,
# 3 for Main, 14 for the stereo inputs, 15 for 2-Trk PB, and so on. An entry is
#
#     which of the block's meters, the block's Instance, the block's Type, 0
#
# Three things say so. Input k+1 is Type 1, Instance k, and is asked for as
# (0, k, 1, 0). The official app's third request, (0, 0, 15, 0) and
# (10, 0, 15, 0), is then 2-Trk PB, a stereo channel, with meters 0 and 10:
# taken here for its left and right side. And a real TouchMix-16 named what
# clipped as (0xff, 0, 3, 0), twice, at the moment Main's own level reached
# the top on both sides (see CLIP_NOTICE). The app's library has a function
# MeterMan::formMeterId(u8, u8, int), found by Touchmix-Revive, which fits.
#
# So the level of any other channel can be asked for in the mixer's own
# numbers. That is reasoned, not seen: such requests are only sent when the
# program is started with --more-meters, until a real mixer has shown them
# right. Touchmix-Revive sent a real TouchMix-16 entries for inputs that do
# not exist; it answered with silence, once with a number that was no level,
# and carried on.
METER_HEADER = bytes.fromhex('03000a000300')
METER_ENTRIES = 8             # entries in one request, as in the official app's largest
METER_INPUTS = 16             # the highest input that may be asked for
METER_BANKS = (tuple(range(1, 9)), tuple(range(9, 17)))
METER_FIXED = 2               # every reply starts with Main L and Main R
METER_LEFT = 0                # which meter of a block: the one beside its fader; of a stereo block, the left side
METER_RIGHT = 10              # the right side of a stereo block, going by the official app's request for 2-Trk PB
METER_CLIPPED = 0xFF          # in a clip notice, in the place of the meter: "this block has clipped"
TYPE_INPUT = 1                # the settings file's Type of In 1 to In 16

# A level is where that signal stands on the mixer's own meter: 0.0 with nothing
# lit, 1.0 with all of it. It is not an amplitude, which is what 0.1.8 took it
# for. QSC's meter has 48 segments and lights the nearest whole number of them:
# 37 green ones that end at its 0 mark, ten yellow ones, and a last one that
# means clipping and turns the whole meter red. Counted in a picture of QSC's
# app; a real TouchMix-16 read 0.010 with the first segment lit, 0.776 at the 0
# mark, 0.977 at the last yellow one and 1.0 when clipping, which fits.
METER_SEGMENTS = 48
METER_ZERO = 37               # segments up to the meter's 0 mark

# The whole meter spans 50 dB: one decibel is 2 % of its height. Measured on a
# real TouchMix-16 with the Main fader as the ruler (Main's meter comes after
# it). A steady tone that stood at 76.6 % of the meter with the fader at 0 dB
# stood at 96.6 % at +10, 56.6 % at -10, 36.6 % at -20 and 16.6 % at -30, and
# was off the meter at -40. So a level is so many decibels from the meter's 0
# mark. What that mark is in dBFS or dBu is not known, and where exactly it
# lies is known to about half a decibel: a tone set "on 0" by eye read 77.6 %
# one day and 76.6 % the next, either side of 37 segments (77.1 %).
METER_DB = 50.0

# The mixer also sends 7.1 messages that no poll asked for. A real TouchMix-16
# sent these, numbered 0x99999999, in the quarter of a second in which its
# input 1 began to clip (the log of 0.1.9):
#
#     99999999 0800 ff000100 ff010200
#     99999999 1000 ff000100 ff000200 ff010200 ff020200      three times, 80 ms apart
#
# Each entry is shaped like a meter request's, with 0xff in front, so
# (0xff, k, 1, 0) is "input k+1 has clipped". The entries with a 2 in third
# place then name Aux 1 to 3 (Type 2 in the settings file), which that input
# was presumably sent to. A second log (0.1.10) had
#
#     99999999 0800 ff000300 ff000300                        19 times in 1.5 s
#
# while Main's level stood at the top of the meter on both sides: Type 3 is
# Main, named once for each side. The list came for as long as the clip
# lasted and stopped with it. In the half minute after it, in which Clear
# Clip was to be pressed on the mixer, the mixer sent nothing at all: no such
# list, no parameter, no action. So the mixer names what clips while it
# clips, and, going by that one log, what stays lit afterwards and how it is
# cleared is each device's own business.
#
# The same sessions began with one message numbered 0xaaaaaaaa that held 112
# zero bytes; what that is, is not known.
CLIP_NOTICE = 0x99999999
OTHER_NOTICE = 0xAAAAAAAA


def input_entries(inputs):
    """The entries that ask for the levels of these inputs (numbered from 1)."""
    return [(METER_LEFT, n - 1, TYPE_INPUT, 0) for n in inputs]


def block_entries(block, stereo=False):
    """The entries that ask for the level of a block of the mixer's settings
    file, given as its (Type, Instance): one, or two for a stereo block."""
    kind, instance = block
    if not all(isinstance(n, int) and 0 <= n <= 255 for n in (kind, instance)):
        raise ValueError('a block is a Type and an Instance from 0 to 255, got %r' % (block,))
    return [(which, instance, kind, 0) for which in ((METER_LEFT, METER_RIGHT) if stereo else (METER_LEFT,))]


def meter_request(inputs):
    """Poll body asking for the levels of these inputs (numbered from 1)."""
    inputs = tuple(inputs)
    if len(inputs) != METER_ENTRIES or not all(isinstance(n, int) and 1 <= n <= METER_INPUTS for n in inputs):
        raise ValueError('a meter request names %d inputs from 1 to %d, got %r'
                         % (METER_ENTRIES, METER_INPUTS, inputs))
    return entries_request(input_entries(inputs))


def entries_request(entries):
    """Poll body asking for one level for each of these entries, at most
    METER_ENTRIES of them: the official app never asks for more at once."""
    entries = [tuple(entry) for entry in entries]
    if not 0 < len(entries) <= METER_ENTRIES \
            or not all(len(e) == 4 and all(isinstance(n, int) and 0 <= n <= 255 for n in e) for e in entries):
        raise ValueError('a meter request has 1 to %d entries of four bytes, got %r' % (METER_ENTRIES, entries))
    return METER_HEADER + b''.join(bytes(entry) for entry in entries)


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


def poll_entries(seq, entries):
    """The poll message asking for Main L/R and one level for each entry.
    For the inputs of a bank it is byte for byte what poll() makes."""
    body = entries_request(entries)
    return frame(POLL_REQ, struct.pack('<II', seq & 0xFFFFFFFF, len(body) + 2) + body)


def parse_poll_entries(payload):
    """Return (seq, [entries]) of a poll, each entry as four numbers."""
    if len(payload) < 8 + len(METER_HEADER):
        raise ProtocolError('short poll request')
    seq = struct.unpack_from('<I', payload)[0]
    entries = payload[8 + len(METER_HEADER):]
    return seq, [tuple(entries[at:at + 4]) for at in range(0, len(entries) - 3, 4)]


def parse_poll_request(payload):
    """Return (seq, [inputs]) of a poll, as the simulated mixer reads it. An
    entry that does not ask for an input's level is given as None."""
    seq, entries = parse_poll_entries(payload)
    return seq, [k + 1 if (a, b, c) == (METER_LEFT, TYPE_INPUT, 0) else None for a, k, b, c in entries]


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


def meter_clips(level):
    """True when the meter lights its last segment at this level: clipping."""
    return level > 0 and int(level * METER_SEGMENTS + 0.5) >= METER_SEGMENTS


def meter_db(level):
    """A level in decibels from the meter's 0 mark (see METER_DB)."""
    return (level - METER_ZERO / METER_SEGMENTS) * METER_DB


def meter_place(db):
    """Where a signal `db` decibels from the meter's 0 mark stands on the meter."""
    return min(1.0, max(0.0, METER_ZERO / METER_SEGMENTS + db / METER_DB))


def parse_clip_notice(payload):
    """The entries of a 7.1 message numbered CLIP_NOTICE, each as four
    numbers, or None when the message is not one.

        u32 0x99999999, u16 n_bytes, u8 entry[n_bytes / 4][4]"""
    if len(payload) < 6:
        return None
    seq, size = struct.unpack_from('<IH', payload)
    if seq != CLIP_NOTICE or size != len(payload) - 6 or size % 4:
        return None
    return [tuple(payload[at:at + 4]) for at in range(6, len(payload), 4)]


def clipped_input(entry):
    """The input (numbered from 1) that an entry of a clip notice names, or
    None when it names something else."""
    a, k, b, c = entry
    return k + 1 if (a, b, c) == (METER_CLIPPED, TYPE_INPUT, 0) and k < METER_INPUTS else None


def clipped_block(entry):
    """The block of the mixer's settings file that an entry of a clip notice
    names, as its (Type, Instance), or None when the entry is not shaped
    like one."""
    a, instance, kind, c = entry
    return (kind, instance) if (a, c) == (METER_CLIPPED, 0) else None


def clip_notice(entries):
    """A clip notice, as the simulated mixer sends it."""
    body = b''.join(bytes(entry) for entry in entries)
    return frame(POLL_RESP, struct.pack('<IH', CLIP_NOTICE, len(body)) + body)


def parse_action(payload):
    """The numbers of an action message (8.3 in Touchmix-Revive's notes, which
    have the mixer use it for alerts, access rights and "clear clips"):
    (code, value, number, length of the text that follows).

        u16 code, f32 value, u32 number, u16 text_len, text"""
    if len(payload) < 12:
        raise ProtocolError('short action')
    return struct.unpack_from('<HfIH', payload)


def parse_file_chunk(payload):
    """Return (offset, data). offset is FILE_START (data = file name),
    FILE_END (data = path on the mixer), or a position in the file."""
    if len(payload) < 6:
        raise ProtocolError('short file chunk')
    offset, length = struct.unpack_from('<IH', payload)
    return offset, payload[6:6 + length]
