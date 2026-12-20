"""Find the mixer on the local network.

The mixer picks its control port itself (it has been seen to change after a
reboot) and advertises it over mDNS / DNS-SD as the service `_ds2inet._tcp`,
with a TXT record like `ProtocolVersion=1 SWVersion=196608 DeviceType=MicroX16`.

Three ways to find it, from quick to slow:

* browse(): the usual multicast question to everyone on the network.
* ask(ip): the same question sent to one device only. Needs its address, but
  no multicast, which an iPad app is not allowed to send.
* locate(ip): connect to its ports until one greets like a TouchMix.
"""
import collections
import errno
import logging
import os
import selectors
import socket
import struct
import time

from . import protocol as P

log = logging.getLogger('tmremote')

SERVICE = '_ds2inet._tcp.local'
MDNS_PORT = 5353
MDNS_GROUP = ('224.0.0.251', MDNS_PORT)

# Ports the control service has been seen on. Both lie in the range Linux
# hands out when a program asks for "any free port", which is probably how
# the mixer picks one. (Older kernels end that range at 61000, newer at 60999.)
KNOWN_PORTS = (42217, 54596)
SCAN_RANGE = (32768, 61000)
EVERY_PORT = (1024, 65535)      # where to look when it is not in SCAN_RANGE after all
OTHER_SERVICES = (22, 23, 12865)    # the mixer listens there too, for something else: never knocked on

_PTR, _TXT, _SRV, _A = 12, 16, 33, 1

# "There is no way to that address", as opposed to "no answer came back".
_NO_ROUTE = frozenset(getattr(errno, name) for name in
                      ('EHOSTUNREACH', 'ENETUNREACH', 'EHOSTDOWN', 'ENETDOWN', 'EADDRNOTAVAIL')
                      if hasattr(errno, name))
_OUT_OF_SOCKETS = frozenset(getattr(errno, name) for name in ('EMFILE', 'ENFILE', 'ENOBUFS', 'ENOMEM')
                            if hasattr(errno, name))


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


# ------------------------------------------------------------------- DNS-SD

def _question(name, rtype, ident=0):
    """A DNS query for one name. `name` is dotted text or a sequence of labels
    (an instance name may itself contain dots)."""
    labels = name.split('.') if isinstance(name, str) else name
    wire = b''.join(bytes([len(raw)]) + raw for raw in (label.encode('utf-8') for label in labels))
    return struct.pack('>HHHHHH', ident, 0, 1, 0, 0, 0) + wire + b'\0' + struct.pack('>HH', rtype, 1)


def _query(name):
    return _question(name, _PTR)


def _labels(data, pos, hops=0):
    """Read a possibly compressed DNS name. Returns (labels, position after it)."""
    labels = []
    while True:
        length = data[pos]
        if length == 0:
            return labels, pos + 1
        if length & 0xC0 == 0xC0:
            if hops > 16:
                raise ValueError('compression loop')
            target = ((length & 0x3F) << 8) | data[pos + 1]
            return labels + _labels(data, target, hops + 1)[0], pos + 2
        labels.append(data[pos + 1:pos + 1 + length].decode('utf-8', 'replace'))
        pos += 1 + length


def _name(data, pos):
    labels, pos = _labels(data, pos)
    return '.'.join(labels), pos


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
        elif rtype == _PTR:
            value = tuple(_labels(data, pos)[0])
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


class _Answers:
    """What the DNS-SD answers so far say about TouchMix services."""

    def __init__(self):
        self.ptr, self.srv, self.txt, self.addrs = {}, {}, {}, {}

    def read(self, data, source):
        try:
            for name, rtype, value in _records(data):
                ours = name.lower().endswith(SERVICE)
                if rtype == _PTR and name.lower() == SERVICE:
                    self.ptr['.'.join(value)] = value
                elif rtype == _SRV and ours:
                    self.srv[name] = (value[0], value[1], source)
                elif rtype == _TXT and ours:
                    self.txt[name] = value
                elif rtype == _A:
                    self.addrs[name] = value
        except (ValueError, IndexError, struct.error):
            pass                    # someone else's malformed packet

    def unresolved(self):
        """Instances that were named, but whose port has not been told."""
        return [labels for name, labels in self.ptr.items() if name not in self.srv]

    def listen(self, socks, timeout, enough):
        """Read answers until `timeout`, or a little longer than `enough()`."""
        deadline = time.monotonic() + timeout
        while socks and time.monotonic() < deadline:
            for s in socks:
                try:
                    data, (source, _) = s.recvfrom(9000)
                except OSError:             # including "nothing yet"
                    continue
                self.read(data, source)
            if enough():
                # answers arrive together; a short grace period catches the rest
                deadline = min(deadline, time.monotonic() + 0.3)

    def mixers(self, ip=None):
        out = []
        for instance, (port, target, source) in self.srv.items():
            out.append({'ip': ip or self.addrs.get(target, source), 'port': port,
                        'name': instance[:-len(SERVICE) - 1],
                        'model': self.txt.get(instance, {}).get('DeviceType', '')})
        return out


