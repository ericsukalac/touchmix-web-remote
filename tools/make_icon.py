"""Draws the home-screen icon (three faders) without any image library.

    python3 tools/make_icon.py tmremote/web/icon.png
"""
import struct
import sys
import zlib

SIZE = 180
BG = (16, 19, 22)
RAIL = (44, 51, 59)
CAPS = [(91, 141, 239), (232, 235, 238), (229, 72, 77)]
HEIGHTS = [0.62, 0.38, 0.74]          # cap position, 0 = top


def main(path):
    px = [[BG] * SIZE for _ in range(SIZE)]

    def rect(x0, y0, x1, y1, color):
        for y in range(max(0, y0), min(SIZE, y1)):
            for x in range(max(0, x0), min(SIZE, x1)):
                px[y][x] = color

    for i, (color, h) in enumerate(zip(CAPS, HEIGHTS)):
        cx = 45 + i * 45
        rect(cx - 3, 30, cx + 3, 150, RAIL)
        cy = int(36 + h * 108)
        rect(cx - 16, cy - 11, cx + 16, cy + 11, color)
        rect(cx - 16, cy - 1, cx + 16, cy + 1, BG)

    raw = b''.join(b'\0' + bytes(c for p in row for c in p) for row in px)

    def chunk(kind, data):
        body = kind + data
        return struct.pack('>I', len(data)) + body + struct.pack('>I', zlib.crc32(body) & 0xFFFFFFFF)

    png = (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', SIZE, SIZE, 8, 2, 0, 0, 0))
           + chunk(b'IDAT', zlib.compress(raw, 9)) + chunk(b'IEND', b''))
    with open(path, 'wb') as f:
        f.write(png)


if __name__ == '__main__':
    main(sys.argv[1])
