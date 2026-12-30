"""The connection to the mixer, and the state shared with the browsers.

One MixerLink holds one TCP session with the mixer (the mixer appears to
allow one per client). It keeps trying: when the mixer is switched off or the
Wi-Fi drops, it searches and reconnects on its own. Every reconnect reloads
the full state from the mixer; nothing a browser sent is ever replayed.
"""
import collections
import json
import logging
import math
import queue
import re
import socket
import threading
import time
import zlib

from . import discover, model, protocol as P
from .names import default_client_name, safe_client_name      # noqa: F401 (where they used to be)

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
ROUND_PAUSE = 10.0         # after asking every address of the network for nothing, wait this long before the next round,
ROUND_PAUSE_MAX = 60.0     # twice as long each time, up to this
NOTE_AGAIN = 600.0         # the same finding about the search is logged again after this long
CHANGES_EVERY = 2.0        # the log sums up what was changed this often, while anything changes
CHANGES_SHOWN = 8          # controls named in one such line
HEARD_VALUES = 6           # values of one unused parameter given in one line
HEARD_LINES = 30           # lines one unused parameter is named in per session; after that it is left out

METER_MAX = 100.0          # a level is 0 to 1; one far above that is no level: the reply was not read right
METER_GIVE_UP = 20         # requests for inputs 9 to 16 without one usable answer, before they stop
METER_SIGNAL = 0.5 / P.METER_SEGMENTS    # the mixer's meter lights its first segment here; less is no signal for the log
METER_LOG_EVERY = 30.0     # while there is signal, the log notes the highest levels this often
POLLS_KEPT = 64            # polls whose answer is still waited for
ODD_LOGGED = 5             # poll replies that could not be read, given in the log per session
EXTRA_MAX = 1.5            # a level asked for with --more-meters is 0 to 1; one above this is no place on a meter
EXTRA_KINDS = ('input', 'pb', 'rec', 'fx', 'bus')    # the channels --more-meters asks for, besides the inputs
EXTRA_UNSEEN = 8           # every so many of those requests, one goes to channels that no page is showing
VIEW_KEPT = 30.0           # a page says what it shows every 10 s or so; after this long it is taken to be gone
VIEWS_KEPT = 32            # pages whose view is kept
CLIP_QUIET = 0.5           # the mixer names what clips every 80 ms or so; this long without is the end of a run
NOTICE_LINES = 60          # log lines for the lists of a session's clip notices
OTHER_LOGGED = 20          # log lines for messages of one kind that the bridge has no use for, per session
EVENTS_KEPT = 2000         # events waiting for one browser; more than this and it has stopped reading


class Subscriber:
    """One browser's event stream: events, in order, and the meter levels.

    Levels do not queue up. Only the newest are kept, and they go out when
    no event is waiting, so a browser that reads slowly, or not at all for a
    while, misses levels and nothing else."""

    def __init__(self):
        self._cond = threading.Condition()
        self._events = collections.deque()
        self._levels = None          # the newest levels not sent yet, as JSON

    def put(self, item):
        """Add an event (None ends the stream). False if too many are waiting."""
        with self._cond:
            if len(self._events) >= EVENTS_KEPT:
                return False
            self._events.append(item)
            self._cond.notify()
            return True

    def put_levels(self, data):
        with self._cond:
            self._levels = data
            self._cond.notify()

    def end(self):
        """Drop what is waiting and end the stream."""
        with self._cond:
            self._events.clear()
            self._levels = None
            self._events.append(None)
            self._cond.notify()

    def get(self, timeout=None):
        """The next thing to send: an event, or else the newest levels as a
        'meters' event. Raises queue.Empty when the time is up."""
        with self._cond:
            if not self._cond.wait_for(lambda: self._events or self._levels is not None, timeout):
                raise queue.Empty
            if self._events:
                return self._events.popleft()
            data, self._levels = self._levels, None
            return 'meters', data


class Extra:
    """One more meter request (--more-meters): the entries that ask for the
    levels of some channels other than the inputs, by the numbers the mixer's
    settings file gives their blocks (see protocol.py)."""

    def __init__(self, title, channels):
        self.title = title                   # the names of the blocks, for the log
        self.channels = channels             # [(channel key, its entries)]: one entry, or two for left and right
        self.entries = [entry for _, entries in channels for entry in entries]
        self.keys = frozenset(key for key, _ in channels)
        self.asked = self.answered = 0       # in this session
        self.before = 0                      # poll replies there had been when it was first sent
        self.last = 0                        # the turn it was last sent in
        self.off = None                      # why it is no longer sent, once it is not


