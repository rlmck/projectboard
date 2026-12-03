"""What every idle pattern shares: the grid, gamma, the app's palette and the
Pattern base class. Pure: no I/O, no clock, no strip.

The grid (contract 6.4): 19 x 13 cells, cell = hold number - 1, so cell 0 is A1
at the bottom left, cell 18 is S1, cell 246 is S13 at the top right. X[c] is the
column (0 = A), Y[c] the row (0 = row 1, at the BOTTOM: up is +y). Every cell
has an LED, holds or not; LED[c] is its strip index (1-247, column-major
serpentine: A runs up, B down, ...). Pixel 0 sits behind the board and is
never in a frame. Patterns work on the grid only, never on strip order.

A pattern returns perceptual levels (0-1, what the eye sees) per cell; gamma
2.2 turns them into PWM (0-255) and the idle current cap scales the frame, the
same for every pattern (to_leds() + Pattern.cap()).
"""
import math
import random

import board

COLS, ROWS = board.COLS, board.ROWS
CELLS = COLS * ROWS
X = [c % COLS for c in range(CELLS)]
Y = [c // COLS for c in range(CELLS)]
LED = [board.led_index(n) for n in range(1, CELLS + 1)]      # cell -> LED index


def _neighbours(c):
    x, y = c % COLS, c // COLS
    return [yy * COLS + xx for yy in (y - 1, y, y + 1) for xx in (x - 1, x, x + 1)
            if 0 <= xx < COLS and 0 <= yy < ROWS and (xx, yy) != (x, y)]


NEIGHBOURS = [_neighbours(c) for c in range(CELLS)]

# ---- Gamma --------------------------------------------------------------------
GAMMA = 2.2
_LUT_N = 4096
_PWM = [int(round(255 * (i / (_LUT_N - 1)) ** GAMMA)) for i in range(_LUT_N)]
PERCEPT = [(v / 255) ** (1 / GAMMA) for v in range(256)]


def to_pwm(p):
    """Perceptual 0-1 -> PWM 0-255 (gamma)."""
    if p <= 0:
        return 0
    if p >= 1:
        return 255
    return _PWM[int(p * (_LUT_N - 1) + 0.5)]


def to_leds(px, k=1.0):
    """Perceptual cells -> {led: (r, g, b)} PWM, scaled by k first; unlit LEDs left out."""
    leds, pw = {}, to_pwm
    for c, p in enumerate(px):
        r, g, b = pw(p[0] * k), pw(p[1] * k), pw(p[2] * k)
        if r or g or b:
            leds[LED[c]] = (r, g, b)
    return leds


def blend(a, b, k):
    """Crossfade two PWM frames ({led: (r, g, b)}) in perceptual space: k=0 is a, k=1 is b."""
    out = {}
    for i in set(a) | set(b):
        ca, cb = a.get(i, (0, 0, 0)), b.get(i, (0, 0, 0))
        rgb = tuple(to_pwm(PERCEPT[x] + (PERCEPT[y] - PERCEPT[x]) * k) for x, y in zip(ca, cb))
        if any(rgb):
            out[i] = rgb
    return out


def dim(frame, k):
    """A PWM frame faded by k (1 = as is, 0 = black), in perceptual space."""
    return blend(frame, {}, 1 - k)


def mix(a, b, k):
    """Crossfade two perceptual frames (lists of [r, g, b]): k=0 is a, k=1 is b."""
    return [[x + (y - x) * k for x, y in zip(p, q)] for p, q in zip(a, b)]


def smooth(x):
    return x * x * (3 - 2 * x)


def smoothstep(a, b, x):
    if x <= a:
        return 0.0
    if x >= b:
        return 1.0
    return smooth((x - a) / (b - a))


# ---- The palette ----------------------------------------------------------------
# Perceptual RGB 0-1 (a hex colour / 255 is already perceptual). The tokens are
# copied from app/tokens.css (pi/tests/test_patterns.py checks they still match);
# the Pi doesn't have app/.
TOKENS = {
    'accent': '#ec4899',     # the app's pink (also --cast)
    'start': '#22c55e',      # hold colours: start green, intermediate blue, finish red
    'int': '#3b82f6',
    'finish': '#ef4444',
    'gold': '#fbbf24',       # stars
    'feet': '#f59e0b',       # feet orange
}


def hex_rgb(h):
    h = h.lstrip('#')
    return tuple(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))


def scaled(rgb, k):
    return tuple(c * k for c in rgb)


