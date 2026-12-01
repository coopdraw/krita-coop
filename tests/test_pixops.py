import os
import random
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from krita_coop import pixops  # noqa: E402


def naive_diff(a, b, ps):
    out = bytearray(len(a))
    for i in range(0, len(a), ps):
        if a[i:i + ps] != b[i:i + ps]:
            out[i:i + ps] = b"\xff" * ps
    return int.from_bytes(bytes(out), "little")


def naive_select(a, b, m, n):
    mb = m.to_bytes(n, "little")
    return bytes(b[i] if mb[i] else a[i] for i in range(n))


class PixopsTests(unittest.TestCase):
    def test_against_naive(self):
        rnd = random.Random(1)
        for ps in (1, 2, 4, 5, 8, 16):
            for w, h in ((64, 64), (7, 3), (1, 1), (64, 1)):
                n = w * h * ps
                a = bytes(rnd.randrange(256) for _ in range(n))
                b = bytearray(a)
                for _ in range(rnd.randrange(0, 40)):  # change a few random bytes
                    b[rnd.randrange(n)] = rnd.randrange(256)
                b = bytes(b)
                m = pixops.diff_mask(a, b, ps)
                self.assertEqual(m, naive_diff(a, b, ps), (ps, w, h))
                c = bytes(rnd.randrange(256) for _ in range(n))
                self.assertEqual(pixops.select(a, c, m, n), naive_select(a, c, m, n))
                pm = pixops.mask_to_pixels(m, n, ps)
                self.assertEqual(len(pm), w * h)
                self.assertEqual(pixops.pixels_to_mask(pm, ps), m)

    def test_identical_and_full(self):
        a = bytes(range(256)) * 64
        self.assertEqual(pixops.diff_mask(a, a, 4), 0)
        b = bytes(255 - x for x in a)
        self.assertEqual(pixops.diff_mask(a, b, 4), pixops.full_mask(len(a)))
        self.assertIs(pixops.select(a, b, 0, len(a)), a)

    def test_speed(self):
        rnd = random.Random(2)
        n = 64 * 64 * 4
        a = bytes(rnd.randrange(256) for _ in range(n))
        b = bytearray(a)
        for i in range(0, n, 7):
            b[i] ^= 1
        b = bytes(b)
        t = time.perf_counter()
        for _ in range(200):
            m = pixops.diff_mask(a, b, 4)
            pixops.select(a, b, m, n)
        per = (time.perf_counter() - t) / 200
        print("\n  diff+select per 64x64 RGBA tile: %.1f us" % (per * 1e6))
        self.assertLess(per, 0.002)


