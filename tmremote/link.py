"""The connection to the mixer, and the state shared with the browsers.

One MixerLink holds one TCP session with the mixer (the mixer appears to
allow one per client). It keeps trying: when the mixer is switched off or the
Wi-Fi drops, it searches and reconnects on its own. Every reconnect reloads
the full state from the mixer; nothing a browser sent is ever replayed.
"""
import collections
import json
import logging
import queue
import re
import socket
import threading
import time
import zlib

from . import discover, model, protocol as P

log = logging.getLogger('tmremote')

CONFIG_FILE = re.compile(r'NH\d+-config\.xml\.dscomp$')
SETTINGS_SUFFIX = '.settings.dqx.dscomp'
MAX_FILE = 32 * 1024 * 1024

POLL_INTERVAL = 0.1        # the official app polls every 80 ms or so
SET_INTERVAL = 0.05        # at most one param-set message per 50 ms
SYNC_TIMEOUT = 25.0        # the config must arrive within this long
SILENCE_TIMEOUT = 8.0      # no data at all for this long: the link is dead
RETRY_DELAY = 2.0
SCAN_PAUSE = 30.0          # after a port scan that found nothing, wait this long before the next,
SCAN_PAUSE_MAX = 300.0     # twice as long each time, up to this
NOTE_AGAIN = 600.0         # the same finding about the search is logged again after this long
CHANGES_EVERY = 2.0        # the log sums up what was changed this often, while anything changes
CHANGES_SHOWN = 8          # controls named in one such line
HEARD_VALUES = 6           # values of one unused parameter given in one line
HEARD_LINES = 30           # lines one unused parameter is named in per session; after that it is left out


def safe_client_name(name):
    """A device name the mixer accepts. QSC warns that apostrophes, dashes and
    commas in a remote device's name cause errors, so only letters and digits
    are kept."""
    return re.sub(r'[^A-Za-z0-9]', '', name)[:24]


def default_client_name():
    host = socket.gethostname().split('.')[0]
    return safe_client_name('WebRemote' + host[:1].upper() + host[1:]) or 'WebRemote'


class Subscriber:
    """One browser's event stream."""

    def __init__(self):
        self.q = queue.Queue(maxsize=2000)

    def put(self, item):
        try:
            self.q.put_nowait(item)
            return True
        except queue.Full:
            return False


