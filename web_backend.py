"""
Browser back-end for the online Drawing Plotter (GitHub Pages).

The page loads Pyodide (Python compiled to WebAssembly), writes the dashboard's Python files into
its virtual file system and calls handle_get / handle_post instead of talking to an HTTP server.
Everything to do with drawings (library, patterns, picture conversion, SVG, layout, G-code) is the
same code as the local dashboard; the plotter itself (UGS, jog, ZERO, PRINT), Claude, the library
review and saving are local-only, so online you download G-code / SVG instead.
"""
import json
import sys
import types


class _UGSError(RuntimeError):
    pass


def _cert_stub():
    """Stands in for cert_plotter/dashboard.py, which talks to UGS on the plotter PC."""
    m = types.ModuleType("dashboard")
    m.UGSError = _UGSError
    m.PEN_UP_Z = 1.0
    m.PIN_PAGE = "<html><body>__ERR__</body></html>"
    m.STATE = {"message": ""}
    defaults = {"pen_up_angle": 102.0, "pen_down_angle": 140.0, "pen_move_time": 0.9, "draw_feed": 8000.0}
    m.load_settings = lambda: dict(defaults)

    def _no(*a, **k):
        raise _UGSError("The plotter is only reachable from the dashboard on the plotter PC.")
    m.ugs = m.ugs_status = m.ugs_gcode = m.ugs_open = m.api = _no
    m.ugs_state_name = lambda st: ""
    m.ugs_running = lambda: False
    m.serial_port = lambda: None
    m.phone_urls = lambda: []
    m.after_print = lambda: ""
    m.qr_png = lambda t: b""
    return m


sys.modules["dashboard"] = _cert_stub()
import draw_dashboard as dd   # noqa: E402

dd.WEB = True
_say = dd.say


def _web_say(msg):
    """Same messages as the plotter PC, but pointing at the download buttons instead of the plotter."""
    msg = (msg.replace("set ZERO and PRINT", "download the G-code")
              .replace("Check the layout, then set ZERO and PRINT.", "Check the layout, then download the G-code."))
    _say(msg)


dd.say = _web_say
dd.UPLOADS.mkdir(parents=True, exist_ok=True)
dd.lib.LIB.mkdir(parents=True, exist_ok=True)
dd.say("Choose a drawing from the library, generate a pattern or upload your own. "
       "This is the online version: download the G-code and plot it from the plotter PC.")
dd.rebuild_sheet()


def _pack(r):
    code, body, ctype = r[0], r[1], r[2]
    headers = r[3] if len(r) > 3 else {}
    if not isinstance(body, (bytes, bytearray)):
        body = json.dumps(body).encode()
    return code, ctype, bytes(body), json.dumps(headers)


def handle_get(path_with_query):
    import urllib.parse
    u = urllib.parse.urlparse(path_with_query)
    return _pack(dd.route_get(u.path, urllib.parse.parse_qs(u.query), False))


def handle_post(path, body, filename=""):
    if hasattr(body, "to_py"):          # a JS Uint8Array from the page
        body = body.to_py()
    return _pack(dd.route_post(path, bytes(body), filename, False))
