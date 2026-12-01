#!/usr/bin/env python3
"""Make the "Green" branding for the co-op build: Krita's own logo, recoloured to greens.

    python make_branding.py <Krita source directory>

Krita picks its application icon and the logo of the splash/about screens from
``krita/pics/branding/<BRANDING>/`` (CMake option ``-DBRANDING=...``; Krita itself ships
``default``, ``Beta``, ``Next`` and ``Plus``).  This script writes ``.../branding/Green`` from
``.../branding/default``: every colour's hue is moved into a band of greens, greys stay grey.
So the co-op build ("Krita Green") can be told from an official Krita at a glance, in the
taskbar/Dock and in the window's corner.

Only the standard library is used (the build's Python has no imaging package).  Nothing is
rewritten when the result would be the same, so it can run before every build.
"""

import colorsys
import gzip
import hashlib
import os
import re
import shutil
import struct
import sys
import zlib

NAME = "Green"
HUE_FROM, HUE_TO = 85.0 / 360.0, 165.0 / 360.0  # yellow-green ... blue-green
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def green(r, g, b):
    """The colour with its hue folded into the green band (same saturation and brightness)."""
    h, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
    if s < 0.02:
        return r, g, b
    # a triangle over the hue circle: no seam where the circle closes (red)
    h = HUE_FROM + (HUE_TO - HUE_FROM) * (1.0 - abs(2.0 * h - 1.0))
    r2, g2, b2 = colorsys.hsv_to_rgb(h, s, v)
    return int(r2 * 255 + 0.5), int(g2 * 255 + 0.5), int(b2 * 255 + 0.5)


# ---- PNG (8-bit RGBA, not interlaced: what Krita's icons are) -----------------------------------
def read_png(data):
    if data[:8] != PNG_MAGIC:
        raise ValueError("not a PNG file")
    pos, idat, head = 8, [], None
    while pos < len(data):
        n, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + n]
        pos += 12 + n
        if kind == b"IHDR":
            head = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            idat.append(body)
    w, h, depth, ctype, _comp, _flt, interlace = head
    if depth != 8 or ctype not in (2, 6) or interlace:
        raise ValueError("only 8-bit RGB(A), non-interlaced PNG files are handled")
    bpp = 4 if ctype == 6 else 3
    raw = zlib.decompress(b"".join(idat))
    stride = w * bpp
    out = bytearray(h * stride)
    prev = bytearray(stride)
    p = 0
    for y in range(h):
        ft = raw[p]
        line = bytearray(raw[p + 1:p + 1 + stride])
        p += 1 + stride
        if ft == 1:
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 255
        elif ft == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 255
        elif ft == 3:
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 255
        elif ft == 4:
            for i in range(stride):
                a = line[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        elif ft != 0:
            raise ValueError("bad PNG filter")
        out[y * stride:(y + 1) * stride] = line
        prev = line
    if bpp == 3:  # no alpha channel: opaque
        rgba = bytearray(w * h * 4)
        rgba[0::4], rgba[1::4], rgba[2::4] = out[0::3], out[1::3], out[2::3]
        rgba[3::4] = bytes([255]) * (w * h)
        out = rgba
    return w, h, out


def write_png(w, h, pixels):
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
    stride = w * 4
    raw = b"".join(b"\x00" + bytes(pixels[y * stride:(y + 1) * stride]) for y in range(h))
    return (PNG_MAGIC + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def recolour_png(data):
    w, h, px = read_png(data)
    memo = {}
    for i in range(0, len(px), 4):
        if px[i + 3] == 0:
            continue
        key = (px[i], px[i + 1], px[i + 2])
        new = memo.get(key)
        if new is None:
            new = memo[key] = green(*key)
        px[i], px[i + 1], px[i + 2] = new
    return write_png(w, h, px)


def recolour_svg(text):
    def swap(m):
        v = m.group(1)
        return "#%02x%02x%02x" % green(int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16))
    return re.sub(r"#([0-9a-fA-F]{6})\b", swap, text)


def make_ico(pngs):
    """An .ico file holding the given PNG files (size -> data) as they are."""
    sizes = [s for s in sorted(pngs) if s <= 256]
    out = struct.pack("<HHH", 0, 1, len(sizes))
    offset = 6 + 16 * len(sizes)
    for s in sizes:
        out += struct.pack("<BBBBHHII", s & 255, s & 255, 0, 0, 1, 32, len(pngs[s]), offset)
        offset += len(pngs[s])
    return out + b"".join(pngs[s] for s in sizes)


def put(path, data):
    """Write only what differs (an untouched file does not trigger a rebuild)."""
    if os.path.exists(path):
        with open(path, "rb") as f:
            if f.read() == data:
                return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return True


def is_green(path):
    """Are the strongly coloured pixels of this PNG file greens? (A check for the build scripts.)"""
    with open(path, "rb") as f:
        _w, _h, px = read_png(f.read())
    coloured = greens = 0
    for i in range(0, len(px), 4):
        r, g, b, a = px[i:i + 4]
        if a > 200 and max(r, g, b) - min(r, g, b) > 100:
            coloured += 1
            greens += g > r and g > b
    print("%s: %d of %d strongly coloured pixels are green" % (os.path.basename(path), greens, coloured))
    return coloured > 100 and greens == coloured


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--is-green":
        sys.exit(0 if is_green(sys.argv[2]) else 1)
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    src = os.path.join(sys.argv[1], "krita", "pics", "branding", "default")
    dst = os.path.join(sys.argv[1], "krita", "pics", "branding", NAME)
    if not os.path.isdir(src):
        sys.exit("no %s" % src)
    # everything the result depends on: the originals and this script
    stamp = hashlib.sha256()
    with open(os.path.abspath(__file__), "rb") as f:
        stamp.update(f.read())
    for root, dirs, files in os.walk(src):
        dirs.sort()
        for name in sorted(files):
            p = os.path.join(root, name)
            stamp.update(os.path.relpath(p, src).replace(os.sep, "/").encode())
            with open(p, "rb") as f:
                stamp.update(f.read())
    stamp = stamp.hexdigest().encode()
    mark = os.path.join(dst, ".made-from")
    if os.path.exists(mark):
        with open(mark, "rb") as f:
            if f.read() == stamp:
                print("branding %s is up to date" % NAME)
                return
    changed = 0
    pngs = {}
    for root, _dirs, files in os.walk(src):
        for name in sorted(files):
            p = os.path.join(root, name)
            rel = os.path.relpath(p, src)
            with open(p, "rb") as f:
                data = f.read()
            low = name.lower()
            try:
                if low.endswith(".png"):
                    data = recolour_png(data)
                    m = re.match(r"(\d+)-apps-krita\.png$", low)
                    if m and root == src:
                        pngs[int(m.group(1))] = data
                elif low.endswith(".svgz"):
                    data = gzip.compress(recolour_svg(gzip.decompress(data).decode("utf-8")).encode("utf-8"), mtime=0)
                elif low.endswith(".svg"):
                    data = recolour_svg(data.decode("utf-8")).encode("utf-8")
                elif low == "krita.ico" and root == src:
                    continue  # made from the recoloured PNG files below
            except (ValueError, zlib.error, UnicodeDecodeError) as e:
                print("  %s kept as it is (%s)" % (rel, e))
            changed += put(os.path.join(dst, rel), data)
    if pngs:
        changed += put(os.path.join(dst, "krita.ico"), make_ico(pngs))
    put(mark, stamp)
    print("branding %s: %d file(s) written to %s" % (NAME, changed, dst))


if __name__ == "__main__":
    main()
