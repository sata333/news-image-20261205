#!/usr/bin/env python3
"""news-image-20261205 — "The World Today": Saturday 5 December 2026 in one image.

Draws a 1024x1024 newspaper front page with Python's standard library ONLY.
No PIL, no network, no system fonts at run time: TrueType fonts bundled in
fonts/ are parsed and rasterised by the Font class below, and the PNG is
encoded by hand with zlib. Output is fully deterministic: same input data
always produces byte-identical output.

Usage:
    python3 main.py                 # writes output/entry.png (or $MAKEFUN_OUTPUT_DIR)
    python3 main.py --test empty    # robustness check: zero stories
    python3 main.py --test single   # robustness check: one region, one story
"""

import math
import os
import struct
import sys
import zlib

# --------------------------------------------------------------------------
# TrueType font parsing and rasterisation (stdlib only)
# --------------------------------------------------------------------------

def _u16(b, o):
    return struct.unpack_from(">H", b, o)[0]


def _i16(b, o):
    return struct.unpack_from(">h", b, o)[0]


def _u32(b, o):
    return struct.unpack_from(">I", b, o)[0]


def _i32(b, o):
    return struct.unpack_from(">i", b, o)[0]


def _f2dot14(b, o):
    return _i16(b, o) / 16384.0


class Font:
    """Minimal TrueType reader: cmap (fmt 4/12), hmtx, glyf (simple+compound).

    Renders glyphs to greyscale bitmaps with 2x2 supersampling for smooth
    edges. All results are cached; rendering is deterministic.
    """

    def __init__(self, path):
        with open(path, "rb") as fh:
            self.data = fh.read()
        d = self.data
        if d[:4] not in (b"\x00\x01\x00\x00", b"true", b"OTTO"):
            raise ValueError("not a TrueType font: %s" % path)
        n_tables = _u16(d, 4)
        self.tables = {}
        for i in range(n_tables):
            o = 12 + i * 16
            tag = d[o:o + 4].decode("latin-1")
            self.tables[tag] = (_u32(d, o + 8), _u32(d, o + 12))
        head_off, _ = self.tables["head"]
        self.units_per_em = _u16(d, head_off + 18)
        self.index_to_loc_format = _i16(d, head_off + 50)
        maxp_off, _ = self.tables["maxp"]
        self.num_glyphs = _u16(d, maxp_off + 4)
        hhea_off, _ = self.tables["hhea"]
        self.ascent = _i16(d, hhea_off + 4)
        self.descent = _i16(d, hhea_off + 6)
        self.line_gap = _i16(d, hhea_off + 8)
        self.num_hmetrics = _u16(d, hhea_off + 34)
        self._cmap = self._load_cmap()
        self._glyph_cache = {}
        self._outline_cache = {}

    # -- tables ------------------------------------------------------------
    def _load_cmap(self):
        d = self.data
        off, _ = self.tables["cmap"]
        n = _u16(d, off + 2)
        best = None
        for i in range(n):
            plat, enc = _u16(d, off + 4 + i * 8), _u16(d, off + 6 + i * 8)
            sub = _u32(d, off + 8 + i * 8)
            fmt = _u16(d, off + sub)
            # Prefer Unicode full (3,10) fmt12, then (3,1)/(0,*) fmt4.
            score = 0
            if fmt == 12 and (plat, enc) in ((3, 10), (0, 4)):
                score = 3
            elif fmt == 4 and (plat, enc) in ((3, 1), (0, 3), (0, 1)):
                score = 2
            elif fmt == 4:
                score = 1
            if score and (best is None or score > best[0]):
                best = (score, off + sub, fmt)
        if best is None:
            return {}
        _, sub_off, fmt = best
        cmap = {}
        if fmt == 12:
            n_groups = _u32(d, sub_off + 12)
            for i in range(n_groups):
                o = sub_off + 16 + i * 12
                start, end, g0 = _u32(d, o), _u32(d, o + 4), _u32(d, o + 8)
                for c in range(start, end + 1):
                    cmap[c] = g0 + (c - start)
        else:  # format 4
            seg_count = _u16(d, sub_off + 6) // 2
            end_off = sub_off + 14
            start_off = end_off + 2 + seg_count * 2
            delta_off = start_off + seg_count * 2
            range_off = delta_off + seg_count * 2
            for i in range(seg_count):
                end_c = _u16(d, end_off + i * 2)
                start_c = _u16(d, start_off + i * 2)
                delta = _i16(d, delta_off + i * 2)
                ro = _u16(d, range_off + i * 2)
                for c in range(start_c, end_c + 1):
                    if c == 0xFFFF:
                        continue
                    if ro == 0:
                        g = (c + delta) & 0xFFFF
                    else:
                        go = range_off + i * 2 + ro + (c - start_c) * 2
                        g = _u16(d, go)
                        if g:
                            g = (g + delta) & 0xFFFF
                    cmap[c] = g
        return cmap

    def glyph_id(self, ch):
        return self._cmap.get(ord(ch), 0)

    def advance(self, gid):
        d = self.data
        off, _ = self.tables["hmtx"]
        if gid < self.num_hmetrics:
            return _u16(d, off + gid * 4)
        return _u16(d, off + (self.num_hmetrics - 1) * 4)

    # -- outlines ----------------------------------------------------------
    def _glyph_offset(self, gid):
        d = self.data
        off, _ = self.tables["loca"]
        if self.index_to_loc_format == 1:
            o0 = _u32(d, off + gid * 4)
            o1 = _u32(d, off + (gid + 1) * 4)
        else:
            o0 = _u16(d, off + gid * 2) * 2
            o1 = _u16(d, off + (gid + 1) * 2) * 2
        goff, _ = self.tables["glyf"]
        return goff + o0, goff + o1

    def outline(self, gid, depth=0):
        """Return list of contours; each contour is a list of (x, y, on_curve)
        points in font units. Compound glyphs are flattened with transforms."""
        if gid in self._outline_cache:
            return self._outline_cache[gid]
        if gid >= self.num_glyphs or depth > 4:
            return []
        d = self.data
        o0, o1 = self._glyph_offset(gid)
        if o1 <= o0:
            self._outline_cache[gid] = []
            return []
        n_contours = _i16(d, o0)
        if n_contours < 0:
            contours = self._compound_outline(d, o0, depth)
        elif n_contours == 0:
            contours = []
        else:
            contours = self._simple_outline(d, o0, n_contours)
        self._outline_cache[gid] = contours
        return contours

    def _simple_outline(self, d, o0, n_contours):
        end_pts = [_u16(d, o0 + 10 + i * 2) for i in range(n_contours)]
        n_points = end_pts[-1] + 1
        instr_len = _u16(d, o0 + 10 + n_contours * 2)
        p = o0 + 10 + n_contours * 2 + 2 + instr_len
        flags = []
        while len(flags) < n_points:
            f = d[p]
            p += 1
            flags.append(f)
            if f & 0x08:  # repeat
                rep = d[p]
                p += 1
                flags.extend([f] * rep)
        xs = []
        x = 0
        for f in flags:
            if f & 0x02:  # x short
                dx = d[p]
                p += 1
                if not (f & 0x10):
                    dx = -dx
            elif f & 0x10:
                dx = 0
            else:
                dx = _i16(d, p)
                p += 2
            x += dx
            xs.append(x)
        ys = []
        y = 0
        for f in flags:
            if f & 0x04:  # y short
                dy = d[p]
                p += 1
                if not (f & 0x20):
                    dy = -dy
            elif f & 0x20:
                dy = 0
            else:
                dy = _i16(d, p)
                p += 2
            y += dy
            ys.append(y)
        contours = []
        start = 0
        for end in end_pts:
            pts = [(xs[i], ys[i], bool(flags[i] & 0x01))
                   for i in range(start, end + 1)]
            contours.append(pts)
            start = end + 1
        return contours

    def _compound_outline(self, d, o0, depth):
        p = o0 + 10
        contours = []
        while True:
            flags = _u16(d, p)
            comp_gid = _u16(d, p + 2)
            p += 4
            if flags & 0x0001:  # args are xy values
                arg1 = _i16(d, p)
                arg2 = _i16(d, p + 2)
                p += 4
                dx, dy = arg1, arg2
            else:  # args are point numbers; ignore matching, use 0 offset
                p += 4
                dx, dy = 0, 0
            a = b = c = e = 0.0
            a, e = 1.0, 1.0
            if flags & 0x0008:  # WE_HAVE_A_SCALE
                s = _f2dot14(d, p)
                p += 2
                a, e = s, s
            elif flags & 0x0040:  # X_AND_Y_SCALE
                a = _f2dot14(d, p)
                e = _f2dot14(d, p + 2)
                p += 4
            elif flags & 0x0080:  # TWO_BY_TWO
                a = _f2dot14(d, p)
                b = _f2dot14(d, p + 2)
                c = _f2dot14(d, p + 4)
                e = _f2dot14(d, p + 6)
                p += 8
            sub = self.outline(comp_gid, depth + 1)
            for contour in sub:
                contours.append(
                    [(x * a + y * c + dx, x * b + y * e + dy, on)
                     for (x, y, on) in contour])
            if not (flags & 0x0020):  # MORE_COMPONENTS
                break
        return contours

    # -- rasterisation -----------------------------------------------------
    def render_glyph(self, gid, px):
        """Return (alpha_rows, width, height, x0, y0_top) for glyph at size px.

        alpha_rows is a bytes object of width*height greyscale values (0-255).
        (x0, y0_top) is the top-left of the bitmap relative to the pen origin
        (baseline), in pixels, rounded deterministically.
        """
        key = (gid, px)
        if key in self._glyph_cache:
            return self._glyph_cache[key]
        contours = self.outline(gid)
        scale = px / float(self.units_per_em)
        if not contours:
            res = (b"", 0, 0, 0, 0)
            self._glyph_cache[key] = res
            return res
        # Flatten outlines to line segments in pixel space (2x supersample).
        ss = 2
        sscale = scale * ss
        xmin = ymin = None
        xmax = ymax = None
        segs = []
        for contour in contours:
            pts = _expand_contour(contour)
            if len(pts) < 2:
                continue
            flat = []
            for i, (x, y) in enumerate(pts):
                px_x, px_y = x * sscale, -y * sscale
                flat.append((px_x, px_y))
                xmin = px_x if xmin is None else min(xmin, px_x)
                xmax = px_x if xmax is None else max(xmax, px_x)
                ymin = px_y if ymin is None else min(ymin, px_y)
                ymax = px_y if ymax is None else max(ymax, px_y)
            for i in range(len(flat)):
                segs.append((flat[i], flat[(i + 1) % len(flat)]))
        if not segs or xmin is None:
            res = (b"", 0, 0, 0, 0)
            self._glyph_cache[key] = res
            return res
        ox = math.floor(xmin)
        oy = math.floor(ymin)
        w = int(math.ceil(xmax)) - ox + 1
        h = int(math.ceil(ymax)) - oy + 1
        if w <= 0 or h <= 0 or w > 400 or h > 400:
            res = (b"", 0, 0, 0, 0)
            self._glyph_cache[key] = res
            return res
        # Scanline fill, non-zero winding, at supersampled resolution.
        edges = []
        for (x0, y0), (x1, y1) in segs:
            if y0 == y1:
                continue
            edges.append((x0 - ox, y0 - oy, x1 - ox, y1 - oy))
        buf = bytearray(w * h)
        for row in range(h):
            yc = row + 0.5
            crossings = []
            for (x0, y0, x1, y1) in edges:
                if (y0 <= yc < y1) or (y1 <= yc < y0):
                    t = (yc - y0) / (y1 - y0)
                    xc = x0 + t * (x1 - x0)
                    crossings.append((xc, 1 if y1 > y0 else -1))
            if not crossings:
                continue
            crossings.sort()
            winding = 0
            run_start = None
            for xc, d in crossings:
                if winding == 0:
                    run_start = xc
                winding += d
                if winding == 0 and run_start is not None:
                    x_a = max(0, int(math.floor(run_start)))
                    x_b = min(w, int(math.ceil(xc)))
                    for xx in range(x_a, x_b):
                        buf[row * w + xx] = 255
                    run_start = None
        # Downsample 2x2 -> 1 pixel alpha.
        dw, dh = (w + 1) // 2, (h + 1) // 2
        out = bytearray(dw * dh)
        for yy in range(dh):
            for xx in range(dw):
                s = 0
                for dy in (0, 1):
                    for dx in (0, 1):
                        sx, sy = xx * 2 + dx, yy * 2 + dy
                        if sx < w and sy < h:
                            s += buf[sy * w + sx]
                out[yy * dw + xx] = (s + 2) // 4
        res = (bytes(out), dw, dh, int(math.floor(ox / ss)),
               int(math.floor(oy / ss)))
        self._glyph_cache[key] = res
        return res

    def text_width(self, text, px):
        scale = px / float(self.units_per_em)
        total = 0.0
        for ch in text:
            total += self.advance(self.glyph_id(ch)) * scale
        return total

    def line_height(self, px):
        return (self.ascent - self.descent + self.line_gap) * px / self.units_per_em