class MixerLink:
    """The session with the mixer, on a thread of its own.

    Deliberately not a subclass of threading.Thread: that class keeps private
    attributes whose names change between Python versions (`_stop` up to
    3.12, `_handle` in 3.13), and a subclass that happens to use one of them
    breaks on exactly those versions."""

    def __init__(self, host=None, port=None, client_name=None, dump_config=None, fallback_host=None):
        """host: the mixer's address, if known. fallback_host: where to look
        when no address was given and discovery finds nothing."""
        self._thread = threading.Thread(target=self.run, name='mixer-link', daemon=True)
        self.host, self.port, self.fallback_host = host, port, fallback_host
        self.client_name = client_name or default_client_name()
        self.dump_config = dump_config

        self.lock = threading.RLock()
        self.layout = None           # model.Layout
        self.status = {'state': 'searching', 'mixer': None, 'client': self.client_name,
                       'access': 'unknown', 'accessList': [], 'detail': ''}
        self.subscribers = set()
        self.debug = {'poll_reply': None, 'poll_replies': 0, 'messages': collections.Counter(),
                      'unknown_ids': collections.Counter(), 'sets_sent': 0}

        self._pending = collections.OrderedDict()    # param_id -> value, waiting to be sent
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._kick = threading.Event()   # retry now instead of after the usual pause
        self._sock = None
        self._send_lock = threading.Lock()
        self._poll_seen = False      # this session has had a poll reply
        self._last_port = None       # where the mixer was last time
        self._next_scan = 0.0
        self._scan_pause = SCAN_PAUSE
        self._noted = {}             # what the search has reported -> when
        self._changes = self._no_changes()      # for the log: who changed what since it was last told
        self._heard = collections.OrderedDict() # for the log: what the mixer reported that the page does not use
        self._heard_lines = collections.Counter()    # param id -> log lines it was named in, this session
        self.scan_range = discover.SCAN_RANGE

    # ------------------------------------------------------------ thread

    def start(self):
        self._thread.start()

    def is_alive(self):
        return self._thread.is_alive()

    def join(self, timeout=None):
        self._thread.join(timeout)

    # ------------------------------------------------------------ browsers

    def subscribe(self):
        """Register a browser. Returns (subscriber, first event), taken under
        one lock so no change falls between the snapshot and the stream."""
        with self.lock:
            sub = Subscriber()
            self.subscribers.add(sub)
            return sub, ('init', json.dumps(self._snapshot(), separators=(',', ':')))

    def unsubscribe(self, sub):
        with self.lock:
            self.subscribers.discard(sub)

    def _snapshot(self):
        return {'status': self.status,
                'layout': self.layout.layout if self.layout else None,
                'values': {str(k): v for k, v in self.layout.values.items()} if self.layout else {}}

    def _publish(self, event, data):
        """Call with self.lock held."""
        item = (event, json.dumps(data, separators=(',', ':')))
        for sub in list(self.subscribers):
            if not sub.put(item):
                # a browser that stopped reading: drop it, it will reconnect and resync
                self.subscribers.discard(sub)
                with sub.q.mutex:
                    sub.q.queue.clear()
                sub.put(None)

    def _set_status(self, **changes):
        with self.lock:
            status = dict(self.status, **changes)
            if status != self.status:
                self.status = status
                self._publish('status', self.status)

    # ------------------------------------------------------------ writes

    def set(self, changes, source=None):
        """Apply changes from a browser: [(param_id, normalized value)].
        Returns 'ok', 'offline' or 'noaccess'. Only controls in the layout
        can be written, and every value is clamped to the control's range."""
        with self.lock:
            if self.status['state'] != 'online' or self.layout is None:
                return 'offline'
            if self.status['access'] == 'none':
                return 'noaccess'
            applied = {}
            for pid, value in changes:
                curve = self.layout.curves.get(pid)
                if curve is None:
                    continue
                try:
                    value = round(curve.clean(value), 5)
                except (TypeError, ValueError):
                    continue
                self.layout.values[pid] = value
                self._pending[pid] = value
                applied[str(pid)] = value
                self._count('page', pid, value)
            if applied:
                self._publish('set', {'v': applied, 'src': source})
                self._wake.set()
        return 'ok'

    # ------------------------------------------------------------ what changed, for the log

    @staticmethod
    def _no_changes():
        return {'page': collections.OrderedDict(), 'mixer': collections.OrderedDict()}

    def _count(self, side, pid, value):
        """Note one change made by `side`. Call with the lock held."""
        entry = self._changes[side].setdefault(pid, [0, value])
        entry[0] += 1
        entry[1] = value

    def _hear(self, pid, value):
        """Note a value the mixer reported for a parameter the page does not
        use. Call with the lock held."""
        entry = self._heard.setdefault(pid, [0, []])
        entry[0] += 1
        values = entry[1]
        if len(values) <= HEARD_VALUES and (not values or values[-1] != value):
            values.append(value)

    def _heard_line(self):
        """The log line for what was heard since the last one, or None. Call
        with the lock held.

        This is how a control the page does not have yet gets worked out:
        someone uses it on the mixer, and the log then holds its number, its
        name in the mixer's settings and the values the mixer gave it, as
        they came. A parameter that never stops changing is named in
        HEARD_LINES lines and then left out, so that it cannot fill the log."""
        heard, self._heard = self._heard, collections.OrderedDict()
        names = self.layout.names if self.layout is not None else {}
        parts, left_out = [], 0
        for pid, (_, values) in heard.items():
            if self._heard_lines[pid] >= HEARD_LINES or len(parts) >= CHANGES_SHOWN:
                left_out += 1
                continue
            self._heard_lines[pid] += 1
            top, section, name = names.get(pid, ('?', '?', '?'))
            if model.value_stays_private(top, name):
                shown = 'not logged'
            else:
                shown = ' -> '.join('%g' % v for v in values[:HEARD_VALUES])
                if len(values) > HEARD_VALUES:
                    shown += ' ...'
            if self._heard_lines[pid] == HEARD_LINES:
                shown += ' (changes often: not listed again)'
            parts.append('%d %s > %s > %s = %s' % (pid, top, section, name, shown))
        if not parts:
            return None
        return 'heard from the mixer, not used by the page: %s%s' % (
            '; '.join(parts), ' and %d more' % left_out if left_out else '')

    def _tell_changes(self):
        """One log line for each side that changed something since the last
        call: how many changes, to which controls, and where each ended.

        A line for every step of a moving fader would bury the rest of the
        log. Controls are given by their number in the mixer's settings and
        values on the mixer's own scale of 0 to 1, so that a line can be
        held against a settings file saved with --dump-config. What came
        from the mixer is given as it came, before the bridge fitted it to
        the control: a switch reported as 0.7 is logged as 0.7.

        A further line tells what the mixer reported for parameters the page
        does not use; see _heard_line."""
        heard = None
        with self.lock:
            if self._heard:
                try:
                    heard = self._heard_line()
                except Exception:           # for the log only, as below
                    self._heard = collections.OrderedDict()
                    log.debug('could not tell what was heard', exc_info=True)
            if not (self._changes['page'] or self._changes['mixer']):
                changes = None
            else:
                changes, self._changes = self._changes, self._no_changes()
        if heard:
            log.debug('%s', heard)
        if changes is None:
            return
        try:
            for side in ('page', 'mixer'):
                controls = changes[side]
                if not controls:
                    continue
                total = sum(count for count, _ in controls.values())
                shown = ', '.join('%d=%g' % (pid, value)
                                  for pid, (_, value) in list(controls.items())[:CHANGES_SHOWN])
                more = len(controls) - CHANGES_SHOWN
                log.debug('from the %s: %d change%s to %d control%s, ending at %s%s', side,
                          total, '' if total == 1 else 's', len(controls), '' if len(controls) == 1 else 's',
                          shown, ' and %d more' % more if more > 0 else '')
        except Exception:                   # this is for the log only: never let it end a session
            log.debug('could not sum up the changes', exc_info=True)

    def reconnect(self):
        """Drop the session; the run loop connects again and reloads everything."""
        self._next_scan, self._scan_pause = 0.0, SCAN_PAUSE      # someone is waiting: look properly
        self._kick.set()
        self._close_socket()

    def stop(self, wait=0):
        """End the session and the thread. With `wait`, give the thread that
        many seconds to finish before returning."""
        self._stop.set()
        self._kick.set()
        self._close_socket()
        if wait and self.is_alive() and threading.current_thread() is not self._thread:
            self.join(wait)

    def close_subscribers(self):
        """End every browser's event stream."""
        with self.lock:
            subs, self.subscribers = list(self.subscribers), set()
        for sub in subs:
            if not sub.put(None):
                with sub.q.mutex:
                    sub.q.queue.clear()
                sub.put(None)

    def debug_info(self):
        with self.lock:
            d = self.debug
            return {'status': self.status,
                    'poll_replies': d['poll_replies'], 'last_poll_reply': d['poll_reply'],
                    'messages': {'%d.%d' % k: v for k, v in d['messages'].items()},
                    'unknown_param_updates': dict(d['unknown_ids'].most_common(40)),
                    'sets_sent': d['sets_sent'],
                    'controls': len(self.layout.curves) if self.layout else 0,
                    'skipped_controls': self.layout.skipped[:40] if self.layout else []}

    # ------------------------------------------------------------ session

    def run(self):
        while not self._stop.is_set():
            target = None
            try:
                target = self._find()
                if target and target[1]:
                    self._last_port = target[1]
                    self._noted.clear()
                    self._session(*target)
                elif not target:
                    self._set_status(state='searching', detail='')
                target = target if target and target[1] else None
            except (OSError, P.ProtocolError, zlib.error, model.ET.ParseError) as e:
                if self._sock is None and isinstance(e, OSError):
                    log.info('mixer session closed on request')     # reconnect() or stop()
                    self._set_status(state='searching', detail='')
                else:
                    log.warning('mixer link: %s', e)
                    self._set_status(state='searching', detail=str(e))
            except Exception:      # a bug must not end the link for good
                log.exception('mixer link failed')
                self._set_status(state='searching', detail='internal error, see the bridge log')
            finally:
                self._close_socket()
                with self.lock:
                    self._pending.clear()
            if not self._stop.is_set():
                self._kick.wait(RETRY_DELAY if target else 1.0)
                self._kick.clear()

    def _find(self):
        """Where the mixer is: (ip, port); (ip, None) when only its address is
        known so far; None when there is nothing to go on."""
        if self.host and self.port:
            return self.host, self.port
        found = discover.browse()
        host = self.host
        if host:
            for m in found:
                if m['ip'] == host:
                    return host, m['port']
        elif found:
            if len(found) > 1:
                log.info('several mixers answered, using the first: %s', found)
            return found[0]['ip'], found[0]['port']
        else:
            host = self.fallback_host
            if not host:
                return None

        # No answer to the question put to everyone (always the case on an iPad, where an app may
        # not send it). Put it to the device at that address alone.
        for mixer in discover.ask(host):
            self._note('the mixer at %s says its control port is %d' % (host, mixer['port']))
            self._next_scan, self._scan_pause = 0.0, SCAN_PAUSE
            return host, mixer['port']
        self._note('%s did not answer when asked for its mixer service (mDNS)' % host)

        # Still nothing: connect to its ports until one greets like a mixer.
        known = tuple(dict.fromkeys(p for p in (self._last_port,) + discover.KNOWN_PORTS if p))
        scan = time.monotonic() >= self._next_scan
        shown = [None]

        def progress(done, total):
            percent = done * 100 // max(total, 1)
            if percent != shown[0]:
                shown[0] = percent
                self._set_status(state='searching', detail='the mixer did not say where its control port is. '
                                 'Searching the ports of %s: %d%%' % (host, percent))

        port, reason = discover.find_port(host, known=known, scan=scan, scan_range=self.scan_range,
                                          wide=bool(self.host), stop=self._stop, progress=progress,
                                          note=self._note)
        if port:
            self._next_scan, self._scan_pause = 0.0, SCAN_PAUSE
            return host, port
        if self._stop.is_set():
            return host, None
        if reason == 'no route':
            detail = ('this device cannot connect to %s at all. Is Wi-Fi on? On an iPad, also check Settings, '
                      'Privacy & Security, Local Network: a-Shell has to be switched on there' % host)
            self._set_status(state='searching', detail=detail)
            return host, None
        if scan and reason in ('silent', 'not found'):      # a long search for nothing: not again right away
            self._next_scan = time.monotonic() + self._scan_pause
            self._scan_pause = min(self._scan_pause * 2, SCAN_PAUSE_MAX)
        if reason in ('unreachable', 'silent'):
            if self.host:
                detail = 'nothing answers at %s. Is the mixer on, and is this device on the same network?' % host
            else:
                detail = 'nothing answers at %s. Is this device on the mixer\'s Wi-Fi?' % host
        else:
            detail = 'no TouchMix found at %s' % host
            if not self.host:
                detail += '. If the mixer has joined another network, start again with --host and its address there'
        self._set_status(state='searching', detail=detail)
        return host, None

    def _note(self, text):
        """Log a finding of the search, but not each of the many times it is found again."""
        now = time.monotonic()
        if now - self._noted.get(text, -NOTE_AGAIN) >= NOTE_AGAIN:
            self._noted[text] = now
            log.info('%s', text)

    def _close_socket(self):
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()

    def _send(self, sock, data):
        with self._send_lock:
            sock.sendall(data)

    def _session(self, ip, port):
        log.info('connecting to the mixer at %s:%d', ip, port)
        self._set_status(state='connecting', detail='')
        sock = socket.create_connection((ip, port), timeout=5.0)
        self._sock = sock
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)

        self._poll_seen = False
        splitter = P.Splitter()
        backlog = []
        while not backlog:                       # the mixer greets first
            data = sock.recv(65536)
            if not data:
                raise P.ProtocolError('the mixer closed the connection before greeting')
            backlog = splitter.feed(data)
        kind, payload = backlog.pop(0)
        if kind != P.HELLO:
            raise P.ProtocolError('expected a greeting, got message type %d.%d' % kind)
        mixer_name, product = P.parse_hello(payload)
        log.info('mixer "%s" (%s) answered', mixer_name, product)
        self._send(sock, P.hello(self.client_name, product + '-AndroidTablet'))

        with self.lock:
            self.layout = None
            self._pending.clear()
            self.status = dict(self.status, state='syncing', access='unknown', accessList=[], detail='',
                               mixer={'name': mixer_name, 'model': product, 'ip': ip, 'firmware': ''})
            self._publish('init', self._snapshot())

        closed = threading.Event()
        writer = threading.Thread(target=self._writer, args=(sock, closed), name='mixer-writer', daemon=True)
        writer.start()
        files = {'name': None, 'buf': None}
        started = last_data = time.monotonic()
        sock.settimeout(1.0)
        try:
            while not self._stop.is_set():
                for kind, payload in backlog:
                    self._handle(kind, payload, files)
                backlog = []
                now = time.monotonic()
                if self.layout is None and now - started > SYNC_TIMEOUT:
                    raise P.ProtocolError('the mixer did not send its settings; '
                                          'another session from this computer may still be open')
                if self._poll_seen and now - last_data > SILENCE_TIMEOUT:
                    raise P.ProtocolError('the mixer stopped answering')
                try:
                    data = sock.recv(65536)
                except socket.timeout:
                    continue
                if not data:
                    raise P.ProtocolError('the mixer closed the connection')
                last_data = time.monotonic()
                backlog = splitter.feed(data)
        finally:
            closed.set()
            self._wake.set()
            try:
                sock.shutdown(socket.SHUT_RDWR)      # frees a writer stuck in a send
            except OSError:
                pass
            writer.join(2.0)
            self._tell_changes()

    def _writer(self, sock, closed):
        """Sends polls and queued parameter changes. Changes to the same
        control are merged, and each message stays small (see MAX_ENTRIES)."""
        seq, next_poll, last_set = 1, 0.0, 0.0
        next_told = time.monotonic() + CHANGES_EVERY
        try:
            while not closed.is_set():
                self._wake.wait(0.02)
                self._wake.clear()
                now = time.monotonic()
                if now >= next_told:
                    self._tell_changes()
                    next_told = now + CHANGES_EVERY
                if now - last_set >= SET_INTERVAL:
                    with self.lock:
                        batch = []
                        while self._pending and len(batch) < P.MAX_ENTRIES:
                            batch.append(self._pending.popitem(last=False))
                    if batch:
                        self._send(sock, P.param_set(batch))
                        self.debug['sets_sent'] += 1
                        last_set = now
                if now >= next_poll:
                    self._send(sock, P.poll(seq))
                    seq += 1
                    next_poll = now + POLL_INTERVAL
        except OSError:
            pass
        finally:
            try:
                sock.shutdown(socket.SHUT_RDWR)      # wakes the reader if it is still waiting
            except OSError:
                pass

    # ------------------------------------------------------------ incoming

    def _handle(self, kind, payload, files):
        self.debug['messages'][kind] += 1
        if kind == P.PARAM_SET:
            self._incoming([(pid, value) for pid, _tag, value in P.parse_param_set(payload)])
        elif kind == P.STATUS:
            self._incoming([P.parse_status(payload)])
        elif kind == P.POLL_RESP:
            _, values = P.parse_poll_reply(payload)
            self._poll_seen = True
            self.debug['poll_replies'] += 1
            self.debug['poll_reply'] = [round(v, 4) for v in values]
        elif kind == P.FILE:
            self._file_chunk(payload, files)

    def _incoming(self, updates):
        with self.lock:
            if self.layout is None:
                return
            changed = {}
            for pid, value in updates:
                curve = self.layout.curves.get(pid) or self.layout.shown.get(pid)
                if curve is None:
                    self.debug['unknown_ids'][pid] += 1
                    self._hear(pid, value)
                    continue
                if pid in self._pending:
                    continue                       # a newer local change is about to be sent
                raw = value
                try:
                    value = round(curve.clean(value), 5)
                except (TypeError, ValueError):
                    continue
                self.layout.values[pid] = value
                changed[str(pid)] = value
                self._count('mixer', pid, raw)     # the log gets it as the mixer sent it
            if changed:
                self._publish('set', {'v': changed, 'src': None})

    def _file_chunk(self, payload, files):
        offset, data = P.parse_file_chunk(payload)
        if offset == P.FILE_START:
            files['name'] = data.decode('ascii', 'replace')
            files['buf'] = bytearray()
        elif files['buf'] is None:
            return
        elif offset == P.FILE_END:
            name, raw = files['name'], bytes(files['buf'])
            files['name'] = files['buf'] = None
            try:
                inflater = zlib.decompressobj()
                raw = inflater.decompress(raw, MAX_FILE)
            except zlib.error:
                pass                               # not compressed after all
            if CONFIG_FILE.search(name):
                self._load_config(raw)
            elif name.endswith(SETTINGS_SUFFIX):
                self._load_access(raw)
        else:
            end = offset + len(data)
            if end > MAX_FILE:
                raise P.ProtocolError('file from the mixer is implausibly large')
            buf = files['buf']
            if end > len(buf):
                buf.extend(b'\0' * (end - len(buf)))
            buf[offset:end] = data

    def _load_config(self, xml_bytes):
        version, params = model.parse_config(xml_bytes)
        layout = model.build(version, params)
        if self.dump_config:
            with open(self.dump_config, 'wb') as f:
                f.write(model.redact_config(xml_bytes))
            log.info('config written to %s (passwords removed)', self.dump_config)
        log.info('mixer settings loaded: firmware %s, %d channels, %d controls',
                 version, len(layout.layout['channels']), len(layout.curves))
        if layout.skipped:
            log.warning('%d controls left out because their stored value could not be read, e.g. %s',
                        len(layout.skipped), layout.skipped[0])
        with self.lock:
            self.layout = layout
            self._pending.clear()
            self._heard.clear()
            self._heard_lines.clear()
            mixer = dict(self.status['mixer'] or {}, firmware=version)
            if layout.layout['mixer']['name']:
                mixer['name'] = layout.layout['mixer']['name']
            self.status = dict(self.status, state='online', mixer=mixer, detail='')
            self._publish('init', self._snapshot())

    def _load_access(self, xml_bytes):
        try:
            flags = model.parse_access(xml_bytes)
        except model.ET.ParseError:
            return
        allowed = [name for name, on in flags.items() if on]
        access = 'all' if flags.get('All') else 'partial' if allowed else 'none'
        log.info('access granted by the mixer to "%s": %s', self.client_name,
                 ', '.join(allowed) if allowed else 'NONE (changes will be ignored until it is allowed on the mixer)')
        self._set_status(access=access, accessList=allowed)
