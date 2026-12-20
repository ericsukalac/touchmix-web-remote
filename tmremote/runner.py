"""Keeps the bridge running, and takes it down in one piece.

Written with a-Shell on iOS in mind, where a command is a thread inside the
app and not a process of its own:

* Ctrl-C there cancels the command's main thread. Python gets no
  KeyboardInterrupt and never shuts down, so every other thread would carry
  on unseen, still holding the mixer connection, and the next start of Python
  in the same app fails ("failed to read thread state"). Two defences:
  keep_main_thread() asks not to be cancelled, so that Ctrl-C arrives as an
  ordinary KeyboardInterrupt; and should the main loop stop all the same, the
  Lifeline notices and stops the rest.
* iOS freezes an app that is not on screen and takes its listening sockets
  away without telling it. The main loop notices the gap in time and has each
  part check itself.
"""
import logging
import platform
import signal
import sys
import threading
import time

log = logging.getLogger('tmremote')

TICK = 0.25             # period of the main loop
CHECK_EVERY = 5.0       # how often the listening sockets are tested
FROZEN_AFTER = 3.0      # a tick that took this long means the whole process stood still
ORPHANED_AFTER = 5.0    # main loop silent for this long: it is gone


def on_ios():
    return sys.platform == 'ios' or (sys.platform == 'darwin' and platform.machine().startswith(('iPad', 'iPhone')))


def keep_main_thread():
    """Switch thread cancellation off for the calling thread, on iOS only.

    a-Shell handles Ctrl-C by calling the program's SIGINT handler and then
    cancelling the command's thread. Python's handler only makes a note for
    the main thread to raise KeyboardInterrupt; the cancellation gets there
    first and the thread is gone. Without the cancellation, the note is acted
    on at the next turn of the main loop. Returns True if it was switched off."""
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


def run(stop, link, web, demo=None, on_start=None, on_tick=None):
    """Blocks until `stop` is set or Ctrl-C arrives. Then stops every part and
    waits for its threads, so that nothing is left running behind.

    `on_start` runs once before the loop and `on_tick` on every turn of it,
    both on the calling thread."""
    once = threading.Lock()
    state = {'down': False}

    def shutdown():
        with once:
            if state['down']:
                return
            state['down'] = True
        stop.set()
        web.stop()
        link.stop(wait=3.0)
        if demo is not None:
            demo.close()
        log.debug('bridge stopped')

    life = Lifeline(shutdown, patience=ORPHANED_AFTER)
    try:
        log.debug('thread cancellation switched off: %s', keep_main_thread())
        if on_start is not None:
            on_start()
        life.start()
        last = time.time()
        next_check = time.monotonic() + CHECK_EVERY
        while not stop.wait(TICK):
            life.beat()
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
            if on_tick is not None:
                on_tick()
    except KeyboardInterrupt:
        pass
    finally:
        life.release()
        shutdown()
        if life.is_alive():
            life.join(2.0)
