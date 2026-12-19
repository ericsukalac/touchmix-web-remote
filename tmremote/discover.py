"""Find the mixer on the local network.

The mixer picks its control port itself (it has been seen to change after a
reboot) and advertises it over mDNS / DNS-SD as the service `_ds2inet._tcp`,
with a TXT record like `ProtocolVersion=1 SWVersion=196608 DeviceType=MicroX16`.
"""
import socket
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import protocol as P

SERVICE = '_ds2inet._tcp.local'
MDNS_GROUP = ('224.0.0.251', 5353)

# Ports the control service has been seen on. Both lie in the range Linux
# hands out when a program asks for "any free port", which is probably how
# the mixer picks one.
KNOWN_PORTS = (42217, 54596)
SCAN_RANGE = (32768, 60999)

_PTR, _TXT, _SRV, _A = 12, 16, 33, 1


def local_addresses():
    """IPv4 addresses of this machine that could be on the mixer's network."""
    found = []
    # connect() on a UDP socket sends nothing; it only picks the outgoing interface
    for probe in ('192.168.1.1', '192.0.2.1', '10.255.255.255'):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((probe, 9))
            found.append(s.getsockname()[0])
        except OSError:
            pass
        finally:
            s.close()
    try:
        found += [info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
    except OSError:
        pass
    out = []
    for addr in found:
        if addr not in out and not addr.startswith(('127.', '169.254.', '0.')):
            out.append(addr)
    return out


def _query(name):
    labels = b''.join(bytes([len(part)]) + part.encode('ascii') for part in name.split('.'))
    return struct.pack('>HHHHHH', 0, 0, 1, 0, 0, 0) + labels + b'\0' + struct.pack('>HH', _PTR, 1)


def _name(data, pos, hops=0):
    """Read a possibly compressed DNS name. Returns (name, position after it)."""
    labels = []
    while True:
        length = data[pos]
        if length == 0:
            return '.'.join(labels), pos + 1
        if length & 0xC0 == 0xC0:
            if hops > 16:
                raise ValueError('compression loop')
            target = ((length & 0x3F) << 8) | data[pos + 1]
            labels.append(_name(data, target, hops + 1)[0])
            return '.'.join(labels), pos + 2
        labels.append(data[pos + 1:pos + 1 + length].decode('utf-8', 'replace'))
        pos += 1 + length


def _records(data):
    """Yield (name, type, value) for each resource record in a DNS message."""
    _, _, questions, answers, authority, additional = struct.unpack_from('>HHHHHH', data)
    pos = 12
    for _ in range(questions):
        _, pos = _name(data, pos)
        pos += 4
    for _ in range(answers + authority + additional):
        name, pos = _name(data, pos)
        rtype, _, _, length = struct.unpack_from('>HHIH', data, pos)
        pos += 10
        rdata = data[pos:pos + length]
        if rtype == _SRV and length >= 7:
            value = (struct.unpack_from('>H', rdata, 4)[0], _name(data, pos + 6)[0])
        elif rtype == _TXT:
            value, i = {}, 0
            while i < len(rdata):
                item = rdata[i + 1:i + 1 + rdata[i]].decode('utf-8', 'replace')
                key, _, val = item.partition('=')
                value[key] = val
                i += 1 + rdata[i]
        elif rtype == _A and length == 4:
            value = socket.inet_ntoa(rdata)
        else:
            value = None
        yield name, rtype, value
        pos += length


def browse(timeout=1.5):
    """Ask the network for TouchMix mixers.

    Returns [{'ip', 'port', 'name', 'model'}]. Empty when nothing answered,
    which also happens on networks that block multicast (many guest Wi-Fis)."""
    socks = []
    for addr in [None] + local_addresses():
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
            if addr:
                s.bind((addr, 0))
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(addr))
            s.settimeout(0.1)
            s.sendto(_query(SERVICE), MDNS_GROUP)
            socks.append(s)
        except OSError:
            pass

    srv, txt, addrs = {}, {}, {}
    deadline = time.monotonic() + timeout
    try:
        while socks and time.monotonic() < deadline:
            for s in socks:
                try:
                    data, (source, _) = s.recvfrom(9000)
                except socket.timeout:
                    continue
                except OSError:
                    continue
                try:
                    for name, rtype, value in _records(data):
                        if rtype == _SRV and name.endswith(SERVICE):
                            srv[name] = (value[0], value[1], source)
                        elif rtype == _TXT and name.endswith(SERVICE):
                            txt[name] = value
                        elif rtype == _A:
                            addrs[name] = value
                except (ValueError, IndexError, struct.error):
                    continue        # someone else's malformed packet
            if srv:
                # answers arrive together; a short grace period catches the rest
                deadline = min(deadline, time.monotonic() + 0.3)
    finally:
        for s in socks:
            s.close()

    out = []
    for instance, (port, target, source) in srv.items():
        out.append({'ip': addrs.get(target, source), 'port': port,
                    'name': instance[:-len(SERVICE) - 1],
                    'model': txt.get(instance, {}).get('DeviceType', '')})
    return out