class ApplyEditTests(unittest.TestCase):
    """pixops.apply_edit: an edit recorded as before -> after, applied to other content."""

    FMT = pixops.channel_format("U8", 4)

    def one(self, state, before, after, fmt=None, ps=4):
        """The edit before -> after on a one-pixel "tile" that now holds ``state``."""
        n = len(state)
        m = pixops.diff_mask(before, after, ps)
        return pixops.apply_edit(state, before, after, m, n, ps, fmt or self.FMT)

    def near(self, got, want, tol=1):
        self.assertTrue(all(abs(a - b) <= tol for a, b in zip(got, want)), "%r is not %r" % (got, want))

    def test_on_the_content_it_was_made_on_it_is_exact(self):
        out, exact = self.one(b"\x10\x20\x30\x80", b"\x10\x20\x30\x80", b"\x11\x22\x33\xc4")
        self.assertEqual((out, exact), (b"\x11\x22\x33\xc4", True))

    def test_without_a_before_or_a_format_it_replaces(self):
        n = 4
        self.assertEqual(pixops.apply_edit(b"\x01\x02\x03\x04", None, b"\x09\x09\x09\x09", pixops.full_mask(n), n, 4,
                                           self.FMT), (b"\x09\x09\x09\x09", True))
        self.assertEqual(pixops.apply_edit(b"\x01\x02\x03\x04", b"\x00\x00\x00\x00", b"\x09\x09\x09\x09",
                                           pixops.full_mask(n), n, 4, None), (b"\x09\x09\x09\x09", True))

    def test_paint_on_empty_is_painted_over_what_is_there_now(self):
        # half-strength red on an empty pixel; the pixel now holds opaque blue
        out, exact = self.one(b"\xff\x00\x00\xff", b"\x00\x00\x00\x00", b"\x00\x00\xff\x80")
        self.assertFalse(exact)
        self.near(out, b"\x7f\x00\x80\xff")

    def test_paint_on_half_transparent_content_that_has_gone(self):
        blue_half = b"\xff\x00\x00\x80"
        # red at 50 % over it: alpha .75, colour 2/3 red + 1/3 blue
        mixed = b"\x55\x00\xaa\xc0"
        out, _ = self.one(b"\x00\x00\x00\x00", blue_half, mixed)
        self.near(out, b"\x00\x00\xff\x80", tol=3)

    def test_erasing_takes_the_same_share_of_what_is_there_now(self):
        out, _ = self.one(b"\x00\xff\x00\xc8", b"\xff\x00\x00\xff", b"\xff\x00\x00\x40")
        self.near(out, b"\x00\xff\x00\x32")
        out, _ = self.one(b"\x00\xff\x00\xc8", b"\xff\x00\x00\xff", b"\x00\x00\x00\x00")
        self.assertEqual(out, b"\x00\x00\x00\x00")

    def test_content_replaced_by_something_more_transparent_stands(self):
        out, _ = self.one(b"\x00\xff\x00\xff", b"\xff\x00\x00\xff", b"\x20\x40\x60\x30")
        self.assertEqual(out, b"\x20\x40\x60\x30")

    def test_opaque_under_opaque_uses_the_colour_of_the_rest_of_the_edit(self):
        # two pixels: grey at 60 % on an empty one and on an opaque blue one; the blue has gone since
        grey = (0x80, 0x80, 0x80)
        on_empty = bytes(grey) + bytes([153])
        on_blue = bytes([int(0x80 * .6 + 255 * .4 + .5), int(0x80 * .6 + .5), int(0x80 * .6 + .5), 255])
        before = b"\x00\x00\x00\x00" + b"\xff\x00\x00\xff"
        after = on_empty + on_blue
        m = pixops.diff_mask(before, after, 4)
        out, _ = pixops.apply_edit(bytes(8), before, after, m, 8, 4, self.FMT)
        self.assertEqual(out[:4], on_empty)
        self.near(out[4:], on_empty, tol=3)

    def test_sixteen_bit(self):
        import struct
        fmt = pixops.channel_format("U16", 8)
        px16 = lambda *v: struct.pack("<4H", *v)  # noqa: E731
        out, exact = self.one(px16(65535, 0, 0, 65535), px16(0, 0, 0, 0), px16(0, 0, 65535, 32768), fmt=fmt, ps=8)
        self.assertFalse(exact)
        got = struct.unpack("<4H", out)
        self.assertTrue(all(abs(a - b) <= 2 for a, b in zip(got, (32767, 0, 32768, 65535))), got)

    def test_formats(self):
        self.assertEqual(pixops.channel_format("U8", 4), ("B", 1, 255, 4))
        self.assertEqual(pixops.channel_format("U8", 2), ("B", 1, 255, 2))   # grey + alpha
        self.assertEqual(pixops.channel_format("U16", 8), ("H", 2, 65535, 4))
        self.assertIsNone(pixops.channel_format("F32", 16))
        self.assertIsNone(pixops.channel_format("U8", 1))                    # no alpha channel

    def test_speed_of_reapplying_a_whole_tile(self):
        n = 64 * 64 * 4
        before = b"\xff\x00\x00\x80" * (64 * 64)
        after = b"\x55\x00\xaa\xc0" * (64 * 64)
        t = time.perf_counter()
        out, exact = pixops.apply_edit(bytes(n), before, after, pixops.full_mask(n), n, 4, self.FMT)
        per = time.perf_counter() - t
        print("\n  re-applying an edit on all 4096 pixels of a tile: %.1f ms" % (per * 1e3))
        self.assertFalse(exact)
        self.assertLess(per, 0.25)


if __name__ == "__main__":
    unittest.main()