ACCENT, START, INT, FINISH, GOLD, FEET = (hex_rgb(TOKENS[k]) for k in
                                          ('accent', 'start', 'int', 'finish', 'gold', 'feet'))
# Glisten's darker stops (not tokens): the deep navy floor most patterns sit on,
# teal and violet. Keep a dark colour's strongest channel at about 0.25 or more:
# below that the 8-bit PWM steps (1, 2, 3 ...) show as jumps in a slow fade.
NAVY = (0.05, 0.08, 0.27)
TEAL = (0.00, 0.30, 0.32)
VIOLET = (0.25, 0.07, 0.42)
COOL_WHITE = (0.80, 0.88, 1.00)


def palette_lut(stops, n=256, wrap=False):
    """[(position 0-1, rgb), ...] -> n colours along it (wrap: the last runs back into the first)."""
    if wrap:
        stops = list(stops) + [(1.0, stops[0][1])]
    lut = []
    for i in range(n):
        v = i / (n - 1) if not wrap else i / n
        for (p0, c0), (p1, c1) in zip(stops, stops[1:]):
            if v <= p1:
                k = (v - p0) / (p1 - p0) if p1 > p0 else 0
                lut.append(tuple(a + (b - a) * k for a, b in zip(c0, c1)))
                break
        else:
            lut.append(stops[-1][1])
    return lut


def splat(px, x, y, rgb, level, sigma, reach=None):
    """Add a soft round spot (a Gaussian, sigma cells) centred at grid point (x, y)."""
    reach = reach or 2.5 * sigma
    k = -0.5 / (sigma * sigma)
    r2max = reach * reach
    x0, x1 = max(0, int(math.ceil(x - reach))), min(COLS - 1, int(math.floor(x + reach)))
    y0, y1 = max(0, int(math.ceil(y - reach))), min(ROWS - 1, int(math.floor(y + reach)))
    cr, cg, cb = rgb[0] * level, rgb[1] * level, rgb[2] * level
    exp = math.exp
    for yy in range(y0, y1 + 1):
        dy2 = (yy - y) * (yy - y)
        row = yy * COLS
        for xx in range(x0, x1 + 1):
            d2 = (xx - x) * (xx - x) + dy2
            if d2 <= r2max:
                e = exp(d2 * k)
                p = px[row + xx]
                p[0] += cr * e
                p[1] += cg * e
                p[2] += cb * e


# ---- Where the holds really are ------------------------------------------------
# The grid's rows wobble about 10% of the board against the real holds, so a
# pattern that draws a shape (tree.py) draws it at each hand hold's real place:
# the holds table's x, y (percent of the board image, y down) turned into grid
# units (x 0-18 left to right, y 0-12 bottom to top). The listener builds them
# with hold_positions() and hands them to the patterns in ctx['hold_pos'] and
# ctx['hand_cells']; Positions() falls back to the grid without them.

def hold_positions(rows):
    """Rows of the holds table (id, kind, x, y) -> ({cell: (bx, by)}, frozenset(hand cells)).

    bx = x / 100 * COLS - 0.5; by runs from 0 at the lowest hand hold to ROWS - 1
    at the highest (the live holds' own y range, not a fixed one). Only hand holds
    on the grid with numeric x, y count; anything else is skipped. Fewer than two
    usable holds (or no height between them): ({}, frozenset()). Never raises."""
    pts = {}
    for r in rows if isinstance(rows, list) else ():
        if not isinstance(r, dict) or r.get('kind') != 'hand':
            continue
        n = board.hold_number(r.get('id'))
        try:
            x, y = float(r.get('x')), float(r.get('y'))
        except (TypeError, ValueError):
            continue
        if n is None or isinstance(r.get('x'), bool) or not (math.isfinite(x) and math.isfinite(y)):
            continue
        pts[n - 1] = (x, y)
    if len(pts) < 2:
        return {}, frozenset()
    ys = [p[1] for p in pts.values()]
    top, bottom = min(ys), max(ys)          # y is measured down the image: the top hold has the smallest
    if bottom - top <= 0:
        return {}, frozenset()
    span = (ROWS - 1) / (bottom - top)
    pos = {c: (x / 100 * COLS - 0.5, (bottom - y) * span) for c, (x, y) in pts.items()}
    return pos, frozenset(pos)


