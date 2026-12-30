"""python3 -m tmremote: start the bridge and serve the web UI."""
import argparse
import logging
import logging.handlers
import os
import platform
import sys
import threading
import time

from . import __version__, discover, names, runner
from .link import MixerLink
from .server import WebUI

log = logging.getLogger('tmremote')

MIXER_AP_ADDRESS = '192.168.1.1'      # the mixer's own address when it runs its own Wi-Fi network
HTTP_PORT = 8080
PAGE_WAIT = 8.0                       # how long the built-in browser gets to fetch the page
LOG_NAME = 'tmremote.log'
STOP_WORDS = ('q', 'quit', 'stop', 'exit')    # typed in the terminal with --ipad; anything else shows the page
KEYS_HELP = ('Typed here, in a-Shell:\n'
             '    Return           shows the mixer page again\n'
             '    q, then Return   stops')


def say(*args, **kwargs):
    """print that shows up at once, also when the output is a pipe or the
    system log. The text goes to the log file as well."""
    try:
        print(*args, flush=True, **kwargs)
    except (OSError, ValueError):
        pass                              # the terminal is gone; the log file still gets it
    log.debug(' '.join(str(a) for a in args), extra={'said': True})


def open_in_app(url):
    """Show the page inside the terminal app this runs in. a-Shell on iOS has
    a built-in browser for that; using Safari instead would put a-Shell in the
    background, where iOS freezes it. Returns True if the command worked,
    which does not yet mean that a page came up.

    Call this on the main thread only: a-Shell finds the window to use
    through the thread its command runs on, and from any other thread the
    request is dropped without an error."""
    try:
        return os.system('internalbrowser %s' % url) == 0
    except OSError:
        return False


def single_file():
    """The single-file program, if that is what runs."""
    return sys.argv[0] if sys.argv and sys.argv[0].endswith('.pyz') else ''


def default_log_path():
    """Beside the single-file program if that is what runs, else in the current folder."""
    program = single_file()
    folder = os.path.dirname(os.path.abspath(program)) if program else os.getcwd()
    return os.path.join(folder, LOG_NAME)


def setup_logging(verbose, path):
    """Messages to the terminal, and everything in detail to `path` if given.
    Returns the handlers, for removing them again."""
    log.setLevel(logging.DEBUG)
    console = logging.StreamHandler()
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(logging.Formatter('%(asctime)s %(message)s', '%H:%M:%S'))
    console.addFilter(lambda record: not getattr(record, 'said', False))     # say() printed it already
    handlers = [console]
    problem = None
    if path:
        try:
            keep = logging.handlers.RotatingFileHandler(path, maxBytes=1000000, backupCount=1, encoding='utf-8')
            if os.path.getsize(path) > 0:
                keep.doRollover()             # each run starts a new file; the one before is kept as .1
            keep.setFormatter(logging.Formatter('%(asctime)s %(threadName)s %(message)s'))
            handlers.append(keep)
        except OSError as e:
            problem = e
    for handler in handlers:
        log.addHandler(handler)
    if problem:
        say('No log file: cannot write %s (%s).' % (path, problem))
    log.debug('tmremote %s, Python %s on %s (%s), arguments %s', __version__, platform.python_version(),
              sys.platform, platform.machine(), sys.argv[1:])
    hints = sorted(k for k in os.environ if k.startswith(('ASHELL', 'TMUX')) or k in ('BROWSER', 'SHORTCUTS'))
    log.debug('folder %s; environment hints: %s', os.getcwd(), ', '.join(hints) or 'none')
    return handlers


