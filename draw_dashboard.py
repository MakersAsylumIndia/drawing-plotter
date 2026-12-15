#!/usr/bin/env python3
"""
Drawing Plotter: a local web page to plot any drawing on A4 or A3 with the Giant Pen Plotter.

  ~/.venvs/certplot/bin/python draw_dashboard.py        (opens http://127.0.0.1:8766)

1. Choose a drawing: from the library, or upload an SVG, a picture (PNG/JPG...) or a short video.
   SVGs become single strokes; pictures are converted with a style you tune (line-art, hatching,
   one continuous line, spiral). Claude can pick the style for you or draw its own version.
2. Paper & layout: A4 / A3, portrait / landscape, border, title block (name, date, drawing time).
3. Plotter: launch/connect UGS, jog to the paper's bottom-left corner, Set ZERO.
4. PRINT.

It shares the plotter, UGS and the pen & speed settings (plotter_settings.json) with the
certificate dashboard; only one of them can print at a time. Phones use a PIN like the certificate one.
"""
import io
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
CERT_DIR = HERE.parent / "IS_residency_certificates" / "cert_plotter"
sys.path.insert(0, str(CERT_DIR))
import dashboard as cert          # noqa: E402  UGS pendant client + shared pen/speed settings

import ai                         # noqa: E402
import generators as gen          # noqa: E402
import library as lib             # noqa: E402
import plotlib as pl              # noqa: E402

HOST = os.environ.get("DRAW_DASH_HOST", "0.0.0.0")
PORT = int(os.environ.get("DRAW_DASH_PORT", "8766"))
PIN_FILE = HERE / "dashboard_pin.txt"
PIN_COOKIE = "drawpin"
UPLOADS = HERE / "uploads"
PRINT_DIR = HERE / "print_files"
DRAW_SETTINGS = HERE / "drawing_settings.json"     # time calibration learnt from real prints
MAX_UPLOAD = 300 * 1024 * 1024
DOWNLOADS = Path.home() / "Downloads"
DOWNLOAD_EXT = {".svg", ".ngc", ".gcode", ".nc", ".png", ".jpg", ".jpeg", ".webp", ".gif"}
RASTER_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv", ".3gp"}

CLIENTS = {}
CLOSE_GRACE_S = 6
STALE_CLIENT_S = 15 * 60
_seen_client = False

# ---------------------------------------------------------------------------
# conversion styles (the sliders on the page come from here)
# ---------------------------------------------------------------------------
STYLES = {
    "lineart": {"label": "Line-art trace", "hint": "Traces dark lines like an ink drawing. Best for logos, sketches, text.",
                "params": [
                    {"k": "mode", "label": "Trace", "type": "select", "options": [["lines", "centre of dark lines"], ["edges", "outlines of shapes"]], "default": "lines"},
                    {"k": "invert", "label": "Lines are", "type": "select", "options": [["dark", "dark on a light background"], ["light", "light on a dark background (blueprints)"]], "default": "dark"},
                    {"k": "threshold", "label": "Darkness cut", "min": 1, "max": 254, "step": 1, "default": 128},
                    {"k": "detail", "label": "Smoothing", "min": 0, "max": 6, "step": 1, "default": 2},
                    {"k": "min_len", "label": "Shortest stroke (mm)", "min": 0, "max": 20, "step": 0.5, "default": 2}]},
    "hatch": {"label": "Hatching", "hint": "Shades with parallel and crossed lines. Best for photos.",
              "params": [
                  {"k": "spacing", "label": "Line spacing (mm)", "min": 0.5, "max": 5, "step": 0.1, "default": 1.2},
                  {"k": "angle", "label": "Angle (°)", "min": 0, "max": 180, "step": 5, "default": 45},
                  {"k": "layers", "label": "Cross layers", "min": 1, "max": 4, "step": 1, "default": 3},
                  {"k": "contrast", "label": "Contrast", "min": 0.5, "max": 3, "step": 0.1, "default": 1.2}]},
    "tsp": {"label": "One continuous line", "hint": "The whole picture as a single unbroken line. Pen goes down once.",
            "params": [
                {"k": "points", "label": "Dots (detail)", "min": 500, "max": 15000, "step": 250, "default": 4000},
                {"k": "contrast", "label": "Contrast", "min": 0.5, "max": 3, "step": 0.1, "default": 1.4}]},
    "spiral": {"label": "Spiral", "hint": "One spiral that wiggles more where the picture is darker.",
               "params": [
                   {"k": "spacing", "label": "Ring spacing (mm)", "min": 0.6, "max": 6, "step": 0.1, "default": 1.5},
                   {"k": "amplitude", "label": "Wiggle", "min": 0, "max": 1.5, "step": 0.05, "default": 0.9},
                   {"k": "wavelength", "label": "Wiggle length (mm)", "min": 0.4, "max": 4, "step": 0.1, "default": 1.0},
                   {"k": "contrast", "label": "Contrast", "min": 0.5, "max": 3, "step": 0.1, "default": 1.2}]},
}


def style_defaults(style):
    return {p["k"]: p["default"] for p in STYLES[style]["params"]}


def clean_params(style, params):
    out = style_defaults(style)
    for p in STYLES[style]["params"]:
        v = (params or {}).get(p["k"], out[p["k"]])
        if p.get("type") == "select":
            out[p["k"]] = v if v in [o[0] for o in p["options"]] else p["default"]
        else:
            try:
                out[p["k"]] = min(max(float(v), p["min"]), p["max"])
            except (TypeError, ValueError):
                pass
    return out


