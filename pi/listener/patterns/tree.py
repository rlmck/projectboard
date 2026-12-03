"""Tree: a Christmas tree for December. A three-tier green tree centred on
column J, brighter at the bottom of each tier and slowly shimmering, a bark
trunk, a gold star on top with a slow glimmer and a soft glint, a warm-white
garland swagged across each tier with a glint running along it, and baubles
on the hand holds inside the tree, each breathing slowly; now and then one
fades to a new colour. Snow falls behind it, with a light snow line along the
bottom outside the trunk. Ported from reference/christmas-tree-preview.html
(Dec 2026), the same constants.

Drawn at each hand hold's real place, not its grid cell (the grid's rows
wobble about 10% of the board against the holds, and on the grid the tree is
a blob): ctx['hold_pos'] / ctx['hand_cells'] from the holds table
(common.hold_positions). Without them (no holds table yet) it draws on the
grid. The LEDs behind the board keep their grid place.

Photosensitivity: nothing flashes. The baubles breathe over 3-6 s, a colour
change fades over 1.8 s, the glints are slow Gaussians, the snow drifts.
"""
import math

from .common import (ACCENT, COLS, COOL_WHITE, FINISH, GOLD, INT, NAVY, ROWS, CELLS, Pattern, Positions,
                     fill, smoothstep, splat_at)

# ---- Tunables -----------------------------------------------------------------
FLOOR = 0.55                # the navy, times NAVY
FOREST = (0.10, 1.0, 0.28)
BARK = (0.45, 0.21, 0.05)
WARM_WHITE = (1.0, 0.82, 0.52)
CX = 9.0                    # the tree's centre: column J
BASE, TOP, W0, TIERS = 2.0, 11.4, 7.6, 3     # grid units: bottom, top, half-width at the bottom, tiers
GREEN = 0.6                 # the tree's level
TIER_SHADE = 0.4            # how much darker the top of a tier is than its bottom
SHIMMER = 0.15              # the slow shimmer's depth
TRUNK_HALF = 1.1            # |x - CX| for the trunk, below BASE - 0.4
TRUNK_LEVEL = 0.8
STAR_Y = 12.0
STAR_SIGMA = 0.75
STAR_GLIMMER = 0.18         # 0.82 +- this, at 1.7 rad/s
STAR_GLINT_EVERY = 7.0      # s
GARLAND = True
GARLAND_AT = 0.42           # up each tier
GARLAND_SAG = 0.9           # cells at the ends (the bottom tier's swag 0.8 of it)
GARLAND_WIDTH = 0.33        # sigma, cells
GARLAND_LEVEL = 0.8
GARLAND_SPEED = 0.12        # boards a second, the glint along it
BAUBLES = 12
BAUBLE_GAP = 1.8            # cells between two baubles at least
BAUBLE_COLOURS = [FINISH, GOLD, INT, ACCENT, FINISH, GOLD]
BAUBLE_BREATHE = (3.0, 6.0)     # s a breath, picked per bauble; level 0.6-1.0
SWAP_FIRST = 6.0            # s before the first colour change
SWAP_EVERY = (4.0, 8.0)     # s between changes
SWAP_FADE = 1.8             # s a change fades over
SNOW = True
SNOW_RATE = 2.5             # flakes a second
FLAKE_SPEED = (0.6, 1.2)    # cells/s down
FLAKE_SWAY = (0.2, 0.6)     # cells either way
FLAKE_LEVEL = (0.35, 0.6)
FLAKE_SIGMA = 0.55
SNOW_BEHIND = 0.85          # how much the tree hides a flake behind it
SNOW_LINE = 0.22            # the snow along the bottom row, outside the trunk
# --------------------------------------------------------------------------------

TIER_H = (TOP - BASE) / TIERS


def tree_at(x, y):
    """(mask 0-1, tier shade 0-1: 0 = the bottom of a tier) at grid point (x, y)."""
    h = min(1.0, max(0.0, (y - BASE) / (TOP - BASE)))
    u = (h * TIERS) % 1
    w = W0 * (1 - h) * (1 - 0.4 * u) + 0.3
    m = ((1 - smoothstep(w - 0.3, w + 0.7, abs(x - CX))) * smoothstep(BASE - 0.6, BASE, y)
         * (1 - smoothstep(TOP, TOP + 0.6, y)))
    return m, u


def _mix(a, b, k):
    return tuple(x + (y - x) * k for x, y in zip(a, b))