def _expand_contour(contour):
    """Convert on/off-curve points to a polyline of on-curve points.

    Quadratic segments are flattened with a fixed subdivision count that
    depends only on chord length, so output is deterministic.
    """
    pts = list(contour)
    n = len(pts)
    if n == 0:
        return []
    # Rotate so the contour starts on an on-curve point.
    if not pts[0][2]:
        if pts[-1][2]:
            pts = [pts[-1]] + pts[:-1]
        else:
            # Two off-curve points in a row at the seam: insert midpoint.
            mx = (pts[0][0] + pts[-1][0]) / 2.0
            my = (pts[0][1] + pts[-1][1]) / 2.0
            pts = [(mx, my, True)] + pts
            n += 1
    out = []
    i = 0
    while i < n:
        x0, y0, _on0 = pts[i]
        x1, y1, on1 = pts[(i + 1) % n]
        if on1:
            out.append((x0, y0))
            i += 1
        else:
            x2, y2, _on2 = pts[(i + 2) % n]
            # Quadratic from (x0,y0) via (x1,y1) to (x2,y2).
            chord = math.hypot(x2 - x0, y2 - y0)
            steps = max(2, min(24, int(chord / 90.0) + 3))
            for s in range(steps):
                t = s / float(steps)
                mt = 1.0 - t
                qx = mt * mt * x0 + 2 * mt * t * x1 + t * t * x2
                qy = mt * mt * y0 + 2 * mt * t * y1 + t * t * y2
                out.append((qx, qy))
            i += 2
    return out


