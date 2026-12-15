"""
The drawing library: every drawing that can be printed again.

library/<id>/meta.json     title, source, status (review / approved / dropped), prints, estimates
library/<id>/lines.npz     the drawing as optimised polylines (mm, y down, box at 0,0)
library/<id>/fixed.npz     only for imports that looked like outlined brush strokes: centre-line version
library/<id>/thumb.png     (+ thumb_fixed.png)
library/<id>/source.*      copy of the original file (small files only)

  python library.py import         # add Giant_Pen_Plotter/GCODE and /SVG (once; skips files already added)
  python library.py estimates      # recompute drawing times with the current pen & speed settings
"""
import json
import re
import shutil
import sys
import threading
import time
import uuid
from pathlib import Path

import plotlib as pl

HERE = Path(__file__).resolve().parent
LIB = HERE / "library"
PLOTTER_DIR = HERE.parent
GCODE_DIR = PLOTTER_DIR / "GCODE"
SVG_DIR = PLOTTER_DIR / "SVG"
LOCK = threading.RLock()
OUTLINE_FLAG = 0.12        # share of ink in brush-stroke outlines above which a fixed version is offered


def item_dir(iid):
    if not re.fullmatch(r"[a-z0-9_-]{4,64}", iid or ""):
        raise ValueError("bad library id")
    return LIB / iid


def read_meta(iid):
    return json.loads((item_dir(iid) / "meta.json").read_text())


def write_meta(iid, meta):
    p = item_dir(iid) / "meta.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, indent=1))
    tmp.replace(p)


def list_items():
    out = []
    for d in sorted(LIB.glob("*/meta.json")):
        try:
            out.append(json.loads(d.read_text()))
        except (OSError, ValueError):
            continue
    out.sort(key=lambda m: m.get("created", ""), reverse=True)
    return out


def lines(iid, version=None):
    m = read_meta(iid)
    v = version or m.get("use", "original")
    f = item_dir(iid) / ("fixed.npz" if v == "fixed" and (item_dir(iid) / "fixed.npz").exists() else "lines.npz")
    return pl.load_lines(f)


def title_from_name(name):
    s = Path(name).stem
    s = re.sub(r"_output_\d+.*$|_\d{3,4}x\d{3,4}mm$|^plotterfiles_", "", s)
    s = re.sub(r"[_]+", " ", s).strip()
    return s[:1].upper() + s[1:] if s else "Drawing"


def best_orientation(polys):
    bb = pl.bbox(polys)
    return "landscape" if (bb[2] - bb[0]) >= (bb[3] - bb[1]) else "portrait"


def estimates(polys, settings, title_lines=("Drawing", "date", "Maker's Asylum")):
    """Drawing time on A4 and A3 (best orientation, border + title block) in seconds."""
    o = best_orientation(polys)
    out = {}
    for paper in ("A4", "A3"):
        sh = pl.sheet(polys, paper, o, border=True, title=True, title_lines=list(title_lines))
        out[paper] = round(pl.estimate_seconds(sh["polys"], draw_feed=settings["draw_feed"],
                                               pen_time=settings["pen_move_time"]))
    return out


def _thumb(polys):
    return pl.render_png(polys, 420, pad=10)


def save_item(polys, title, source_type, settings, source_file=None, status="approved", extra=None, optimize=True):
    polys = pl.normalize(pl.optimize(polys) if optimize else polys)
    if not polys:
        raise ValueError("That drawing has no lines.")
    iid = time.strftime("%Y%m%d") + "-" + uuid.uuid4().hex[:8]
    d = LIB / iid
    d.mkdir(parents=True)
    pl.save_lines(d / "lines.npz", polys)
    (d / "thumb.png").write_bytes(_thumb(polys))
    bb = pl.bbox(polys)
    meta = {"id": iid, "title": title, "source_type": source_type, "status": status, "use": "original",
            "created": time.strftime("%Y-%m-%d %H:%M:%S"), "n_lines": len(polys),
            "length_mm": round(pl.total_length(polys)), "w": round(float(bb[2]), 2), "h": round(float(bb[3]), 2),
            "est": estimates(polys, settings), "est_settings": [settings["draw_feed"], settings["pen_move_time"]],
            "prints": [], "outline_score": None, "has_fixed": False}
    if source_file:
        src = Path(source_file)
        meta["source_name"] = src.name
        meta["source_path"] = str(src)
        if src.exists() and src.stat().st_size < 30e6:
            shutil.copy2(src, d / ("source" + src.suffix.lower()))
    meta.update(extra or {})
    write_meta(iid, meta)
    return iid