class MixerLink:
    """The session with the mixer, on a thread of its own.

    Deliberately not a subclass of threading.Thread: that class keeps private
    attributes whose names change between Python versions (`_stop` up to
    3.12, `_handle` in 3.13), and a subclass that happens to use one of them
    breaks on exactly those versions."""

    def __init__(self, host=None, port=None, client_name=None, dump_config=None, fallback_host=None,
                 meters=True, more_meters=False):
        """host: the mixer's address, if known. fallback_host: where to look
        when no address was given and nothing on this device's network
        answers. meters: show levels, and ask the mixer for those of inputs
        9 to 16 as well. more_meters: also ask for the levels of the other
        channels, which no real mixer has been seen to answer yet."""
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
                      'unknown_ids': collections.Counter(), 'sets_sent': 0,
                      'poll_sizes': collections.Counter(), 'poll_odd': 0, 'poll_odd_reply': None,
                      'clip_notices': 0, 'clip_notice': None, 'unasked': 0, 'unasked_reply': None}

        self.meters = bool(meters)
        self.more = self.meters and bool(more_meters)
        self.levels = {}             # channel key -> level, 0 to 1 on the mixer's meter; [left, right] for a stereo one
        self._inputs = frozenset()   # the numbers of the mixer's inputs, from its settings
        self._more_off = None        # why inputs 9 to 16 are no longer asked for, once they are not
        self._polls = {}             # sequence number -> which of P.METER_BANKS that poll asked for
        self._asked = [0, 0]         # polls sent for each bank, this session
        self._answered = [0, 0]      # and usable answers to them
        self._replies_before = 0     # poll replies there had been when inputs 9 to 16 were first asked for
        self._odd_logged = 0
        self._peaks = {}             # for the log: channel key -> [highest levels] since they were last told
        self._turn = 0               # polls sent this session,
        self._bank_turn = 0          # and those of them that asked for inputs
        self._extras = []            # the requests of --more-meters, for this session's settings
        self._extras_off = {}        # entries of such a request -> why it is not sent again in this run
        self._left_out = {}          # channel key -> why its level is not shown in this run
        self._views = {}             # page id -> (the channels it shows, when it said so)
        self._order = {}             # channel key -> its place on the page
        self._block_keys = {}        # (Type, Instance) of a block of the settings -> channel key

        self.clips = set()           # keys of the channels whose clip light is on, until a page clears it
        self._named = {}             # channel key -> when the mixer last named it in a clip notice
        self._notice = None          # the run of clip notices coming in now: first, last, count, entries
        self._notice_lines = 0
        self._unasked_logged = 0
        self._other_logged = collections.Counter()   # message kind -> log lines it has had this session

        self._pending = collections.OrderedDict()    # param_id -> value, waiting to be sent
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._kick = threading.Event()   # retry now instead of after the usual pause
        self._sock = None
        self._send_lock = threading.Lock()
        self._poll_seen = False      # this session has had a poll reply
        self._last_port = None       # where the mixer was last time
        self._last_host = None
        self._next_scan = 0.0
        self._scan_pause = SCAN_PAUSE
        self._next_round = 0.0
        self._round_pause = ROUND_PAUSE
        self._nowhere = ''           # why the last search had nothing to go on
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
                'values': {str(k): v for k, v in self.layout.values.items()} if self.layout else {},
                'metered': self._metered(), 'meters': self.levels, 'clips': self._clips_shown(),
                # with --more-meters the page is to say which strips it shows
                'view': any(extra.off is None for extra in self._extras),
                'meter': {'segments': P.METER_SEGMENTS, 'zero': P.METER_ZERO, 'db': P.METER_DB}}

    def _metered(self):
        """The channels the page draws a meter for: key -> how many bars. Call with the lock held."""
        if not self.meters or self.layout is None:
            return {}
        metered = {'main': 2} if any(ch['key'] == 'main' for ch in self.layout.layout['channels']) else {}
        for bank in self._banks():
            metered.update(('in%d' % n, 1) for n in P.METER_BANKS[bank] if n in self._inputs)
        for extra in self._extras:
            if extra.off is None:
                metered.update((key, len(entries)) for key, entries in extra.channels if key not in self._left_out)
        return metered

    def set_view(self, page, keys):
        """A page says which channels it is showing. With --more-meters the
        levels of those are asked for often, and of the others now and then.
        Returns the channels of these that the bridge knows."""
        with self.lock:
            known = frozenset(key for key in keys if key in self._order)
            self._views.pop(page, None)
            while len(self._views) >= VIEWS_KEPT:
                del self._views[min(self._views, key=lambda p: self._views[p][1])]
            self._views[page] = (known, time.monotonic())
            return sorted(known)

    def _shown(self):
        """The channels some page shows now, or None when no page has said.
        Call with the lock held."""
        now = time.monotonic()
        for page in [page for page, (_, at) in self._views.items() if now - at > VIEW_KEPT]:
            del self._views[page]
        if not self._views:
            return None
        return frozenset().union(*(keys for keys, _ in self._views.values()))

    def _publish(self, event, data):
        """Call with self.lock held."""
        item = (event, json.dumps(data, separators=(',', ':')))
        for sub in list(self.subscribers):
            if not sub.put(item):
                # a browser that stopped reading: drop it, it will reconnect and resync
                self.subscribers.discard(sub)
                sub.end()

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
        self._next_round, self._round_pause = 0.0, ROUND_PAUSE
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
                sub.end()

    def debug_info(self):
        with self.lock:
            d = self.debug
            if not self.meters:
                more = 'not asked for: started with --no-meters'
            elif self._more_off:
                more = 'no longer asked for: ' + self._more_off
            elif self.layout is None:
                more = 'not asked for until the mixer has sent its settings'
            elif 1 not in self._banks():
                more = 'not asked for: the mixer has no such inputs'
            else:
                more = 'asked for'
            if not self.more:
                others = 'not asked for: that is tried only when started with --more-meters'
            elif self.layout is None:
                others = 'not asked for until the mixer has sent its settings'
            else:
                others = [{'channels': extra.title,
                           'state': 'asked for' if extra.off is None else 'no longer asked for: ' + extra.off,
                           'asked_this_session': extra.asked, 'answered_this_session': extra.answered,
                           'left_out': {key: self._left_out[key] for key in self._in_order(extra.keys)
                                        if key in self._left_out}}
                          for extra in self._extras]
            shown = self._shown()
            # In the order someone looking into the meters needs it: the page shows the top of this.
            meters = {'shown': self.meters,
                      'inputs_9_to_16': more,
                      'other_channels': others,
                      'on_the_pages_now': self._in_order(shown) if shown is not None else 'no page has said',
                      'asked_this_session': {'1-8': self._asked[0], '9-16': self._asked[1]},
                      'answered_this_session': {'1-8': self._answered[0], '9-16': self._answered[1]},
                      'replies_not_understood': d['poll_odd'],
                      'reply_sizes': {str(size): n for size, n in sorted(d['poll_sizes'].items())},
                      'last_reply': self._reply_text(d['poll_reply']),
                      'last_reply_not_understood': self._reply_text(d['poll_odd_reply']),
                      'clip_lights': self._clips_shown(),
                      'clip_notices': d['clip_notices'],
                      'last_clip_notice': self._reply_text(d['clip_notice']),
                      'other_unasked': d['unasked'],
                      'last_other_unasked': self._reply_text(d['unasked_reply']),
                      'levels_are': 'places on the mixer\'s meter: 0 nothing lit, %.3f its 0 mark, 1 clipping'
                                    % (P.METER_ZERO / P.METER_SEGMENTS),
                      'levels': dict(self.levels)}
            return {'meters': meters, 'status': self.status,
                    'poll_replies': d['poll_replies'],
                    'messages': {'%d.%d' % k: v for k, v in d['messages'].items()},
                    'unknown_param_updates': dict(d['unknown_ids'].most_common(40)),
                    'sets_sent': d['sets_sent'],
                    'controls': len(self.layout.curves) if self.layout else 0,
                    'skipped_controls': self.layout.skipped[:40] if self.layout else []}

    # ------------------------------------------------------------ meters

    def _banks(self):
        """Which of P.METER_BANKS are asked for. Call with the lock held.

        Inputs 1 to 8 always: that poll is the official app's own, and it is
        what keeps the session alive. Inputs 9 to 16 only for a mixer that
        has them, and only until it turns out not to answer."""
        if self.meters and self._more_off is None and self.layout is not None \
                and self._inputs.intersection(P.METER_BANKS[1]):
            return (0, 1)
        return (0,)

    def _ask(self, seq):
        """The poll numbered `seq`, as the message to send. What it asks for
        is noted, for the answer tells only the number.

        The inputs take turns, 1 to 8 and 9 to 16. With --more-meters every
        other poll is for the other channels instead, as far as a page shows
        any of them: see _next_extra."""
        with self.lock:
            self._turn += 1
            self._polls.pop(seq - POLLS_KEPT, None)
            extra = self._next_extra() if self._extras and self._turn % 2 == 0 else None
            if extra is not None and extra.answered == 0:
                if extra.asked == 0:
                    extra.before = self.debug['poll_replies']
                elif extra.asked >= METER_GIVE_UP \
                        and self.debug['poll_replies'] - extra.before >= METER_GIVE_UP // 2:
                    self._give_up_extra(extra, 'the mixer gave no usable answer to %d requests' % extra.asked)
                    extra = None
            if extra is not None:
                extra.asked += 1
                extra.last = self._turn
                self._polls[seq] = extra
                return P.poll_entries(seq, extra.entries)
            banks = self._banks()
            self._bank_turn += 1
            bank = banks[self._bank_turn % len(banks)]
            if bank and self._answered[1] == 0:
                if self._asked[1] == 0:
                    self._replies_before = self.debug['poll_replies']
                elif self._asked[1] >= METER_GIVE_UP \
                        and self.debug['poll_replies'] - self._replies_before >= METER_GIVE_UP // 2:
                    # replies do come in meanwhile, so the link is fine: it is these requests
                    self._give_up('the mixer gave no usable answer to %d requests' % self._asked[1])
                    bank = 0
            self._polls[seq] = bank
            self._asked[bank] += 1
            return P.poll(seq, P.METER_BANKS[bank])

    def _next_extra(self):
        """The request of --more-meters whose turn it is, or None when this
        poll is better spent on the inputs. Call with the lock held.

        The one that was sent longest ago, among those with a channel that a
        page is showing. Every EXTRA_UNSEEN-th time, and whenever no page has
        said what it shows, among all of them: a clip light has to come on
        for a channel nobody is looking at, and the log should have every
        channel's levels."""
        live = [extra for extra in self._extras if extra.off is None]
        shown = self._shown()
        if shown is not None and (self._turn // 2) % EXTRA_UNSEEN:
            live = [extra for extra in live if extra.keys.intersection(shown)]
        return min(live, key=lambda extra: extra.last) if live else None

    def _build_extras(self, layout):
        """The requests of --more-meters for a mixer with these settings: its
        channels other than the inputs, a group of the page at a time, at
        most P.METER_ENTRIES entries to a request."""
        if not self.more:
            return []
        groups = collections.OrderedDict()
        for ch in layout.layout['channels']:
            key = ch['key']
            if key == 'main' or ch['group'] == 'in' or ch['kind'] not in EXTRA_KINDS \
                    or key not in layout.ids or 'f' not in ch['strip']:
                continue                    # Main comes with every answer; no fader, no meter beside it
            entries = P.block_entries(layout.ids[key], layout.stereo.get(key, False))
            groups.setdefault(ch['group'], []).append((key, entries))
        extras = []
        for channels in groups.values():
            batches = [[]]
            for key, entries in channels:
                if sum(len(e) for _, e in batches[-1]) + len(entries) > P.METER_ENTRIES:
                    batches.append([])
                batches[-1].append((key, entries))
            for batch in batches:
                extra = Extra(', '.join(layout.blocks[layout.ids[key]] for key, _ in batch), batch)
                extra.off = self._extras_off.get(tuple(extra.entries))
                extras.append(extra)
        return extras

    def _give_up_extra(self, extra, why, tell_page=True):
        """Stop sending a request of --more-meters until the program is
        started again. Call with the lock held."""
        extra.off = self._extras_off[tuple(extra.entries)] = why
        log.warning('levels of %s (--more-meters): %s. Not asking for them again in this run', extra.title, why)
        if tell_page and self.layout is not None:
            self._publish('init', self._snapshot())      # the page takes those meters away

    def _leave_out(self, key, why):
        """Show no level for a channel whose answer is not one. Call with the lock held."""
        self._left_out[key] = why
        name = self.layout.blocks.get(self.layout.ids.get(key), key) if self.layout is not None else key
        log.warning('level of %s (--more-meters): %s. Its meter is left out in this run', name, why)
        if self.layout is not None:
            self._publish('init', self._snapshot())

    def _give_up(self, why, tell_page=True):
        """Stop asking for inputs 9 to 16 until the program is started again.
        Call with the lock held."""
        self._more_off = why
        log.warning('levels of inputs 9 to 16: %s. Not asking for them again in this run', why)
        if tell_page and self.layout is not None:
            self._publish('init', self._snapshot())      # the page takes those meters away

    def _set_levels(self, levels):
        """Call with the lock held."""
        if levels != self.levels:
            self.levels = levels
            data = json.dumps(levels, separators=(',', ':'))
            for sub in self.subscribers:
                sub.put_levels(data)

    def _take_levels(self, payload):
        """Read a poll reply. One that cannot be read is counted, kept for
        /api/debug and otherwise ignored: meters must never cost the session."""
        d = self.debug
        try:
            seq, levels = P.parse_poll_reply(payload)
        except P.ProtocolError:
            seq, levels = None, []
        with self.lock:
            if seq in (P.CLIP_NOTICE, P.OTHER_NOTICE) and seq not in self._polls:
                self._take_notice(seq, payload)
                return
            d['poll_replies'] += 1
            d['poll_sizes'][len(payload)] += 1
            d['poll_reply'] = payload
            bank = self._polls.pop(seq, None)
            if isinstance(bank, Extra):
                self._take_extra(bank, levels, payload)
                return
            if bank is None and len(self._banks()) == 1 and not self._extras:
                bank = 0                    # only one thing is asked for, so this answers it
            inputs = P.METER_BANKS[bank] if bank is not None else ()
            if not inputs or len(levels) != P.METER_FIXED + len(inputs) \
                    or not all(math.isfinite(v) and 0 <= v <= METER_MAX for v in levels):
                d['poll_odd'] += 1
                d['poll_odd_reply'] = payload
                if self._odd_logged < ODD_LOGGED:
                    self._odd_logged += 1
                    log.debug('poll reply not understood (%d bytes, asked for %s): %s', len(payload),
                              'inputs %d to %d' % (inputs[0], inputs[-1]) if inputs else 'nothing known',
                              self._reply_text(payload))
                return
            self._answered[bank] += 1
            if self._answered[bank] == 1:
                log.info('the mixer reports levels: Main and inputs %d to %d', inputs[0], inputs[-1])
            if not self.meters:
                return
            new = dict(self.levels)
            new['main'] = [P.meter_level(levels[0]), P.meter_level(levels[1])]
            for n, level in zip(inputs, levels[P.METER_FIXED:]):
                if n in self._inputs:
                    new['in%d' % n] = P.meter_level(level)
            self._show_levels(new, ['main'] + ['in%d' % n for n in inputs if n in self._inputs])

    def _show_levels(self, new, keys):
        """Take `new` as the levels. Of `keys`, the ones that just came in,
        note the highest for the log and light the clip light of each that
        stands at the top of the meter. Call with the lock held."""
        clipping = []
        for key in keys:
            now = new[key] if isinstance(new[key], list) else [new[key]]
            if max(now) >= METER_SIGNAL:
                self._peaks[key] = [max(pair) for pair in zip(self._peaks.get(key, now), now)]
            if any(P.meter_clips(v) for v in now):
                clipping.append(key)
        self._set_levels(new)
        self._latch(clipping, 'its level reached the top of the meter')

    def _take_extra(self, extra, levels, payload):
        """The answer to a request of --more-meters. Call with the lock held.

        It has to have Main's two levels and one for each entry. A channel
        whose answer is no place on a meter loses its meter for this run,
        and the log says what came instead: that is what there is to learn."""
        d = self.debug
        if len(levels) != P.METER_FIXED + len(extra.entries) \
                or not all(math.isfinite(v) and 0 <= v <= METER_MAX for v in levels[:P.METER_FIXED]):
            d['poll_odd'] += 1
            d['poll_odd_reply'] = payload
            if self._odd_logged < ODD_LOGGED:
                self._odd_logged += 1
                log.debug('poll reply not understood (%d bytes, asked for %s): %s', len(payload), extra.title,
                          self._reply_text(payload))
            return
        extra.answered += 1
        if extra.answered == 1:
            log.info('the mixer answers for more levels (--more-meters): %s', extra.title)
            log.debug('that first answer, Main left and right and then %s: %s',
                      ', '.join('%s%s' % (key, ' left and right' if len(entries) > 1 else '')
                                for key, entries in extra.channels), self._reply_text(payload))
        new = dict(self.levels)
        new['main'] = [P.meter_level(levels[0]), P.meter_level(levels[1])]
        came, at = ['main'], P.METER_FIXED
        for key, entries in extra.channels:
            values = levels[at:at + len(entries)]
            at += len(entries)
            if key in self._left_out:
                continue
            if not all(math.isfinite(v) and 0 <= v <= EXTRA_MAX for v in values):
                new.pop(key, None)
                self._leave_out(key, 'the mixer answered %s, which is no place on its meter'
                                % ' and '.join('%g' % v for v in values))
                continue
            shown = [P.meter_level(v) for v in values]
            new[key] = shown if len(shown) > 1 else shown[0]
            came.append(key)
        if extra.keys.issubset(self._left_out) and extra.off is None:
            self._give_up_extra(extra, 'none of its channels was answered with a level')
        self._show_levels(new, came)

    # ------------------------------------------------------------ clip lights

    def _in_order(self, keys):
        """Main, then the channels as the page has them."""
        place = self._order
        return sorted(keys, key=lambda key: (key != 'main', place.get(key, len(place)),
                                             int(key[2:]) if key[2:].isdigit() else 0, key))

    def _clips_shown(self):
        """The channels whose clip light is on, as the page gets them. Call with the lock held."""
        metered = self._metered()
        return self._in_order(key for key in self.clips if key in metered)

    def _set_clips(self, clips):
        """Call with the lock held."""
        before = self._clips_shown()
        self.clips = set(clips)
        now = self._clips_shown()
        if now != before:
            self._publish('clips', now)

    def _latch(self, keys, why):
        """Switch on the clip light of each of these channels that has a
        meter. It stays on until a page clears it: the meter itself only
        shows a clip for as long as it lasts. Call with the lock held."""
        if not keys or not self.meters:
            return
        metered = self._metered()
        new = [key for key in keys if key in metered and key not in self.clips]
        if new:
            self._set_clips(self.clips.union(new))
            log.debug('clip light on: %s (%s)', ', '.join(self._in_order(new)), why)

    def clear_clips(self, keys=None):
        """Put out the clip lights of these channels, or of all. Returns
        those that were on. This is the page's own doing: nothing is sent to
        the mixer, whose clip lights have their own Clear Clip. A channel
        that is still clipping gets its light back with the next level."""
        with self.lock:
            gone = set(self.clips) if keys is None else self.clips.intersection(keys)
            if gone:
                self._set_clips(self.clips - gone)
                log.debug('clip light cleared from a page: %s', ', '.join(self._in_order(gone)))
            return self._in_order(gone)

    def _take_notice(self, seq, payload):
        """A 7.1 message that no poll asked for. Call with the lock held.

        One numbered P.CLIP_NOTICE lists what clips, by the numbers of the
        mixer's settings file (see protocol.py). A channel that it names, and
        did not name in the half second before, gets its clip light if it has
        a meter here: the mixer sees a clip that falls between two looks at
        the levels. The list comes for as long as the clip lasts, so a name
        that merely stays in it does not switch a light back on that a page
        has cleared.

        The log gets each list as it changes, and a line when the notices
        stop."""
        d = self.debug
        entries = P.parse_clip_notice(payload)
        if entries is None:
            d['unasked'] += 1
            d['unasked_reply'] = payload
            if self._unasked_logged < ODD_LOGGED:
                self._unasked_logged += 1
                log.debug('message from the mixer that no poll asked for, numbered %08x: %s', seq,
                          self._reply_text(payload))
            return
        now = time.monotonic()
        d['clip_notices'] += 1
        d['clip_notice'] = payload
        run = self._notice
        if run is not None and now - run['last'] > CLIP_QUIET:
            self._end_notices(now)
            run = None
        if run is None:
            run = self._notice = {'first': now, 'last': now, 'count': 0, 'entries': None}
        run['count'] += 1
        run['last'] = now
        if entries != run['entries']:
            run['entries'] = entries
            if self._notice_lines < NOTICE_LINES:
                self._notice_lines += 1
                log.debug('the mixer names what has clipped: %s (%s)%s', self._clip_names(entries),
                          self._reply_text(payload),
                          '. No more such lines in this session' if self._notice_lines == NOTICE_LINES else '')
        named = list(collections.OrderedDict.fromkeys(
            key for key in (self._block_keys.get(P.clipped_block(entry)) for entry in entries) if key))
        fresh = [key for key in named if key not in self._named or now - self._named[key] > CLIP_QUIET]
        for key in named:
            self._named[key] = now
        self._latch(fresh, 'the mixer named it')

    def _clip_names(self, entries):
        """What a clip notice names, in the words of the mixer's settings
        file: 'In 1, Aux 2, Main, Main'. Call with the lock held."""
        blocks = self.layout.blocks if self.layout is not None else {}
        parts = []
        for entry in entries:
            name = blocks.get(P.clipped_block(entry))
            if name is None and P.clipped_input(entry):
                name = 'In %d' % P.clipped_input(entry)
            parts.append(name or '%s (not worked out)' % bytes(entry).hex())
        return ', '.join(parts) or 'nothing: an empty list'

    def _end_notices(self, now=None):
        """The log line for a run of clip notices that is over. Call with the lock held."""
        run, self._notice = self._notice, None
        if run is None:
            return
        now = time.monotonic() if now is None else now
        log.debug('the mixer has stopped naming what clipped: %d message%s in %.1f s, the last %.1f s ago, with %s',
                  run['count'], '' if run['count'] == 1 else 's', run['last'] - run['first'], now - run['last'],
                  self._clip_names(run['entries'] or []))

    def _tell_notices(self):
        """Note the end of a run of clip notices once none has come for a while."""
        with self.lock:
            run = self._notice
            if run is not None and time.monotonic() - run['last'] > CLIP_QUIET:
                self._end_notices()

    def _other(self, kind, payload):
        """A message the bridge has no use for. The log gets its kind and
        size, and the numbers of an action: Clear Clip may well arrive as
        one. Text is left out, for it can be a name or a password."""
        if self._other_logged[kind] >= OTHER_LOGGED:
            return
        self._other_logged[kind] += 1
        try:
            if kind[0] == 8 and len(payload) >= 12:
                shown = 'an action: code %d, value %g, number 0x%08x, text of %d bytes (not logged)' \
                    % P.parse_action(payload) + ', %d bytes in all' % len(payload)
            elif kind[0] == 9:
                shown = '%d bytes, a text value (not logged)' % len(payload)
            else:
                shown = '%d bytes: %s%s' % (len(payload), payload[:16].hex(), ' ...' if len(payload) > 16 else '')
            log.debug('message %d.%d from the mixer, not used by the page: %s%s', kind[0], kind[1], shown,
                      '. No more of this kind in this session' if self._other_logged[kind] == OTHER_LOGGED else '')
        except Exception:                   # for the log only
            log.debug('could not tell of a message %r', kind, exc_info=True)

    @staticmethod
    def _reply_text(payload):
        """A poll reply as hexadecimal: its number, the size it states, then
        four bytes to a group, which is one level."""
        if payload is None:
            return None
        shown = payload[:206]
        parts = [shown[:4].hex(), shown[4:6].hex()] + [shown[at:at + 4].hex() for at in range(6, len(shown), 4)]
        return '%d bytes: %s%s' % (len(payload), ' '.join(part for part in parts if part),
                                   ' ...' if len(payload) > len(shown) else '')

    def _tell_levels(self):
        """One log line with the highest levels since the last one, when
        there was any signal. Something to hold against the mixer's own meters."""
        with self.lock:
            peaks, self._peaks = self._peaks, {}
        if not peaks:
            return
        try:
            with self.lock:
                keys = self._in_order(peaks)
            log.debug('levels on the mixer\'s meter (0 nothing lit, %.3f its 0 mark, 1 clipping), '
                      'the highest since the last such line: %s', P.METER_ZERO / P.METER_SEGMENTS, ', '.join(
                          '%s %s' % (key, '/'.join('%.3f' % v for v in peaks[key])) for key in keys))
        except Exception:                   # for the log only
            log.debug('could not tell the levels', exc_info=True)

    def _meters_start(self):
        with self.lock:
            self._polls.clear()
            self._asked, self._answered = [0, 0], [0, 0]
            self._turn = self._bank_turn = 0
            self._extras = []               # until this session's settings are in
            self._odd_logged = 0
            self._peaks = {}
            self._set_levels({})
            self._named = {}
            self._notice = None
            self._notice_lines = self._unasked_logged = 0
            self._other_logged = collections.Counter()

    def _meters_end(self):
        self._tell_levels()
        with self.lock:
            self._end_notices()
            asked_to_close = self._sock is None        # reconnect() or stop(), not the mixer or the network
            if self._more_off is None and not self._answered[1] \
                    and self._asked[1] >= (3 if asked_to_close else 1):
                # The mixer never answered such a request in this session. Better without those
                # meters than to ask a mixer again that may not like the question.
                self._give_up('the connection ended before the mixer answered one', tell_page=False)
            for extra in self._extras:
                if extra.off is None and not extra.answered and extra.asked >= (3 if asked_to_close else 1):
                    self._give_up_extra(extra, 'the connection ended before the mixer answered one', tell_page=False)
            if self._extras:
                log.debug('requests for levels in this session, sent and answered: inputs 1 to 8 %d and %d, '
                          'inputs 9 to 16 %d and %d%s', self._asked[0], self._answered[0], self._asked[1],
                          self._answered[1], ''.join('; %s %d and %d' % (extra.title, extra.asked, extra.answered)
                                                     for extra in self._extras))
            self._polls.clear()
            self._set_levels({})

    # ------------------------------------------------------------ session

    def run(self):
        while not self._stop.is_set():
            target = None
            try:
                target = self._find()
                if target and target[1]:
                    self._last_host, self._last_port = target
                    self._noted.clear()
                    self._session(*target)
                elif not target:
                    self._set_status(state='searching', detail=self._nowhere)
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
        known so far; None when there is nothing to go on, and then
        self._nowhere says what was tried."""
        self._nowhere = ''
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
            # Nobody gave an address, and the question put to everyone got no answer (it never
            # does on an iPad, where an app may not send it). Ask around, one address at a time.
            mixer = self._ask_around()
            if mixer or self._stop.is_set():
                return mixer
            host = self._fallback()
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

    def _ask_around(self):
        """With no address to go on: ask the address the mixer had last time,
        then every address of the network this device is on, for the mixer
        service. Returns (ip, port) or None.

        It is the question ask() puts, one small packet to each address and
        nothing else: no connection is tried, and no address outside this
        device's own home or stage network is asked. A round that finds
        nothing is repeated after a pause that grows, so that a mixer that is
        off does not have the network asked over and over."""
        if self._last_host:
            for mixer in discover.ask(self._last_host):
                self._note('the mixer is at %s as before, and says its control port is %d'
                           % (self._last_host, mixer['port']))
                return self._last_host, mixer['port']
        now = time.monotonic()
        networks = discover.own_networks()
        if not networks:
            self._nowhere = 'this device has no address on a home or stage network. Is Wi-Fi on?'
            return None
        spans = ' and '.join('%s to %s' % (others[0], others[-1]) for _, others in networks)
        self._nowhere = ('no mixer answered on this network (%s). Is the mixer on, and on the same Wi-Fi as this '
                         'device? If you know its address, start again with --host and that address' % spans)
        if now < self._next_round:
            return None
        for own, others in networks:
            self._set_status(state='searching', detail='asking the %d other addresses of this network (%s to %s) '
                             'for the mixer' % (len(others), others[0], others[-1]))
            tally = discover.ask_around(others, stop=self._stop)
            if tally['mixers']:
                mixer = tally['mixers'][0]
                if len(tally['mixers']) > 1:
                    log.info('several mixers answered, using the first: %s', tally['mixers'])
                self._note('found the mixer at %s: it says its control port is %d' % (mixer['ip'], mixer['port']))
                self._next_round, self._round_pause = 0.0, ROUND_PAUSE
                return mixer['ip'], mixer['port']
            if tally['asked'] and tally['failed'] == tally['asked']:
                self._note('could not ask any address of this network from %s: %s' % (own, tally['error']))
                self._nowhere = ('this device cannot send anything onto its network (%s). Is Wi-Fi on? On an iPad, '
                                 'also check Settings, Privacy & Security, Local Network: a-Shell has to be '
                                 'switched on there' % tally['error'])
            else:
                self._note('asked %d addresses (%s to %s) for the mixer service: none answered'
                           % (tally['asked'], others[0], others[-1]))
        if not self._stop.is_set():
            self._next_round = time.monotonic() + self._round_pause
            self._round_pause = min(self._round_pause * 2, ROUND_PAUSE_MAX)
        return None

    def _fallback(self):
        """The address to try when nothing on this device's network answered:
        the one the mixer has on its own Wi-Fi (--ipad). Only when this
        device may be on that Wi-Fi, though. On a home network the same
        address is likely to be the router."""
        host = self.fallback_host
        if not host or host.startswith('127.'):
            return host
        mine = discover.local_addresses()
        if mine and not any(discover.same_network(host, addr) for addr in mine):
            return None
        return host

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
        self._meters_start()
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
            self._meters_end()

    def _writer(self, sock, closed):
        """Sends polls and queued parameter changes. Changes to the same
        control are merged, and each message stays small (see MAX_ENTRIES)."""
        seq, next_poll, last_set = 1, 0.0, 0.0
        next_told = time.monotonic() + CHANGES_EVERY
        next_levels = time.monotonic() + METER_LOG_EVERY
        try:
            while not closed.is_set():
                self._wake.wait(0.02)
                self._wake.clear()
                now = time.monotonic()
                if now >= next_told:
                    self._tell_changes()
                    next_told = now + CHANGES_EVERY
                if now >= next_levels:
                    self._tell_levels()
                    next_levels = now + METER_LOG_EVERY
                if self._notice is not None:
                    self._tell_notices()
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
                    self._send(sock, self._ask(seq))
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
            self._poll_seen = True
            self._take_levels(payload)
        elif kind == P.FILE:
            self._file_chunk(payload, files)
        elif kind != P.SESSION:             # that one comes with every session, and says nothing known
            self._other(kind, payload)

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
            self._inputs = frozenset(int(ch['key'][2:]) for ch in layout.layout['channels']
                                     if re.match(r'in\d+$', ch['key']))
            self._order = {ch['key']: place for place, ch in enumerate(layout.layout['channels'])}
            self._block_keys = {block: key for key, block in layout.ids.items()}
            self._extras = self._build_extras(layout)
            if self._extras:
                log.info('--more-meters: also asking for the levels of %s',
                         '; '.join(extra.title for extra in self._extras if extra.off is None) or 'nothing more')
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