# --------------------------------------------------------------------------
# Canvas: RGB image, drawing primitives, PNG encoder
# --------------------------------------------------------------------------

class Canvas:
    def __init__(self, w, h, bg):
        self.w, self.h = w, h
        self.buf = bytearray(w * h * 3)
        r, g, b = bg
        for i in range(0, len(self.buf), 3):
            self.buf[i] = r
            self.buf[i + 1] = g
            self.buf[i + 2] = b

    def _idx(self, x, y):
        return (y * self.w + x) * 3

    def set_px(self, x, y, color):
        if 0 <= x < self.w and 0 <= y < self.h:
            i = self._idx(x, y)
            self.buf[i], self.buf[i + 1], self.buf[i + 2] = color

    def blend_px(self, x, y, color, alpha):
        """Alpha 0-255 over the current pixel."""
        if alpha <= 0 or not (0 <= x < self.w and 0 <= y < self.h):
            return
        if alpha >= 255:
            self.set_px(x, y, color)
            return
        i = self._idx(x, y)
        inv = 255 - alpha
        self.buf[i] = (color[0] * alpha + self.buf[i] * inv) // 255
        self.buf[i + 1] = (color[1] * alpha + self.buf[i + 1] * inv) // 255
        self.buf[i + 2] = (color[2] * alpha + self.buf[i + 2] * inv) // 255

    def fill_rect(self, x, y, w, h, color):
        x0 = max(0, int(x))
        y0 = max(0, int(y))
        x1 = min(self.w, int(x + w))
        y1 = min(self.h, int(y + h))
        if x1 <= x0 or y1 <= y0:
            return
        row = bytes(color) * (x1 - x0)
        for yy in range(y0, y1):
            i = self._idx(x0, yy)
            self.buf[i:i + len(row)] = row

    def rect(self, x, y, w, h, color, lw=1):
        self.fill_rect(x, y, w, lw, color)
        self.fill_rect(x, y + h - lw, w, lw, color)
        self.fill_rect(x, y, lw, h, color)
        self.fill_rect(x + w - lw, y, lw, h, color)

    def hline(self, x, y, w, color, lw=1):
        self.fill_rect(x, y, w, lw, color)

    def vline(self, x, y, h, color, lw=1):
        self.fill_rect(x, y, lw, h, color)

    def line(self, x0, y0, x1, y1, color, lw=1):
        dx = x1 - x0
        dy = y1 - y0
        steps = max(abs(dx), abs(dy), 1)
        for s in range(steps + 1):
            t = s / float(steps)
            cx = int(round(x0 + dx * t))
            cy = int(round(y0 + dy * t))
            half = lw // 2
            for ox in range(-half, half + 1):
                for oy in range(-half, half + 1):
                    self.set_px(cx + ox, cy + oy, color)

    def fill_circle(self, cx, cy, r, color):
        for yy in range(int(cy - r), int(cy + r) + 1):
            dy = yy - cy
            half = int(math.sqrt(max(0, r * r - dy * dy)))
            self.fill_rect(cx - half, yy, half * 2 + 1, 1, color)

    def ring(self, cx, cy, r, color, lw=2):
        for yy in range(int(cy - r - lw), int(cy + r + lw) + 1):
            dy = yy - cy
            for sgn in (1, -1):
                pass
            half_o = math.sqrt(max(0, (r + lw) * (r + lw) - dy * dy))
            half_i = math.sqrt(max(0, r * r - dy * dy)) if abs(dy) < r else 0
            self.fill_rect(int(cx - half_o), yy, int(half_o - half_i) + 1, 1, color)
            self.fill_rect(int(cx + half_i), yy, int(half_o - half_i) + 1, 1, color)

    def fill_poly(self, points, color):
        """Scanline fill for a simple polygon (even-odd)."""
        if len(points) < 3:
            return
        ymin = int(min(p[1] for p in points))
        ymax = int(max(p[1] for p in points))
        n = len(points)
        for yy in range(max(0, ymin), min(self.h, ymax + 1)):
            yc = yy + 0.5
            xs = []
            for i in range(n):
                x0, y0 = points[i]
                x1, y1 = points[(i + 1) % n]
                if (y0 <= yc < y1) or (y1 <= yc < y0):
                    t = (yc - y0) / (y1 - y0)
                    xs.append(x0 + t * (x1 - x0))
            xs.sort()
            for k in range(0, len(xs) - 1, 2):
                self.fill_rect(int(math.ceil(xs[k])), yy,
                               int(math.floor(xs[k + 1])) - int(math.ceil(xs[k])) + 1,
                               1, color)

    # -- text --------------------------------------------------------------
    def draw_text(self, font, text, x, y, size, color):
        """Draw text with its baseline at (x, y). Returns width in pixels."""
        pen = float(x)
        scale = size / float(font.units_per_em)
        for ch in text:
            gid = font.glyph_id(ch)
            alpha, gw, gh, bx, by = font.render_glyph(gid, size)
            if gw and gh:
                ox = int(round(pen)) + bx
                oy = int(round(y)) + by
                for row in range(gh):
                    base = row * gw
                    for col in range(gw):
                        a = alpha[base + col]
                        if a:
                            self.blend_px(ox + col, oy + row, color, a)
            pen += font.advance(gid) * scale
        return pen - x

    def text_width(self, font, text, size):
        return font.text_width(text, size)


def write_png(canvas, path):
    w, h = canvas.w, canvas.h
    raw = bytearray()
    row_len = w * 3
    for y in range(h):
        raw.append(0)  # filter: none
        start = y * row_len
        raw += canvas.buf[start:start + row_len]
    comp = zlib.compress(bytes(raw), 9)

    def chunk(tag, data):
        out = struct.pack(">I", len(data)) + tag + data
        out += struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        return out

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", ihdr)
    png += chunk(b"IDAT", comp)
    png += chunk(b"IEND", b"")
    with open(path, "wb") as fh:
        fh.write(png)
    return len(png)

# --------------------------------------------------------------------------
# Colours
# --------------------------------------------------------------------------
PAPER = (247, 243, 232)
INK = (20, 33, 61)
INK_SOFT = (58, 66, 86)
RULE = (20, 33, 61)
RED = (185, 28, 28)
BLUE = (29, 78, 216)
TEAL = (15, 118, 110)
AMBER = (180, 83, 9)
GREEN = (21, 128, 61)
PURPLE = (109, 40, 217)
SLATE = (71, 85, 105)
CARD_BG = (255, 253, 247)
CARD_TINT = (238, 234, 220)
WHITE = (255, 255, 255)
SEA = (214, 226, 232)
LAND = (47, 94, 110)

# --------------------------------------------------------------------------
# The day's news — 38 stories, all first reported on 5 December 2026 (UTC).
# Sources verified live on 6 December 2026 (JST) across AP, Reuters,
# Bloomberg, CNBC, ESPN, Japan Times, Kyiv Independent, Horizon,
# Open Chronicle, News Observatory, Rediff, TRT World, GaiaDB, sumi.news.
# "CLAIMED" marks figures that differ between reports or rest on one source.
# --------------------------------------------------------------------------