# ---------------------------------------------------------------------------
# state
# ---------------------------------------------------------------------------
LOCK = threading.RLock()
CONVERT_LOCK = threading.Lock()
STATE = {
    "message": "Choose a drawing from the library or upload your own.",
    "phase": "idle",            # idle / printing / finishing
    "zeroed": False,
    "current": None,            # {"kind": "library"|"job", "id", "title", "version"}
    "layout": {"paper": "A3", "orient": "landscape", "margin": 12.0, "border": True, "title": True,
               "title_text": "", "by": "", "date": "", "scale": 100.0, "rotate": False, "smooth": True},
    "sheet": None,              # {rev, est, length, lines, size}
    "print": None,              # {title, started, progress, est}
    "import": {"running": False, "done": 0, "total": 0, "name": "", "log": []},
    "busy": "",                 # what the server is working on (converting, asking Claude...)
}
SHEET = {"polys": [], "png": b"", "big": b"", "rev": 0, "paper": (420, 297)}
JOBS = {}


def say(msg):
    with LOCK:
        STATE["message"] = msg


def set_busy(text):
    with LOCK:
        STATE["busy"] = text


def settings():
    return cert.load_settings()


def draw_settings():
    try:
        return json.loads(DRAW_SETTINGS.read_text())
    except (OSError, ValueError):
        return {"time_factor": 1.0, "history": []}


def time_factor():
    return float(draw_settings().get("time_factor", 1.0))


def learn_time(actual, estimated_raw):
    """After a real print: keep the median ratio of the last prints as the estimate's correction."""
    if estimated_raw <= 60 or actual <= 30:
        return
    d = draw_settings()
    h = (d.get("history") or [])[-9:] + [round(actual / estimated_raw, 3)]
    h_sorted = sorted(h)
    d["history"] = h
    d["time_factor"] = h_sorted[len(h_sorted) // 2]
    DRAW_SETTINGS.write_text(json.dumps(d, indent=1))


# ---------------------------------------------------------------------------
# current drawing -> sheet
# ---------------------------------------------------------------------------
def current_polys():
    with LOCK:
        cur = STATE["current"]
    if not cur:
        return [], None
    if cur["kind"] == "library":
        return lib.lines(cur["id"], cur.get("version")), cur
    job = JOBS.get(cur["id"])
    return (job.get("polys") or [] if job else []), cur


def title_lines(title, est_s=None, credit=""):
    L = STATE["layout"]
    date = L.get("date") or time.strftime("%d %b %Y")
    dur = pl.fmt_duration(est_s) if est_s else "0 h 00 min"
    line2 = f"{date}  -  drawing time {dur}"
    line3 = f"Maker's Asylum  -  {L['paper']} {L['orient']}"
    if L.get("by"):
        line3 = f"by {L['by']}  -  " + line3
    lines = [L.get("title_text") or title or "Drawing", line2, line3]
    if credit:
        lines.append(f"art: {credit}")
    return lines


def rebuild_sheet():
    polys, cur = current_polys()
    with LOCK:
        L = dict(STATE["layout"])
    points_full = sum(len(p) for p in polys)
    if L.get("smooth") and polys:
        # drop points that sit within 0.05 mm of the line (far below the pen's ~0.4 mm line width):
        # fewer, longer G-code moves keep GRBL's planner fed, so curves plot smoothly
        polys = pl.simplify(polys, pl.SMOOTH_TOL)
    st = settings()
    title = (cur or {}).get("title", "")
    credit = ""
    if cur and cur["kind"] == "library":
        try:
            credit = lib.read_meta(cur["id"]).get("credit", "")
        except (OSError, ValueError):
            pass
    kw = dict(paper=L["paper"], orient=L["orient"], margin=L["margin"], border=L["border"], title=L["title"],
              scale_pct=L["scale"], rotate=L["rotate"])
    sh = pl.sheet(polys, title_lines=title_lines(title, credit=credit), **kw)
    raw = pl.estimate_seconds(sh["polys"], draw_feed=st["draw_feed"], pen_time=st["pen_move_time"])
    est = raw * time_factor()
    if L["title"]:
        sh = pl.sheet(polys, title_lines=title_lines(title, est, credit), **kw)
    pw, ph = sh["paper"]
    groups = [(sh["parts"]["drawing"], (32, 31, 35)), (sh["parts"]["border"] + sh["parts"]["title"], (60, 60, 65))]
    png = pl.render_png(None, 1100, paper=(pw, ph), colors=groups, pad=6)
    with LOCK:
        SHEET.update(polys=sh["polys"], png=png, big=b"", rev=SHEET["rev"] + 1, paper=(pw, ph), groups=groups)
        STATE["sheet"] = {"rev": SHEET["rev"], "est": round(est), "est_raw": round(raw),
                          "length_m": round(pl.total_length(sh["polys"]) / 1000, 1), "lines": len(sh["polys"]),
                          "size": [round(sh["size"][0]), round(sh["size"][1])], "paper": [pw, ph],
                          "points": sum(len(p) for p in sh["polys"]),
                          "points_full": points_full + sum(len(p) for p in sh["parts"]["border"] + sh["parts"]["title"]),
                          "empty": not polys}
    return STATE["sheet"]


def big_png():
    with LOCK:
        if not SHEET["big"] and SHEET.get("groups"):
            SHEET["big"] = pl.render_png(None, 3000, paper=SHEET["paper"], colors=SHEET["groups"], pad=10, width=1)
        return SHEET["big"]


# ---------------------------------------------------------------------------
# uploads
# ---------------------------------------------------------------------------
def new_job(name, data):
    ext = Path(name).suffix.lower()
    if ext not in RASTER_EXT | VIDEO_EXT | {".svg", ".ngc", ".gcode", ".nc"}:
        raise ValueError("Upload an SVG, G-code, a picture (PNG, JPG, GIF, WEBP, BMP, TIFF) or a short video (MP4, MOV, WEBM).")
    jid = uuid.uuid4().hex[:10]
    d = UPLOADS / jid
    d.mkdir(parents=True)
    src = d / ("source" + ext)
    src.write_bytes(data)
    kind = "svg" if ext == ".svg" else "gcode" if ext in (".ngc", ".gcode", ".nc") else \
        ("video" if ext in VIDEO_EXT else "raster")
    job = {"id": jid, "dir": d, "kind": kind, "name": name, "title": lib.title_from_name(name), "src": src,
           "style": "lineart", "params": style_defaults("lineart"), "fills": "auto", "frames": 0, "frame": 0,
           "polys": [], "stats": {}, "ai": None, "saved_id": None, "fix_outlines": True}
    if kind == "video":
        job["frames"] = extract_frames(src, d)
        if not job["frames"]:
            shutil.rmtree(d, ignore_errors=True)
            raise ValueError("Couldn't read frames from that video.")
        job["frame"] = job["frames"] // 2
        set_picture(job, d / f"frame_{job['frame']}.jpg")
    elif kind == "raster":
        set_picture(job, src)
    JOBS[jid] = job
    return job


def extract_frames(src, d, n=8):
    try:
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                                    "default=nw=1:nk=1", str(src)], capture_output=True, text=True, timeout=30).stdout or 0)
    except (ValueError, subprocess.SubprocessError):
        dur = 0
    k = 0
    for i in range(n):
        t = dur * (i + 0.5) / n if dur > 0 else i
        out = d / f"frame_{k}.jpg"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(src), "-frames:v", "1",
                        "-vf", "scale='min(1600,iw)':-2", "-q:v", "3", str(out)], capture_output=True, timeout=60)
        if out.exists() and out.stat().st_size > 0:
            k += 1
    return k


