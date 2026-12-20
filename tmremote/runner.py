"""Keeps the bridge running, and takes it down in one piece.

Written with a-Shell on iOS in mind, where a command is a thread inside the
app and not a process of its own:

* Ctrl-C there cancels the command's main thread. Python gets no
  KeyboardInterrupt and never shuts down, so every other thread would carry
  on unseen, still holding the mixer connection, and the next start of Python
  in the same app fails ("failed to read thread state"). keep_main_thread()
  asks not to be cancelled; and should the main loop stop all the same, the
  Lifeline notices and stops the rest.
* With the cancellation off, Ctrl-C did nothing at all on a real iPad
  (0.1.3): the KeyboardInterrupt that a-Shell's source led one to expect did
  not come. Why is not known. So stopping does not depend on it: a line
  typed in the terminal reaches the program (Typed), and `q` is the way to
  stop. CtrlC is a second way to notice Ctrl-C, and the log says which of
  the ways worked.
* The page is shown in a-Shell's own browser, which covers the terminal.
  Going back to the terminal is easy, going forward to the page again is
  not, so a typed line also asks for the page to be shown again.
* iOS freezes an app that is not on screen and takes its listening sockets
  away without telling it. The main loop notices the gap in time and has each
  part check itself.
"""
import logging
import os
import platform
import select
import signal
import stat
import sys
import threading
import time

log = logging.getLogger('tmremote')

TICK = 0.25             # period of the main loop
CHECK_EVERY = 5.0       # how often the listening sockets are tested
FROZEN_AFTER = 3.0      # a tick that took this long means the whole process stood still
ORPHANED_AFTER = 5.0    # main loop silent for this long: it is gone
MAX_TYPED = 200         # characters kept of a line that was typed and not entered yet


def on_ios():
    return sys.platform == 'ios' or (sys.platform == 'darwin' and platform.machine().startswith(('iPad', 'iPhone')))


def keep_main_thread():
    """Switch thread cancellation off for the calling thread, on iOS only.

    a-Shell handles Ctrl-C by calling the program's SIGINT handler and then
    cancelling the command's thread. Python's handler only makes a note for
    the main thread to raise KeyboardInterrupt; the cancellation gets there
    first and the thread is gone. Without the cancellation the thread stays,
    which is what matters; the KeyboardInterrupt that should then follow has
    not been seen on a real iPad (see the top of this file).
    Returns True if it was switched off."""
    if not on_ios() or threading.current_thread() is not threading.main_thread():
        return False
    if signal.getsignal(signal.SIGINT) is not signal.default_int_handler:
        return False        # no KeyboardInterrupt would come: better to stay cancellable
    try:
        import ctypes
        cancel_disable = 0                      # PTHREAD_CANCEL_DISABLE on Apple systems
        previous = ctypes.c_int(0)
        return ctypes.CDLL(None).pthread_setcancelstate(cancel_disable, ctypes.byref(previous)) == 0
    except Exception:
        return False


class Lifeline:
    """Calls `on_orphaned` once, from a thread of its own, if beat() stops
    being called."""

    def __init__(self, on_orphaned, patience=ORPHANED_AFTER, interval=0.5):
        self._thread = threading.Thread(target=self._watch, name='lifeline', daemon=True)
        self.on_orphaned = on_orphaned
        self.interval = interval
        self.limit = max(2, int(round(patience / interval)))
        self._beats = 0
        self._released = threading.Event()

    def beat(self):
        self._beats += 1

    def release(self):
        """The main loop is ending in the normal way."""
        self._released.set()

    def start(self):
        self._thread.start()

    def is_alive(self):
        return self._thread.is_alive()

    def join(self, timeout=None):
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout)

    def _watch(self):
        seen, misses = self._beats, 0
        while not self._released.wait(self.interval):
            if self._beats != seen:
                seen, misses = self._beats, 0
                continue
            # Counted in this thread's own ticks, not by the clock: when the whole process is
            # frozen (iOS, a closed laptop) this thread stands still too, and that is no death.
            misses += 1
            if misses >= self.limit:
                log.warning('the main loop has stopped; shutting the bridge down')
                try:
                    self.on_orphaned()
                except Exception:
                    log.exception('shutting down after losing the main loop failed')
                return


class Typed:
    """Lines typed in the terminal while the bridge runs.

    Looked at from the main loop and never waited for. A thread left waiting
    for the keyboard could not be stopped, and in a-Shell, where the next
    command gets its input from the same place, it would take the first line
    typed to that command. a-Shell hands a line over when Return is pressed."""

    def __init__(self, stream):
        self._buf = b''
        self._after_cr = False
        try:
            self._fd = stream.fileno()
            self._kind = stat.S_IFMT(os.fstat(self._fd).st_mode)
        except Exception:                   # whatever is wrong with it: the bridge runs without
            self._fd = None                 # no keyboard to read: there are never any lines

    def lines(self):
        """The lines entered since the last call, without their line ends.
        Ctrl-C that arrives as a character comes back as a line of its own,
        '\x03', and drops what was typed before it and not entered."""
        for _ in range(8):                  # a flood of input must not hold the main loop up
            if self._fd is None:
                break
            try:
                if not select.select([self._fd], [], [], 0)[0]:
                    break
                # Were the input closed behind our back, its number would pass to the next thing
                # opened, a connection of ours as likely as not. Never read from one of those.
                same = stat.S_IFMT(os.fstat(self._fd).st_mode) == self._kind
                data = os.read(self._fd, 1024) if same else b''
            except Exception:
                data = b''
            if not data:
                log.debug('nothing more can be typed to this program: its input has ended')
                self._fd = None
                break
            if self._after_cr and data.startswith(b'\n'):
                data = data[1:]             # the second half of a line end that came in two pieces
            self._after_cr = data.endswith(b'\r')
            self._buf += data.replace(b'\r\n', b'\n').replace(b'\r', b'\n')
        lines = []
        *interrupted, rest = self._buf.split(b'\x03')
        for part in interrupted:
            lines += part.split(b'\n')[:-1]
            lines.append(b'\x03')
        *entered, rest = rest.split(b'\n')
        self._buf = rest[-MAX_TYPED:]
        return [line.decode('utf-8', 'replace') for line in lines + entered]


