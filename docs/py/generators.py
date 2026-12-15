"""
Generative plotter designs (in the style of the drawscape / plotter-pen references in
Giant_Pen_Plotter/RASTERS/drawscape_plots). Each returns polylines in mm (y down) filling a w x h box.

  circuit     PCB traces: orthogonal / 45° runs ending in via rings
  ribbons     bundles of parallel lines that twist and cross
  truchet     multi-line truchet tiles: arcs, straights and crossings drawn with parallel strokes
  springs     a winding maze path drawn as a zig-zag "spring"
  terrain     3D wireframe landscape with hidden lines removed
  linefield   vertical lines displaced by noise, with white "rivers"
  contours    topographic contour lines of a noise landscape
"""
import math

import cv2
import numpy as np
from skimage import measure

import plotlib as pl


# ---------------------------------------------------------------------------
# noise
# ---------------------------------------------------------------------------
def fbm(W, H, scale, seed, octaves=4):
    """Smooth value noise in [0,1], W x H samples, features about `scale` samples wide."""
    rng = np.random.default_rng(seed)
    out = np.zeros((H, W))
    amp, tot = 1.0, 0.0
    s = max(scale, 2.0)
    for _ in range(octaves):
        gw, gh = max(2, int(W / s) + 3), max(2, int(H / s) + 3)
        g = rng.random((gh, gw)).astype(np.float32)
        big = cv2.resize(g, (int(gw * s), int(gh * s)), interpolation=cv2.INTER_CUBIC)
        out += amp * big[:H, :W]
        tot += amp
        amp *= 0.5
        s /= 2
        if s < 1.5:
            break
    out /= tot
    lo, hi = out.min(), out.max()
    return (out - lo) / (hi - lo + 1e-9)


def _circle(c, r, n=None):
    n = n or max(12, int(2 * math.pi * r / 0.4))
    t = np.linspace(0, 2 * math.pi, n + 1)
    return np.column_stack([c[0] + r * np.cos(t), c[1] + r * np.sin(t)])


def _arc(c, r, a0, a1, step=0.4):
    n = max(4, int(abs(a1 - a0) * r / step) + 1)
    t = np.linspace(a0, a1, n)
    return np.column_stack([c[0] + r * np.cos(t), c[1] + r * np.sin(t)])