def set_picture(job, path):
    img = pl.load_gray(path, 1400)
    job["img"] = img
    job["picture"] = Path(path)
    cv2_ok = __import__("cv2").imwrite(str(job["dir"] / "picture.jpg"), __import__("cv2").imread(str(path)))
    job["params"] = dict(style_defaults(job["style"]))
    if job["style"] == "lineart":
        job["params"]["threshold"] = pl.auto_threshold(img)
    return cv2_ok


def fit_box():
    """Size the converter works at: the drawing area of the chosen paper (so spacings are real mm)."""
    with LOCK:
        L = dict(STATE["layout"])
    sh = pl.sheet([], L["paper"], L["orient"], margin=L["margin"], border=L["border"], title=L["title"],
                  title_lines=["Drawing", "date", "Maker's Asylum"])
    b = sh["box"]
    w, h = b[2] - b[0], b[3] - b[1]
    return (h, w) if L["rotate"] else (w, h)


def convert(job):
    t0 = time.time()
    if job["kind"] == "generator":
        bw, bh = fit_box()
        polys = gen.make(job["design"], bw, bh, job["params"], seed=job["seed"])
        if not polys:
            raise ValueError("Nothing generated with these settings.")
        job["polys"] = pl.normalize(pl.optimize(polys, two_opt=0.8))
        job["stats"] = {"seconds": round(time.time() - t0, 1)}
        job["saved_id"] = None
        return
    if job["kind"] in ("svg", "gcode") or job.get("ai_svg"):
        if job["kind"] == "gcode" and not job.get("ai_svg"):
            polys, stats = pl.parse_gcode(job["src"]), {}
        else:
            polys, stats = pl.parse_svg(job.get("ai_svg") or job["src"], fills=job.get("fills", "auto"))
        if not polys:
            raise ValueError("No drawable lines found in that file (text has to be converted to paths first).")
        score, _ = pl.outline_score(polys)
        stats["outline_score"] = round(score, 2)
        if job.get("fix_outlines", True) and score >= lib.OUTLINE_FLAG:
            fixed = pl.fix_outlines(polys)
            if pl.total_length(fixed) < 0.92 * pl.total_length(polys):
                polys = fixed
                stats["outlines_fixed"] = True
        job["stats"] = stats
    else:
        img = job["img"]
        bw, bh = fit_box()
        p = job["params"]
        st = job["style"]
        if st == "lineart":
            polys = pl.raster_lineart(img, bw, bh, mode=p["mode"], threshold=p["threshold"], detail=int(p["detail"]),
                                      min_len=p["min_len"], invert=p.get("invert") == "light")
            join = 0.15
        elif st == "hatch":
            polys = pl.raster_hatch(img, bw, bh, spacing=p["spacing"], angle=p["angle"], layers=int(p["layers"]),
                                    contrast=p["contrast"])
            join = p["spacing"] * 1.6
        elif st == "tsp":
            polys = pl.raster_tsp(img, bw, bh, points=int(p["points"]), contrast=p["contrast"])
            join = 0.15
        else:
            polys = pl.raster_spiral(img, bw, bh, spacing=p["spacing"], amplitude=p["amplitude"],
                                     wavelength=p["wavelength"], contrast=p["contrast"])
            join = 0.3
        if not polys:
            raise ValueError("Nothing to draw with these settings; try another darkness cut or more contrast.")
        polys = pl.optimize(polys, join_tol=join, two_opt=0.8)
        job["stats"] = {}
    job["polys"] = pl.normalize(pl.optimize(polys) if job["kind"] in ("svg", "gcode") or job.get("ai_svg") else polys)
    job["stats"]["seconds"] = round(time.time() - t0, 1)
    job["saved_id"] = None