class CtrlC:
    """A second way to notice Ctrl-C, for where no KeyboardInterrupt comes.

    Python's signal handler does two things. It leaves a note for the main
    thread, which raises KeyboardInterrupt when it gets to it; and, when it
    has been given a file descriptor, it writes the number of the signal to
    it, at once and from whichever thread the handler runs on. This reads
    the other end of that. Python itself decides whether the calling thread
    may ask for this; where it may not, pressed() is always False."""

    def __init__(self):
        self._read = self._write = None
        self._before = -1
        self.works = False
        self.problem = ''
        try:
            self._read, self._write = os.pipe()
            os.set_blocking(self._read, False)
            os.set_blocking(self._write, False)
            self._before = signal.set_wakeup_fd(self._write, warn_on_full_buffer=False)
            self.works = True
        except Exception as e:              # ValueError: not Python's main thread. Whatever it
            self.problem = str(e) or type(e).__name__       # is, the bridge runs without this.
            self._close_pipe()

    def pressed(self):
        if not self.works:
            return False
        try:
            return signal.SIGINT in os.read(self._read, 64)
        except Exception:                   # nothing written (BlockingIOError): the usual case
            return False

    def close(self):
        if self.works:
            self.works = False
            try:
                signal.set_wakeup_fd(self._before)
            except Exception:
                # Python still has the pipe's number. Leave the pipe open: closed, its number
                # goes to the next file that is opened, and a later Ctrl-C would write into that.
                return
        self._close_pipe()

    def _close_pipe(self):
        for fd in (self._read, self._write):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._read = self._write = None


def run(stop, link, web, demo=None, on_start=None, on_tick=None, typed=None, on_line=None):
    """Blocks until `stop` is set or Ctrl-C arrives. Then stops every part and
    waits for its threads, so that nothing is left running behind. Returns
    'ctrl-c' or 'stop', whichever ended it.

    `on_start` runs once before the loop and `on_tick` on every turn of it.
    `typed` is where typed lines come from, normally sys.stdin, and each line
    is given to `on_line`. All three are called on the calling thread."""
    once = threading.Lock()
    state = {'down': False}

    def shutdown():
        # The lock is held to the end: whoever comes second waits until all is stopped. And a
        # stop that was cut short (Ctrl-C pressed again) starts over; every step can be repeated.
        with once:
            if state['down']:
                return
            stop.set()
            web.stop()
            link.stop(wait=3.0)
            if demo is not None:
                demo.close()
            state['down'] = True
            log.debug('bridge stopped')

    life = Lifeline(shutdown, patience=ORPHANED_AFTER)
    keys = Typed(typed) if typed is not None and on_line is not None else None
    ctrl_c = None
    why = 'stop'
    try:
        log.debug('thread cancellation switched off: %s', keep_main_thread())
        ctrl_c = CtrlC()
        log.debug('Ctrl-C handler: %r; second way to notice Ctrl-C: %s', signal.getsignal(signal.SIGINT),
                  'ready' if ctrl_c.works else 'not available (%s)' % ctrl_c.problem)
        if on_start is not None:
            on_start()
        life.start()
        last = time.time()
        next_check = time.monotonic() + CHECK_EVERY
        while not stop.wait(TICK):
            life.beat()
            if ctrl_c.pressed():
                log.debug('Ctrl-C (noticed the second way: no KeyboardInterrupt came of it)')
                why = 'ctrl-c'
                break
            now = time.time()
            frozen = now - last > FROZEN_AFTER
            last = now
            if frozen:
                log.info('awake again after a pause: checking the connections')
                link.reconnect()
            if frozen or time.monotonic() >= next_check:
                web.check()
                if demo is not None:
                    demo.check()
                next_check = time.monotonic() + CHECK_EVERY
                last = time.time()
            if keys is not None:
                for line in keys.lines():
                    try:
                        on_line(line)
                    except Exception:
                        log.exception('could not act on what was typed')
                    last = time.time()      # however long that took, it was not the device sleeping
            if on_tick is not None:
                on_tick()
    except KeyboardInterrupt:
        log.debug('Ctrl-C (KeyboardInterrupt)')
        why = 'ctrl-c'
    finally:
        life.release()
        for _ in range(5):
            try:
                shutdown()
                break
            except KeyboardInterrupt:       # pressed again: finish stopping all the same
                continue
        if ctrl_c is not None:
            ctrl_c.close()
        if life.is_alive():
            life.join(2.0)
    return why
