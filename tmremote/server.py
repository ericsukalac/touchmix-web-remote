"""HTTP side of the bridge: serves the web UI and relays between browsers and
the mixer link.

    GET  /                the UI
    GET  /api/events      server-sent events: init, set, status, ping
    POST /api/set         {"cid": "...", "changes": [[param_id, value], ...]}
    POST /api/reconnect   drop the mixer session and load everything again
    GET  /api/debug       link counters and the last raw poll reply
"""
import json
import logging
import pkgutil
import queue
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
PING_SECONDS = 10


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'tmremote'

    def log_message(self, fmt, *args):
        log.debug('http %s %s', self.address_string(), fmt % args)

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
                    item = sub.q.get(timeout=PING_SECONDS)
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

    def __init__(self, address, link):
        super().__init__(address, Handler)
        self.link = link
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

    def handle_error(self, request, client_address):
        log.debug('http connection from %s ended with an error', client_address, exc_info=True)


class WebUI:
    """Keeps the web server up. iOS takes a suspended app's sockets away, so
    after the iPad comes back from another app the listening socket can be
    dead; when that happens it is opened again on the same port."""

    def __init__(self, bind, port, link):
        self.bind, self.link = bind, link
        self.server = Server((bind, port), link)       # raises OSError if the port is taken
        self.port = self.server.server_address[1]
        self._stopped = threading.Event()

    def serve_forever(self):
        while not self._stopped.is_set():
            try:
                self.server.serve_forever(poll_interval=0.25)
            except (ListenerBroken, OSError, ValueError):
                log.warning('web server socket lost, opening it again')
            self.server.server_close()
            while not self._stopped.is_set():
                try:
                    self.server = Server((self.bind, self.port), self.link)
                    break
                except OSError as e:
                    log.debug('cannot reopen port %d yet: %s', self.port, e)
                    self._stopped.wait(0.5)

    def stop(self):
        self._stopped.set()
        # shutdown() waits for a running serve_forever and would wait forever without one
        t = threading.Thread(target=self.server.shutdown, daemon=True)
        t.start()
        t.join(2.0)
        self.server.server_close()