def job_info(job):
    if not job:
        return None
    return {"id": job["id"], "kind": job["kind"], "name": job["name"], "title": job["title"], "style": job["style"],
            "params": job["params"], "fills": job.get("fills", "auto"), "frames": job["frames"], "frame": job["frame"],
            "stats": job.get("stats", {}), "lines": len(job.get("polys") or []), "ai": job.get("ai"),
            "fix_outlines": job.get("fix_outlines", True),
            "ai_svg": bool(job.get("ai_svg")), "saved_id": job.get("saved_id"),
            "has_picture": "img" in job, "design": job.get("design"), "seed": job.get("seed")}


# ---------------------------------------------------------------------------
# printing
# ---------------------------------------------------------------------------
def slug(s):
    return re.sub(r"[^a-z0-9]+", "_", (s or "drawing").lower()).strip("_")[:40] or "drawing"


def watch_print(info):
    t0, seen_run = time.time(), False
    last_done, last_change = -1, time.time()
    try:
        while True:
            time.sleep(1.0)
            st = cert.ugs_status()
            state = cert.ugs_state_name(st)
            total, done = st.get("rowCount") or 0, st.get("completedRowCount") or 0
            remaining = st.get("remainingRowCount")
            if state in ("RUN", "RUNNING", "JOG") or (done and done < total):
                seen_run = True
            with LOCK:
                info["progress"] = [done, total]
            if state in ("ALARM", "DOOR", "DISCONNECTED"):
                raise cert.UGSError(f"Plotter reported {state} during the print")
            if done != last_done:
                last_done, last_change = done, time.time()
            if state == "IDLE" and seen_run and remaining and time.time() - last_change > 6:
                raise cert.UGSError(f"the print stopped at line {done} of {total} (cancelled in UGS?)")
            if state == "IDLE" and (seen_run or time.time() - t0 > 8) and (remaining == 0 or (total and done >= total)):
                break
        with LOCK:
            STATE["phase"] = "finishing"
        cert.ugs_gcode(cert.after_print())
        time.sleep(1.5)
        secs = time.time() - info["started"]
        if info.get("lib_id"):
            lib.record_print(info["lib_id"], info["paper"], info["orient"], secs, info["est"])
        learn_time(secs, info["est_raw"])
        with LOCK:
            STATE["phase"] = "idle"
            STATE["print"] = None
        say(f"Done: {info['title']} took {pl.fmt_duration(secs)}. Pen is up at zero. Fit new paper to print again.")
    except Exception as e:
        traceback.print_exc()
        with LOCK:
            STATE["phase"] = "idle"
            STATE["print"] = None
        say(f"Printing {info['title']} stopped: {e}. Check the plotter, then PRINT again.")


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
def require_idle():
    with LOCK:
        if STATE["phase"] in ("printing", "finishing"):
            raise ValueError("Wait for the print to finish.")


