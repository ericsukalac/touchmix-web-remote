"""Packs the bridge into one file, for copying to an iPad (or anywhere else):

    python3 tools/build_pyz.py            ->  dist/tmremote.pyz
    python3 dist/tmremote.pyz --demo

Only the standard library is needed to build it and to run it.
"""
import pathlib
import sys
import zipapp

ROOT = pathlib.Path(__file__).resolve().parent.parent


def build(target):
    target = pathlib.Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)

    def wanted(path):                       # path is relative to the project folder
        if path.parts == ('LICENSE',):      # the license travels with the file
            return True
        return path.parts[0] == 'tmremote' and '__pycache__' not in path.parts and path.suffix != '.pyc'

    zipapp.create_archive(ROOT, target, main='tmremote.__main__:main', filter=wanted, compressed=True)
    return target


if __name__ == '__main__':
    out = build(sys.argv[1] if len(sys.argv) > 1 else ROOT / 'dist' / 'tmremote.pyz')
    print('%s (%d KB)' % (out, out.stat().st_size // 1024))