def find_and_tell(args):
    """--discover: look for mixers, print what was found, change nothing."""
    mine = discover.local_addresses()
    say('This device: %s' % (', '.join(mine) or 'no network address found'))
    found = discover.browse(timeout=3.0)
    address = (args.host or '').partition(':')[0]
    if not found:
        say('No answer to the discovery query sent to the whole network (normal on an iPad).')
    if not found and not address:
        for own, others in discover.own_networks():
            say('Asking each of the %d other addresses of this network (%s to %s) for its mixer service...'
                % (len(others), others[0], others[-1]))
            tally = discover.ask_around(others, first=False)
            found += tally['mixers']
            if tally['asked'] and tally['failed'] == tally['asked']:
                say('    could not send to any of them (%s).' % tally['error'])
            else:
                say('    %s.' % ('%d answered' % len(tally['mixers']) if tally['mixers'] else 'none answered'))
        if not found and args.ipad and (not mine or any(discover.same_network(MIXER_AP_ADDRESS, a) for a in mine)):
            address = MIXER_AP_ADDRESS          # where the mixer is on its own Wi-Fi
    if not found and address:
        say('Asking %s itself for its mixer service...' % address)
        found = discover.ask(address, tries=3)
        say('It answered.' if found else 'No answer to that either.')
    if not found and address:
        say('Trying the ports of %s one by one. This can take a few minutes.' % address)
        shown = [0]

        def progress(done, total):
            tenth = done * 10 // max(total, 1)
            if tenth != shown[0]:
                shown[0] = tenth
                say('    %d%% searched' % (tenth * 10))

        mixer, reason = discover.locate(address, known=discover.KNOWN_PORTS, wide=bool(args.host),
                                        progress=progress, note=lambda text: say('    ' + text))
        if mixer:
            found = [mixer]
        elif reason == 'no route':
            say('This device cannot connect to %s at all. Is Wi-Fi on? On an iPad, also check\n'
                'Settings, Privacy & Security, Local Network: a-Shell has to be switched on there.' % address)
            return 1
        elif reason in ('unreachable', 'silent'):
            say('Nothing answers at %s. Is the mixer on, and is this device on the same network?' % address)
            return 1
        else:
            say('Something answers at %s, but no TouchMix was found there.' % address)
            return 1
    for m in found:
        say('%-15s port %-5d %s (%s)' % (m['ip'], m['port'], m['name'], m['model']))
    if not found:
        say('No mixer answered. Is it on this network? Some networks block discovery (mDNS);\n'
            'if you know its address, try again with --host IP.')
    return 0 if found else 1


def main(argv=None, stop=None):
    """`stop` is an optional threading.Event that ends the bridge when set."""
    ap = argparse.ArgumentParser(
        prog='python3 -m tmremote',
        description='Web remote for QSC TouchMix-8/16 mixers. Run it on a computer on the same network '
                    'as the mixer, then open the address it prints on the iPad.')
    ap.add_argument('--host', metavar='IP[:PORT]',
                    help='address of the mixer. Default: find it on the network this device is on, by asking '
                         'everyone at once (mDNS) and, where that gets no answer, each address in turn')
    ap.add_argument('--http-port', type=int, metavar='N',
                    help='port of the web UI (default %d; with --ipad the next free one from there)' % HTTP_PORT)
    ap.add_argument('--bind', metavar='ADDR',
                    help='address the web UI listens on (default: all interfaces; with --ipad only this device)')
    ap.add_argument('--ipad', action='store_true',
                    help='run on the iPad itself, in the a-Shell app: serve only this device, open the page in '
                         'a-Shell\'s own browser, and look for the mixer at %s as well, where it is on its '
                         'own Wi-Fi' % MIXER_AP_ADDRESS)
    ap.add_argument('--name', metavar='NAME',
                    help='name this controller shows up as on the mixer, which grants access per name. '
                         'Letters and digits only. Kept in %s beside the program for the runs after, '
                         'where the program is the single file or runs with --ipad. Default: the name kept '
                         'there, else one made from this computer\'s name, else one made up for this device '
                         'and kept' % names.NAME_FILE)
    ap.add_argument('--demo', action='store_true', help='no mixer needed: use a built-in simulated TouchMix-16')
    ap.add_argument('--discover', action='store_true', help='list the mixers found on the network, then exit')
    ap.add_argument('--dump-config', metavar='FILE',
                    help='save the config the mixer sends (passwords removed), for troubleshooting')
    ap.add_argument('--no-meters', action='store_true',
                    help='show no level meters, and ask the mixer for nothing beyond what versions before '
                         '0.1.8 asked it')
    ap.add_argument('--more-meters', action='store_true',
                    help='a trial: also ask the mixer for the levels of the stereo inputs, 2-Trk, the FX returns '
                         'and the aux outputs. No real mixer has been seen to answer these requests yet, so '
                         'try it with the amplifiers off first')
    ap.add_argument('--log', metavar='FILE',
                    help='write a detailed log to FILE. With --ipad this is on by default, '
                         'as %s beside the program' % LOG_NAME)
    ap.add_argument('-v', '--verbose', action='store_true')
    ap.add_argument('--version', action='version', version=__version__)
    args = ap.parse_args(argv)

    if args.discover:
        handlers = setup_logging(args.verbose, args.log)
        try:
            return find_and_tell(args)
        finally:
            for handler in handlers:
                log.removeHandler(handler)
                handler.close()

    handlers = setup_logging(args.verbose, args.log or (default_log_path() if args.ipad else None))
    try:
        return serve(args, stop or threading.Event())
    except Exception:
        log.exception('the bridge stopped on an error')
        raise
    finally:
        for handler in handlers:
            log.removeHandler(handler)
            handler.close()