def api(action, p):
    if action == "select":                      # a library drawing
        require_idle()
        m = lib.read_meta(p["id"])
        ver = p.get("version") or m.get("use", "original")
        with LOCK:
            STATE["current"] = {"kind": "library", "id": m["id"], "title": m["title"], "version": ver}
            o = lib.best_orientation(lib.lines(m["id"], ver))
            STATE["layout"]["orient"] = o
            STATE["layout"]["title_text"] = ""
            STATE["layout"]["rotate"] = False
        rebuild_sheet()
        say(f"{m['title']} on {STATE['layout']['paper']} {STATE['layout']['orient']}. Check the layout, then set ZERO and PRINT.")
        return {}

    if action == "layout":
        L = {}
        if p.get("paper") in pl.PAPERS:
            L["paper"] = p["paper"]
        if p.get("orient") in ("portrait", "landscape"):
            L["orient"] = p["orient"]
        for k in ("border", "title", "rotate", "smooth"):
            if k in p:
                L[k] = bool(p[k])
        for k in ("title_text", "by", "date"):
            if k in p:
                L[k] = str(p[k])[:70]
        if "scale" in p:
            L["scale"] = min(max(float(p["scale"]), 10), 100)
        if "margin" in p:
            L["margin"] = min(max(float(p["margin"]), 5), 40)
        with LOCK:
            old = dict(STATE["layout"])
            STATE["layout"].update(L)
            cur = STATE["current"]
        # a converted picture is made for its paper: redo it when the drawing area changes size
        area_changed = any(old.get(k) != STATE["layout"].get(k) for k in ("paper", "orient", "rotate", "border", "title", "margin"))
        if cur and cur["kind"] == "job" and area_changed:
            job = JOBS.get(cur["id"])
            if job and job["kind"] in ("raster", "video", "generator") and not job.get("ai_svg"):
                with CONVERT_LOCK:
                    convert(job)
        rebuild_sheet()
        return {}

    if action == "convert":                     # {jid, style?, params?, fills?}
        require_idle()
        job = JOBS.get(p.get("jid"))
        if not job:
            raise ValueError("That upload is gone (the dashboard was restarted). Upload it again.")
        if p.get("style") in STYLES and p["style"] != job["style"]:
            job["style"] = p["style"]
            job["params"] = style_defaults(job["style"])
            if job["style"] == "lineart" and "img" in job:
                job["params"]["threshold"] = pl.auto_threshold(job["img"])
        if "params" in p:
            job["params"] = clean_params(job["style"], {**job["params"], **p["params"]})
        if p.get("fills") in ("auto", "centerline", "outline"):
            job["fills"] = p["fills"]
        if "fix_outlines" in p:
            job["fix_outlines"] = bool(p["fix_outlines"])
        if p.get("use_picture"):
            job["ai_svg"] = None
        set_busy("Converting…")
        try:
            with CONVERT_LOCK:
                convert(job)
        finally:
            set_busy("")
        with LOCK:
            STATE["current"] = {"kind": "job", "id": job["id"], "title": job["title"], "version": None}
        rebuild_sheet()
        say(f"{job['title']}: {len(job['polys'])} lines. Adjust the settings, or set ZERO and PRINT.")
        return {"job": job_info(job)}

    if action == "generate":                    # {design, params?, seed?, new_seed?}
        require_idle()
        name = p.get("design")
        if name not in gen.DESIGNS:
            raise ValueError("Unknown design.")
        with LOCK:
            cur = STATE["current"]
        job = JOBS.get(cur["id"]) if cur and cur["kind"] == "job" else None
        if not job or job["kind"] != "generator" or job["design"] != name:
            jid = uuid.uuid4().hex[:10]
            d = UPLOADS / jid
            d.mkdir(parents=True, exist_ok=True)
            job = {"id": jid, "dir": d, "kind": "generator", "design": name, "name": gen.DESIGNS[name]["label"],
                   "title": gen.DESIGNS[name]["label"], "style": None, "seed": int(time.time()) % 100000,
                   "params": {q["k"]: q["default"] for q in gen.DESIGNS[name]["params"]}, "frames": 0, "frame": 0,
                   "polys": [], "stats": {}, "ai": None, "saved_id": None, "fix_outlines": False}
            JOBS[jid] = job
        if p.get("new_seed"):
            job["seed"] = (job["seed"] * 7919 + 13) % 100000
        if "params" in p:
            for q in gen.DESIGNS[name]["params"]:
                if q["k"] in p["params"]:
                    try:
                        job["params"][q["k"]] = min(max(float(p["params"][q["k"]]), q["min"]), q["max"])
                    except (TypeError, ValueError):
                        pass
        set_busy("Generating…")
        try:
            with CONVERT_LOCK:
                convert(job)
        finally:
            set_busy("")
        with LOCK:
            STATE["current"] = {"kind": "job", "id": job["id"], "title": job["title"], "version": None}
        rebuild_sheet()
        say(f"{job['title']} (pattern #{job['seed']}): {len(job['polys'])} strokes. 'New pattern' rolls another one.")
        return {"job": job_info(job)}

    if action == "frame":                       # pick a video frame
        job = JOBS.get(p.get("jid"))
        n = int(p.get("n", 0))
        if not job or job["kind"] != "video" or not 0 <= n < job["frames"]:
            raise ValueError("No such frame.")
        job["frame"] = n
        set_picture(job, job["dir"] / f"frame_{n}.jpg")
        job["ai_svg"] = None
        return api("convert", {"jid": job["id"]})

    if action == "ai":                          # {jid, mode: pick|draw, note}
        require_idle()
        job = JOBS.get(p.get("jid"))
        if not job or "picture" not in job:
            raise ValueError("Upload a picture or video first.")
        note = str(p.get("note") or "")[:600]
        if p.get("mode") == "draw":
            set_busy("Claude is drawing… (about 1–3 minutes)")
            try:
                svg = ai.draw_svg(job["dir"] / "picture.jpg", note)
            finally:
                set_busy("")
            f = job["dir"] / f"claude_{int(time.time())}.svg"
            f.write_text(svg)
            job["ai_svg"] = str(f)
            job["ai"] = {"mode": "draw", "note": note, "reason": "Claude drew this version as single-stroke lines."}
            r = api("convert", {"jid": job["id"]})
            say(f"Claude's drawing is ready: {len(job['polys'])} lines. Use 'Back to my picture' to compare.")
            return r
        set_busy("Asking Claude for the best style…")
        try:
            d = ai.pick_style(job["dir"] / "picture.jpg", note)
        finally:
            set_busy("")
        style = d.get("style") if d.get("style") in STYLES else "lineart"
        params = {"mode": d.get("lineart_mode"), **{k: d.get(k) for k in ("threshold", "detail", "min_len", "spacing",
                                                                          "angle", "layers", "contrast", "amplitude",
                                                                          "wavelength", "points")}}
        job["ai"] = {"mode": "pick", "note": note, "reason": d.get("reason", "")}
        job["ai_svg"] = None
        job["style"] = style
        job["params"] = clean_params(style, params)
        r = api("convert", {"jid": job["id"]})
        say(f"Claude chose {STYLES[style]['label']}: {d.get('reason', '')}")
        return r

    if action == "save":                        # save the current upload into the library
        with LOCK:
            cur = STATE["current"]
        if not cur or cur["kind"] != "job":
            raise ValueError("Only an upload can be saved; library drawings are there already.")
        job = JOBS[cur["id"]]
        title = (p.get("title") or job["title"]).strip()[:80]
        job["title"] = title
        iid = save_job(job)
        say(f"Saved '{title}' to the library.")
        return {"id": iid}

    if action == "review":                      # {id, action: keep|fixed|drop|review}
        m = lib.set_status(p["id"], p.get("action"))
        return {"meta": m}

    if action == "rename":
        m = lib.rename(p["id"], str(p.get("title", "")))
        with LOCK:
            if STATE["current"] and STATE["current"].get("id") == m["id"]:
                STATE["current"]["title"] = m["title"]
        rebuild_sheet()
        return {}

    if action == "import":
        with LOCK:
            if STATE["import"]["running"]:
                raise ValueError("Import is already running.")
            STATE["import"] = {"running": True, "done": 0, "total": 0, "name": "", "log": []}
        threading.Thread(target=import_job, daemon=True).start()
        return {}

    # --- plotter (shared code with the certificate dashboard) ---------------
    if action in ("launch_ugs", "connect", "jog", "pen", "try_angle"):
        if action != "launch_ugs" and action != "connect":
            require_idle()
        r = cert.api(action, p)
        if action == "connect":
            say(f"Connected on {r.get('port')}; pen settings sent and pen up. Jog to the paper's bottom-left corner, then Set ZERO.")
        elif action == "launch_ugs":
            say("UGS is open. Press Connect.")
        return r

    if action == "save_pen":
        r = cert.api("save_pen", p)
        say(cert.STATE["message"])
        threading.Thread(target=lambda: (lib.refresh_estimates(settings()), rebuild_sheet()), daemon=True).start()
        return r

    if action == "zero":
        require_idle()
        cert.ugs_gcode("G10 L2 P1 Z0")
        time.sleep(0.4)
        cert.ugs_gcode("G10 L20 P1 X0 Y0")
        with LOCK:
            STATE["zeroed"] = True
        say("ZERO set at the paper's bottom-left corner. Press PRINT when the paper is in place.")
        return {}

    if action == "print":
        with LOCK:
            if not STATE["zeroed"]:
                raise ValueError("Set ZERO first (jog the pen to the paper's bottom-left corner).")
            if STATE["phase"] in ("printing", "finishing"):
                raise ValueError("Already printing.")
            cur = STATE["current"]
            sh = dict(STATE["sheet"] or {})
            L = dict(STATE["layout"])
        if not cur or sh.get("empty", True):
            raise ValueError("Choose a drawing first.")
        st = cert.ugs_state_name(cert.ugs_status())
        if st != "IDLE":
            raise ValueError(f"The plotter is {st or 'not ready'}; it must be Idle to start "
                             f"(is the certificate dashboard printing?).")
        lib_id = cur["id"] if cur["kind"] == "library" else save_job(JOBS[cur["id"]])
        with LOCK:
            polys = list(SHEET["polys"])
            ph = SHEET["paper"][1]
        PRINT_DIR.mkdir(exist_ok=True)
        f = PRINT_DIR / f"{slug(cur['title'])}_{L['paper']}_{L['orient']}.ngc"
        f.write_text(pl.to_gcode(polys, ph, name=cur["title"], draw_feed=settings()["draw_feed"]))
        cert.ugs_open(f)
        cert.ugs("POST", "/files/send")
        info = {"title": cur["title"], "started": time.time(), "progress": [0, 0], "est": sh["est"],
                "est_raw": sh["est_raw"], "lib_id": lib_id, "paper": L["paper"], "orient": L["orient"], "file": f.name}
        with LOCK:
            STATE["phase"] = "printing"
            STATE["print"] = info
        say(f"Printing {cur['title']} … about {pl.fmt_duration(sh['est'])}.")
        threading.Thread(target=watch_print, args=(info,), daemon=True).start()
        return {}

    if action == "stop":
        cert.ugs("GET", "/files/cancel")
        time.sleep(1)
        cert.ugs_gcode(f"G90 G0 Z{cert.PEN_UP_Z:g}")
        say("Stopped and pen lifted. PRINT starts the drawing again from the beginning.")
        return {}

    if action == "bye":
        with LOCK:
            CLIENTS.pop(str(p.get("cid", ""))[:40], None)
        return {}

    raise ValueError(f"unknown action {action}")


