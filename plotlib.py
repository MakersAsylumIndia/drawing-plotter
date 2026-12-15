"""
plotlib: everything the Drawing Plotter does to lines.

A drawing is a list of polylines: numpy arrays of shape (N, 2), in millimetres, y pointing DOWN
(like SVG and like the paper as you look at it). G-code is written with y UP and the plotter's
zero at the paper's bottom-left corner.

  parse_gcode / parse_svg          files -> polylines (+ stats)
  raster_lineart / raster_hatch /  pictures -> polylines
  raster_tsp / raster_spiral
  centerline_mask                  filled areas -> single centre lines (skeleton tracing)
  outline_score / fix_outlines     find and repair "outlined brush strokes"
  optimize                         join touching lines, order them to cut pen-up travel
  sheet                            paper + border + title block + drawing placed on it
  estimate_seconds                 drawing time from GRBL's acceleration model
  to_gcode / render_png            output
"""
import math
import re
import time
from pathlib import Path

import cv2
import numpy as np
from scipy.spatial import cKDTree
import shapely

HERE = Path(__file__).resolve().parent
FONT_FILE = HERE / "fonts" / "HersheySans1.svg"

PAPERS = {"A4": (210.0, 297.0), "A3": (297.0, 420.0)}   # portrait width, height (mm)
PEN_UP_Z, PEN_DOWN_Z = 1.0, -1.0
SMOOTH_TOL = 0.05          # mm: "smooth G-code" drops points closer than this to the line


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def poly_lengths(polys):
    return np.array([float(np.sum(np.hypot(*np.diff(p, axis=0).T))) if len(p) > 1 else 0.0 for p in polys])


def total_length(polys):
    return float(poly_lengths(polys).sum()) if polys else 0.0


def bbox(polys):
    if not polys:
        return np.array([0, 0, 1, 1], float)
    allp = np.concatenate(polys)
    return np.array([allp[:, 0].min(), allp[:, 1].min(), allp[:, 0].max(), allp[:, 1].max()])


def transform(polys, scale=1.0, dx=0.0, dy=0.0):
    return [p * scale + (dx, dy) for p in polys]


def rotate90(polys):
    """Rotate a quarter turn clockwise (as seen on paper, y down)."""
    return [np.column_stack([-p[:, 1], p[:, 0]]) for p in polys]


def simplify(polys, tol):
    """Douglas-Peucker on every line (shapely, vectorised). Keeps lines' end points."""
    if tol <= 0 or not polys:
        return polys
    out = []
    geoms = [shapely.LineString(p) for p in polys if len(p) >= 2]
    simp = shapely.simplify(np.array(geoms, dtype=object), tol, preserve_topology=False)
    for g in simp:
        c = shapely.get_coordinates(g)
        if len(c) >= 2:
            out.append(c)
    return out


def drop_short(polys, min_len):
    if min_len <= 0:
        return polys
    L = poly_lengths(polys)
    return [p for p, l in zip(polys, L) if l >= min_len]


def chaikin(p, n=1):
    """Corner-cutting smoothing for traced pixel lines (keeps end points of open lines)."""
    for _ in range(n):
        if len(p) < 3:
            return p
        closed = np.allclose(p[0], p[-1])
        q = 0.75 * p[:-1] + 0.25 * p[1:]
        r = 0.25 * p[:-1] + 0.75 * p[1:]
        mid = np.empty((2 * len(q), 2))
        mid[0::2], mid[1::2] = q, r
        p = np.vstack([mid, mid[:1]]) if closed else np.vstack([p[:1], mid, p[-1:]])
    return p


# ---------------------------------------------------------------------------
# G-code in
# ---------------------------------------------------------------------------
_WORD = re.compile(r"([GXYZF])\s*(-?\d+(?:\.\d*)?|-?\.\d+)", re.I)


_VAR = re.compile(r"^\s*#(\d+)\s*=\s*(-?[\d.]+)", re.M)
_EXPR = re.compile(r"\[([^\]]*)\]")


def _expand_params(text):
    """Gcodetools 'parametric' output: X[1.71*#10+#6] with #10 = 1 etc. -> plain numbers."""
    if "[" not in text:
        return text
    var = {k: float(v) for k, v in _VAR.findall(text)}

    def ev(m):
        e = re.sub(r"#(\d+)", lambda v: repr(var.get(v.group(1), 0.0)), m.group(1))
        if not re.fullmatch(r"[\d.eE+\-*/() ]*", e):
            return "0"
        try:
            return f"{eval(e, {'__builtins__': {}}, {}):.6f}"
        except Exception:
            return "0"
    text = _VAR.sub("", text)
    return _EXPR.sub(ev, text)


def parse_gcode(path):
    """Pen-down moves of a .ngc as polylines (mm, y down). The pen is down while Z <= 0
    (Gcodetools: Z1 up / Z0 down; our files: Z+1 / Z-1). Files that never move Z: G1 draws, G0 travels."""
    text = _expand_params(Path(path).read_text(errors="replace"))
    has_z = re.search(r"(^|\s)Z\s*-?\d", text, re.M | re.I) is not None
    polys, cur = [], []
    x = y = 0.0
    z = 1.0
    g = 0
    for raw in text.splitlines():
        line = re.sub(r"\([^)]*\)|;.*", "", raw).strip()
        if not line or line.startswith("%"):
            continue
        words = _WORD.findall(line)
        if not words:
            continue
        nx, ny, nz = x, y, z
        moved = False
        for k, v in words:
            k = k.upper()
            if k == "G":
                gv = int(float(v))
                if gv in (0, 1, 2, 3):
                    g = gv
            elif k == "X":
                nx, moved = float(v), True
            elif k == "Y":
                ny, moved = float(v), True
            elif k == "Z":
                nz = float(v)
        down_before = (z <= 0.0) if has_z else (g != 0)
        down_after = (nz <= 0.0) if has_z else (g != 0)
        if moved:
            if down_before and down_after:
                if not cur:
                    cur = [(x, -y)]
                cur.append((nx, -ny))
            else:
                if len(cur) > 1:
                    polys.append(np.array(cur))
                cur = []
        if has_z and not down_after and len(cur) > 1:
            polys.append(np.array(cur))
            cur = []
        if has_z and down_after and not down_before:
            cur = [(nx, -ny)]
        x, y, z = nx, ny, nz
    if len(cur) > 1:
        polys.append(np.array(cur))
    polys = [p for p in polys if len(p) > 1 and np.ptp(p, axis=0).max() > 1e-6]
    return polys


# ---------------------------------------------------------------------------
# SVG in
# ---------------------------------------------------------------------------
PX_TO_MM = 25.4 / 96.0


