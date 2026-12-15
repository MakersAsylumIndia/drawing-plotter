"""
Claude helpers for the Drawing Plotter.

  pick_style(image, note)  -> which converter + settings suit this picture (JSON)
  draw_svg(image, note)    -> Claude draws its own single-stroke line drawing (SVG text)

The API key is read from anthropic_api_key.txt next to this file (only your user can read it), or
from ANTHROPIC_API_KEY. It never goes to the browser.
"""
import base64
import json
import os
import re
from pathlib import Path

import cv2

HERE = Path(__file__).resolve().parent
KEY_FILE = HERE / "anthropic_api_key.txt"
MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class AIError(RuntimeError):
    pass


def key_status():
    k = _key()
    return "ready" if k else "no key"


def _key():
    try:
        k = KEY_FILE.read_text().strip()
        if k:
            return k
    except OSError:
        pass
    return os.environ.get("ANTHROPIC_API_KEY", "").strip()


def _client():
    try:
        import anthropic
    except ImportError as e:
        raise AIError("The anthropic package isn't installed in the venv.") from e
    k = _key()
    if not k:
        raise AIError(f"No Claude API key yet. Paste one into {KEY_FILE} (one line), then try again.")
    return anthropic.Anthropic(api_key=k, timeout=300.0)


def _image_block(path, max_side=1568):
    img = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if img is None:
        raise AIError("Couldn't read the picture.")
    h, w = img.shape[:2]
    s = min(1.0, max_side / max(h, w))
    if s < 1:
        img = cv2.resize(img, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 88])
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": base64.standard_b64encode(buf.tobytes()).decode()}}


def _create(client, stream=False, **kw):
    """Messages call with server-side refusal fallback; retried without it if the API rejects the option."""
    import anthropic
    try:
        if stream:
            with client.beta.messages.stream(betas=[FALLBACK_BETA], fallbacks="default", **kw) as s:
                return s.get_final_message()
        return client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **kw)
    except anthropic.BadRequestError as e:
        if "fallback" not in str(e).lower():
            raise AIError(f"Claude API: {e.message}") from e
    except anthropic.AuthenticationError as e:
        raise AIError("Claude API key was refused. Check anthropic_api_key.txt.") from e
    except anthropic.RateLimitError as e:
        raise AIError("Claude API is rate limited right now. Try again in a minute.") from e
    except anthropic.APIConnectionError as e:
        raise AIError("Couldn't reach the Claude API. Is the PC online?") from e
    except anthropic.APIStatusError as e:
        raise AIError(f"Claude API error {e.status_code}: {e.message}") from e
    try:
        if stream:
            with client.messages.stream(**kw) as s:
                return s.get_final_message()
        return client.messages.create(**kw)
    except anthropic.APIStatusError as e:
        raise AIError(f"Claude API error {e.status_code}: {e.message}") from e
    except anthropic.APIConnectionError as e:
        raise AIError("Couldn't reach the Claude API. Is the PC online?") from e


def _text(resp):
    if resp.stop_reason == "refusal":
        raise AIError("Claude declined this picture.")
    return "".join(b.text for b in resp.content if b.type == "text")


STYLE_SCHEMA = {
    "type": "object",
    "properties": {
        "style": {"type": "string", "enum": ["lineart", "hatch", "tsp", "spiral"]},
        "reason": {"type": "string"},
        "lineart_mode": {"type": "string", "enum": ["lines", "edges"]},
        "threshold": {"type": "integer"},
        "detail": {"type": "integer"},
        "min_len": {"type": "number"},
        "spacing": {"type": "number"},
        "angle": {"type": "number"},
        "layers": {"type": "integer"},
        "contrast": {"type": "number"},
        "amplitude": {"type": "number"},
        "wavelength": {"type": "number"},
        "points": {"type": "integer"},
    },
    "required": ["style", "reason", "lineart_mode", "threshold", "detail", "min_len", "spacing", "angle",
                 "layers", "contrast", "amplitude", "wavelength", "points"],
    "additionalProperties": False,
}