def save_job(job):
    if job.get("saved_id"):
        return job["saved_id"]
    src = Path(job["ai_svg"]) if job.get("ai_svg") else job.get("src")
    vector = job["kind"] in ("svg", "gcode") or job.get("ai_svg")
    extra = {"style": None if vector else job["style"], "params": None if vector else job["params"],
             "upload_name": job["name"]}
    stype = "claude" if job.get("ai_svg") else job["kind"]
    if job["kind"] == "generator":
        extra = {"design": job["design"], "params": job["params"], "seed": job["seed"]}
    iid = lib.save_item(job["polys"], job["title"], stype, settings(), source_file=src, status="approved",
                        extra=extra, optimize=False)
    pic = job["dir"] / "picture.jpg"
    if pic.exists():
        shutil.copy2(pic, lib.item_dir(iid) / "picture.jpg")
    job["saved_id"] = iid
    return iid


def import_job():
    def log(m):
        with LOCK:
            STATE["import"]["log"] = (STATE["import"]["log"] + [m])[-200:]

    def prog(k, n, name):
        with LOCK:
            STATE["import"].update(done=k, total=n, name=name)
    try:
        lib.import_folders(settings(), log=log, progress=prog)
    except Exception as e:
        log(f"! {e}")
    with LOCK:
        STATE["import"]["running"] = False


def snapshot(local=False):
    try:
        st = cert.ugs_status()
        ugs_info = {"reachable": True, "state": cert.ugs_state_name(st), "work": st.get("workCoord"),
                    "file": st.get("fileName")}
    except cert.UGSError:
        ugs_info = {"reachable": False, "running": cert.ugs_running()}
    with LOCK:
        s = json.loads(json.dumps({k: v for k, v in STATE.items()}, default=str))
        cur = STATE["current"]
        job = JOBS.get(cur["id"]) if cur and cur["kind"] == "job" else None
    s["job"] = job_info(job)
    s["ugs"] = ugs_info
    s["port"] = cert.serial_port()
    s["settings"] = settings()
    s["time_factor"] = time_factor()
    s["ai_key"] = ai.key_status()
    if s.get("print"):
        s["print"]["elapsed"] = round(time.time() - s["print"]["started"])
    if local:
        s["phone"] = {"urls": phone_urls(), "pin": get_pin()}
    return s


def recent_downloads(days=3):
    """Plottable files saved to ~/Downloads recently (newest first): for SVGs downloaded from the sources."""
    out = []
    try:
        cutoff = time.time() - days * 86400
        for f in DOWNLOADS.iterdir():
            if f.is_file() and f.suffix.lower() in DOWNLOAD_EXT and f.stat().st_mtime > cutoff \
                    and f.stat().st_size < MAX_UPLOAD:
                out.append({"name": f.name, "size": f.stat().st_size, "mtime": f.stat().st_mtime})
    except OSError:
        pass
    out.sort(key=lambda x: -x["mtime"])
    return out[:25]