HERO = [
    {
        "headline": "F-16 down near Hormuz; pilot rescued",
        "body": "A US fighter jet crashed near the Strait of Hormuz; an uncrewed US boat pulled its pilot from the sea.",
        "source": "AP · JAPAN TIMES",
        "icon": "jet",
        "accent": BLUE,
    },
    {
        "headline": "Hasan executed by firing squad",
        "body": "Nidal Hasan was shot at Fort Hood — the US military's first execution since 1961, and first by firing squad since 1945.",
        "source": "AP · TRT WORLD",
        "icon": "scales",
        "accent": RED,
    },
    {
        "headline": "Tunnel lorry fire kills 26 in Fujian",
        "body": "A lorry caught fire in a motorway tunnel in south-east China; 26 people died in the smoke and flames.",
        "source": "HORIZON",
        "icon": "flame",
        "accent": AMBER,
    },
]

CARDS = [
    {
        "headline": "Missile hits Kyiv mall; four killed",
        "body": "Russian missile hit the Oasis mall in Kyiv; four killed, 12 wounded.",
        "source": "REUTERS", "icon": "missile", "accent": RED,
    },
    {
        "headline": "Gunmen storm Reko Diq mine in Pakistan",
        "body": "Baloch gunmen hit the Canadian-run mine; nine killed, 30 hostages. [CLAIMED]",
        "source": "HORIZON · AP", "icon": "mine", "accent": AMBER,
    },
    {
        "headline": "China samples asteroid Kamo'oalewa",
        "body": "Tianwen-2 sampled asteroid 2016 HO3; samples due back in 2027.",
        "source": "NEWS OBSERVATORY", "icon": "asteroid", "accent": PURPLE,
    },
    {
        "headline": "$40 HIV jab reaches Zambia",
        "body": "Twice-yearly HIV jab lenacapavir, nearly 100% effective, lands at ~$40 a year.",
        "source": "NEWS OBSERVATORY", "icon": "syringe", "accent": GREEN,
    },
    {
        "headline": "Riyadh vows response to Houthi attacks",
        "body": "Riyadh announced a military response, citing civilian protection.",
        "source": "OPEN CHRONICLE", "icon": "flag", "accent": TEAL,
    },
    {
        "headline": "Gambia votes; Barrow seeks third term",
        "body": "Gambians dropped marbles into drums to pick a president amid price worries.",
        "source": "REUTERS · AP", "icon": "ballot", "accent": BLUE,
    },
    {
        "headline": "Myanmar strikes hit wedding, market",
        "body": "Junta strikes killed at least 30 at a wedding and a market. [CLAIMED]",
        "source": "GAIADB", "icon": "burst", "accent": RED,
    },
    {
        "headline": "Blast kills five at Russian nuclear centre",
        "body": "An explosion at the Sarov weapons research centre killed five people.",
        "source": "HORIZON", "icon": "atom", "accent": SLATE,
    },
    {
        "headline": "Markets slide as chip fears spread",
        "body": "Nasdaq fell 2.4%, the S&P 1.5% and the Nikkei 2.7% on chip fears.",
        "source": "HORIZON", "icon": "chart", "accent": RED,
    },
    {
        "headline": "Nvidia delays 10-Q; Huang grilled",
        "body": "Nvidia held back its 10-Q filing as its chief faced Congress on China chips.",
        "source": "CNBC", "icon": "chip", "accent": GREEN,
    },
    {
        "headline": "Chelsea thrash Liverpool 3–0",
        "body": "Caicedo, Emegha and Estevao scored after Liverpool went down to ten men.",
        "source": "ESPN", "icon": "soccer", "accent": BLUE,
    },
    {
        "headline": "Kopylov beats Adesanya in Riyadh",
        "body": "Roman Kopylov beat Israel Adesanya on points in the UFC main event in Riyadh.",
        "source": "ESPN · UFC", "icon": "octagon", "accent": PURPLE,
    },
]

SECTIONS = [
    ("NORTH AMERICA", BLUE, [
        ("Waltz named White House press secretary", "JAPAN TIMES"),
        ("Bolton jailed six months over classified files", "JAPAN TIMES"),
        ("US jobs flat; unemployment falls to 4.0%", "BLS"),
    ]),
    ("LATIN AMERICA & CARIBBEAN", TEAL, [
        ("Venezuela opposition convoy attacked", "OPEN CHRONICLE"),
        ("Plane drops leaflets over Havana urging votes", "HORIZON"),
    ]),
    ("EUROPE WEST", SLATE, [
        ("Belgium budget talks to avert collapse", "REUTERS"),
        ("AfD eyes first state premier in Saxony-Anhalt", "REUTERS"),
        ("France to halve Russian tourist visas in 2027 [CLAIMED]", "OPEN CHRONICLE"),
    ]),
    ("EUROPE EAST & UKRAINE", RED, [
        ("EU sends Ukraine €1.8bn defence loan", "OPEN CHRONICLE"),
        ("UK backs NATO downing Russian missiles", "KYIV INDEPENDENT"),
    ]),
    ("MIDDLE EAST", AMBER, [
        ("Tanker attacked off Fujairah", "OPEN CHRONICLE"),
        ("Hezbollah vows open-ended street protests", "MINS.NEWS"),
    ]),
    ("AFRICA", GREEN, [
        ("23 migrants drown off Tunisia, four children", "HORIZON"),
        ("Kenya wildlife chief arrested in power row", "GAIADB"),
        ("Morocco–Algeria row over zellige tiles", "GAIADB"),
    ]),
    ("SOUTH ASIA", PURPLE, [
        ("School blast kills 10 in Afghanistan", "GAIADB"),
        ("Narang to lead India's Olympic body", "REDIFF"),
    ]),
    ("EAST ASIA & PACIFIC", TEAL, [
        ("Malang bullying death shocks Indonesia", "HORIZON"),
        ("Japan leads Tokyo Grand Slam judo, day one", "SUMI.NEWS"),
    ]),
    ("MARKETS & BUSINESS", SLATE, [
        ("Fed and Bank of Canada set for rate rises", "BLOOMBERG"),
        ("Canada growth stalls at 1.7%", "GAIADB"),
    ]),
    ("TECH, SCIENCE & SPORT", BLUE, [
        ("Cognition raises $3bn+ at $78bn valuation", "NEWS OBSERVATORY"),
        ("Sindarov holds chess title lead over Gukesh", "ESPN"),
    ]),
]

TIMELINE = [
    ("08:00", "Gambia votes; Barrow seeks a third term"),
    ("~12:00", "Fujian tunnel fire toll confirmed at 26"),
    ("~15:00", "US F-16 down near Hormuz; pilot rescued"),
    ("~17:30", "Chelsea beat Liverpool 3–0"),
    ("18:00", "UFC Fight Night under way in Riyadh"),
    ("20:57", "US confirms first military execution since 1961"),
    ("21:23", "Musk accuses Gates of seeking USAID control"),
]

MAP_MARKERS = [
    # (label, lat, lon, label dx, label dy) — badges sit over open sea
    ("KYIV", 50.45, 30.52, -24, -16),
    ("TEXAS", 31.00, -97.80, -46, 12),
    ("GAMBIA", 13.44, -16.58, -58, 14),
    ("HORMUZ", 26.50, 56.50, 10, 16),
    ("FUJIAN", 26.00, 118.00, 8, -14),
]