def serve(args, stop):
    host = port = fallback = demo = None
    if args.demo:
        from .demo import DemoMixer
        demo = DemoMixer(lively=True)
        host, port = demo.host, demo.port
        say('Demo mode: talking to a simulated mixer. Nothing here reaches a real one.')
    elif args.host:
        host, _, p = args.host.partition(':')
        port = int(p) if p else None
    elif args.ipad:
        fallback = MIXER_AP_ADDRESS
    bind = args.bind or ('127.0.0.1' if args.ipad else '0.0.0.0')

    # The simulator grants every name everything, so nothing is kept for it.
    keep = (args.ipad or single_file()) and not args.demo
    name, about_name = names.choose(args.name, os.path.dirname(default_log_path()) if keep else None)
    if args.more_meters and args.no_meters:
        say('--more-meters does nothing together with --no-meters.')
    link = MixerLink(host=host, port=port, client_name=name, dump_config=args.dump_config,
                     fallback_host=fallback, meters=not args.no_meters, more_meters=args.more_meters)
    if args.http_port is not None:
        ports = [args.http_port]
    elif args.ipad:
        # The page is opened for the user, so any port will do, and the app
        # this runs in may be using the usual one itself.
        ports = list(range(HTTP_PORT, HTTP_PORT + 10)) + [0]
    else:
        ports = [HTTP_PORT]             # people bookmark the address: keep it predictable
    web = None
    for number in ports:
        try:
            web = WebUI(bind, number, link)
            break
        except OSError as e:
            problem = e
    if web is None:
        say('Cannot listen on port %d: %s. Try --http-port with another number.' % (ports[0], problem),
            file=sys.stderr)
        if demo is not None:
            demo.close()
        return 1
    url = 'http://127.0.0.1:%d/' % web.port
    help_text = ('The mixer page did not open by itself. Open %s in Safari, with this app\n'
                 'kept visible beside it (Split View): iOS freezes it when it is hidden.' % url)
    waiting = {'since': None, 'hits': 0}

    def show_page():
        # On this thread, the one the command runs on, and with the server already answering.
        waiting['hits'] = web.page_hits
        if open_in_app(url):
            waiting['since'] = time.monotonic()
        else:
            say(help_text)

    def on_start():
        link.start()
        web.start()
        addrs = discover.local_addresses() if bind in ('0.0.0.0', '') else [bind]
        say('Web UI:')
        for addr in addrs or ['<this computer\'s address>']:
            say('    http://%s:%d/' % (addr, web.port))
        say('This controller appears on the mixer as "%s".' % link.client_name)
        for line in about_name:
            say(line)
        if link.more:
            say('--more-meters: asking the mixer for the levels of its other channels as well. That is a trial:\n'
                'see what the bars of the stereo inputs, 2-Trk, FX and aux strips do, and keep the log.')
        if not args.ipad:
            say('Press Ctrl-C to stop.')
            return
        say(KEYS_HELP)
        show_page()

    def on_line(line):
        if line.strip().lower() in STOP_WORDS or line == '\x03':
            log.debug('asked to stop from the keyboard (%r)', line)
            stop.set()
        else:
            log.debug('asked for the page from the keyboard (%r)', line[:20])
            say('Showing the mixer page. Return shows it again; q, then Return stops.')
            show_page()

    def on_tick():
        # The command can report success without a page coming up, so go by what the server sees.
        if waiting['since'] is None:
            return
        if web.page_hits > waiting['hits']:
            log.info('the page is open')
            waiting['since'] = None
        elif time.monotonic() - waiting['since'] > PAGE_WAIT:
            say(help_text)
            waiting['since'] = None

    why = runner.run(stop, link, web, demo, on_start, on_tick,
                     typed=sys.stdin if args.ipad else None, on_line=on_line)
    log.debug('ended by: %s', why)
    say('Stopped.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