def browse(timeout=1.5):
    """Ask the network for TouchMix mixers.

    Returns [{'ip', 'port', 'name', 'model'}]. Empty when nothing answered,
    which also happens on networks that block multicast (many guest Wi-Fis)
    and always on an iPad, where an app may not send it."""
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

    answers = _Answers()
    try:
        answers.listen(socks, timeout, lambda: answers.srv)
    finally:
        for s in socks:
            s.close()
    return answers.mixers()


def ask(ip, timeout=1.0, tries=1, port=None):
    """Ask the device at `ip` itself for its TouchMix service.

    The same DNS-SD question browse() sends to everyone, sent to that one
    address instead (RFC 6762 calls it a direct unicast query; mDNS responders
    answer it the same way). It needs no multicast, so it also works from an
    iPad app. Returns a list like browse()'s, with `ip` as the address."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    except OSError as e:
        log.debug('asking %s for its mixer service: %s', ip, e)
        return []
    answers = _Answers()
    where = (ip, port or MDNS_PORT)
    ident = os.getpid() & 0xFFFF or 1
    try:
        s.settimeout(0.1)
        for _ in range(tries):
            s.sendto(_question(SERVICE, _PTR, ident), where)
            answers.listen([s], timeout, lambda: answers.ptr or answers.srv)
            # An answer normally brings the port and the rest along. If it only named the service, ask on.
            waiting = answers.unresolved()[:4]
            if waiting:
                for labels in waiting:
                    s.sendto(_question(labels, _SRV, ident), where)
                    s.sendto(_question(labels, _TXT, ident), where)
                answers.listen([s], timeout, lambda: not answers.unresolved())
            if answers.srv:
                break
    except OSError as e:
        log.debug('asking %s for its mixer service: %s', ip, e)
    finally:
        s.close()
    return answers.mixers(ip=ip)


# ---------------------------------------------------------------- without mDNS
# Where neither question gets an answer, the mixer can still be recognised by
# connecting: it greets every client that does.

def _checksum(data):
    if len(data) % 2:
        data += b'\0'
    total = sum(struct.unpack('>%dH' % (len(data) // 2), data))
    total = (total >> 16) + (total & 0xFFFF)
    total += total >> 16
    return ~total & 0xFFFF


def ping(ip, timeout=1.0, tries=2):
    """Does `ip` answer an ICMP echo request, as it would the `ping` command?

    Returns (answer, words): True, False, or None where a program is not
    allowed to ask. Used to tell a device that keeps quiet on closed ports
    from one that is not there at all."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP)
    except (OSError, AttributeError) as e:
        return None, 'cannot be tried here (%s)' % e
    ident = os.getpid() & 0xFFFF
    try:
        for seq in range(1, tries + 1):
            body = struct.pack('>HH', ident, seq) + b'tmremote'
            packet = struct.pack('>BBH', 8, 0, _checksum(struct.pack('>BBH', 8, 0, 0) + body)) + body
            started = time.monotonic()
            try:
                s.sendto(packet, (ip, 0))
            except OSError as e:
                if e.errno in _NO_ROUTE:
                    return False, 'no way to that address from here (%s)' % e
                return None, 'cannot be tried here (%s)' % e
            while True:
                left = started + timeout - time.monotonic()
                if left <= 0:
                    break
                s.settimeout(left)
                try:
                    data, source = s.recvfrom(1024)
                except socket.timeout:
                    break
                except OSError as e:
                    return None, 'cannot be tried here (%s)' % e
                if source[0] != ip:
                    continue
                if data[:1] and data[0] >> 4 == 4:          # macOS and iOS hand over the IP header as well
                    data = data[(data[0] & 0x0F) * 4:]
                if data[:1] == b'\0':                       # echo reply
                    return True, 'answered'
        return False, 'no answer'
    finally:
        s.close()


def _greeting(buf, ended=False):
    """What the first bytes from a port say: None while more are needed, else
    ('mixer', (name, product)) or ('open', None)."""
    if len(buf) >= 6:
        length = struct.unpack_from('<H', buf, 4)[0]
        if struct.unpack_from('<HH', buf) != P.HELLO or not 6 <= length <= 512:
            return 'open', None
        if len(buf) >= length:
            try:
                return 'mixer', P.parse_hello(buf[6:length])
            except (P.ProtocolError, struct.error):
                return 'open', None
    if ended or len(buf) > 512:
        return 'open', None
    return None