FOOTER_SOURCES = ("AP · Reuters · Bloomberg · CNBC · ESPN · Japan Times · "
                  "Kyiv Independent · Horizon · Open Chronicle · News "
                  "Observatory · Rediff · TRT World · GaiaDB · sumi.news")


def story_count():
    return len(HERO) + len(CARDS) + sum(len(items) for _n, _c, items in SECTIONS)


# --------------------------------------------------------------------------
# Text helpers — with the overlap guard: line pitch must be >= font height x1.15
# --------------------------------------------------------------------------

def wrap_text(font, text, size, max_w):
    words = text.split(" ")
    lines = []
    cur = ""
    for word in words:
        trial = word if not cur else cur + " " + word
        if font.text_width(trial, size) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def draw_lines(cv, font, lines, x, y_top, size, color, pitch):
    """Draw lines whose first baseline sits at y_top + ascent; assert the
    overlap guard (pitch >= line height x 1.15)."""
    need = font.line_height(size) * 1.15
    assert pitch >= need, "line pitch %.1f < %.1f for size %d" % (pitch, need, size)
    asc = font.ascent * size / font.units_per_em
    for i, line in enumerate(lines):
        cv.draw_text(font, line, x, y_top + asc + i * pitch, size, color)


def truncate(font, text, size, max_w):
    if font.text_width(text, size) <= max_w:
        return text
    ell = "…"
    while text and font.text_width(text + ell, size) > max_w:
        text = text[:-1]
    return text + ell


# --------------------------------------------------------------------------
# Vector illustrations (all drawn with primitives, no external assets)
# --------------------------------------------------------------------------

def _clip_rect(cv, x, y, w, h):
    cv.rect(int(x), int(y), int(w), int(h), INK, 1)


