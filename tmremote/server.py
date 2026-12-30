"""HTTP side of the bridge: serves the web UI and relays between browsers and
the mixer link.

    GET  /                the UI
    GET  /api/events      server-sent events: init, set, status, meters, clips, ping
    POST /api/set         {"cid": "...", "changes": [[param_id, value], ...]}
    POST /api/clips       {"clear": "all"} or {"clear": ["in1", ...]}: put clip lights out
    POST /api/view        {"cid": "...", "keys": ["in1", ...]}: the channels this page shows now
    POST /api/reconnect   drop the mixer session and load everything again
    GET  /api/debug       link counters, meter levels and the last raw poll reply
"""
import json
import logging
import pkgutil
import queue
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

log = logging.getLogger('tmremote')

STATIC = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/index.html': ('index.html', 'text/html; charset=utf-8'),
    '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
    '/style.css': ('style.css', 'text/css; charset=utf-8'),
    '/manifest.json': ('manifest.json', 'application/manifest+json'),
    '/icon.png': ('icon.png', 'image/png'),
}
MAX_BODY = 64 * 1024
MAX_CHANGES = 256
MAX_KEYS = 128
PING_SECONDS = 10


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'tmremote'

    def log_message(self, fmt, *args):
        log.debug('http %s %s', self.address_string(), fmt % args)

    def log_request(self, code='-', size='-'):
        # A moving fader sends a request for every step. The link sums the changes up for the
        # log instead (MixerLink._tell_changes); only requests that were turned down are listed.
        if getattr(self, 'command', None) == 'POST' and str(getattr(code, 'value', code)) == '200' \
                and urlsplit(getattr(self, 'path', '')).path in ('/api/set', '/api/view'):
            return                          # a page also says what it shows every few seconds
        super().log_request(code, size)

    # ------------------------------------------------------------ helpers

    def _send(self, code, body, ctype='application/json', extra=()):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, separators=(',', ':')).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        for key, value in extra:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _same_origin(self):
        """Refuse writes that another web site made this browser send.
        A page from elsewhere cannot set this content type without asking
        first (which is never granted), and its Origin gives it away."""
        if (self.headers.get('Content-Type') or '').split(';')[0].strip().lower() != 'application/json':
            return False
        origin = self.headers.get('Origin')
        if origin and urlsplit(origin).netloc != (self.headers.get('Host') or ''):
            return False
        return True

    # ------------------------------------------------------------ routes

    def do_GET(self):
        path = urlsplit(self.path).path
        link = self.server.link
        if path in STATIC:
            name, ctype = STATIC[path]
            if name == 'index.html':
                self.server.shared.page_hits += 1
            try:
                # through the package loader, so it also works from the single-file build
                self._send(200, pkgutil.get_data(__package__, 'web/' + name), ctype)
            except OSError:
                self._send(404, {'error': 'not found'})
        elif path == '/api/events':
            self._events(link)
        elif path == '/api/debug':
            self._send(200, link.debug_info())
        else:
            self._send(404, {'error': 'not found'})

    def do_POST(self):
        path = urlsplit(self.path).path
        link = self.server.link
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY:
            self.close_connection = True
            return self._send(413, {'error': 'too large'})
        raw = self.rfile.read(length) if length else b''
        if not self._same_origin():
            return self._send(403, {'error': 'forbidden'})

        if path == '/api/reconnect':
            link.reconnect()
            return self._send(200, {'ok': True})
        if path == '/api/clips':
            try:
                clear = json.loads(raw.decode('utf-8'))['clear']
                if clear != 'all' and not (isinstance(clear, list) and all(isinstance(key, str) for key in clear)):
                    raise ValueError('neither "all" nor a list of channels')
            except (ValueError, TypeError, KeyError, UnicodeDecodeError):
                return self._send(400, {'error': 'bad request'})
            # the page's own lights, kept by the bridge: nothing goes to the mixer, so no access is needed
            return self._send(200, {'ok': True, 'cleared': link.clear_clips(None if clear == 'all' else clear)})
        if path == '/api/view':
            try:
                body = json.loads(raw.decode('utf-8'))
                page, keys = body['cid'], body['keys']
                if not (isinstance(page, str) and 0 < len(page) <= 40 and isinstance(keys, list)
                        and len(keys) <= MAX_KEYS and all(isinstance(key, str) for key in keys)):
                    raise ValueError('neither a page nor a list of channels')
            except (ValueError, TypeError, KeyError, UnicodeDecodeError):
                return self._send(400, {'error': 'bad request'})
            # what the page shows decides which levels are asked for most often; nothing is written
            return self._send(200, {'ok': True, 'keys': link.set_view(page, keys)})
        if path != '/api/set':
            return self._send(404, {'error': 'not found'})
        try:
            body = json.loads(raw.decode('utf-8'))
            changes = [(int(pid), float(value)) for pid, value in body['changes'][:MAX_CHANGES]]
            source = str(body.get('cid') or '')[:40] or None
        except (ValueError, TypeError, KeyError, UnicodeDecodeError):
            return self._send(400, {'error': 'bad request'})
        result = link.set(changes, source)
        if result == 'ok':
            self._send(200, {'ok': True})
        else:
            self._send(409, {'error': result})

    def _events(self, link):
        sub, first = link.subscribe()
        try:
            self.connection.settimeout(30)
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Accel-Buffering', 'no')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.close_connection = True
            item = first
            while item is not None:
                event, data = item
                self.wfile.write(('event: %s\ndata: %s\n\n' % (event, data)).encode('utf-8'))
                self.wfile.flush()
                try:
                    item = sub.get(timeout=PING_SECONDS)
                except queue.Empty:
                    item = ('ping', '{}')
        except OSError:
            pass                    # the browser went away
        finally:
            link.unsubscribe(sub)