def _knock(ip, port, connect_timeout=0.3, read_timeout=1.0):
    """Knock on one port. Returns (state, greeting, words): 'mixer' with
    (name, product) when a TouchMix greeted, 'open' for some other service,
    'refused' when nothing listens there (so the device is up), 'silent' when
    no answer came in time, 'failed' when the connection could not be tried."""
    try:
        sock = socket.create_connection((ip, port), timeout=connect_timeout)
    except ConnectionRefusedError:
        return 'refused', None, 'refused'
    except socket.timeout:
        return 'silent', None, 'no answer'
    except OSError as e:
        if e.errno == errno.ETIMEDOUT:
            return 'silent', None, 'no answer'
        return 'failed', None, 'failed (%s)' % e
    verdict = None
    try:
        sock.settimeout(read_timeout)
        buf = b''
        while verdict is None:
            chunk = sock.recv(512)
            buf += chunk
            verdict = _greeting(buf, ended=not chunk)
    except OSError:
        verdict = ('open', None)
    finally:
        sock.close()
    if verdict[0] == 'mixer':
        return 'mixer', verdict[1], 'a TouchMix'
    return 'open', None, 'open, but no TouchMix greeting'


def probe(ip, port, connect_timeout=0.3, read_timeout=1.0):
    """Knock on one port. Returns (state, greeting):
    'mixer' with (name, product) when a TouchMix greeted, 'open' for some
    other service, 'refused' when nothing listens there (the host is up),
    'unreachable' when there was no answer at all."""
    state, greeting, _ = _knock(ip, port, connect_timeout, read_timeout)
    return ('unreachable' if state in ('silent', 'failed') else state), greeting