def library_snapshot():
    f = time_factor()
    out = []
    for m in lib.list_items():
        if m.get("status") == "dropped":
            continue
        use = m.get("use", "original")
        est = m.get("est_fixed") if use == "fixed" and m.get("est_fixed") else m.get("est", {})
        out.append({"id": m["id"], "title": m["title"], "status": m["status"], "use": use,
                    "source_type": m.get("source_type"), "source_name": m.get("source_name", ""),
                    "est": {k: round(v * f) for k, v in (est or {}).items()},
                    "est_original": {k: round(v * f) for k, v in (m.get("est") or {}).items()},
                    "est_fixed": {k: round(v * f) for k, v in (m.get("est_fixed") or {}).items()},
                    "prints": len(m.get("prints", [])), "last_print": (m.get("prints") or [{}])[-1].get("date"),
                    "has_fixed": m.get("has_fixed", False), "outline_score": m.get("outline_score"),
                    "lines": m.get("n_lines"), "created": m.get("created", ""),
                    "collection": m.get("collection") or ("uploads" if m.get("source_type") in ("raster", "video", "claude", "generator") else "imports"),
                    "credit": m.get("credit", "")})
    return out


# ---------------------------------------------------------------------------
# phone access (own PIN, same scheme as the certificate dashboard)
# ---------------------------------------------------------------------------
def get_pin():
    try:
        pin = PIN_FILE.read_text().strip()
        if re.fullmatch(r"\d{6}", pin):
            return pin
    except OSError:
        pass
    pin = f"{secrets.randbelow(10**6):06d}"
    PIN_FILE.write_text(pin + "\n")
    os.chmod(PIN_FILE, 0o600)
    return pin


def phone_urls():
    return [{"label": x["label"], "url": re.sub(r":\d+/$", f":{PORT}/", x["url"])} for x in cert.phone_urls()]