class Tree(Pattern):
    name = 'tree'
    about = 'a Christmas tree: green tiers, a gold star, breathing baubles, a garland and snow behind'

    def setup(self):
        self.src = ()               # the ctx positions the layout was built from
        self.flakes = []            # [x, y, speed, phase, sway, level]
        self.swap_at = SWAP_FIRST
        self._layout()

    def _layout(self):
        """Everything that depends on where the cells are: rebuilt when the holds change."""
        hp, hc = self.ctx.get('hold_pos'), self.ctx.get('hand_cells')
        self.src = (hp, hc)
        try:
            self.pos = Positions(hp, hc)
        except Exception:           # bad positions: the grid, never a failure
            self.pos = Positions()
        xs, ys = self.pos.x, self.pos.y
        self.mask, self.shade = [], []
        for c in range(CELLS):
            m, u = tree_at(xs[c], ys[c])
            self.mask.append(m)
            self.shade.append(u)
        self.trunk = [c for c in range(CELLS) if ys[c] <= BASE - 0.4 and abs(xs[c] - CX) <= TRUNK_HALF]
        self.ground = [c for c in range(CELLS) if ys[c] < 0.7 and abs(xs[c] - CX) > 1.2]
        self.green = [c for c in range(CELLS) if self.mask[c] > 0.01]
        self.phase = [xs[c] * 0.55 + ys[c] * 0.35 for c in range(CELLS)]
        # The garland: per tier, the cells it touches and how much (the glint is added per frame).
        self.garland = []
        for i in range(TIERS):
            y0 = BASE + (i + GARLAND_AT) * TIER_H
            half = W0 * (1 - (i + GARLAND_AT) / TIERS) * 0.85 + 0.3
            sag = GARLAND_SAG * (1 if i % 2 else 0.8)
            row = []
            for c in range(CELLS):
                if self.mask[c] < 0.3:
                    continue
                q = (xs[c] - CX) / half
                yc = y0 + sag * q * q
                g = math.exp(-((ys[c] - yc) ** 2) / (2 * GARLAND_WIDTH * GARLAND_WIDTH))
                if g >= 0.02:
                    row.append((c, g * self.mask[c] * GARLAND_LEVEL, xs[c] / COLS + i * 0.33))
            self.garland.append(row)
        # The baubles: hand holds well inside the tree, below the star, spread out.
        rng = self.rng
        cand = [c for c in self.pos.holds if self.mask[c] > 0.85 and ys[c] <= TOP - 1.5]
        rng.shuffle(cand)
        self.baubles = []           # [cell, colour, next colour or None, change start, breath s, phase]
        for c in cand:
            if len(self.baubles) >= BAUBLES:
                break
            if any(math.hypot(xs[b[0]] - xs[c], ys[b[0]] - ys[c]) < BAUBLE_GAP for b in self.baubles):
                continue
            self.baubles.append([c, rng.choice(BAUBLE_COLOURS), None, 0.0, rng.uniform(*BAUBLE_BREATHE),
                                 rng.uniform(0, 6.3)])

    def _snow(self, px, t, dt):
        rng, pos = self.rng, self.pos
        if rng.random() < 1 - math.exp(-SNOW_RATE * dt):
            self.flakes.append([rng.uniform(-0.5, COLS - 0.5), ROWS + 0.5, rng.uniform(*FLAKE_SPEED),
                                rng.uniform(0, 6.3), rng.uniform(*FLAKE_SWAY), rng.uniform(*FLAKE_LEVEL)])
        for f in self.flakes:
            f[1] -= f[2] * dt
            xs = f[0] + math.sin(t * 0.9 + f[3]) * f[4]
            lv = f[5] * (1 - SNOW_BEHIND * tree_at(xs, f[1])[0])
            if lv > 0.005:
                splat_at(px, pos, xs, f[1], COOL_WHITE, lv, FLAKE_SIGMA)
        self.flakes = [f for f in self.flakes if f[1] > -1.5]
        r, g, b = (v * SNOW_LINE for v in COOL_WHITE)
        for c in self.ground:
            p = px[c]
            p[0] += r
            p[1] += g
            p[2] += b

    def levels(self, t):
        dt = min(self.step_dt(t), 0.5)
        if (self.ctx.get('hold_pos'), self.ctx.get('hand_cells')) != self.src:
            self._layout()          # the holds arrived, or the board was republished
        px = fill(NAVY, FLOOR)
        if SNOW:
            self._snow(px, t, dt)
        # the tree
        sin, mask, shade, phase = math.sin, self.mask, self.shade, self.phase
        fr, fg, fb = FOREST
        for c in self.green:
            m = mask[c]
            lv = GREEN * (1.12 - TIER_SHADE * shade[c]) * ((1 - SHIMMER) + SHIMMER * sin(0.7 * t + phase[c]))
            p = px[c]
            p[0] += (fr * lv - p[0]) * m
            p[1] += (fg * lv - p[1]) * m
            p[2] += (fb * lv - p[2]) * m
        # the trunk
        bark = [v * TRUNK_LEVEL for v in BARK]
        for c in self.trunk:
            px[c] = list(bark)
        # the garland, a glint running along it
        if GARLAND:
            wr, wg, wb = WARM_WHITE
            run0 = t * GARLAND_SPEED
            for row in self.garland:
                for c, k, off in row:
                    run = (off - run0) % 1
                    k2 = k * (0.45 + 0.55 * math.exp(-((run - 0.5) ** 2) / 0.006))
                    p = px[c]
                    p[0] += wr * k2
                    p[1] += wg * k2
                    p[2] += wb * k2
        # the baubles: one hand hold each, breathing; now and then one fades to a new colour
        if t >= self.swap_at and self.baubles:
            still = [b for b in self.baubles if b[2] is None] or self.baubles
            b = self.rng.choice(still)
            b[2] = self.rng.choice([x for x in BAUBLE_COLOURS if x != b[1]])
            b[3] = t
            self.swap_at = t + self.rng.uniform(*SWAP_EVERY)
        for b in self.baubles:
            col = b[1]
            if b[2] is not None:
                k = smoothstep(0, SWAP_FADE, t - b[3])
                col = _mix(b[1], b[2], k)
                if k >= 1:
                    b[1], b[2] = b[2], None
            lv = 0.6 + 0.4 * (0.5 + 0.5 * sin(2 * math.pi * t / b[4] + b[5]))
            px[b[0]] = [col[0] * lv, col[1] * lv, col[2] * lv]
        # the star
        glimmer = (1 - STAR_GLIMMER) + STAR_GLIMMER * sin(1.7 * t)
        glint = math.exp(-(((t % STAR_GLINT_EVERY) - STAR_GLINT_EVERY / 2) ** 2) / 0.35)
        splat_at(px, self.pos, CX, STAR_Y, _mix(GOLD, WARM_WHITE, glint * 0.7), glimmer + 0.25 * glint, STAR_SIGMA)
        return px