class ListenerBroken(Exception):
    """The listening socket stopped working and has to be opened again."""


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, link, shared):
        super().__init__(address, Handler)
        self.link = link
        self.shared = shared            # the WebUI: what outlives one listening socket
        self._accept_failures = 0

    def get_request(self):
        try:
            request = super().get_request()
        except OSError:
            # The stock server ignores this and tries again at once, forever.
            self._accept_failures += 1
            if self._accept_failures >= 20:
                raise ListenerBroken()
            time.sleep(0.05)
            raise
        self._accept_failures = 0
        return request

    def process_request(self, request, client_address):
        # as the stock threading server, but the thread and its connection are kept track of
        thread = threading.Thread(target=self._work, args=(request, client_address), name='http', daemon=True)
        self.shared.track(thread, request)
        thread.start()

    def _work(self, request, client_address):
        try:
            self.process_request_thread(request, client_address)
        finally:
            self.shared.untrack(threading.current_thread(), request)

    def handle_error(self, request, client_address):
        log.debug('http connection from %s ended with an error', client_address, exc_info=True)


class WebUI:
    """The web server, kept alive and stoppable.

    iOS takes a frozen app's sockets away, so after the iPad comes back from
    another app the listening socket can be dead. Sometimes that shows as an
    error on it and sometimes not at all, which is why check() also tests it
    from the outside. Either way it is opened again on the same port."""

    def __init__(self, bind, port, link):
        self.bind, self.link = bind, link
        self.page_hits = 0                              # times the page itself was fetched
        self._lock = threading.Lock()
        self._threads, self._conns = set(), set()
        self._stopped = threading.Event()
        self._serving = threading.Event()
        self._thread = None
        self.server = Server((bind, port), link, self)  # raises OSError if the port is taken
        self.port = self.server.server_address[1]

    def track(self, thread, conn):
        with self._lock:
            self._threads.add(thread)
            self._conns.add(conn)

    def untrack(self, thread, conn):
        with self._lock:
            self._threads.discard(thread)
            self._conns.discard(conn)

    def start(self):
        """Serve in a thread of its own."""
        self._thread = threading.Thread(target=self.serve_forever, name='web', daemon=True)
        self._thread.start()

    def serve_forever(self):
        while not self._stopped.is_set():
            self._serving.set()
            try:
                self.server.serve_forever(poll_interval=0.25)
            except (ListenerBroken, OSError, ValueError):
                log.warning('web server socket lost, opening it again')
            finally:
                self._serving.clear()
            self.server.server_close()
            while not self._stopped.is_set():
                try:
                    self.server = Server((self.bind, self.port), self.link, self)
                    break
                except OSError as e:
                    log.debug('cannot reopen port %d yet: %s', self.port, e)
                    self._stopped.wait(0.5)

    def _interrupt(self):
        """Make a running serve_forever return."""
        if self._serving.is_set():
            # shutdown() waits for the serving loop; never wait on it without a limit
            helper = threading.Thread(target=self.server.shutdown, name='web-shutdown', daemon=True)
            helper.start()
            helper.join(2.0)

    def check(self):
        """True if the page can be reached. If not, the listening socket is
        replaced by a new one."""
        if self._stopped.is_set():
            return False
        host = '127.0.0.1' if self.bind in ('', '0.0.0.0') else self.bind
        try:
            socket.create_connection((host, self.port), timeout=1.0).close()
            return True
        except OSError:
            log.warning('the web server does not answer on port %d, opening it again', self.port)
            self._interrupt()
            return False

    def stop(self):
        """Stop serving, end every open connection and wait for the threads."""
        self._stopped.set()
        self._interrupt()
        self.link.close_subscribers()                 # ends the event streams
        with self._lock:
            conns, threads = list(self._conns), list(self._threads)
        for conn in conns:
            try:
                conn.shutdown(socket.SHUT_RDWR)       # ends connections that sit idle
            except OSError:
                pass
        deadline = time.monotonic() + 2.0
        me = threading.current_thread()
        for thread in threads + [self._thread]:
            if thread is not None and thread is not me:
                thread.join(max(0.0, deadline - time.monotonic()))
        self.server.server_close()
