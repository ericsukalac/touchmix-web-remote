"""python3 -m tmremote: start the bridge and serve the web UI."""
import argparse
import logging
import os
import subprocess
import sys
import threading

from . import __version__, discover
from .link import MixerLink, safe_client_name
from .server import WebUI

MIXER_AP_ADDRESS = '192.168.1.1'      # the mixer's own address when it runs its own Wi-Fi network
HTTP_PORT = 8080


def say(*args, **kwargs):
    """print that shows up at once, also when the output is a pipe or the system log."""
    print(*args, flush=True, **kwargs)


def open_in_app(url):
    """Show the page inside the terminal app this runs in. a-Shell on iOS has
    a built-in browser for that; using Safari instead would put a-Shell in the
    background, where iOS freezes it. Returns True if a browser was started."""
    try:
        if subprocess.run(['internalbrowser', url]).returncode == 0:
            return True
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    try:
        return os.system('internalbrowser "%s"' % url) == 0
    except OSError:
        return False


def find_and_tell(args):
    """--discover: look for mixers, print what was found, change nothing."""
    say('This device: %s' % (', '.join(discover.local_addresses()) or 'no network address found'))
    found = discover.browse(timeout=3.0)
    address = (args.host or '').partition(':')[0] or (MIXER_AP_ADDRESS if args.ipad else '')
    if not found and address:
        say('No answer to the discovery query (normal on an iPad). Trying %s directly; '
            'this can take half a minute.' % address)
        mixer, reason = discover.locate(address, known=discover.KNOWN_PORTS)
        if mixer:
            found = [mixer]
        elif reason == 'unreachable':
            say('Nothing answers at %s. Is this device on the same network as the mixer?' % address)
            return 1
        else:
            say('Something answers at %s, but it does not look like a TouchMix.' % address)
            return 1
    for m in found:
        say('%-15s port %-5d %s (%s)' % (m['ip'], m['port'], m['name'], m['model']))
    if not found:
        say('No mixer answered. Is it on this network? Some networks block discovery (mDNS);\n'
            'if you know its address, try again with --host IP.')
    return 0 if found else 1


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog='python3 -m tmremote',
        description='Web remote for QSC TouchMix-8/16 mixers. Run it on a computer on the same network '
                    'as the mixer, then open the address it prints on the iPad.')
    ap.add_argument('--host', metavar='IP[:PORT]',
                    help='address of the mixer. Default: find it on the network (mDNS)')
    ap.add_argument('--http-port', type=int, metavar='N',
                    help='port of the web UI (default %d; with --ipad the next free one from there)' % HTTP_PORT)
    ap.add_argument('--bind', metavar='ADDR',
                    help='address the web UI listens on (default: all interfaces; with --ipad only this device)')
    ap.add_argument('--ipad', action='store_true',
                    help='run on the iPad itself, in the a-Shell app: serve only this device, look for the '
                         'mixer at %s unless --host says otherwise, and open the page in a-Shell\'s '
                         'own browser' % MIXER_AP_ADDRESS)
    ap.add_argument('--name', metavar='NAME',
                    help='name this controller shows up as on the mixer. Access is granted per name, '
                         'so keep it the same from run to run. Letters and digits only')
    ap.add_argument('--demo', action='store_true', help='no mixer needed: use a built-in simulated TouchMix-16')
    ap.add_argument('--discover', action='store_true', help='list the mixers found on the network, then exit')
    ap.add_argument('--dump-config', metavar='FILE',
                    help='save the config the mixer sends (passwords removed), for troubleshooting')
    ap.add_argument('-v', '--verbose', action='store_true')
    ap.add_argument('--version', action='version', version=__version__)
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format='%(asctime)s %(message)s', datefmt='%H:%M:%S')

    if args.discover:
        return find_and_tell(args)

    host = port = fallback = None
    if args.demo:
        from .demo import DemoMixer
        demo = DemoMixer()
        host, port = demo.host, demo.port
        say('Demo mode: talking to a simulated mixer. Nothing here reaches a real one.')
    elif args.host:
        host, _, p = args.host.partition(':')
        port = int(p) if p else None
    elif args.ipad:
        fallback = MIXER_AP_ADDRESS
    bind = args.bind or ('127.0.0.1' if args.ipad else '0.0.0.0')

    name = args.name
    if name and safe_client_name(name) != name:
        name = safe_client_name(name) or None
        say('The mixer has trouble with punctuation in device names; using "%s" instead of "%s".'
            % (name or 'the default name', args.name))
    link = MixerLink(host=host, port=port, client_name=name, dump_config=args.dump_config,
                     fallback_host=fallback)
    if args.http_port is not None:
        ports = [args.http_port]
    elif args.ipad:
        # The page is opened for the user, so any port will do, and the app
        # this runs in may be using the usual one itself.
        ports = list(range(HTTP_PORT, HTTP_PORT + 10)) + [0]
    else:
        ports = [HTTP_PORT]             # people bookmark the address: keep it predictable
    server = None
    for number in ports:
        try:
            server = WebUI(bind, number, link)
            break
        except OSError as e:
            problem = e
    if server is None:
        say('Cannot listen on port %d: %s. Try --http-port with another number.' % (ports[0], problem),
            file=sys.stderr)
        return 1
    link.start()

    addrs = discover.local_addresses() if bind in ('0.0.0.0', '') else [bind]
    say('Web UI:')
    for addr in addrs or ['<this computer\'s address>']:
        say('    http://%s:%d/' % (addr, server.port))
    say('This controller appears on the mixer as "%s".' % link.client_name)
    say('Press Ctrl-C to stop.')

    if args.ipad:
        def show():
            url = 'http://127.0.0.1:%d/' % server.port
            if not open_in_app(url):
                say('Could not open the built-in browser. Open %s in Safari, with this app\n'
                    'kept visible next to it (Split View): iOS freezes it when it is hidden.' % url)
        threading.Timer(0.5, show).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        link.stop()
        server.stop()
    return 0


if __name__ == '__main__':
    sys.exit(main())