def _subpath_points(sub, tol):
    """Sample one svgelements subpath as a polyline with ~tol spacing on curves."""
    from svgelements import Line, Move, Close
    pts = []
    for seg in sub:
        if isinstance(seg, Move):
            pts.append((seg.end.x, seg.end.y))
            continue
        if seg.start is None or seg.end is None:
            continue
        if not pts:
            pts.append((seg.start.x, seg.start.y))
        if isinstance(seg, (Line, Close)):
            pts.append((seg.end.x, seg.end.y))
        else:
            try:
                L = seg.length(error=1e-3)
            except Exception:
                L = math.dist((seg.start.x, seg.start.y), (seg.end.x, seg.end.y))
            n = max(2, min(400, int(math.ceil(L / tol)) + 1))
            for t in np.linspace(0, 1, n)[1:]:
                q = seg.point(float(t))
                pts.append((q.x, q.y))
    return np.array(pts, float) if len(pts) > 1 else None


def parse_svg(path_or_text, fills="auto", tol_mm=0.15, log=print):
    """SVG -> single-stroke polylines (mm, y down).
    Stroked shapes stay as they are. Filled shapes (no stroke): thin ones (letters, brush strokes)
    become their centre line; wide ones keep their outline ("auto"). fills: auto / centerline / outline.
    Returns (polys, stats)."""
    from svgelements import SVG, Shape, Text, Path as SPath
    src = path_or_text
    if isinstance(src, (str, Path)) and Path(str(src)).exists():
        svg = SVG.parse(str(src), reify=True)
    else:
        import io
        svg = SVG.parse(io.StringIO(str(src)), reify=True)
    tol = tol_mm / PX_TO_MM
    stroke_polys, fill_shapes = [], []
    n_text = n_fill = n_stroke = 0
    for el in svg.elements():
        if isinstance(el, Text):
            n_text += 1
            continue
        if not isinstance(el, Shape):
            continue
        try:
            if el.values.get("visibility") == "hidden" or el.values.get("display") == "none":
                continue
        except Exception:
            pass
        has_stroke = el.stroke is not None and el.stroke.value is not None and (el.stroke.alpha or 0) > 0 \
            and (el.stroke_width or 0) > 0
        has_fill = el.fill is not None and el.fill.value is not None and (el.fill.alpha or 0) > 0
        if has_fill:
            try:                                   # white / near-white fills are paper, not ink
                if 0.299 * el.fill.red + 0.587 * el.fill.green + 0.114 * el.fill.blue > 235:
                    has_fill = False
            except Exception:
                pass
        if not has_stroke and not has_fill:
            continue
        try:
            path = SPath(el)
        except Exception:
            continue
        rings = []
        for sub in path.as_subpaths():
            pts = _subpath_points(list(sub), tol)
            if pts is not None:
                rings.append(pts * PX_TO_MM)
        if not rings:
            continue
        if has_stroke:
            n_stroke += 1
            stroke_polys.extend(rings)
        else:
            n_fill += 1
            fill_shapes.append(rings)
    polys = list(stroke_polys)
    n_center = 0
    if fill_shapes:
        diag = float(np.hypot(*np.ptp(np.concatenate([r for s in fill_shapes for r in s] + (polys or [])), axis=0)))
        thin, wide = [], []
        for rings in fill_shapes:
            A = abs(sum(_signed_area(r) for r in rings))
            P = sum(_perimeter(r) for r in rings)
            w = 2 * A / P if P > 0 else 0
            if fills == "centerline" or (fills == "auto" and w < max(0.025 * diag, 1.0)):
                thin.append(rings)
            else:
                wide.append(rings)
        for rings in wide:
            polys.extend(_close(r) for r in rings)
        if thin:
            n_center = len(thin)
            polys.extend(centerline_rings(thin, log=log))
    polys, n_clip = _clip_to_page(polys, svg)
    stats = {"strokes": n_stroke, "filled": n_fill, "centerlined": n_center, "text_skipped": n_text}
    if n_clip:
        stats["clipped"] = n_clip
    return polys, stats


def _clip_to_page(polys, svg):
    """Drop / cut whatever lies outside the SVG's page (hidden layers, stray objects off the artboard)."""
    try:
        W, H = float(svg.width), float(svg.height)
    except (TypeError, ValueError, AttributeError):
        return polys, 0
    if not (W > 0 and H > 0) or not polys:
        return polys, 0
    page = shapely.box(0, 0, W * PX_TO_MM, H * PX_TO_MM)
    out, n = [], 0
    for p in polys:
        x0, y0 = p.min(axis=0)
        x1, y1 = p.max(axis=0)
        if x0 >= 0 and y0 >= 0 and x1 <= W * PX_TO_MM and y1 <= H * PX_TO_MM:
            out.append(p)
            continue
        n += 1
        g = shapely.LineString(p).intersection(page)
        for part in getattr(g, "geoms", [g]):
            if not part.is_empty and part.geom_type == "LineString" and part.length > 0:
                out.append(np.array(part.coords))
    return out, n


def _signed_area(r):
    x, y = r[:, 0], r[:, 1]
    return 0.5 * float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))


def _perimeter(r):
    rr = np.vstack([r, r[:1]])
    return float(np.sum(np.hypot(*np.diff(rr, axis=0).T)))


def _close(r):
    return r if np.allclose(r[0], r[-1]) else np.vstack([r, r[:1]])


# ---------------------------------------------------------------------------
# Centre lines: rasterise filled areas, skeletonise, trace
# ---------------------------------------------------------------------------
def centerline_rings(shapes, px_mm=None, log=print):
    """shapes: list of shapes, each a list of rings (even-odd fill). -> centre-line polylines (mm)."""
    allp = np.concatenate([r for s in shapes for r in s])
    x0, y0 = allp.min(axis=0)
    x1, y1 = allp.max(axis=0)
    span = max(x1 - x0, y1 - y0, 1e-6)
    if px_mm is None:
        widths = []
        for rings in shapes:
            A = abs(sum(_signed_area(r) for r in rings))
            P = sum(_perimeter(r) for r in rings)
            if P > 0:
                widths.append(2 * A / P)
        w = float(np.median(widths)) if widths else span / 200
        px_mm = 5.0 / max(w, 1e-6)                    # about 5 px across a typical stroke
        px_mm = min(px_mm, 6000 / span)
        px_mm = max(px_mm, 1500 / span)
    pad = 4
    W, H = int((x1 - x0) * px_mm) + 2 * pad, int((y1 - y0) * px_mm) + 2 * pad
    mask = np.zeros((H, W), np.uint8)
    for rings in shapes:
        cnts = [np.round((r - (x0, y0)) * px_mm * 16 + pad * 16).astype(np.int32) for r in rings]
        m = np.zeros_like(mask)
        cv2.fillPoly(m, cnts, 1, lineType=cv2.LINE_8, shift=4)   # one call = even-odd holes
        mask |= m
    lines = centerline_mask(mask)
    return [(l - pad) / px_mm + (x0, y0) for l in lines]