PIN_PAGE = cert.PIN_PAGE.replace("Certificate Plotter", "Drawing Plotter")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json", headers=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def is_local(self):
        return self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def has_pin_cookie(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == PIN_COOKIE and secrets.compare_digest(v, get_pin()):
                return True
        return False

    def allowed(self):
        return self.is_local() or self.has_pin_cookie()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            if "pin" in q and not self.is_local():
                if secrets.compare_digest(q["pin"][0].strip(), get_pin()):
                    cookie = f"{PIN_COOKIE}={get_pin()}; Max-Age={30 * 86400}; Path=/; HttpOnly; SameSite=Strict"
                    return self._send(303, b"", "text/plain", {"Location": "/", "Set-Cookie": cookie})
                time.sleep(1.5)
                return self._send(401, PIN_PAGE.replace("__ERR__", '<p class="err">Wrong PIN, try again.</p>').encode(),
                                  "text/html; charset=utf-8")
            if not self.allowed():
                return self._send(401, PIN_PAGE.replace("__ERR__", "").encode(), "text/html; charset=utf-8")
            return self._send(200, (HERE / "draw_dashboard.html").read_bytes(), "text/html; charset=utf-8")
        if u.path in ("/icon.png",) or u.path.startswith("/design/"):
            return self._send(*route_get(u.path, q, self.is_local()))
        if not self.allowed():
            return self._send(401, {"error": "PIN needed"})
        if u.path == "/api/state":
            cid = q.get("cid", [""])[0][:40]
            if cid:
                global _seen_client
                with LOCK:
                    CLIENTS[cid] = time.time()
                    _seen_client = True
        self._send(*route_get(u.path, q, self.is_local()))

    def do_POST(self):
        origin = self.headers.get("Origin")
        same_origin = origin in (None, f"http://{self.headers.get('Host')}",
                                 f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}")
        if not same_origin or not self.allowed():
            return self._send(403, {"error": "forbidden"})
        u = urllib.parse.urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        if u.path == "/upload" and (n <= 0 or n > MAX_UPLOAD):
            return self._send(200, {"ok": False, "error": "File is empty or too big (max 300 MB)."})
        data = self.rfile.read(n) if n > 0 else b""
        name = urllib.parse.unquote(self.headers.get("X-Filename") or "upload")
        self._send(*route_post(u.path, data, name, self.is_local()))


# ---------------------------------------------------------------------------
# routes: used by the local HTTP server AND by the in-browser version (web_backend.py)
# each returns (status, body, content_type[, headers])
# ---------------------------------------------------------------------------
WEB = False                       # True when running inside the browser (GitHub Pages, Pyodide)
LOCAL_ONLY = {"launch_ugs", "connect", "jog", "pen", "try_angle", "save_pen", "zero", "print", "stop",
              "ai", "import", "import_download", "review", "rename", "save"}


def route_get(path, q, local):
    m = re.fullmatch(r"/design/([a-z]+)\.png", path)
    if m:
        f = HERE / "assets" / "designs" / f"{m[1]}.png"
        if f.exists():
            return 200, f.read_bytes(), "image/png", {"Cache-Control": "max-age=3600"}
    if path == "/icon.png":
        f = HERE / "assets" / "icon.png"
        if f.exists():
            return 200, f.read_bytes(), "image/png"
    if path == "/api/state":
        return 200, snapshot(local=local and not WEB), "application/json"
    if path == "/api/library":
        designs = {k: {kk: vv for kk, vv in v.items() if kk != "fn"} for k, v in gen.DESIGNS.items()}
        return 200, {"items": library_snapshot(), "styles": STYLES, "designs": designs, "web": WEB}, "application/json"
    if path == "/api/sources":
        try:
            return 200, {"sources": json.loads((HERE / "sources.json").read_text()),
                         "downloads": recent_downloads() if local and not WEB else None}, "application/json"
        except (OSError, ValueError) as e:
            return 200, {"sources": [], "error": str(e)}, "application/json"
    if path == "/sheet.png":
        with LOCK:
            png = SHEET["png"]
        return 200, png or pl.render_png([], 600, paper=(420, 297)), "image/png"
    if path == "/sheet_big.png":
        return 200, big_png() or b"", "image/png"
    if path in ("/export.ngc", "/export.svg"):
        with LOCK:
            cur = STATE["current"]
            polys = list(SHEET["polys"])
            pw, ph = SHEET["paper"]
            L = dict(STATE["layout"])
        if not cur or not polys:
            return 404, {"error": "Choose a drawing first."}, "application/json"
        fname = f"{slug(cur['title'])}_{L['paper']}_{L['orient']}"
        if path.endswith(".ngc"):
            body = pl.to_gcode(polys, ph, name=cur["title"], draw_feed=settings()["draw_feed"]).encode()
            return 200, body, "text/plain", {"Content-Disposition": f'attachment; filename="{fname}.ngc"'}
        body = pl.to_svg(polys, (pw, ph), title=cur["title"]).encode()
        return 200, body, "image/svg+xml", {"Content-Disposition": f'attachment; filename="{fname}.svg"'}
    if path == "/qr.png" and local and not WEB:
        target = q.get("u", [""])[0]
        if target in [x["url"] for x in phone_urls()]:
            return 200, cert.qr_png(f"{target}?pin={get_pin()}"), "image/png"
    m = re.fullmatch(r"/lib/([a-z0-9_-]+)/(thumb|thumb_fixed|picture)\.(png|jpg)", path)
    if m:
        try:
            f = lib.item_dir(m[1]) / f"{m[2]}.{m[3]}"
        except ValueError:
            f = None
        if f and f.is_file():
            return 200, f.read_bytes(), "image/png" if m[3] == "png" else "image/jpeg", {"Cache-Control": "max-age=60"}
    m = re.fullmatch(r"/job/([a-f0-9]{10})/(picture|frame_\d+)\.jpg", path)
    if m and m[1] in JOBS:
        f = JOBS[m[1]]["dir"] / f"{m[2]}.jpg"
        if f.is_file():
            return 200, f.read_bytes(), "image/jpeg"
    return 404, {"error": "not found"}, "application/json"


def route_post(path, data, filename, local):
    try:
        if path == "/upload":
            name = re.sub(r"[^\w.\- ]+", "_", Path(filename or "upload").name)[:80] or "upload"
            if not data or len(data) > MAX_UPLOAD:
                raise ValueError("File is empty or too big (max 300 MB).")
            require_idle()
            set_busy("Reading the upload…")
            try:
                job = new_job(name, data)
            finally:
                set_busy("")
            return 200, {"ok": True, **api("convert", {"jid": job["id"]})}, "application/json"
        m = re.fullmatch(r"/api/([a-z_]+)", path)
        if not m:
            return 404, {"error": "not found"}, "application/json"
        p = json.loads(data or b"{}")
        if WEB and m[1] in LOCAL_ONLY:
            raise ValueError("That needs the dashboard on the plotter PC. Online, use Download G-code instead.")
        if m[1] == "import_download":           # only this PC's own Downloads folder
            if not local:
                raise ValueError("Downloads can only be loaded on the plotter PC itself.")
            fname = Path(str(p.get("name", ""))).name
            f = DOWNLOADS / fname
            if not fname or f.suffix.lower() not in DOWNLOAD_EXT or not f.is_file():
                raise ValueError("That file isn't in Downloads any more.")
            require_idle()
            set_busy("Reading the file…")
            try:
                job = new_job(fname, f.read_bytes())
            finally:
                set_busy("")
            return 200, {"ok": True, **api("convert", {"jid": job["id"]})}, "application/json"
        return 200, {"ok": True, **(api(m[1], p) or {})}, "application/json"
    except (ValueError, KeyError, cert.UGSError, ai.AIError) as e:
        set_busy("")
        msg = str(e) if not isinstance(e, KeyError) else f"missing {e}"
        say(msg)
        return 200, {"ok": False, "error": msg}, "application/json"
    except Exception as e:
        set_busy("")
        traceback.print_exc()
        return 500, {"ok": False, "error": str(e)}, "application/json"


def busy_now():
    with LOCK:
        return STATE["phase"] in ("printing", "finishing") or STATE["import"]["running"] or bool(STATE["busy"])


def watchdog(srv):
    empty_since = None
    while True:
        time.sleep(1)
        now = time.time()
        with LOCK:
            for cid, t in list(CLIENTS.items()):
                if now - t > STALE_CLIENT_S:
                    CLIENTS.pop(cid, None)
            empty = _seen_client and not CLIENTS
        if not empty or busy_now():
            empty_since = None
            continue
        empty_since = empty_since or now
        if now - empty_since >= CLOSE_GRACE_S:
            print("\nDashboard tab closed - stopping the dashboard.")
            srv.shutdown()
            return


def main():
    UPLOADS.mkdir(exist_ok=True)
    lib.LIB.mkdir(exist_ok=True)
    rebuild_sheet()
    threading.Thread(target=lambda: lib.refresh_estimates(settings()), daemon=True).start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    threading.Thread(target=watchdog, args=(srv,), daemon=True).start()
    url = f"http://127.0.0.1:{PORT}/"
    print(f"Drawing Plotter running at {url}  (Ctrl+C to stop)")
    for x in phone_urls():
        print(f"  Phone ({x['label']}): {x['url']}   PIN {get_pin()}")
    if not os.environ.get("DRAW_DASH_NO_BROWSER"):
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
