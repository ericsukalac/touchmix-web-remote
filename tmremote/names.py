"""The name this controller goes by on the mixer.

The mixer keeps what a remote device may change under the device's name
(Menu, Remote Control, Devices), so two devices with one name share one set
of rights, and a device that changes its name loses its own. QSC's app uses
the name of the iPad. A program inside a-Shell cannot see that name: there
every iPad is called "localhost", and before 0.1.11 every iPad was therefore
"WebRemoteLocalhost".

So, in this order:

1. the name given with --name, which is kept for the runs after it;
2. the name kept from an earlier run, in a small file beside the program;
3. on a computer whose own name says something: "WebRemote" and that name,
   as before, kept nowhere because it does not change;
4. otherwise a name made for this device, "WebRemoteiPad" and four letters
   or digits, and kept. The four come from the folder iOS gives the app on
   this one device where there is such a thing, so that the same iPad gets
   the same name again even if the file is lost; else they are drawn.
"""
import hashlib
import os
import platform
import re
import secrets
import socket

NAME_FILE = 'tmremote-name.txt'
NAME_LENGTH = 24
MARKS = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'      # none that are taken for one another when read off a screen
SAYS_NOTHING = ('', 'localhost', 'ipad', 'iphone', 'ipod', 'mobile', 'unknown')
_APP_FOLDER = re.compile(r'[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}')


def safe_client_name(name):
    """A device name the mixer accepts. QSC warns that apostrophes, dashes and
    commas in a remote device's name cause errors, so only letters and digits
    are kept."""
    return re.sub(r'[^A-Za-z0-9]', '', name or '')[:NAME_LENGTH]


def host_name(hostname=None):
    """This computer's own name as part of a device name, or '' when it has
    none that tells it from the next one."""
    host = (socket.gethostname() if hostname is None else hostname).split('.')[0]
    if host.lower() in SAYS_NOTHING or host.lower().startswith('localhost'):
        return ''
    return safe_client_name(host[:1].upper() + host[1:])


def default_client_name(hostname=None):
    """The name used when nothing is kept and nothing was given: as every version so far."""
    host = (socket.gethostname() if hostname is None else hostname).split('.')[0]
    return safe_client_name('WebRemote' + host[:1].upper() + host[1:]) or 'WebRemote'


def _kind():
    machine = platform.machine() or ''
    for kind in ('iPad', 'iPhone'):
        if machine.startswith(kind):
            return kind
    return ''


def made_name(places=None):
    """A name for a device that has none: the same one every time where the
    system gives the app a folder of its own on this device (iOS does, and
    names it with a long number), else one drawn at random."""
    places = (os.path.expanduser('~'), os.getcwd()) if places is None else places
    for place in places:
        found = _APP_FOLDER.search(place or '')
        if found:
            digest = hashlib.sha256(found.group(0).lower().encode('ascii')).digest()
            return 'WebRemote' + _kind() + ''.join(MARKS[byte % len(MARKS)] for byte in digest[:4])
    return 'WebRemote' + _kind() + ''.join(secrets.choice(MARKS) for _ in range(4))


def _kept(path):
    try:
        with open(path, encoding='utf-8') as f:
            return safe_client_name(f.read(200).strip())
    except (OSError, UnicodeDecodeError):
        return ''


def _keep(path, name):
    try:
        with open(path, 'w', encoding='utf-8') as f:
            f.write(name + '\n')
        return True
    except OSError:
        return False


def choose(given=None, folder=None, hostname=None, places=None):
    """The name to use, and what to tell the user about it: (name, [lines]).

    given: what --name said. folder: where the name is kept from run to run,
    or None to keep nothing (the simulator needs no name of its own)."""
    told = []
    path = os.path.join(folder, NAME_FILE) if folder else None
    if given:
        name = safe_client_name(given)
        if name != given:
            told.append('The mixer has trouble with punctuation in device names; using "%s" instead of "%s".'
                        % (name or 'the usual name', given))
        if name:
            if path and _kept(path) != name and _keep(path, name):
                told.append('That name is kept in %s, so --name is not needed again.' % NAME_FILE)
            return name, told
    kept = _kept(path) if path else ''
    if kept:
        return kept, told
    host = host_name(hostname)
    if host or not path:
        return default_client_name(hostname), told
    name = made_name(places)
    if not _keep(path, name):
        usual = default_client_name(hostname)
        told.append('Cannot keep a name for this device in %s, so it goes by "%s", as every device without a name '
                    'of its own does. --name NAME gives it one.' % (path, usual))
        return usual, told
    told.append('This device has no name of its own that a program can see, so it now goes by "%s" on the mixer\n'
                '(kept in %s). A name that is new to the mixer may change nothing there until it is allowed:\n'
                'on the mixer, Menu, Remote Control, Devices. --name NAME picks another name.' % (name, NAME_FILE))
    return name, told