def centerline_mask(mask, smooth=1, simplify_px=0.6, min_px=3):
    """Binary mask (1 = ink) -> centre-line polylines in pixel coordinates (x, y)."""
    from skimage.morphology import skeletonize
    sk = skeletonize(mask.astype(bool))
    lines = trace_skeleton(sk)
    out = []
    for l in lines:
        if len(l) < 2:
            continue
        l = l.astype(float)
        if smooth:
            l = chaikin(l, smooth)
        out.append(l)
    out = simplify(out, simplify_px)
    return [l for l in out if np.hypot(*np.ptp(l, axis=0)) >= min_px or len(l) > 3]


_OFFS = [(-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1)]


def trace_skeleton(sk):
    """1-px skeleton -> list of (N,2) [x, y] pixel polylines. Each skeleton edge is drawn once."""
    H, W = sk.shape
    ys, xs = np.nonzero(sk)
    n = len(ys)
    if n == 0:
        return []
    idx = -np.ones((H + 2, W + 2), np.int64)
    idx[ys + 1, xs + 1] = np.arange(n)
    pad = np.zeros((H + 2, W + 2), bool)
    pad[1:-1, 1:-1] = sk
    nbrs = [[] for _ in range(n)]
    for dy, dx in _OFFS:
        if (dy, dx) < (0, 0):
            continue                       # each pair once
        j = idx[ys + 1 + dy, xs + 1 + dx]
        ok = j >= 0
        if dy != 0 and dx != 0:
            # drop a diagonal step when an L-shaped path through a 4-neighbour exists (kills tiny triangles)
            ok &= ~(pad[ys + 1, xs + 1 + dx] | pad[ys + 1 + dy, xs + 1])
        for a, b in zip(np.nonzero(ok)[0], j[ok]):
            nbrs[a].append(int(b))
            nbrs[int(b)].append(int(a))
    deg = np.array([len(v) for v in nbrs])
    visited = set()
    lines = []

    def walk(a, b):
        path = [a, b]
        visited.add((min(a, b), max(a, b)))
        prev, cur = a, b
        while deg[cur] == 2:
            nxt = nbrs[cur][0] if nbrs[cur][0] != prev else nbrs[cur][1]
            e = (min(cur, nxt), max(cur, nxt))
            if e in visited:
                break
            visited.add(e)
            path.append(nxt)
            prev, cur = cur, nxt
        return path

    for a in np.nonzero(deg != 2)[0]:
        for b in nbrs[a]:
            if (min(a, b), max(a, b)) not in visited:
                lines.append(walk(int(a), b))
    for a in range(n):                       # closed loops left over
        for b in nbrs[a]:
            if (min(a, b), max(a, b)) not in visited:
                lines.append(walk(a, b))
    pts = np.column_stack([xs, ys])
    out = [pts[np.array(l)] for l in lines]
    return _join_at_junctions(out)


def _join_at_junctions(lines):
    """Glue traced pieces that meet end to end, preferring the straightest continuation,
    so a letter like 'T' becomes 2 strokes instead of 3."""
    if len(lines) < 2:
        return lines
    ends = {}
    for i, l in enumerate(lines):
        for side in (0, 1):
            p = tuple(l[0] if side == 0 else l[-1])
            ends.setdefault(p, []).append((i, side))
    alive = {i: l for i, l in enumerate(lines)}
    for p, lst in ends.items():
        while True:
            live = [(i, s) for i, s in lst if i in alive and tuple(alive[i][0] if s == 0 else alive[i][-1]) == p]
            if len(live) < 2:
                break
            best, bi = None, None
            for a in range(len(live)):
                for b in range(a + 1, len(live)):
                    (i, si), (j, sj) = live[a], live[b]
                    if i == j:
                        continue
                    va = _dir_away(alive[i], si)
                    vb = _dir_away(alive[j], sj)
                    c = float(np.dot(va, vb))         # -1 = straight through
                    if best is None or c < best:
                        best, bi = c, (live[a], live[b])
            if bi is None or best > -0.3:
                break
            (i, si), (j, sj) = bi
            A = alive.pop(i)
            B = alive.pop(j)
            A = A[::-1] if si == 0 else A            # A ends at p
            B = B if sj == 0 else B[::-1]            # B starts at p
            merged = np.vstack([A, B[1:]])
            k = max(alive.keys(), default=-1) + 1 + len(lines)
            alive[k] = merged
            for side, q in ((0, tuple(merged[0])), (1, tuple(merged[-1]))):
                ends.setdefault(q, []).append((k, side))
            lst = ends[p]
    return list(alive.values())


def _dir_away(l, side, n=6):
    if side == 0:
        v = l[min(n, len(l) - 1)] - l[0]
    else:
        v = l[max(-n - 1, -len(l))] - l[-1]
    nv = np.hypot(*v)
    return v / nv if nv else np.zeros(2)


# ---------------------------------------------------------------------------
# Outlined brush strokes: detect and repair
# ---------------------------------------------------------------------------
def _closed_loops(polys):
    bb = bbox(polys)
    diag = float(np.hypot(bb[2] - bb[0], bb[3] - bb[1]))
    tol = max(diag * 0.002, 0.05)
    closed, open_ = [], []
    for p in polys:
        (closed if len(p) >= 4 and np.hypot(*(p[0] - p[-1])) <= tol else open_).append(p)
    return closed, open_, diag