def add_fixed(iid, fixed, settings):
    d = item_dir(iid)
    fixed = pl.normalize(pl.optimize(fixed))
    pl.save_lines(d / "fixed.npz", fixed)
    (d / "thumb_fixed.png").write_bytes(_thumb(fixed))
    m = read_meta(iid)
    m["has_fixed"] = True
    m["est_fixed"] = estimates(fixed, settings)
    m["n_lines_fixed"] = len(fixed)
    write_meta(iid, m)


def set_status(iid, action):
    with LOCK:
        m = read_meta(iid)
        if action == "keep":
            m["status"], m["use"] = "approved", "original"
        elif action == "fixed":
            if not m.get("has_fixed"):
                raise ValueError("This drawing has no fixed version.")
            m["status"], m["use"] = "approved", "fixed"
        elif action == "drop":
            m["status"] = "dropped"
        elif action == "review":
            m["status"] = "review"
        else:
            raise ValueError("unknown review action")
        write_meta(iid, m)
        return m


def rename(iid, title):
    with LOCK:
        m = read_meta(iid)
        m["title"] = title.strip()[:80] or m["title"]
        write_meta(iid, m)
        return m


def record_print(iid, paper, orient, seconds, est):
    with LOCK:
        m = read_meta(iid)
        m.setdefault("prints", []).append({"date": time.strftime("%Y-%m-%d %H:%M"), "paper": f"{paper} {orient}",
                                           "seconds": round(seconds), "estimated": round(est)})
        write_meta(iid, m)


def refresh_estimates(settings, log=print):
    for m in list_items():
        if m.get("est_settings") == [settings["draw_feed"], settings["pen_move_time"]]:
            continue
        try:
            m["est"] = estimates(lines(m["id"], "original"), settings)
            if m.get("has_fixed"):
                m["est_fixed"] = estimates(lines(m["id"], "fixed"), settings)
            m["est_settings"] = [settings["draw_feed"], settings["pen_move_time"]]
            write_meta(m["id"], m)
        except Exception as e:
            log(f"! estimate {m.get('title')}: {e}")


# ---------------------------------------------------------------------------
# One-time import of the plotter's old GCODE and SVG folders
# ---------------------------------------------------------------------------
SKIP = re.compile(r"cert|PEN_PLOTTER_TEMPLATE|_gcode\.svg$|\.svg\.\d{4}_|template", re.I)


def import_candidates():
    files = []
    for folder, pat in ((GCODE_DIR, "*.ngc"), (SVG_DIR, "*.svg")):
        for f in sorted(folder.glob(pat)):
            if f.is_file() and not SKIP.search(f.name):
                files.append(f)
    return files


def import_folders(settings, log=print, progress=None):
    LIB.mkdir(exist_ok=True)
    done = {m.get("source_path") for m in list_items()}
    files = [f for f in import_candidates() if str(f) not in done]
    log(f"{len(files)} file(s) to import")
    for k, f in enumerate(files, 1):
        if progress:
            progress(k, len(files), f.name)
        t0 = time.time()
        try:
            if f.suffix.lower() == ".ngc":
                polys, stats = pl.parse_gcode(f), {}
            else:
                polys, stats = pl.parse_svg(f, log=log)
            polys = [p for p in polys if len(p) > 1]
            if not polys:
                log(f"- {f.name}: no lines found, skipped")
                continue
            score, width = pl.outline_score(polys)
            iid = save_item(polys, title_from_name(f.name), "gcode" if f.suffix == ".ngc" else "svg", settings,
                            source_file=f, status="review",
                            extra={"outline_score": round(score, 3), "import_stats": stats})
            made = False
            if score >= OUTLINE_FLAG:
                try:
                    fixed = pl.fix_outlines(polys, log=log)
                    # only worth offering if it really replaced outlines (ink drops noticeably)
                    if pl.total_length(fixed) < 0.92 * pl.total_length(polys):
                        add_fixed(iid, fixed, settings)
                        made = True
                except Exception as e:
                    log(f"  ! couldn't make a fixed version: {e}")
            log(f"+ {f.name}: {len(polys)} lines, outline score {score:.2f}"
                f"{' (fixed version made)' if made else ''}  [{time.time() - t0:.1f} s]")
        except Exception as e:
            log(f"! {f.name}: {e}")


def _settings():
    sys.path.insert(0, str(PLOTTER_DIR / "IS_residency_certificates" / "cert_plotter"))
    import dashboard as cert       # shared pen & speed settings (plotter_settings.json)
    return cert.load_settings()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "import":
        import_folders(_settings())
    elif cmd == "estimates":
        refresh_estimates(_settings())
    else:
        print(__doc__)