STYLE_SYSTEM = """You set up a pen plotter (one pen, single strokes, A4 or A3 paper) that turns a picture into lines.
Pick the conversion that will look best for THIS picture and the person's request, and its settings.

Styles and their settings (only the chosen style's settings matter; fill the others with their defaults):
- lineart: traces lines like an ink drawing. Best for logos, sketches, line drawings, cartoons, text, high-contrast
  graphics. lineart_mode "lines" = centre lines of dark strokes (drawings, text); "edges" = outlines of shapes
  (photos of objects, flat-colour graphics). threshold 1-254 (darkness cut, default 128; higher keeps lighter lines),
  detail 0-6 (blur; 0 keeps fine detail and noise, 3+ smooths; default 2), min_len 0-20 mm (drop strokes shorter
  than this; default 2).
- hatch: tone as parallel/cross hatching. Best for photos and portraits with smooth shading. spacing 0.5-5 mm
  (default 1.2; smaller = darker and slower), angle 0-180 (default 45), layers 1-4 (cross-hatch layers, default 3),
  contrast 0.5-3 (default 1.2).
- tsp: the whole picture as one continuous line (TSP art). Best for portraits and bold subjects with clear dark areas;
  looks like scribbled stippling. points 500-15000 (default 4000; more = more detail and longer), contrast 0.5-3
  (default 1.4).
- spiral: one spiral that wiggles more where it is darker. Striking for faces and centred subjects. spacing 0.6-6 mm
  (default 1.5), amplitude 0-1.5 (default 0.9), wavelength 0.4-4 mm (default 1.0), contrast 0.5-3 (default 1.2).
Defaults when not used: lineart_mode lines, threshold 128, detail 2, min_len 2, spacing 1.2, angle 45, layers 3,
contrast 1.2, amplitude 0.9, wavelength 1.0, points 4000.
Keep drawing time sensible (under about 90 minutes on A3). In "reason", one or two plain sentences for the person
at the plotter: what you chose and why."""


def pick_style(image_path, note=""):
    client = _client()
    msg = [_image_block(image_path),
           {"type": "text", "text": "Request from the person: " + (note.strip() or "(none, choose what suits the picture)")}]
    resp = _create(client, model=MODEL, max_tokens=8000, system=STYLE_SYSTEM,
                   output_config={"effort": "medium", "format": {"type": "json_schema", "schema": STYLE_SCHEMA}},
                   messages=[{"role": "user", "content": msg}])
    try:
        data = json.loads(_text(resp))
    except json.JSONDecodeError as e:
        raise AIError("Claude's answer wasn't readable; try again.") from e
    return data


DRAW_SYSTEM = """You are an illustrator who draws for a pen plotter: one pen, single strokes, no fills, no shading by
filled areas. Make a line drawing inspired by the picture and the person's request.

Reply with ONE complete SVG document and nothing else.
Rules:
- <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 W H"> with W and H matching the picture's proportions,
  the longer side 1000.
- Only <path>, <line>, <polyline>, <polygon>, <circle>, <ellipse>, <rect> elements, all with fill="none"
  stroke="black" stroke-width="2". No <text>, no images, no gradients, no filters, no clip paths, no CSS.
- Every stroke is drawn as a single line once; never draw a thick line as two parallel outlines.
- Any lettering is drawn as single-stroke paths.
- Clear, confident contours and a few well-chosen interior lines; for tone use sparse hatching strokes, not fills.
- Keep it plottable: at most about 1500 path segments in total."""


def draw_svg(image_path, note=""):
    client = _client()
    img = cv2.imread(str(image_path))
    h, w = img.shape[:2] if img is not None else (1000, 1000)
    msg = [_image_block(image_path),
           {"type": "text", "text": f"The picture is {w} x {h} pixels. Request from the person: "
                                    + (note.strip() or "a clean line drawing of the main subject")}]
    resp = _create(client, stream=True, model=MODEL, max_tokens=64000, system=DRAW_SYSTEM,
                   output_config={"effort": "high"}, messages=[{"role": "user", "content": msg}])
    txt = _text(resp)
    m = re.search(r"<svg\b.*?</svg>", txt, re.S | re.I)
    if not m:
        raise AIError("Claude didn't return a drawing; try again or reword the request.")
    svg = m.group(0)
    svg = re.sub(r"<(script|foreignObject|image)\b.*?(</\1>|/>)", "", svg, flags=re.S | re.I)
    return svg