class Positions:
    """Each cell's place for a pattern that follows the real holds: x[c], y[c] in grid
    units, and holds, the hand-hold cells. From ctx['hold_pos'] / ctx['hand_cells'];
    cells without a position (the LEDs behind the board) keep their grid place. With
    none at all (no holds table yet), the grid, and every cell but the feet signs as
    a hold. Bad values are ignored, never raised."""

    def __init__(self, cells=None, hands=None):
        self.x = [float(v) for v in X]
        self.y = [float(v) for v in Y]
        placed = set()
        for c, xy in (cells.items() if isinstance(cells, dict) else ()):
            try:
                bx, by = float(xy[0]), float(xy[1])
            except (TypeError, ValueError, IndexError, KeyError):
                continue
            if isinstance(c, int) and 0 <= c < CELLS and math.isfinite(bx) and math.isfinite(by):
                self.x[c], self.y[c] = bx, by
                placed.add(c)
        self.real = bool(placed)
        try:
            hs = {c for c in hands if isinstance(c, int) and 0 <= c < CELLS} if hands else set()
        except TypeError:
            hs = set()
        self.holds = sorted(hs or placed or (c for c in range(CELLS) if 'hold%d' % (c + 1) not in board.FEET_HOLDS))
        self.bins = {}                      # floor(y) -> cells, so a splat looks only at the rows it reaches
        for c in range(CELLS):
            self.bins.setdefault(int(math.floor(self.y[c])), []).append(c)


def splat_at(px, pos, x, y, rgb, level, sigma, reach=None):
    """splat() on a Positions: a soft round spot at (x, y) over every cell's own
    place (pos.x, pos.y) rather than its grid cell."""
    reach = reach or 2.5 * sigma
    k = -0.5 / (sigma * sigma)
    r2max = reach * reach
    cr, cg, cb = rgb[0] * level, rgb[1] * level, rgb[2] * level
    xs, ys, bins, exp = pos.x, pos.y, pos.bins, math.exp
    for b in range(int(math.floor(y - reach)), int(math.floor(y + reach)) + 1):
        for c in bins.get(b, ()):
            dx = xs[c] - x
            if dx > reach or dx < -reach:
                continue
            dy = ys[c] - y
            d2 = dx * dx + dy * dy
            if d2 <= r2max:
                e = exp(d2 * k)
                p = px[c]
                p[0] += cr * e
                p[1] += cg * e
                p[2] += cb * e


def fill(rgb=NAVY, k=1.0):
    """A fresh frame with every cell at one colour."""
    r, g, b = rgb[0] * k, rgb[1] * k, rgb[2] * k
    return [[r, g, b] for _ in range(CELLS)]


class Pattern:
    """One idle pattern. Subclasses set name and about, may override setup(),
    and must implement levels(t): t is seconds since the pattern started (it
    only goes forward; a late frame just jumps ahead), and the result is a list
    of CELLS [r, g, b] perceptual levels (0-1; anything outside is clipped).
    ctx is shared with the renderer (ctx['benchmarks']: see teaser.py; ctx['hold_pos'],
    ctx['hand_cells']: hold_positions() above, used by tree.py).

    Used on its own (the tests, the bench), frame(t) applies the brightness,
    gamma and the idle current cap. On the Pi, patterns.Idle does that instead,
    so it can crossfade two patterns first.
    """
    name = ''
    about = ''

    def __init__(self, brightness=1.0, max_ma=2000.0, ma_per_channel=20.0, seed=None, ctx=None):
        self.brightness = min(max(float(brightness), 0.0), 1.0)
        self.max_ma = float(max_ma)
        self.ma_per_channel = float(ma_per_channel)
        self.rng = random.Random(seed)
        self.ctx = ctx if ctx is not None else {}
        self.t = None
        self.capped_frames = 0      # frames the current cap scaled down
        self.last_cap, self.last_ma = 1.0, 0.0
        self.setup()

    def setup(self):
        pass

    def step_dt(self, t):
        """Seconds since the last frame (0 for the first), and remember t."""
        dt = 0.0 if self.t is None else max(0.0, t - self.t)
        self.t = t
        return dt

    def levels(self, t):
        raise NotImplementedError

    def cap(self, leds):
        """The idle current cap on a PWM frame (board.scale); counts the frames it scaled down."""
        out, cap, ma = board.scale(leds, 1.0, self.max_ma, self.ma_per_channel)
        self.last_cap, self.last_ma = cap, ma
        if cap < 1:
            self.capped_frames += 1
        return out

    def frame(self, t):
        """{led: (r, g, b)} PWM 0-255 at t seconds, capped; unlit LEDs left out, pixel 0 never in it."""
        return self.cap(to_leds(self.levels(t), self.brightness))