# ---------------------------------------------------------------- without mDNS
# iOS does not let an ordinary app send multicast, so on an iPad the query
# above goes nowhere. The mixer greets every client that connects, which is
# enough to recognise its control port.

def probe(ip, port, connect_timeout=0.3, read_timeout=1.0):
    """Knock on one port. Returns (state, greeting):
    'mixer' with (name, product) when a TouchMix greeted, 'open' for some
    other service, 'refused' when nothing listens there (the host is up),
    'unreachable' when there was no answer at all."""
    try:
        sock = socket.create_connection((ip, port), timeout=connect_timeout)
    except ConnectionRefusedError:
        return 'refused', None
    except OSError:
        return 'unreachable', None
    try:
        sock.settimeout(read_timeout)
        buf = b''
        while len(buf) < 6 or len(buf) < struct.unpack_from('<H', buf, 4)[0]:
            chunk = sock.recv(512)
            if not chunk or len(buf) + len(chunk) > 512:
                return 'open', None
            buf += chunk
        kind = struct.unpack_from('<HH', buf)
        if kind != P.HELLO:
            return 'open', None
        return 'mixer', P.parse_hello(buf[6:])
    except (OSError, P.ProtocolError, struct.error):
        return 'open', None
    finally:
        sock.close()


def locate(ip, known=KNOWN_PORTS, scan=True, scan_range=SCAN_RANGE, budget=25.0, workers=48, stop=None):
    """Find the mixer's control port at `ip` by connecting: first the ports it
    is known to use, then, if `scan`, every port in `scan_range`.

    Returns (mixer, reason). mixer is {'ip', 'port', 'name', 'model'} like an
    entry from browse(), or None; reason then says why: 'unreachable' (nothing
    at that address answers) or 'not found'. `stop` is an optional
    threading.Event that calls the search off."""
    def hit(port, greeting):
        return {'ip': ip, 'port': port, 'name': greeting[0], 'model': greeting[1]}

    states = []
    for port in known:
        state, greeting = probe(ip, port, connect_timeout=1.0)
        if state == 'mixer':
            return hit(port, greeting), ''
        states.append(state)
    if states and all(state == 'unreachable' for state in states):
        return None, 'unreachable'       # no point knocking on 28,000 more ports
    if not scan:
        return None, 'not found'

    deadline = time.monotonic() + budget
    found, done = [], threading.Event()

    def knock(port):
        if done.is_set() or time.monotonic() > deadline or (stop is not None and stop.is_set()):
            return
        state, greeting = probe(ip, port)
        if state == 'mixer':
            found.append(hit(port, greeting))
            done.set()

    # iOS allows a process only a few hundred open sockets, hence the modest pool
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(knock, [p for p in range(scan_range[0], scan_range[1] + 1) if p not in known]))
    return (found[0], '') if found else (None, 'not found')


def find_port(ip, **options):
    """locate(), reduced to (port or None, reason)."""
    mixer, reason = locate(ip, **options)
    return (mixer['port'] if mixer else None), reason