def icon_jet(cv, x, y, w, h):
    sky = (206, 227, 240)
    cv.fill_rect(x, y, w, h, sky)
    cv.fill_circle(x + int(w * 0.82), y + int(h * 0.22), 10, (250, 204, 21))
    cv.fill_rect(x, y + int(h * 0.72), w, int(h * 0.28), (43, 101, 140))
    for i in range(5):
        cv.fill_rect(x + i * (w // 5), y + int(h * 0.72) + 4, w // 10, 2, WHITE)
    # jet: fuselage + wings + tail, flying right
    cx, cy = x + w // 2, y + int(h * 0.42)
    body = [(cx - 52, cy), (cx - 30, cy - 7), (cx + 28, cy - 7),
            (cx + 52, cy), (cx + 28, cy + 7), (cx - 30, cy + 7)]
    cv.fill_poly(body, (52, 58, 74))
    cv.fill_poly([(cx - 8, cy - 6), (cx + 6, cy - 26), (cx + 16, cy - 26),
                  (cx + 10, cy - 6)], (30, 41, 59))
    cv.fill_poly([(cx - 8, cy + 6), (cx + 6, cy + 24), (cx + 16, cy + 24),
                  (cx + 10, cy + 6)], (30, 41, 59))
    cv.fill_poly([(cx - 52, cy - 4), (cx - 44, cy - 18), (cx - 36, cy - 4)],
                 (30, 41, 59))
    cv.fill_circle(cx + 34, cy - 2, 4, (147, 197, 253))
    cv.fill_rect(cx - 58, cy - 1, 8, 2, (249, 115, 22))


def icon_scales(cv, x, y, w, h):
    cv.fill_rect(x, y, w, h, (233, 229, 220))
    cv.fill_rect(x, y + h - 8, w, 8, (120, 113, 108))
    cx = x + w // 2
    cy = y + 8
    cv.fill_rect(cx - 2, cy + 10, 4, h - 26, INK)
    cv.fill_rect(cx - 26, cy + 8, 52, 4, INK)
    cv.fill_circle(cx, cy + 6, 5, INK)
    for sgn in (-1, 1):
        bx = cx + sgn * 24
        cv.line(bx, cy + 12, bx, cy + 30, INK, 1)
        cv.fill_poly([(bx - 12, cy + 30), (bx + 12, cy + 30), (bx, cy + 42)],
                     (180, 83, 9))
    cv.fill_rect(cx - 14, y + h - 14, 28, 6, INK)


def icon_flame(cv, x, y, w, h):
    cv.fill_rect(x, y, w, h, (66, 60, 52))
    road = max(4, h // 8)
    cv.fill_rect(x, y + h - road, w, road, (38, 36, 33))
    cv.fill_rect(x + w // 2 - 12, y + h - road // 2 - 1, 24, 2, (250, 204, 21))
    # dark tunnel mouth
    ax0, ax1 = x + w // 4, x + 3 * w // 4
    top = y + h // 5
    cv.fill_poly([(ax0, y + h - road), (ax0, top + 6), (x + w // 2, top),
                  (ax1, top + 6), (ax1, y + h - road)], (26, 25, 23))
    # flame, scaled to the panel
    fx = x + w // 2
    fy = y + h - road
    fh = float(h - road - 4)
    cv.fill_poly([(fx - fh * 0.45, fy), (fx - fh * 0.35, fy - fh * 0.75),
                  (fx - fh * 0.10, fy - fh), (fx + fh * 0.20, fy - fh * 0.70),
                  (fx + fh * 0.45, fy - fh * 0.20), (fx + fh * 0.25, fy)],
                 (249, 115, 22))
    cv.fill_poly([(fx - fh * 0.25, fy), (fx - fh * 0.18, fy - fh * 0.50),
                  (fx + fh * 0.05, fy - fh * 0.65),
                  (fx + fh * 0.25, fy - fh * 0.15), (fx + fh * 0.12, fy)],
                 (250, 204, 21))
    cv.fill_poly([(fx - fh * 0.10, fy), (fx - fh * 0.05, fy - fh * 0.25),
                  (fx + fh * 0.10, fy - fh * 0.10), (fx + fh * 0.05, fy)],
                 (255, 255, 255))


def icon_missile(cv, x, y, w, h):
    cv.fill_rect(x, y, w, h, (226, 232, 240))
    # building silhouettes
    cv.fill_rect(x + 8, y + h - 22, 26, 22, (100, 116, 139))
    cv.fill_rect(x + 40, y + h - 30, 22, 30, (71, 85, 105))
    cv.fill_rect(x + 68, y + h - 16, 30, 16, (100, 116, 139))
    for bx, by in ((14, h - 16), (46, h - 24), (74, h - 10)):
        cv.fill_rect(x + bx, y + by, 4, 4, (250, 204, 21))
    # missile streaking down-right: smoke trail + body + blast
    for i in range(6):
        t = i / 5.0
        sx = int(x + 14 + t * 44)
        sy = int(y + 6 + t * 24)
        cv.fill_circle(sx, sy, 2, (203, 213, 225))
    cv.line(x + 52, y + 26, x + 66, y + 36, (185, 28, 28), 3)
    cv.fill_poly([(x + 66, y + 36), (x + 76, y + 32), (x + 72, y + 42)],
                 (185, 28, 28))
    cv.fill_circle(x + 60, y + 32, 5, (249, 115, 22))
    cv.fill_circle(x + 52, y + 27, 3, (250, 204, 21))


def icon_mine(cv, x, y, w, h):
    cv.fill_rect(x, y, w, h, (231, 222, 200))
    cv.fill_poly([(x, y + h), (x + w // 3, y + 8), (x + 2 * w // 3, y + h)],
                 (120, 113, 108))
    cv.fill_poly([(x + w // 3, y + h), (x + 2 * w // 3, y + 16),
                  (x + w, y + h)], (87, 83, 78))
    cv.fill_circle(x + int(w * 0.78), y + 10, 7, (250, 204, 21))
    # warning triangle
    tx, ty = x + w - 34, y + h - 30
    cv.fill_poly([(tx, ty), (tx + 26, ty), (tx + 13, ty + 22)], (245, 158, 11))
    cv.fill_rect(tx + 12, ty + 7, 2, 8, INK)
    cv.fill_rect(tx + 12, ty + 17, 2, 2, INK)


def icon_asteroid(cv, x, y, w, h):
    cv.fill_rect(x, y, w, h, (15, 23, 42))
    for sx, sy in ((12, 10), (w - 16, 14), (w // 2, 8), (20, h - 12)):
        cv.fill_rect(x + sx, y + sy, 2, 2, WHITE)
    cx, cy = x + w // 2, y + h // 2 + 2
    rr = min(24, h // 2 - 3)
    cv.ring(cx, cy, rr, (148, 163, 184), 1)
    cv.fill_circle(cx, cy, 15, (148, 163, 184))
    cv.fill_circle(cx - 5, cy - 4, 4, (100, 116, 139))
    cv.fill_circle(cx + 6, cy + 5, 3, (100, 116, 139))
    cv.fill_circle(cx + 4, cy - 7, 2, (100, 116, 139))
    # small probe
    cv.fill_rect(cx + 26, cy - 18, 10, 6, (250, 204, 21))
    cv.line(cx + 24, cy - 12, cx + 18, cy - 6, (250, 204, 21), 1)


def icon_syringe(cv, x, y, w, h):
    cv.fill_rect(x, y, w, h, (220, 252, 231))
    # shield
    sx, sy = x + 12, y + 6
    cv.fill_poly([(sx, sy), (sx + 26, sy), (sx + 26, sy + 16),
                  (sx + 13, sy + 30), (sx, sy + 16)], (21, 128, 61))
    cv.fill_rect(sx + 11, sy + 8, 4, 14, WHITE)
    cv.fill_rect(sx + 6, sy + 13, 14, 4, WHITE)
    # syringe diagonal
    cv.line(x + w - 12, y + 8, x + w - 34, y + 30, (30, 41, 59), 2)
    cv.fill_poly([(x + w - 40, y + 26), (x + w - 26, y + 12),
                  (x + w - 18, y + 20), (x + w - 32, y + 34)], (147, 197, 253))
    cv.fill_rect(x + w - 46, y + 32, 10, 4, (30, 41, 59))


def icon_flag(cv, x, y, w, h):
    cv.fill_rect(x, y, w, h, (254, 242, 226))
    # dunes
    cv.fill_poly([(x, y + h), (x + w // 2, y + int(h * 0.55)), (x + w, y + h)],
                 (217, 180, 130))
    cv.fill_poly([(x, y + h), (x + w // 4, y + int(h * 0.7)), (x + w // 2, y + h)],
                 (190, 150, 100))
    # flag pole + green flag
    cv.fill_rect(x + 16, y + 6, 3, h - 10, INK)
    cv.fill_poly([(x + 19, y + 6), (x + 58, y + 12), (x + 19, y + 22)],
                 (0, 122, 61))
    cv.fill_rect(x + 24, y + 12, 22, 2, WHITE)
    cv.fill_circle(x + int(w * 0.8), y + 12, 8, (250, 204, 21))


def icon_ballot(cv, x, y, w, h):
    cv.fill_rect(x, y, w, h, (219, 234, 254))
    bx, by = x + w // 2 - 16, y + h - 26
    cv.fill_rect(bx, by, 32, 22, (29, 78, 216))
    cv.fill_rect(bx + 10, by - 3, 12, 4, INK)
    cv.fill_rect(bx + 6, by + 7, 20, 3, WHITE)
    cv.fill_rect(bx + 6, by + 13, 14, 3, WHITE)
    # ballot paper + check
    cv.fill_poly([(x + w // 2 - 8, y + 4), (x + w // 2 + 10, y + 4),
                  (x + w // 2 + 8, y + 22), (x + w // 2 - 10, y + 22)],
                 WHITE)
    cv.line(x + w // 2 - 5, y + 13, x + w // 2 - 1, y + 18, (21, 128, 61), 2)
    cv.line(x + w // 2 - 1, y + 18, x + w // 2 + 7, y + 7, (21, 128, 61), 2)


def icon_burst(cv, x, y, w, h):
    cv.fill_rect(x, y, w, h, (254, 226, 226))
    cx, cy = x + w // 2, y + h // 2
    rr = min(24, h // 2 - 3)
    for ang in range(0, 360, 30):
        rad = math.radians(ang)
        x1 = cx + int(10 * math.cos(rad))
        y1 = cy + int(10 * math.sin(rad))
        x2 = cx + int(rr * math.cos(rad))
        y2 = cy + int(rr * math.sin(rad))
        cv.line(x1, y1, x2, y2, (220, 38, 38), 3)
    cv.fill_circle(cx, cy, 9, (249, 115, 22))
    cv.fill_circle(cx, cy, 4, (250, 204, 21))


def icon_atom(cv, x, y, w, h):
    cv.fill_rect(x, y, w, h, (226, 232, 240))
    cx, cy = x + w // 2, y + h // 2
    cv.ring(cx, cy, 18, (71, 85, 105), 1)
    cv.ring(cx, cy, 13, (71, 85, 105), 1)
    cv.fill_circle(cx, cy, 4, (185, 28, 28))
    for ang in (30, 150, 270):
        rad = math.radians(ang)
        cv.fill_circle(cx + int(18 * math.cos(rad)),
                       cy + int(18 * math.sin(rad)), 3, (29, 78, 216))
    cv.fill_poly([(x + w - 18, y + h - 16), (x + w - 4, y + h - 16),
                  (x + w - 11, y + h - 4)], (245, 158, 11))


def icon_chart(cv, x, y, w, h):
    cv.fill_rect(x, y, w, h, WHITE)
    ox, oy = x + 10, y + h - 10
    cv.line(ox, y + 6, ox, oy, INK, 1)
    cv.line(ox, oy, x + w - 8, oy, INK, 1)
    bars = [(0, 26), (1, 18), (2, 22), (3, 10)]
    for i, bh in bars:
        bx = ox + 8 + i * 16
        cv.fill_rect(bx, oy - bh, 10, bh, (29, 78, 216) if i < 3 else (185, 28, 28))
    cv.line(ox + 6, y + 10, x + w - 10, y + 26, (185, 28, 28), 2)
    cv.fill_poly([(x + w - 10, y + 26), (x + w - 18, y + 22),
                  (x + w - 18, y + 30)], (185, 28, 28))


def icon_chip(cv, x, y, w, h):
    cv.fill_rect(x, y, w, h, (220, 252, 231))
    cx, cy = x + w // 2, y + h // 2
    for i in range(4):
        px = cx - 12 + i * 8
        cv.fill_rect(px, cy - 22, 3, 6, INK)
        cv.fill_rect(px, cy + 16, 3, 6, INK)
    for i in range(3):
        py = cy - 10 + i * 10
        cv.fill_rect(cx - 22, py, 6, 3, INK)
        cv.fill_rect(cx + 16, py, 6, 3, INK)
    cv.fill_rect(cx - 16, cy - 16, 32, 32, (30, 41, 59))
    cv.fill_rect(cx - 8, cy - 8, 16, 16, (21, 128, 61))
    cv.fill_rect(cx - 3, cy - 3, 6, 6, WHITE)


def icon_soccer(cv, x, y, w, h):
    cv.fill_rect(x, y, w, h, (34, 139, 34))
    cv.fill_rect(x, y + h - 10, w, 10, (22, 101, 52))
    # goal
    cv.rect(x + 8, y + 8, 34, 22, WHITE, 2)
    cv.line(x + 8, y + 19, x + 42, y + 19, WHITE, 1)
    cv.line(x + 25, y + 8, x + 25, y + 30, WHITE, 1)
    # ball
    cx, cy = x + w - 26, y + h - 24
    cv.fill_circle(cx, cy, 13, WHITE)
    cv.fill_poly([(cx, cy - 6), (cx + 6, cy - 2), (cx + 4, cy + 5),
                  (cx - 4, cy + 5), (cx - 6, cy - 2)], INK)
    cv.line(cx, cy - 6, cx, cy - 13, INK, 1)
    cv.line(cx + 6, cy - 2, cx + 13, cy - 4, INK, 1)
    cv.line(cx - 6, cy - 2, cx - 13, cy - 4, INK, 1)


def icon_octagon(cv, x, y, w, h):
    cv.fill_rect(x, y, w, h, (243, 232, 255))
    cx, cy = x + w // 2, y + h // 2
    rr = min(24, h // 2 - 3)
    pts = []
    for i in range(8):
        ang = math.radians(22.5 + i * 45)
        pts.append((cx + int(rr * math.cos(ang)), cy + int(rr * math.sin(ang))))
    cv.fill_poly(pts, (30, 41, 59))
    pts2 = []
    for i in range(8):
        ang = math.radians(22.5 + i * 45)
        pts2.append((cx + int((rr - 5) * math.cos(ang)),
                     cy + int((rr - 5) * math.sin(ang))))
    cv.fill_poly(pts2, (226, 232, 240))
    cv.fill_circle(cx, cy, 7, (185, 28, 28))
    cv.fill_circle(cx, cy, 3, WHITE)


ICONS = {
    "jet": icon_jet, "scales": icon_scales, "flame": icon_flame,
    "missile": icon_missile, "mine": icon_mine, "asteroid": icon_asteroid,
    "syringe": icon_syringe, "flag": icon_flag, "ballot": icon_ballot,
    "burst": icon_burst, "atom": icon_atom, "chart": icon_chart,
    "chip": icon_chip, "soccer": icon_soccer, "octagon": icon_octagon,
}

# --------------------------------------------------------------------------
# Layout — 1024 x 1024 newspaper front page
# --------------------------------------------------------------------------
W, H = 1024, 1024
MX = 16            # side margin
CW = W - 2 * MX    # content width = 992

Y_MAST = 10
MAST_H = 70
Y_HERO = 86
HERO_H = 124
Y_BAND = 216
BAND_H = 102
Y_CARDS = 324
CARD_H = 115
CARD_GAP = 4
Y_SEC = 683
SEC_ROW_H = 61
Y_FOOT = 994


def load_fonts(base):
    here = os.path.dirname(os.path.abspath(__file__))
    fdir = os.path.join(here, "fonts")
    if not os.path.isdir(fdir):
        fdir = os.path.join(base, "fonts")
    sans = Font(os.path.join(fdir, "DejaVuSans.ttf"))
    sans_b = Font(os.path.join(fdir, "DejaVuSans-Bold.ttf"))
    serif = Font(os.path.join(fdir, "DejaVuSerif.ttf"))
    serif_b = Font(os.path.join(fdir, "DejaVuSerif-Bold.ttf"))
    return sans, sans_b, serif, serif_b


def load_worldmap(path):
    rows = []
    with open(path, "r") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if line:
                rows.append(line)
    return rows


def draw_worldmap(cv, x, y, rows, markers, font_b):
    """108x45 land bitmap ('#'=land), 2px pitch; sea = thin 1px dots.
    Markers from lat/lon via col=floor((lon+180)*0.3), row=floor((90-lat)*0.3);
    badges sit over the sea with leader lines."""
    pitch = 2
    mw = 108 * pitch
    mh = 45 * pitch
    # sea dots
    for sy in range(0, mh, 3):
        for sx in range(0, mw, 3):
            cv.set_px(x + sx, y + sy, (178, 196, 208))
    # land
    for r, line in enumerate(rows[:45]):
        for c, ch in enumerate(line[:108]):
            if ch == "#":
                cv.fill_rect(x + c * pitch, y + r * pitch, 2, 2, LAND)
    # markers
    for label, lat, lon, dx, dy in markers:
        col = int((lon + 180.0) * 0.3)
        row = int((90.0 - lat) * 0.3)
        px = x + col * pitch + 1
        py = y + row * pitch + 1
        lx, ly = px + dx, py + dy
        cv.line(px, py, lx + 2, ly + 4, RED, 1)
        tw = font_b.text_width(label, 8)
        bw, bh = int(tw) + 8, 11
        cv.fill_rect(lx - 2, ly - 2, bw + 2, bh + 2, WHITE)
        cv.rect(lx - 2, ly - 2, bw + 2, bh + 2, RED, 1)
        cv.draw_text(font_b, label, lx + 2, ly + 8, 8, RED)
        cv.fill_circle(px, py, 3, RED)
        cv.fill_circle(px, py, 1, WHITE)


def render(heroes, cards, sections, timeline, markers, out_path, base_dir):
    sans, sans_b, serif, serif_b = load_fonts(base_dir)
    cv = Canvas(W, H, PAPER)

    # ---- masthead ---------------------------------------------------------
    cv.draw_text(sans_b, "ONE DAY  ·  ONE PICTURE  ·  THE WORLD",
                 MX, Y_MAST + 10, 10, RED)
    cv.draw_text(serif_b, "The World Today", MX, Y_MAST + 50, 38, INK)
    date_txt = "Saturday 5 December 2026"
    dw = serif_b.text_width(date_txt, 19)
    cv.draw_text(serif_b, date_txt, W - MX - dw, Y_MAST + 50, 19, INK)
    sub = "%d stories  ·  checked against live sources, 6 Dec 2026" % story_count()
    sw = sans.text_width(sub, 10)
    cv.draw_text(sans, sub, W - MX - sw, Y_MAST + 62, 10, INK_SOFT)
    cv.hline(MX, Y_MAST + MAST_H - 4, CW, INK, 2)
    cv.hline(MX, Y_MAST + MAST_H - 1, CW, INK, 1)

    # ---- hero row: 3 biggest stories -------------------------------------
    hero_w = 322
    hero_gap = 13
    for i, st in enumerate(heroes[:3]):
        hx = MX + i * (hero_w + hero_gap)
        hy = Y_HERO
        cv.fill_rect(hx, hy, hero_w, HERO_H, CARD_BG)
        cv.rect(hx, hy, hero_w, HERO_H, INK, 1)
        cv.fill_rect(hx, hy, hero_w, 5, st["accent"])
        # illustration on the left, text on the right
        ICONS[st["icon"]](cv, hx + 1, hy + 6, 104, HERO_H - 7)
        tx = hx + 112
        tw = hero_w - 112 - 8
        hl = wrap_text(sans_b, st["headline"], 15, tw)
        assert len(hl) <= 2, "hero headline wraps to %d lines: %r" % (len(hl), st["headline"])
        draw_lines(cv, sans_b, hl[:2], tx, hy + 8, 15, INK, 21)
        body = wrap_text(sans, st["body"], 10, tw)
        assert len(body) <= 4, "hero body wraps to %d lines: %r" % (len(body), st["body"])
        draw_lines(cv, sans, body[:4], tx, hy + 52, 10, INK_SOFT, 14)
        cv.draw_text(sans_b, st["source"], tx, hy + HERO_H - 6, 8, st["accent"])

    # ---- map + timeline band ---------------------------------------------
    band_y = Y_BAND
    map_w = 330
    cv.fill_rect(MX, band_y, map_w, BAND_H, CARD_BG)
    cv.rect(MX, band_y, map_w, BAND_H, INK, 1)
    rows = load_worldmap(os.path.join(base_dir, "worldmap.txt"))
    map_x = MX + (map_w - 216) // 2
    draw_worldmap(cv, map_x, band_y + 2, rows, markers, sans_b)
    cv.draw_text(sans_b, "RED DOTS: THE DAY'S FLASHPOINTS",
                 map_x, band_y + BAND_H - 3, 8, RED)

    tl_x = MX + map_w + 13
    tl_w = W - MX - tl_x
    cv.fill_rect(tl_x, band_y, tl_w, BAND_H, CARD_BG)
    cv.rect(tl_x, band_y, tl_w, BAND_H, INK, 1)
    cv.draw_text(sans_b, "THE DAY IN UTC — KEY MOMENTS",
                 tl_x + 10, band_y + 16, 12, INK)
    cv.hline(tl_x + 10, band_y + 22, tl_w - 20, CARD_TINT, 1)
    col_w = (tl_w - 20) // 2
    for i, (t, txt) in enumerate(timeline[:8]):
        col = i // 4
        row_i = i % 4
        ex = tl_x + 10 + col * col_w
        ey = band_y + 40 + row_i * 18
        cv.draw_text(sans_b, t, ex, ey, 11, RED)
        tw = sans_b.text_width(t, 11)
        shown = truncate(sans, txt, 11, col_w - tw - 8)
        cv.draw_text(sans, shown, ex + tw + 6, ey, 11, INK)

    # ---- illustrated cards: 4 columns x 3 rows ----------------------------
    card_w = 244
    card_gap = (CW - 4 * card_w) // 3
    for i, st in enumerate(cards[:12]):
        col = i % 4
        row_i = i // 4
        cx = MX + col * (card_w + card_gap)
        cy = Y_CARDS + row_i * (CARD_H + CARD_GAP)
        cv.fill_rect(cx, cy, card_w, CARD_H, CARD_BG)
        cv.rect(cx, cy, card_w, CARD_H, INK, 1)
        cv.fill_rect(cx, cy, card_w, 4, st["accent"])
        ICONS[st["icon"]](cv, cx + 1, cy + 5, card_w - 2, 38)
        hl = wrap_text(sans_b, st["headline"], 12, card_w - 14)
        assert len(hl) <= 2, "card headline wraps to %d lines: %r" % (len(hl), st["headline"])
        draw_lines(cv, sans_b, hl[:2], cx + 7, cy + 44, 12, INK, 16.5)
        body = wrap_text(sans, st["body"], 10, card_w - 14)
        assert len(body) <= 2, "card body wraps to %d lines: %r" % (len(body), st["body"])
        draw_lines(cv, sans, body[:2], cx + 7, cy + 77, 10,
                   INK_SOFT, 13.5)
        cv.draw_text(sans_b, st["source"], cx + 7, cy + CARD_H - 5, 8,
                     st["accent"])

    # ---- region sections: 2 columns x 5 rows ------------------------------
    sec_w = 488
    sec_gap = CW - 2 * sec_w
    for i, (name, color, items) in enumerate(sections[:10]):
        col = i % 2
        row_i = i // 2
        sx = MX + col * (sec_w + sec_gap)
        sy = Y_SEC + row_i * SEC_ROW_H
        cv.fill_rect(sx, sy, sec_w, 16, color)
        cv.draw_text(sans_b, name, sx + 6, sy + 12, 11, WHITE)
        cnt = "%d" % len(items)
        cw = sans_b.text_width(cnt, 11)
        cv.draw_text(sans_b, cnt, sx + sec_w - cw - 6, sy + 12, 11, WHITE)
        for j, (headline, src) in enumerate(items[:3]):
            ly = sy + 16 + j * 15
            line = headline + "  — " + src
            shown = truncate(sans, line, 11, sec_w - 12)
            cv.draw_text(sans, shown, sx + 6, ly + 12, 11, INK)
        cv.hline(sx, sy + SEC_ROW_H - 1, sec_w, CARD_TINT, 1)

    # ---- footer ------------------------------------------------------------
    cv.hline(MX, Y_FOOT, CW, INK, 2)
    src_line = "Sources: " + FOOTER_SOURCES
    src_line = truncate(sans, src_line, 9, CW)
    cv.draw_text(sans, src_line, MX, Y_FOOT + 12, 9, INK_SOFT)
    cv.draw_text(sans, "All %d stories were first reported on 5 December 2026 (UTC). "
                 "Drawn with Python's standard library only — no photos, no network."
                 % story_count(), MX, Y_FOOT + 24, 8, SLATE)

    # ---- newsprint grain (deterministic, seeded) ---------------------------
    _apply_grain(cv)

    size = write_png(cv, out_path)
    return size


def _apply_grain(cv):
    """Sparse deterministic paper grain: keeps flat areas from looking
    dead and is part of the image's texture, not padding."""
    import random
    rng = random.Random(20261205)
    w, h = cv.w, cv.h
    for _ in range(120000):
        gx = rng.randrange(w)
        gy = rng.randrange(h)
        delta = rng.choice((-8, -6, 6, 8))
        i = (gy * w + gx) * 3
        for k in range(3):
            v = cv.buf[i + k] + delta
            cv.buf[i + k] = 0 if v < 0 else (255 if v > 255 else v)


# --------------------------------------------------------------------------
# Entry point + robustness self-tests
# --------------------------------------------------------------------------

def main(argv):
    base_dir = os.path.dirname(os.path.abspath(__file__))
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR") or os.path.join(base_dir, "output")
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, "entry.png")

    mode = None
    if len(argv) > 2 and argv[1] == "--test":
        mode = argv[2]
    if mode == "empty":
        size = render([], [], [], [], [], out_path, base_dir)
        print("empty-data render OK: %d bytes" % size)
        return 0
    if mode == "single":
        size = render(
            HERO[:1], CARDS[:1],
            [("NORTH AMERICA", BLUE, [("One story only", "AP")])],
            TIMELINE[:1], MAP_MARKERS[:1], out_path, base_dir)
        print("single-region render OK: %d bytes" % size)
        return 0

    size = render(HERO, CARDS, SECTIONS, TIMELINE, MAP_MARKERS, out_path, base_dir)
    print("wrote %s (%d bytes, %d stories)" % (out_path, size, story_count()))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
