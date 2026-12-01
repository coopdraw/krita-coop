"""Per-pixel tile operations without numpy.

Tiles are raw pixel bytes (``ps`` bytes per pixel).  Masks are Python big
integers with every byte of a selected pixel set to 0xFF, so comparing,
selecting and merging a 64x64 tile costs a handful of C-level big-int
operations (tens of microseconds) instead of a Python loop over pixels.
"""

import zlib

_NONZERO_TO_FF = bytes([0] + [255] * 255)
_low_cache = {}
_full_cache = {}
_zero_cache = {}
_zcrc_cache = {}


def zero(n):
    z = _zero_cache.get(n)
    if z is None:
        z = _zero_cache[n] = bytes(n)
    return z


def zero_crc(n):
    c = _zcrc_cache.get(n)
    if c is None:
        c = _zcrc_cache[n] = zlib.crc32(zero(n))
    return c


def _low_mask(n, ps):
    key = (n, ps)
    m = _low_cache.get(key)
    if m is None:
        m = _low_cache[key] = int.from_bytes((b"\xff" + bytes(ps - 1)) * (n // ps), "little")
    return m


def full_mask(n):
    m = _full_cache.get(n)
    if m is None:
        m = _full_cache[n] = (1 << (8 * n)) - 1
    return m


def _collapse(m, ps):
    """OR the bytes of each pixel into the pixel's first byte."""
    if ps & (ps - 1) == 0:
        s = 8
        while s < 8 * ps:
            m |= m >> s
            s <<= 1
        return m
    acc = m
    for k in range(1, ps):
        acc |= m >> (8 * k)
    return acc


def _spread(m, ps):
    """Copy each pixel's first byte into all of its bytes."""
    if ps & (ps - 1) == 0:
        s = 8
        while s < 8 * ps:
            m |= m << s
            s <<= 1
        return m
    acc = m
    for k in range(1, ps):
        acc |= m << (8 * k)
    return acc


def diff_mask(a, b, ps):
    """Mask of the pixels that differ between ``a`` and ``b`` (0 when identical)."""
    if a == b:
        return 0
    n = len(a)
    x = (int.from_bytes(a, "little") ^ int.from_bytes(b, "little")).to_bytes(n, "little")
    m = int.from_bytes(x.translate(_NONZERO_TO_FF), "little")
    return _spread(_collapse(m, ps) & _low_mask(n, ps), ps)


def select(a, b, m, n):
    """Pixels of ``b`` where ``m`` is set, ``a`` elsewhere."""
    if m == 0:
        return a
    if m == full_mask(n):
        return b
    A = int.from_bytes(a, "little")
    B = int.from_bytes(b, "little")
    return ((A & ~m) | (B & m)).to_bytes(n, "little")


def mask_to_pixels(m, n, ps):
    """One byte per pixel (0x00 / 0xFF) - the compact form sent over the wire."""
    return m.to_bytes(n, "little")[0::ps]


def pixels_to_mask(pm, ps):
    buf = bytearray(len(pm) * ps)
    buf[0::ps] = pm
    return _spread(int.from_bytes(bytes(buf).translate(_NONZERO_TO_FF), "little"), ps)


# ---- re-applying an edit on other content ------------------------------------------------------
#
# An edit is recorded as "these pixels were ``before`` and became ``vals``".  Where the content
# under it is still ``before``, applying it means taking ``vals``.  Where the content is something
# else now (someone else painted there in the meantime, or an older stroke under it was undone),
# the edit is re-applied: what it added is worked out from before/after and painted on what is
# there now.  That is exact for paint over (partly) transparent content and for erasing; over
# fully opaque content the paint's colour is taken from the rest of the same edit (exact for a
# stroke of one colour), or else guessed as the strongest colour that fits.

def channel_format(depth, ps):
    """How to read a pixel's channels: (memoryview format, bytes per channel, largest value,
    channels).  None for formats edits can't be re-applied in (they just replace pixels).
    In all of Krita's colour spaces the alpha channel is the last one."""
    if depth == "U8":
        code, size, top = "B", 1, 255
    elif depth == "U16":
        code, size, top = "H", 2, 65535
    else:
        return None
    if ps % size or ps // size < 2:
        return None
    return code, size, top, ps // size


def _clamp(v, top):
    v = int(v + 0.5)
    return 0 if v < 0 else top if v > top else v


def _solve_paint(B, O, top, na):
    """Colour and strength of the paint that turned pixel B into O, when alpha went up from a
    not fully opaque B (the exact case).  None otherwise."""
    ab, ao = B[na], O[na]
    if ab >= top or ao <= ab:
        return None
    a = (ao - ab) / float(top - ab)
    k = ab * (1.0 - a)
    return [(O[c] * ao - B[c] * k) / (a * top) for c in range(na)], a


def paint_colour(before, vals, m, ps, fmt):
    """The colour an edit painted with, averaged over the pixels where that can be worked out
    exactly (weighted by strength).  None if there are no such pixels."""
    code, size, top, nch = fmt
    na = nch - 1
    n = len(vals)
    bv = memoryview(before).cast(code) if size > 1 else before
    ov = memoryview(vals).cast(code) if size > 1 else vals
    pm = mask_to_pixels(m, n, ps)
    acc = [0.0] * na
    weight = 0.0
    i = pm.find(b"\xff")
    while i >= 0:
        o = i * nch
        r = _solve_paint(bv[o:o + nch], ov[o:o + nch], top, na)
        if r is not None and r[1] >= 0.05:
            for c in range(na):
                acc[c] += min(max(r[0][c], 0.0), top) * r[1]
            weight += r[1]
        i = pm.find(b"\xff", i + 1)
    if weight <= 0.0:
        return None
    return [v / weight for v in acc]


def _over(S, C, a, top, na):
    """Paint colour C with strength a over pixel S."""
    sa = S[na] / float(top)
    ra = a + sa * (1.0 - a)
    if ra <= 0.0:
        return (0,) * (na + 1)
    k = sa * (1.0 - a)
    out = [_clamp((C[c] * a + S[c] * k) / ra, top) for c in range(na)]
    out.append(_clamp(ra * top, top))
    return out


def _repaint_pixel(B, O, S, top, na, colour):
    """What pixel S becomes when the edit B -> O is applied to it. ``colour()`` gives the
    edit's paint colour (or None)."""
    ab, ao = B[na], O[na]
    if ao < ab:
        tol = top >> 7
        if ao and any(abs(O[c] - B[c]) > tol for c in range(na)):
            return O  # replaced by something else (moved, filtered...): the result stands
        ra = (S[na] * ao + ab // 2) // ab  # erased: the same share of what is there now
        if ra == 0:
            return (0,) * (na + 1)
        return tuple(S[:na]) + (ra,)
    r = _solve_paint(B, O, top, na)
    if r is not None:
        return _over(S, [min(max(v, 0.0), top) for v in r[0]], r[1], top, na)
    if all(O[c] == B[c] for c in range(na)):
        return S  # the edit did not change this pixel
    # alpha stayed the same (opaque, or alpha-locked): only the colours tell
    C = colour()
    a = None
    if C is not None:
        den = sum((C[c] - B[c]) ** 2 for c in range(na))
        if den > 0.5:
            a = sum((O[c] - B[c]) * (C[c] - B[c]) for c in range(na)) / den
            a = min(max(a, 0.0), 1.0)
            miss = sum((O[c] - (B[c] + a * (C[c] - B[c]))) ** 2 for c in range(na))
            if miss > na * (top * 0.03) ** 2:
                a = None  # the edit's main colour doesn't explain this pixel
    if a is None:  # the weakest paint (so the strongest colour) that explains the change
        a = 0.0
        for c in range(na):
            if O[c] > B[c]:
                a = max(a, (O[c] - B[c]) / float(top - B[c]))
            elif O[c] < B[c]:
                a = max(a, (B[c] - O[c]) / float(B[c]))
        C = [min(max(B[c] + (O[c] - B[c]) / a, 0.0), top) for c in range(na)]
    if ab >= top:
        return _over(S, C, a, top, na)
    if S[na] == 0:
        return S
    out = [_clamp(S[c] + a * (C[c] - S[c]), top) for c in range(na)]  # alpha-locked recolouring
    out.append(S[na])
    return out


_UNSET = object()


def apply_edit(state, before, vals, m, n, ps, fmt, memo=None):
    """Apply the edit "pixels in mask ``m`` were ``before`` and became ``vals``" to ``state``.

    Returns ``(new_state, exact)``; ``exact`` is True when ``state`` was ``before`` on all of
    ``m`` (the result is then simply ``vals`` there).  ``before`` None, or ``fmt`` None, means
    the edit replaces pixels.  ``memo`` (a one-element list) keeps the edit's paint colour
    between calls for the same edit."""
    if before is None or fmt is None or m == 0:
        return select(state, vals, m, n), True
    d = diff_mask(state, before, ps) & m
    if d == 0:
        return select(state, vals, m, n), True
    code, size, top, nch = fmt
    na = nch - 1
    out = bytearray(select(state, vals, m & ~d, n))
    if size > 1:
        sv, bv, ov, wv = (memoryview(state).cast(code), memoryview(before).cast(code),
                          memoryview(vals).cast(code), memoryview(out).cast(code))
    else:
        sv, bv, ov, wv = state, before, vals, out
    if memo is None:
        memo = [_UNSET]

    def colour():
        if memo[0] is _UNSET:
            memo[0] = paint_colour(before, vals, m, ps, fmt)
        return memo[0]

    pm = mask_to_pixels(d, n, ps)
    i = pm.find(b"\xff")
    while i >= 0:
        o = i * nch
        res = _repaint_pixel(bv[o:o + nch], ov[o:o + nch], sv[o:o + nch], top, na, colour)
        for c in range(nch):
            wv[o + c] = res[c]
        i = pm.find(b"\xff", i + 1)
    return bytes(out), False