# ---------------------------------------------------------------------------
# designs
# ---------------------------------------------------------------------------
def circuit(w, h, seed=1, pitch=6.0, density=0.75, via=0.35):
    """Traces on a grid that never cross; each ends in a ring (via)."""
    rng = np.random.default_rng(seed)
    nx, ny = int(w // pitch), int(h // pitch)
    occ = np.zeros((ny + 1, nx + 1), bool)
    dirs = [(1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1)]
    r = pitch * via
    polys = []
    cells = [(i, j) for j in range(1, ny) for i in range(1, nx)]
    rng.shuffle(cells)
    target = density * len(cells)
    used = 0
    for (i, j) in cells:
        if occ[j, i] or used > target:
            continue
        d = int(rng.integers(0, 4)) * 2               # start orthogonal
        path = [(i, j)]
        occ[j, i] = True
        L = int(rng.integers(4, 40))
        for _ in range(L):
            cand = [d] if rng.random() > 0.25 else []
            cand += [(d + k) % 8 for k in ((1, -1) if rng.random() < .5 else (-1, 1))]
            moved = False
            for dd in cand:
                dx, dy = dirs[dd]
                ni, nj = path[-1][0] + dx, path[-1][1] + dy
                if not (1 <= ni < nx and 1 <= nj < ny) or occ[nj, ni]:
                    continue
                if dx and dy and (occ[path[-1][1], ni] and occ[nj, path[-1][0]]):
                    continue                               # don't cut through a diagonal
                path.append((ni, nj))
                occ[nj, ni] = True
                d = dd if dd % 2 == 0 or rng.random() < 0.5 else dd
                if dd % 2 == 1:                           # a 45° step turns back to orthogonal next
                    d = (dd + (1 if rng.random() < .5 else -1)) % 8
                moved = True
                break
            if not moved:
                break
        if len(path) < 3:
            continue
        used += len(path)
        pts = np.array(path, float) * pitch
        # pull the ends back to the ring edges
        for end in (0, -1):
            a, b = pts[end], pts[1 if end == 0 else -2]
            v = (b - a) / (np.hypot(*(b - a)) + 1e-9)
            polys.append(_circle(a, r))
            pts[end] = a + v * r
        polys.append(pts)
    return polys


def ribbons(w, h, seed=1, rows=5, lines=14, twists=3.0):
    """Bundles of parallel lines whose width swings through zero, so they twist."""
    rng = np.random.default_rng(seed)
    polys = []
    x = np.linspace(0, w, int(w / 0.5))
    band = h / rows
    for r in range(rows):
        cy = band * (r + 0.5)
        ph = rng.random() * 2 * math.pi
        amp = band * (0.12 + 0.12 * rng.random())
        wav = rng.uniform(0.6, 1.4)
        center = cy + amp * np.sin(2 * math.pi * wav * x / w + ph)
        tw = twists * rng.uniform(0.7, 1.3)
        width = band * 0.42 * np.cos(2 * math.pi * tw * x / w + rng.random() * 6)
        for k in range(lines):
            o = (k / (lines - 1) - 0.5) * 2
            y = center + o * width
            pts = np.column_stack([x, y])
            polys.append(pts if k % 2 == 0 else pts[::-1])
    return pl.simplify(polys, 0.02)


def truchet(w, h, seed=1, tile=18.0, strands=4, cross=0.25):
    """Tiles of quarter arcs, straights and crossings, each drawn with parallel strands."""
    rng = np.random.default_rng(seed)
    nx, ny = max(1, int(w // tile)), max(1, int(h // tile))
    s = tile
    gap = s / (2 * strands + 2)
    offs = [(-(strands - 1) / 2 + k) * gap for k in range(strands)]
    polys = []
    for j in range(ny):
        for i in range(nx):
            x0, y0 = i * s, j * s
            t = rng.random()
            if t < cross:                                  # crossing: one direction over, other broken
                hor = rng.random() < 0.5
                for o in offs:
                    if hor:
                        polys.append(np.array([[x0, y0 + s / 2 + o], [x0 + s, y0 + s / 2 + o]]))
                    else:
                        polys.append(np.array([[x0 + s / 2 + o, y0], [x0 + s / 2 + o, y0 + s]]))
                lo, hi = s / 2 - gap * (strands / 2 + 0.5), s / 2 + gap * (strands / 2 + 0.5)
                for o in offs:
                    if hor:
                        polys += [np.array([[x0 + s / 2 + o, y0], [x0 + s / 2 + o, y0 + lo]]),
                                  np.array([[x0 + s / 2 + o, y0 + hi], [x0 + s / 2 + o, y0 + s]])]
                    else:
                        polys += [np.array([[x0, y0 + s / 2 + o], [x0 + lo, y0 + s / 2 + o]]),
                                  np.array([[x0 + hi, y0 + s / 2 + o], [x0 + s, y0 + s / 2 + o]])]
            elif t < cross + 0.15:                         # straight through
                if rng.random() < 0.5:
                    polys += [np.array([[x0, y0 + s / 2 + o], [x0 + s, y0 + s / 2 + o]]) for o in offs]
                else:
                    polys += [np.array([[x0 + s / 2 + o, y0], [x0 + s / 2 + o, y0 + s]]) for o in offs]
            else:                                          # two quarter-arc bundles
                if rng.random() < 0.5:
                    corners = [((x0, y0), 0, math.pi / 2), ((x0 + s, y0 + s), math.pi, 1.5 * math.pi)]
                else:
                    corners = [((x0 + s, y0), math.pi / 2, math.pi), ((x0, y0 + s), 1.5 * math.pi, 2 * math.pi)]
                for c, a0, a1 in corners:
                    for o in offs:
                        polys.append(_arc(c, s / 2 + o, a0, a1))
    return polys


def springs(w, h, seed=1, cell=16.0, amplitude=0.26, pitch=1.6):
    """A truchet maze of rounded paths, each drawn as a zig-zag spring."""
    rng = np.random.default_rng(seed)
    nx, ny = max(1, int(w // cell)), max(1, int(h // cell))
    s = cell
    centres = []
    for j in range(ny):
        for i in range(nx):
            x0, y0 = i * s, j * s
            if rng.random() < 0.5:
                corners = [((x0, y0), 0, math.pi / 2), ((x0 + s, y0 + s), math.pi, 1.5 * math.pi)]
            else:
                corners = [((x0 + s, y0), math.pi / 2, math.pi), ((x0, y0 + s), 1.5 * math.pi, 2 * math.pi)]
            for c, a0, a1 in corners:
                centres.append(_arc(c, s / 2, a0, a1, step=0.2))
    paths = pl.optimize(centres, join_tol=0.05)            # glue arcs into long winding paths
    a = amplitude * s / 2
    out = []
    for p in paths:
        seg = np.diff(p, axis=0)
        L = np.concatenate([[0], np.cumsum(np.hypot(seg[:, 0], seg[:, 1]))])
        if L[-1] < pitch * 2:
            continue
        t = np.arange(0, L[-1], pitch / 2)
        xs, ys = np.interp(t, L, p[:, 0]), np.interp(t, L, p[:, 1])
        q = np.column_stack([xs, ys])
        d = np.gradient(q, axis=0)
        n = np.column_stack([-d[:, 1], d[:, 0]])
        n /= np.hypot(n[:, 0], n[:, 1])[:, None] + 1e-9
        sign = np.where(np.arange(len(q)) % 2 == 0, 1.0, -1.0)
        out.append(q + n * (a * sign)[:, None])
    return out


def terrain(w, h, seed=1, rows=70, height=0.35, roughness=0.5, columns=True):
    """A noise landscape seen from above at an angle, as a wireframe with hidden lines removed."""
    N = 220
    rows = int(rows)
    hf = fbm(N, rows, scale=N * (0.45 - 0.35 * roughness), seed=seed)
    hf = cv2.resize(hf.astype(np.float32), (N, rows), interpolation=cv2.INTER_CUBIC)
    xs = np.linspace(0, w, N)
    depth = h * (1 - height) * 0.92
    base = np.linspace(h * height + depth, h * height, rows)        # front row lowest on paper
    amp = h * height
    screen = [base[r] - hf[r] * amp for r in range(rows)]          # y down: higher = smaller y
    horizon = np.full(N, np.inf)
    polys = []

    def visible_runs(y, hz, xcoords):
        vis = y <= hz + 1e-6
        e = np.diff(np.concatenate([[0], vis.astype(np.int8), [0]]))
        return [np.column_stack([xcoords[a:b], y[a:b]]) for a, b in zip(np.nonzero(e == 1)[0], np.nonzero(e == -1)[0]) if b - a > 1]

    for r in range(rows):                                          # front to back
        y = screen[r]
        if columns and r > 0:                                      # links to the row in front
            prev = screen[r - 1]
            for c in range(0, N, 4):
                seg = np.linspace(prev[c], y[c], 6)
                if np.all(seg <= horizon[c] + 1e-6):
                    polys.append(np.array([[xs[c], prev[c]], [xs[c], y[c]]]))
        polys += visible_runs(y, horizon, xs)
        horizon = np.minimum(horizon, y)
    return pl.simplify(polys, 0.03)


def linefield(w, h, seed=1, spacing=1.4, wobble=3.0, rivers=0.08):
    """Vertical lines bent by a noise field, broken where white rivers run."""
    G = 300
    gx, gy = G, max(2, int(G * h / w))
    n1 = fbm(gx, gy, gx * 0.35, seed)
    n2 = fbm(gx, gy, gx * 0.25, seed + 7)
    polys = []
    ys = np.linspace(0, h, int(h / 0.5))
    for x in np.arange(spacing / 2, w, spacing):
        gi = min(int(x / w * (gx - 1)), gx - 1)
        col = np.interp(ys, np.linspace(0, h, gy), n1[:, gi])
        riv = np.interp(ys, np.linspace(0, h, gy), n2[:, gi])
        xx = x + (col - 0.5) * 2 * wobble
        on = np.abs(riv - 0.5) > rivers
        e = np.diff(np.concatenate([[0], on.astype(np.int8), [0]]))
        for a, b in zip(np.nonzero(e == 1)[0], np.nonzero(e == -1)[0]):
            if b - a > 2:
                polys.append(np.column_stack([xx[a:b], ys[a:b]]))
    return pl.simplify(polys, 0.03)


def contours(w, h, seed=1, levels=40, scale=0.45, rings=0.0):
    """Topographic contour lines of a smooth landscape (optionally mixed with concentric rings)."""
    G = 500
    gx, gy = G, max(2, int(G * h / w))
    f = fbm(gx, gy, gx * scale, seed)
    if rings > 0:
        yy, xx = np.mgrid[0:gy, 0:gx]
        d = np.hypot(xx - gx / 2, yy - gy / 2) / max(gx, gy)
        f = (1 - rings) * f + rings * (1 - d)
    polys = []
    sx, sy = w / (gx - 1), h / (gy - 1)
    for lv in np.linspace(f.min(), f.max(), int(levels) + 2)[1:-1]:
        for c in measure.find_contours(f, lv):
            if len(c) > 3:
                polys.append(np.column_stack([c[:, 1] * sx, c[:, 0] * sy]))
    return pl.simplify(polys, 0.05)


DESIGNS = {
    "circuit": {"label": "Circuit board", "fn": circuit, "hint": "PCB traces that never cross, ending in via rings.",
                "params": [{"k": "pitch", "label": "Grid (mm)", "min": 3, "max": 15, "step": 0.5, "default": 6},
                           {"k": "density", "label": "Density", "min": 0.2, "max": 1, "step": 0.05, "default": 0.75},
                           {"k": "via", "label": "Via size", "min": 0.15, "max": 0.45, "step": 0.05, "default": 0.35}]},
    "ribbons": {"label": "Twisting ribbons", "fn": ribbons, "hint": "Bundles of parallel lines that twist and cross.",
                "params": [{"k": "rows", "label": "Ribbons", "min": 1, "max": 12, "step": 1, "default": 5},
                           {"k": "lines", "label": "Lines per ribbon", "min": 4, "max": 30, "step": 1, "default": 14},
                           {"k": "twists", "label": "Twists", "min": 0.5, "max": 8, "step": 0.5, "default": 3}]},
    "truchet": {"label": "Truchet strands", "fn": truchet, "hint": "Tiles of arcs, straights and crossings in parallel strokes.",
                "params": [{"k": "tile", "label": "Tile (mm)", "min": 8, "max": 40, "step": 1, "default": 18},
                           {"k": "strands", "label": "Strands", "min": 2, "max": 7, "step": 1, "default": 4},
                           {"k": "cross", "label": "Crossings", "min": 0, "max": 0.6, "step": 0.05, "default": 0.25}]},
    "springs": {"label": "Spring maze", "fn": springs, "hint": "A winding maze drawn as zig-zag springs.",
                "params": [{"k": "cell", "label": "Cell (mm)", "min": 6, "max": 30, "step": 1, "default": 16},
                           {"k": "amplitude", "label": "Spring width", "min": 0.1, "max": 0.9, "step": 0.05, "default": 0.26},
                           {"k": "pitch", "label": "Zig-zag pitch (mm)", "min": 0.6, "max": 4, "step": 0.1, "default": 1.6}]},
    "terrain": {"label": "Wireframe terrain", "fn": terrain, "hint": "A 3D noise landscape with hidden lines removed.",
                "params": [{"k": "rows", "label": "Rows", "min": 20, "max": 160, "step": 5, "default": 70},
                           {"k": "height", "label": "Height", "min": 0.1, "max": 0.6, "step": 0.05, "default": 0.35},
                           {"k": "roughness", "label": "Roughness", "min": 0, "max": 1, "step": 0.05, "default": 0.5}]},
    "linefield": {"label": "Line field", "fn": linefield, "hint": "Vertical lines bent by noise, with white rivers.",
                  "params": [{"k": "spacing", "label": "Spacing (mm)", "min": 0.6, "max": 5, "step": 0.1, "default": 1.4},
                             {"k": "wobble", "label": "Bend (mm)", "min": 0, "max": 12, "step": 0.5, "default": 3},
                             {"k": "rivers", "label": "Rivers", "min": 0, "max": 0.25, "step": 0.01, "default": 0.08}]},
    "contours": {"label": "Contour lines", "fn": contours, "hint": "Topographic contours of a smooth landscape.",
                 "params": [{"k": "levels", "label": "Levels", "min": 8, "max": 120, "step": 2, "default": 40},
                            {"k": "scale", "label": "Feature size", "min": 0.15, "max": 1, "step": 0.05, "default": 0.45},
                            {"k": "rings", "label": "Ripple rings", "min": 0, "max": 0.9, "step": 0.05, "default": 0}]},
}


def make(name, w, h, params=None, seed=1):
    d = DESIGNS[name]
    kw = {p["k"]: p["default"] for p in d["params"]}
    for p in d["params"]:
        if params and p["k"] in params:
            try:
                kw[p["k"]] = min(max(float(params[p["k"]]), p["min"]), p["max"])
            except (TypeError, ValueError):
                pass
    for k in ("rows", "lines", "strands", "levels"):
        if k in kw:
            kw[k] = int(round(kw[k]))
    return d["fn"](w, h, seed=int(seed), **kw)