def _parallel():
    """How many connections to try at once. iOS gives a whole app 256 open
    files, and the app this runs in needs some itself."""
    try:
        import resource
        soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        if soft <= 0 or soft == resource.RLIM_INFINITY:
            soft = 1024
    except Exception:
        soft = 256
    return max(16, min(256, soft // 2))


def sweep(ip, ports, timeout=0.35, read_timeout=1.5, parallel=None, stop=None, progress=None):
    """Connect to each of `ports` at `ip`, many at a time, until one greets
    like a TouchMix.

    A closed port costs next to nothing when the device refuses it, and
    `timeout` when the device says nothing at all (some do, for every closed
    port), so that is what sets the pace. Returns a tally: 'mixer' is
    (port, (name, product)) or None; 'open' lists ports where something else
    listens; 'refused', 'silent' and 'tried' are counts; 'errors' counts other
    failures by error number; 'at_once' is the most connections that were
    under way together; 'stopped' says `stop` was set before the end."""
    todo = collections.deque(ports)
    tally = {'mixer': None, 'open': [], 'refused': 0, 'silent': 0, 'tried': 0, 'total': len(todo),
             'errors': collections.Counter(), 'at_once': 0, 'stopped': False}
    parallel = parallel or _parallel()
    try:
        watch = selectors.DefaultSelector()
    except (OSError, AttributeError):
        watch = selectors.SelectSelector()
    live = {}                   # socket -> [port, deadline, bytes read; None while still connecting]
    told = 0.0

    def drop(sock):
        del live[sock]
        try:
            watch.unregister(sock)
        except (KeyError, ValueError, OSError):
            pass
        sock.close()

    def failed(err):
        if err == errno.ECONNREFUSED:
            tally['refused'] += 1
        else:
            tally['errors'][err] += 1

    try:
        while (todo or live) and tally['mixer'] is None:
            if stop is not None and stop.is_set():
                tally['stopped'] = True
                break
            while todo and len(live) < parallel:
                port = todo[0]
                try:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                except OSError as e:
                    if e.errno in _OUT_OF_SOCKETS and live:
                        parallel = max(4, len(live))    # this is as many as there are to be had
                        break
                    raise
                todo.popleft()
                tally['tried'] += 1
                sock.setblocking(False)
                err = sock.connect_ex((ip, port))
                if err in (errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY, errno.EINTR):
                    live[sock] = [port, time.monotonic() + timeout, None]
                    watch.register(sock, selectors.EVENT_WRITE)
                elif err in (0, errno.EISCONN):
                    live[sock] = [port, time.monotonic() + read_timeout, b'']
                    watch.register(sock, selectors.EVENT_READ)
                else:
                    sock.close()
                    failed(err)
            tally['at_once'] = max(tally['at_once'], len(live))

            for key, _ in (watch.select(0.05) if live else ()):
                sock = key.fileobj
                entry = live.get(sock)
                if entry is None:
                    continue
                if entry[2] is None:                    # the connection attempt has ended
                    err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    if err:
                        drop(sock)
                        failed(err)
                    else:
                        entry[1], entry[2] = time.monotonic() + read_timeout, b''
                        watch.modify(sock, selectors.EVENT_READ)
                    continue
                try:
                    chunk = sock.recv(512)
                except (BlockingIOError, InterruptedError):
                    continue
                except OSError:
                    chunk = b''
                entry[2] += chunk
                verdict = _greeting(entry[2], ended=not chunk)
                if verdict is not None:
                    drop(sock)
                    if verdict[0] == 'mixer':
                        tally['mixer'] = (entry[0], verdict[1])
                    else:
                        tally['open'].append(entry[0])

            now = time.monotonic()
            for sock, (port, deadline, buf) in list(live.items()):
                if now >= deadline:
                    drop(sock)
                    if buf is None:
                        tally['silent'] += 1
                    else:
                        tally['open'].append(port)      # connected, but said nothing we know
            if progress is not None and now - told >= 0.5:
                told = now
                progress(tally['tried'] - len(live), tally['total'])
    finally:
        for sock in list(live):
            drop(sock)
        watch.close()
    return tally


def locate(ip, known=KNOWN_PORTS, scan=True, scan_range=SCAN_RANGE, wide=False, stop=None,
           progress=None, note=None, parallel=None):
    """Find the mixer's control port at `ip` by connecting: first the ports it
    is known to use, then, if `scan`, every port in `scan_range`.

    `wide` is for an address that somebody gave, rather than one that was
    assumed: every other port is searched after that as well, and the search
    is made even if the device does not answer a ping.

    Returns (mixer, reason). mixer is {'ip', 'port', 'name', 'model'} like an
    entry from browse(), or None; reason then says why: 'no route' (this
    device cannot even try: no network, or not allowed onto it), 'unreachable'
    (nothing at that address answers, so its ports were not searched),
    'silent' (they were, and not one gave a sign of life) or 'not found'
    (something is there, but no mixer). `stop` is an optional
    threading.Event that calls the search off. `note` is called with a line
    of text for each thing found out on the way, `progress` with
    (ports done, ports in all) during the search."""
    note = note or (lambda text: None)

    def hit(port, greeting):
        return {'ip': ip, 'port': port, 'name': greeting[0], 'model': greeting[1]}

    states = []
    for port in known:
        state, greeting, words = _knock(ip, port, connect_timeout=1.0)
        if state == 'mixer':
            return hit(port, greeting), ''
        states.append(state)
        note('port %d at %s: %s' % (port, ip, words))

    alive = True
    if not any(state in ('refused', 'open') for state in states):
        # Nothing came back. A device that is not there, or one that keeps quiet on closed ports?
        # (A TouchMix does: it answers a ping, and says nothing on a port it does not serve.)
        alive, words = ping(ip)
        note('ping %s: %s' % (ip, words))
        if alive is not True:
            if states and all(state == 'failed' for state in states):
                return None, 'no route'
            if alive is False and not wide:
                return None, 'unreachable'  # no point knocking on 28,000 more ports
    if not scan:
        return None, ('unreachable' if alive is False else 'not found')

    low, high = scan_range
    skip = set(known) | set(OTHER_SERVICES)
    ports = [p for p in range(low, high + 1) if p not in skip]
    if wide:
        ports += [p for p in range(EVERY_PORT[0], EVERY_PORT[1] + 1) if not low <= p <= high and p not in skip]
    note('searching %d ports at %s for the mixer' % (len(ports), ip))
    started = time.monotonic()
    tally = sweep(ip, ports, stop=stop, progress=progress, parallel=parallel)
    words = 'searched %d of %d ports at %s in %d s, up to %d at a time: %d refused, %d gave no answer' % (
        tally['tried'], tally['total'], ip, time.monotonic() - started, tally['at_once'], tally['refused'],
        tally['silent'])
    if tally['open']:
        words += ', %d open without a TouchMix greeting (%s)' % (
            len(tally['open']), ', '.join(str(p) for p in sorted(tally['open'])[:12]))
    if tally['mixer']:
        words += ', a TouchMix on port %d' % tally['mixer'][0]
    if tally['errors']:
        words += '; other failures: %s' % ', '.join(
            '%d x %s' % (count, errno.errorcode.get(err, err)) for err, count in tally['errors'].most_common(4))
    if tally['stopped']:
        words += ' (called off before the end)'
    note(words)
    if tally['mixer']:
        return hit(*tally['mixer']), ''
    if alive is False and not tally['refused'] and not tally['open']:
        return None, 'silent'
    return None, 'not found'


def find_port(ip, **options):
    """locate(), reduced to (port or None, reason)."""
    mixer, reason = locate(ip, **options)
    return (mixer['port'] if mixer else None), reason