def group_loops(loops):
    """Closed loops -> shapes [outer, hole, hole...] by even-odd nesting (a letter 'o' = 2 loops)."""
    n = len(loops)
    if n == 0:
        return []
    geoms = []
    for r in loops:
        g = shapely.Polygon(r)
        if not g.is_valid:
            g = g.buffer(0)
        geoms.append(g)
    areas = np.array([g.area for g in geoms])
    tree = shapely.STRtree(geoms)
    probe = [shapely.Point(r[len(r) // 2]) for r in loops]
    parent = -np.ones(n, int)
    depth = np.zeros(n, int)
    pairs = tree.query(probe, predicate="within")          # (probe index, container index)
    cont = {}
    for i, j in zip(*pairs):
        if i != j and areas[j] > areas[i]:
            cont.setdefault(int(i), []).append(int(j))
    for i, js in cont.items():
        depth[i] = len(js)
        parent[i] = min(js, key=lambda j: areas[j])
    shapes = {}
    for i in range(n):
        if depth[i] % 2 == 0:
            shapes.setdefault(i, [loops[i]])
    for i in range(n):
        if depth[i] % 2 == 1 and parent[i] >= 0 and parent[i] in shapes:
            shapes[parent[i]].append(loops[i])
        elif depth[i] % 2 == 1:
            shapes[i] = [loops[i]]
    return list(shapes.values())


def _shape_metrics(rings):
    A = abs(abs(_signed_area(rings[0])) - sum(abs(_signed_area(r)) for r in rings[1:]))
    P = sum(_perimeter(r) for r in rings)
    w = 2 * A / P if P > 0 else 0.0
    elong = P * P / (4 * math.pi * A) if A > 0 else 0.0
    return A, P, w, elong


def _is_brush_outline(rings, diag):
    """Long and thin, not tiny-and-degenerate (lines drawn out and back), not the whole drawing."""
    A, P, w, elong = _shape_metrics(rings)
    r = rings[0]
    size = float(np.hypot(*np.ptp(r, axis=0)))
    return max(0.08, 0.0004 * diag) < w < 0.02 * diag and elong > 3.0 and size < 0.5 * diag


def outline_score(polys):
    """Share of the ink (by length) in long thin closed shapes = brush strokes drawn as outlines
    instead of single lines. Returns (score 0..1, typical stroke width)."""
    if not polys:
        return 0.0, 0.0
    closed, open_, diag = _closed_loops(polys)
    total = total_length(polys) or 1.0
    thin_len, widths = 0.0, []
    for rings in group_loops(closed):
        if _is_brush_outline(rings, diag):
            thin_len += sum(_perimeter(r) for r in rings)
            widths.append(_shape_metrics(rings)[2])
    return min(thin_len / total, 1.0), (float(np.median(widths)) if widths else 0.0)


def fix_outlines(polys, log=print):
    """Replace brush-stroke outlines (long thin closed shapes) by their centre lines.
    Everything else (open lines, real closed shapes like triangles and circles) stays as it is."""
    closed, open_, diag = _closed_loops(polys)
    if not closed:
        return polys
    thin, keep = [], []
    for rings in group_loops(closed):
        (thin if _is_brush_outline(rings, diag) else keep).append(rings)
    if not thin:
        return polys
    good = []
    for rings in thin:
        (good if _is_band(rings) else keep).append(rings)
    if not good:
        return polys
    lines = centerline_rings(good, log=log)
    return open_ + [r for rings in keep for r in rings] + lines


def _is_band(rings, px_per_w=6.0):
    """True if the even-odd fill of this shape is a band of even width (a brush stroke),
    not a big area: its widest point is at most ~2x its average width."""
    A, P, w, elong = _shape_metrics(rings)
    if w <= 0:
        return False
    pxmm = px_per_w / w
    allp = np.concatenate(rings)
    x0, y0 = allp.min(axis=0)
    W, H = (np.ptp(allp, axis=0) * pxmm).astype(int) + 6
    if W * H > 4e6:
        pxmm *= math.sqrt(4e6 / (W * H))
        W, H = (np.ptp(allp, axis=0) * pxmm).astype(int) + 6
    m = np.zeros((H, W), np.uint8)
    cv2.fillPoly(m, [np.round(((r - (x0, y0)) * pxmm + 3) * 16).astype(np.int32) for r in rings], 1,
                 lineType=cv2.LINE_8, shift=4)
    if m.sum() == 0:
        return False
    dt = cv2.distanceTransform(m, cv2.DIST_L2, 3)
    widest = 2 * float(dt.max()) / pxmm
    return widest <= 2.2 * w + 2 / pxmm


# ---------------------------------------------------------------------------
# Rasters
# ---------------------------------------------------------------------------
def load_gray(path, max_side=1600):
    img = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
    if img is None:
        raise ValueError("Couldn't read that picture.")
    if img.ndim == 3 and img.shape[2] == 4:        # transparent -> white
        a = img[:, :, 3:4].astype(float) / 255
        img = (img[:, :, :3] * a + 255 * (1 - a)).astype(np.uint8)
    if img.ndim == 3:
        img = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    if img.dtype != np.uint8:
        img = cv2.normalize(img, None, 0, 255, cv2.NORM_MINMAX).astype(np.uint8)
    h, w = img.shape
    s = max_side / max(h, w)
    if s < 1:
        img = cv2.resize(img, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
    return img


def auto_threshold(img):
    """Otsu's threshold: a good starting point for line-art."""
    t, _ = cv2.threshold(cv2.GaussianBlur(img, (5, 5), 0), 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    return int(t)


def _fit(img, box_w, box_h):
    """mm per pixel so the picture fits the box."""
    h, w = img.shape
    return min(box_w / w, box_h / h)


def _darkness(img, contrast=1.0, brightness=0.0):
    d = 1.0 - img.astype(float) / 255.0
    lo, hi = np.percentile(d, [2, 99.5])                 # auto-levels: grey paper becomes white
    if hi - lo > 0.05:
        d = np.clip((d - lo) / (hi - lo), 0, 1)
    d = np.clip((d - 0.5) * contrast + 0.5 + brightness, 0, 1)
    return d


def raster_lineart(img, box_w, box_h, mode="lines", threshold=128, detail=2, min_len=2.0, invert=False):
    """Ink drawing look. mode 'lines': centre lines of the dark strokes; 'edges': outlines of shapes."""
    g = 255 - img if invert else img
    k = int(detail) * 2 + 1
    if k > 1:
        g = cv2.GaussianBlur(g, (k, k), 0)
    s = _fit(img, box_w, box_h)
    if mode == "edges":
        lo = max(5, int(threshold * 0.5))
        e = cv2.Canny(g, lo, max(lo + 10, int(threshold)))
        e = cv2.dilate(e, np.ones((2, 2), np.uint8))
        mask = e > 0
    else:
        mask = g < threshold
        mask = cv2.morphologyEx(mask.astype(np.uint8), cv2.MORPH_OPEN, np.ones((2, 2), np.uint8)) > 0
    lines = centerline_mask(mask.astype(np.uint8), smooth=1, simplify_px=0.7)
    polys = [l * s for l in lines]
    return drop_short(polys, min_len)


def _sample(d, pts_px):
    h, w = d.shape
    xi = np.clip(pts_px[:, 0].astype(int), 0, w - 1)
    yi = np.clip(pts_px[:, 1].astype(int), 0, h - 1)
    inside = (pts_px[:, 0] >= 0) & (pts_px[:, 0] < w) & (pts_px[:, 1] >= 0) & (pts_px[:, 1] < h)
    return np.where(inside, d[yi, xi], 0.0)


def raster_hatch(img, box_w, box_h, spacing=1.2, angle=45, layers=3, contrast=1.2, min_len=0.6):
    """Tone as hatching: layer k is drawn where the darkness passes its threshold; each layer at a new angle."""
    d = _darkness(cv2.GaussianBlur(img, (3, 3), 0), contrast)
    s = _fit(img, box_w, box_h)
    h, w = img.shape
    W, H = w * s, h * s
    step = 0.25
    polys = []
    angles = [angle, angle + 90, angle + 45, angle - 45][:max(1, min(4, int(layers)))]
    n = len(angles)
    for k, a in enumerate(angles):
        thr = (k + 0.5) / (n + 0.5)
        th = math.radians(a)
        u = np.array([math.cos(th), math.sin(th)])      # along the line
        v = np.array([-u[1], u[0]])                     # across
        c = np.array([W / 2, H / 2])
        R = math.hypot(W, H) / 2
        offs = np.arange(-R, R, spacing)
        ts = np.arange(-R, R, step)
        for i, o in enumerate(offs):
            pts = c + o * v + ts[:, None] * u
            on = _sample(d, pts / s) > thr
            if not on.any():
                continue
            e = np.diff(np.concatenate([[0], on.astype(np.int8), [0]]))
            starts, stops = np.nonzero(e == 1)[0], np.nonzero(e == -1)[0]
            for a0, b0 in zip(starts, stops):
                if (b0 - a0) * step >= min_len:
                    seg = np.array([pts[a0], pts[b0 - 1]])
                    polys.append(seg if i % 2 == 0 else seg[::-1])
    return polys


def raster_spiral(img, box_w, box_h, spacing=1.5, amplitude=0.9, wavelength=1.0, contrast=1.2):
    """One spiral from the centre outwards; it wiggles more where the picture is darker."""
    d = _darkness(cv2.GaussianBlur(img, (3, 3), 0), contrast)
    s = _fit(img, box_w, box_h)
    h, w = img.shape
    W, H = w * s, h * s
    c = np.array([W / 2, H / 2])
    R = math.hypot(W, H) / 2
    turns = R / spacing
    ds = 0.15                                           # mm along the spiral
    # arc length of r = b*theta ~ b/2 * theta^2  -> theta(s) = sqrt(2 s / b)
    b = spacing / (2 * math.pi)
    total = b / 2 * (2 * math.pi * turns) ** 2
    sarr = np.arange(0, total, ds)
    theta = np.sqrt(2 * sarr / b)
    r = b * theta
    base = c + np.column_stack([r * np.cos(theta), r * np.sin(theta)])
    dark = _sample(d, base / s)
    phase = 2 * math.pi * sarr / max(wavelength, 0.2)
    off = np.sin(phase) * dark * amplitude * spacing / 2
    pts = c + np.column_stack([(r + off) * np.cos(theta), (r + off) * np.sin(theta)])
    inside = (pts[:, 0] >= 0) & (pts[:, 0] <= W) & (pts[:, 1] >= 0) & (pts[:, 1] <= H)
    e = np.diff(np.concatenate([[0], inside.astype(np.int8), [0]]))
    polys = [pts[a:b_] for a, b_ in zip(np.nonzero(e == 1)[0], np.nonzero(e == -1)[0]) if b_ - a > 2]
    return simplify(polys, 0.03)


def raster_tsp(img, box_w, box_h, points=4000, contrast=1.4, seed=1, time_limit=6.0):
    """The whole picture as ONE unbroken line through dots placed by darkness (TSP art)."""
    d = _darkness(cv2.GaussianBlur(img, (3, 3), 0), contrast) ** 1.5
    s = _fit(img, box_w, box_h)
    h, w = img.shape
    rng = np.random.default_rng(int(seed))
    wgt = d.ravel()
    if wgt.sum() <= 0:
        return []
    n = int(min(max(points, 100), 20000))
    pick = rng.choice(len(wgt), size=n, replace=True, p=wgt / wgt.sum())
    ys, xs = np.divmod(pick, w)
    pts = np.column_stack([xs + rng.random(n), ys + rng.random(n)]) * s
    pts = _relax(pts, d, s, rng)
    order = _nn_tour(pts)
    order = _two_opt(pts, order, time_limit)
    return [pts[order]]


def _relax(pts, d, s, rng, iters=2):
    """A couple of Lloyd-like steps: push dots apart a little so the line looks even."""
    for _ in range(iters):
        tree = cKDTree(pts)
        dist, nb = tree.query(pts, k=2)
        v = pts - pts[nb[:, 1]]
        nv = np.hypot(v[:, 0], v[:, 1])[:, None] + 1e-9
        pts = pts + 0.25 * v / nv * np.minimum(dist[:, 1:2], s * 2)
    return pts


def _nn_tour(pts):
    n = len(pts)
    tree = cKDTree(pts)
    used = np.zeros(n, bool)
    order = [0]
    used[0] = True
    cur = 0
    for _ in range(n - 1):
        k = 8
        while True:
            dd, ii = tree.query(pts[cur], k=min(k, n))
            ii = np.atleast_1d(ii)
            free = ii[~used[ii]]
            if len(free):
                nxt = int(free[0])
                break
            if k >= n:
                nxt = int(np.nonzero(~used)[0][0])
                break
            k *= 4
        used[nxt] = True
        order.append(nxt)
        cur = nxt
    return np.array(order)


def _two_opt(pts, order, time_limit):
    """2-opt with neighbour lists (open path)."""
    t0 = time.time()
    n = len(order)
    if n < 5:
        return order
    tree = cKDTree(pts)
    _, nbr = tree.query(pts, k=min(9, n))
    pos = np.empty(n, int)
    improved = True
    while improved and time.time() - t0 < time_limit:
        improved = False
        pos[order] = np.arange(n)
        P = pts[order]
        for i in range(n - 1):
            if time.time() - t0 > time_limit:
                break
            a, b = order[i], order[i + 1]
            dab = np.hypot(*(pts[a] - pts[b]))
            for c in nbr[a][1:]:
                j = pos[c]
                if j <= i + 1 or j >= n - 1:
                    continue
                d_ = order[j + 1]
                delta = np.hypot(*(pts[a] - pts[c])) + np.hypot(*(pts[b] - pts[d_])) - dab - np.hypot(*(pts[c] - pts[d_]))
                if delta < -1e-9:
                    order[i + 1:j + 1] = order[i + 1:j + 1][::-1]
                    pos[order[i + 1:j + 1]] = np.arange(i + 1, j + 1)
                    improved = True
                    break
    return order


# ---------------------------------------------------------------------------
# Order the lines: join touching ones, then nearest-next with reversal
# ---------------------------------------------------------------------------
def optimize(polys, join_tol=0.15, dedupe=True, merge=True, two_opt=1.5):
    """Make a drawing quick to plot without changing how it looks.
    1. dedupe: drop line segments drawn twice (doubled paths in imported files)
    2. merge: join lines whose ends touch (within join_tol), flipping them as needed
    3. order: nearest next line, starting at the paper's bottom-left
    4. two_opt: improve the order by reversing runs of lines (seconds of time budget; 0 = off)"""
    polys = [np.asarray(p, float) for p in polys if len(p) >= 2]
    if len(polys) < 2:
        return polys
    deduped = dedupe_segments(polys) if dedupe else polys
    if deduped is polys:
        return _order(polys, join_tol, merge, two_opt)
    # removing repeats can break lines that used to connect: keep whichever version plots faster
    a = _order(deduped, join_tol, merge, two_opt / 2 if two_opt else 0)
    b = _order(polys, join_tol, merge, two_opt / 2 if two_opt else 0)
    return a if _plot_cost(a, join_tol) <= _plot_cost(b, join_tol) else b


def _order(polys, join_tol, merge, two_opt):
    if merge:
        polys = merge_lines(polys, join_tol)
    polys = _greedy_order(polys, join_tol)
    if two_opt and len(polys) > 3:
        polys = two_opt_lines(polys, two_opt)
        polys = _join_consecutive(polys, join_tol)
    return polys


def _plot_cost(polys, join_tol, lift_s=1.8, draw_mm_s=133.0, travel_mm_s=166.0):
    """Quick seconds estimate for comparing two orderings of the same drawing."""
    t, prev = 0.0, np.zeros(2)
    for p in polys:
        d = float(np.hypot(*(p[0] - prev)))
        if d > join_tol:
            t += lift_s + d / travel_mm_s
        prev = p[-1]
    return t + total_length(polys) / draw_mm_s


def dedupe_segments(polys, tol=0.02, min_split=240.0):
    """Remove line work that repeats earlier line work (either direction).
    Repeats at either end of a line are trimmed and fully repeated lines dropped, both of which
    never cost a pen lift. A repeat in the middle of a line is only cut out when it is longer than
    min_split mm (a pen lift costs about as much time as drawing 240 mm)."""
    q = 1.0 / tol
    seen = set()
    out = []
    changed = False
    for p in polys:
        keys = np.round(p * q).astype(np.int64)
        dup = np.zeros(len(p) - 1, bool)
        for k in range(1, len(p)):
            a, b = tuple(keys[k - 1]), tuple(keys[k])
            if a == b:
                continue
            key = (a, b) if a <= b else (b, a)
            if key in seen:
                dup[k - 1] = True
            else:
                seen.add(key)
        if not dup.any():
            out.append(p)
            continue
        changed = True
        if dup.all():
            continue                                   # the whole line was already drawn
        seg_len = np.hypot(*np.diff(p, axis=0).T)
        keep = ~dup
        first, last = int(np.argmax(keep)), len(keep) - 1 - int(np.argmax(keep[::-1]))
        # inside the kept span, short repeated runs are drawn again
        e = np.diff(np.concatenate([[0], dup[first:last + 1].astype(np.int8), [0]]))
        for r0, r1 in zip(np.nonzero(e == 1)[0], np.nonzero(e == -1)[0]):
            if seg_len[first + r0:first + r1].sum() < min_split:
                keep[first + r0:first + r1] = True
        e = np.diff(np.concatenate([[0], keep.astype(np.int8), [0]]))
        for r0, r1 in zip(np.nonzero(e == 1)[0], np.nonzero(e == -1)[0]):
            out.append(p[r0:r1 + 1])
    return out if changed else polys


def merge_lines(polys, tol=0.15):
    """Join lines whose end points are within tol, in any direction (like vpype linemerge)."""
    n = len(polys)
    if n < 2 or tol <= 0:
        return polys
    pts = np.vstack([np.array([p[0] for p in polys]), np.array([p[-1] for p in polys])])
    tree = cKDTree(pts)
    used = np.zeros(n, bool)
    out = []

    def nearest(pt):
        best, bk = None, None
        for k in tree.query_ball_point(pt, tol):
            if used[k % n]:
                continue
            d = float(np.hypot(*(pts[k] - pt)))
            if best is None or d < best:
                best, bk = d, k
        return bk, best

    for i in range(n):
        if used[i]:
            continue
        used[i] = True
        line = polys[i]
        while True:                                   # grow forward from the end
            k, d = nearest(line[-1])
            if k is None:
                break
            j = k % n
            used[j] = True
            q = polys[j] if k < n else polys[j][::-1]
            line = np.vstack([line, q[1:] if d < 1e-9 else q])
        while True:                                   # grow backward from the start
            k, d = nearest(line[0])
            if k is None:
                break
            j = k % n
            used[j] = True
            q = polys[j][::-1] if k < n else polys[j]
            line = np.vstack([q[:-1] if d < 1e-9 else q, line])
        out.append(line)
    return out


def two_opt_lines(polys, time_limit=1.5):
    """2-opt on the order of lines: reversing a run of lines (and each line in it) when that
    shortens the pen-up moves. The first line stays first."""
    P = list(polys)
    n = len(P)
    S = np.array([p[0] for p in P])
    E = np.array([p[-1] for p in P])
    t0 = time.time()
    improved = True
    while improved and time.time() - t0 < time_limit:
        improved = False
        for i in range(n - 2):
            if time.time() - t0 > time_limit:
                break
            js = np.arange(i + 1, n)
            nxt = np.minimum(js + 1, n - 1)
            last = js == n - 1
            old = np.hypot(*(E[i] - S[i + 1])) + np.where(last, 0.0, np.hypot(*(E[js] - S[nxt]).T))
            new = np.hypot(*(E[js] - E[i]).T) + np.where(last, 0.0, np.hypot(*(S[i + 1] - S[nxt]).T))
            gain = old - new
            k = int(np.argmax(gain))
            if gain[k] > 1e-6:
                j = int(js[k])
                P[i + 1:j + 1] = [p[::-1] for p in reversed(P[i + 1:j + 1])]
                S[i + 1:j + 1], E[i + 1:j + 1] = E[i + 1:j + 1][::-1].copy(), S[i + 1:j + 1][::-1].copy()
                improved = True
    return P


def _join_consecutive(polys, join_tol):
    out = []
    for p in polys:
        if out and np.hypot(*(out[-1][-1] - p[0])) <= join_tol:
            out[-1] = np.vstack([out[-1], p[1:]])
        else:
            out.append(p)
    return out


def _greedy_order(polys, join_tol=0.15):
    polys = [p for p in polys if len(p) >= 2]
    if len(polys) < 2:
        return polys
    n = len(polys)
    starts = np.array([p[0] for p in polys])
    ends = np.array([p[-1] for p in polys])
    pts = np.vstack([starts, ends])                     # index k<n: start of k; k>=n: end of k-n
    tree = cKDTree(pts)
    used = np.zeros(n, bool)
    out = []
    cur_pt = np.array([bbox(polys)[0], bbox(polys)[3]])  # start near the paper's bottom-left
    remaining = n
    k = 16
    while remaining:
        kk = min(k, 2 * n)
        dd, ii = tree.query(cur_pt, k=kk)
        ii = np.atleast_1d(ii)
        cand = [j for j in ii if not used[j % n]]
        if not cand:
            if kk >= 2 * n:
                break
            k *= 4
            continue
        j = cand[0]
        i = j % n
        p = polys[i] if j < n else polys[i][::-1]
        used[i] = True
        remaining -= 1
        if out and np.hypot(*(out[-1][-1] - p[0])) <= join_tol:
            out[-1] = np.vstack([out[-1], p[1:]])
        else:
            out.append(p)
        cur_pt = p[-1]
        k = 16
    return out


# ---------------------------------------------------------------------------
# Hershey text (single stroke)
# ---------------------------------------------------------------------------
class Hershey:
    def __init__(self, path=FONT_FILE):
        txt = Path(path).read_text()
        self.glyphs = {}
        for m in re.finditer(r'<glyph\b([^>]*)/?>', txt):
            attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', m.group(1)))
            u = attrs.get("unicode")
            if u is None:
                continue
            u = u.replace("&amp;", "&").replace("&quot;", '"').replace("&lt;", "<").replace("&gt;", ">").replace("&apos;", "'")
            if len(u) != 1:
                continue
            strokes, cur = [], []
            toks = re.findall(r"[ML]|-?\d+(?:\.\d+)?", attrs.get("d", ""))
            i = 0
            while i < len(toks):
                t = toks[i]
                if t in "ML":
                    if t == "M" and len(cur) > 1:
                        strokes.append(np.array(cur))
                    if t == "M":
                        cur = []
                    cur.append((float(toks[i + 1]), float(toks[i + 2])))
                    i += 3
                else:
                    cur.append((float(toks[i]), float(toks[i + 1])))
                    i += 2
            if len(cur) > 1:
                strokes.append(np.array(cur))
            self.glyphs[u] = (float(attrs.get("horiz-adv-x", 500)), strokes)
        self.cap = 662.0

    def text(self, s, x, y, cap_mm):
        """Polylines for s with its baseline-left at (x, y) on paper (y down). Returns (polys, width)."""
        k = cap_mm / self.cap
        out, cx = [], 0.0
        for ch in s:
            adv, strokes = self.glyphs.get(ch, self.glyphs.get("?", (500, [])))
            for st in strokes:
                out.append(np.column_stack([x + (cx + st[:, 0]) * k, y - st[:, 1] * k]))
            cx += adv
        return out, cx * k

    def width(self, s, cap_mm):
        return sum(self.glyphs.get(ch, (500, []))[0] for ch in s) * cap_mm / self.cap


_FONT = None


def font():
    global _FONT
    if _FONT is None:
        _FONT = Hershey()
    return _FONT


def fmt_duration(sec):
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m = rem // 60
    if h:
        return f"{h} h {m:02d} min"
    return f"{max(m, 1)} min" if sec >= 60 else f"{sec} s"


# ---------------------------------------------------------------------------
# The sheet: paper, border, title block, drawing
# ---------------------------------------------------------------------------
def paper_size(paper="A3", orient="landscape"):
    w, h = PAPERS[paper]
    return (h, w) if orient == "landscape" else (w, h)


def sheet(drawing, paper="A3", orient="landscape", margin=12.0, border=True, title=True,
          title_lines=None, scale_pct=100.0, rotate=False, align="center"):
    """Place a drawing on paper. Returns dict(polys=[...all lines, mm, y down], parts={...}, box=...)
    The drawing is scaled to fit the area inside the margin (and above the title block)."""
    pw, ph = paper_size(paper, orient)
    parts = {"border": [], "title": [], "drawing": []}
    inner = [margin, margin, pw - margin, ph - margin]        # x0, y0, x1, y1
    gap = 6.0
    if border:
        x0, y0, x1, y1 = inner
        parts["border"].append(np.array([[x0, y1], [x1, y1], [x1, y0], [x0, y0], [x0, y1]]))
        inner = [x0 + gap, y0 + gap, x1 - gap, y1 - gap]
    if title:
        lines = [l for l in (title_lines or []) if l]
        f = font()
        big = 5.0 if paper == "A4" else 6.0
        small = 2.8 if paper == "A4" else 3.2
        caps = [big] + [small] * (len(lines) - 1)
        pad = 3.0
        lead = [c * 1.75 for c in caps]
        tw = max([f.width(l, c) for l, c in zip(lines, caps)] + [50.0]) + 2 * pad
        tw = min(tw, (inner[2] - inner[0]) * 0.7)
        th = sum(lead) + pad * 1.2
        bx1, by1 = (pw - margin, ph - margin) if border else (inner[2], inner[3])
        bx0, by0 = bx1 - tw, by1 - th
        # title block shares the border's bottom-right corner: draw only its left and top sides
        if border:
            parts["title"].append(np.array([[bx0, by1], [bx0, by0], [bx1, by0]]))
        else:
            parts["title"].append(np.array([[bx0, by1], [bx0, by0], [bx1, by0], [bx1, by1], [bx0, by1]]))
        y = by0 + pad * 0.6
        for l, c, ld in zip(lines, caps, lead):
            y += ld
            while f.width(l, c) > tw - 2 * pad + 0.01 and len(l) > 4:
                l = l[:-1]
            t, _ = f.text(l, bx0 + pad, y - (ld - c) * 0.55, c)
            parts["title"].extend(t)
        inner[3] = min(inner[3], by0 - gap) if not border else by0 - gap
    box = [inner[0], inner[1], inner[2], inner[3]]
    d = rotate90(drawing) if rotate else drawing
    if d:
        bb = bbox(d)
        dw, dh = max(bb[2] - bb[0], 1e-9), max(bb[3] - bb[1], 1e-9)
        bw, bh = box[2] - box[0], box[3] - box[1]
        s = min(bw / dw, bh / dh) * max(min(scale_pct, 100.0), 5.0) / 100.0
        ox = box[0] + (bw - dw * s) / 2 - bb[0] * s
        oy = box[1] + (bh - dh * s) / 2 - bb[1] * s
        parts["drawing"] = transform(d, s, ox, oy)
        size = (dw * s, dh * s)
    else:
        size = (0, 0)
    allp = parts["drawing"] + parts["title"] + parts["border"]
    return {"polys": allp, "parts": parts, "paper": (pw, ph), "box": box, "size": size}


# ---------------------------------------------------------------------------
# Time estimate (GRBL-like: acceleration, junction deviation, pen moves)
# ---------------------------------------------------------------------------
def estimate_seconds(polys, draw_feed=8000.0, max_rate=10000.0, accel=100.0, pen_time=0.9,
                     junction_dev=0.01, join_tol=0.2):
    if not polys:
        return 0.0
    vmax = min(draw_feed, max_rate) / 60.0
    vr = max_rate / 60.0
    a = accel
    total = 0.0
    lifts = 0
    prev_end = np.zeros(2)
    for i, p in enumerate(polys):
        travel = float(np.hypot(*(p[0] - prev_end)))
        if i == 0 or travel > join_tol:
            total += _move_time(travel, vr, a)
            lifts += 1
        prev_end = p[-1]
    total += lifts * 2 * pen_time
    # drawing: vectorised junction speeds, then one forward and one backward pass per line
    for p in polys:
        seg = np.diff(p, axis=0)
        L = np.hypot(seg[:, 0], seg[:, 1])
        keep = L > 1e-6
        seg, L = seg[keep], L[keep]
        if len(L) == 0:
            continue
        u = seg / L[:, None]
        if len(L) > 1:
            cos_t = -np.einsum("ij,ij->i", u[:-1], u[1:])
            sin_h = np.sqrt(np.clip(0.5 * (1 - cos_t), 0, 1))
            with np.errstate(divide="ignore", invalid="ignore"):
                vj2 = np.where(sin_h < 0.999, a * junction_dev * sin_h / (1 - sin_h), vmax ** 2)
            vj2 = np.minimum(vj2, vmax ** 2)
        else:
            vj2 = np.zeros(0)
        v2 = np.concatenate([[0.0], vj2, [0.0]])          # speed^2 at each vertex
        twoaL = 2 * a * L
        v2 = _passes(v2, twoaL)
        vin, vout = np.sqrt(v2[:-1]), np.sqrt(v2[1:])
        vpk = np.minimum(vmax, np.sqrt(np.maximum((twoaL + v2[:-1] + v2[1:]) / 2, 0)))
        t_acc = (vpk - vin) / a
        t_dec = (vpk - vout) / a
        d_acc = (vpk ** 2 - v2[:-1]) / (2 * a)
        d_dec = (vpk ** 2 - v2[1:]) / (2 * a)
        cruise = np.maximum(L - d_acc - d_dec, 0)
        total += float(np.sum(t_acc + t_dec + cruise / np.maximum(vpk, 1e-6)))
    return total * 1.04 + 5.0           # serial/planner overhead, start and finish


def _passes(v2, twoaL):
    v2 = v2.copy()
    n = len(twoaL)
    # backward: must be able to stop
    for i in range(n - 1, -1, -1):
        lim = v2[i + 1] + twoaL[i]
        if v2[i] > lim:
            v2[i] = lim
    for i in range(n):
        lim = v2[i] + twoaL[i]
        if v2[i + 1] > lim:
            v2[i + 1] = lim
    return v2


def _move_time(d, v, a):
    if d <= 0:
        return 0.0
    if d < v * v / a:
        return 2 * math.sqrt(d / a)
    return d / v + v / a


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
def to_gcode(polys, paper_h, name="drawing", draw_feed=8000.0, join_tol=0.2):
    """G-code with zero at the paper's bottom-left: X = x, Y = paper height - y.
    Pen: G0 Z1 = up, G0 Z-1 = down (the servo follows Z; its speed is GRBL $112/$122)."""
    out = [f"(Drawing Plotter: {re.sub(r'[()]', '', name)[:60]})",
           f"(made {time.strftime('%Y-%m-%d %H:%M')}; zero = paper bottom-left corner)",
           "G21", "G90", "G17", f"G0 Z{PEN_UP_Z:g}"]
    pen_down = False
    last = None
    F = f"F{draw_feed:g}"
    for p in polys:
        if len(p) < 2:
            continue
        x0, y0 = p[0][0], paper_h - p[0][1]
        if pen_down and last is not None and math.hypot(x0 - last[0], y0 - last[1]) <= join_tol:
            pass
        else:
            if pen_down:
                out.append(f"G0 Z{PEN_UP_Z:g}")
            out.append(f"G0 X{x0:.3f} Y{y0:.3f}")
            out.append(f"G0 Z{PEN_DOWN_Z:g}")
            pen_down = True
        first = True
        for x, y in p[1:]:
            out.append(f"G1 X{x:.3f} Y{paper_h - y:.3f}" + (f" {F}" if first else ""))
            first = False
        last = (p[-1][0], paper_h - p[-1][1])
    out += [f"G0 Z{PEN_UP_Z:g}", "G0 X0 Y0", "M2"]
    return "\n".join(out) + "\n"


def render_png(polys, size_px=900, paper=None, colors=None, bg=(255, 255, 255), pad=8, width=1):
    """Lines (mm, y down) -> PNG bytes. paper=(w, h) draws the sheet; else fits the lines' box.
    colors: list of (polys, BGR) groups instead of one black group."""
    groups = colors or [(polys, (32, 31, 35))]
    if paper:
        x0, y0, x1, y1 = 0, 0, paper[0], paper[1]
    else:
        allp = [p for g, _ in groups for p in g]
        x0, y0, x1, y1 = bbox(allp) if allp else (0, 0, 1, 1)
    w, h = max(x1 - x0, 1e-6), max(y1 - y0, 1e-6)
    s = (size_px - 2 * pad) / max(w, h)
    W, H = int(w * s) + 2 * pad, int(h * s) + 2 * pad
    img = np.full((H, W, 3), (240, 240, 240) if paper else bg, np.uint8)
    if paper:
        cv2.rectangle(img, (pad, pad), (W - pad, H - pad), bg, -1)
        cv2.rectangle(img, (pad, pad), (W - pad, H - pad), (204, 204, 204), 1)
    for g, col in groups:
        arrs = [np.round(((p - (x0, y0)) * s + pad) * 4).astype(np.int32) for p in g if len(p) > 1]
        if arrs:
            cv2.polylines(img, arrs, False, col, width, lineType=cv2.LINE_AA, shift=2)
    ok, buf = cv2.imencode(".png", img)
    return buf.tobytes()


def save_lines(path, polys):
    if not polys:
        np.savez_compressed(path, pts=np.zeros((0, 2), np.float32), idx=np.zeros(1, np.int64))
        return
    lens = np.array([len(p) for p in polys])
    idx = np.concatenate([[0], np.cumsum(lens)])
    np.savez_compressed(path, pts=np.concatenate(polys).astype(np.float32), idx=idx)


def load_lines(path):
    z = np.load(path)
    pts, idx = z["pts"].astype(float), z["idx"]
    return [pts[idx[i]:idx[i + 1]] for i in range(len(idx) - 1)]


def normalize(polys):
    """Move the drawing's box to (0, 0)."""
    if not polys:
        return polys
    bb = bbox(polys)
    return transform(polys, 1.0, -bb[0], -bb[1])


def to_svg(polys, paper, title="drawing"):
    """The sheet as a plotter SVG: one stroked path per line, in millimetres, paper-sized page."""
    pw, ph = paper
    esc = lambda s: re.sub(r"[<>&\"]", "", str(s))[:80]
    out = [f'<?xml version="1.0" encoding="UTF-8"?>',
           f'<svg xmlns="http://www.w3.org/2000/svg" width="{pw:g}mm" height="{ph:g}mm" viewBox="0 0 {pw:g} {ph:g}">',
           f'<title>{esc(title)}</title>',
           '<g fill="none" stroke="black" stroke-width="0.4" stroke-linecap="round" stroke-linejoin="round">']
    for p in polys:
        if len(p) < 2:
            continue
        d = "M" + " L".join(f"{x:.3f} {y:.3f}" for x, y in p)
        out.append(f'<path d="{d}"/>')
    out += ["</g>", "</svg>"]
    return "\n".join(out) + "\n"
