# Drawing Plotter

A dashboard for plotting any drawing on the Maker's Asylum Giant Pen Plotter, on A4 or A3: a library of plottable drawings, generative patterns, photo-to-line conversion and SVG/G-code import, with paper layout, border, title block and drawing-time estimates.

**Use it online:** https://makersasylumindia.github.io/drawing-plotter/

The online version runs the same Python drawing code in your browser (Pyodide), so you can browse, generate, convert, lay out and **download G-code or SVG**. Plotting itself (UGS, jog, ZERO, PRINT), Claude, the review tab and the full library run on the plotter PC with the local dashboard below.

**User guide:** [Drawing Plotter Guide](https://docs.google.com/document/d/1GtT2JE0wh5f26r5Gfys4iSsE619jkBRUgNOgknWhJxg/edit) (Google Doc, also behind the 📖 HELP button).

A local dashboard for plotting any drawing on the Giant Pen Plotter, on A4 or A3. It is the general-purpose sibling of the Certificate Plotter (`../IS_residency_certificates/cert_plotter`).

**Start:** double-click **Drawing Plotter** on the desktop, or run:

```bash
~/.venvs/certplot/bin/python draw_dashboard.py
```

It opens http://127.0.0.1:8766. Phones use the QR code or PIN shown on the PC's screen. The PIN is in `dashboard_pin.txt` and is separate from the certificate PIN.

## What it does

1. **Choose a drawing**
   - **Library:** every saved drawing with a thumbnail, its estimated time on A4 and A3, and how often it was printed. You can search and sort it.
   - **Generate a pattern:** seven generative designs in the style of the plotter references in `RASTERS/drawscape_plots`:
     - circuit board, twisting ribbons, truchet strands, spring maze, wireframe terrain (hidden lines removed), line field, contour lines
     - each has 3 sliders, and **New pattern** rolls another random version; they fill the paper you choose (`generators.py`)
   - **🌐 External sources** (`sources.json`, easy to edit): PlotterFiles, Plotter SVGs, Turtletoy, Plotterfun, SquiggleCam, Doodle Mosaic, DrawingBotV3, Serpentine Plotter, GenerativeArt studio, DrawingBots Flow Lines / Rad Lines / SVG Optimizer / Plotter Text, Hack Club Blot, Sandify, and the DrawingBots generator index. Each card says how to get an SVG out. On the PC, files saved to `~/Downloads` in the last 3 days are listed under **Just downloaded**, and **Load** puts one on the paper. On a phone, use Upload.
   - **📷 Take a photo** (Upload tab, and on the photo-tool cards) opens the phone's camera and converts the photo here.
   - **Upload your own:**
     - **SVG / G-code** is turned into single strokes. Stroked lines stay as they are. Filled shapes become one centre line when they are thin (letters, brush shapes) and keep their outline when they are wide. Outlined brush strokes (two parallel lines around a thin shape) are merged into one centre line.
     - **Pictures** (PNG, JPG, GIF, WEBP, BMP, TIFF) are converted with a live preview and sliders, in four styles:
       - *Line-art trace*: centre lines of the dark lines, or outlines of shapes.
       - *Hatching*: up to four cross layers.
       - *One continuous line*: TSP art.
       - *Spiral*: wiggles more where the picture is darker.
     - **A short video or photo** showing what you want: pick one of 8 frames, then convert it like a picture, or ask Claude.
   - **✨ Ask Claude:** *Pick the style for me* has Claude choose the style and slider settings for the picture. *Draw it as line art* has Claude draw its own single-stroke SVG, which then goes through the SVG path above. Both accept an optional note ("bold outline of the dog, no background").
   - **Review imports:** drawings imported from the old `GCODE/` and `SVG/` folders wait here until you click Keep, Use fixed or Drop. Where a drawing looked like outlined brush strokes, a "fixed" single-line version is shown next to it.
2. **Paper & layout:**
   - A4 or A3, portrait or landscape.
   - Optional outline border.
   - Optional title block in the bottom-right corner with the name, date, estimated drawing time, "by …", paper size and Maker's Asylum, written in the single-stroke Hershey Sans font.
   - Drawing size in %, and rotate 90°.
   - The preview is exactly what is plotted. Click it to enlarge.
3. **Plotter & ZERO:** the same controls as the certificate dashboard. ZERO is the **bottom-left corner of the paper**.
4. **PRINT:** the pen lifts and returns to zero afterwards. A printed upload is saved to the library. Each print's real duration is logged and used to correct later estimates (`drawing_settings.json`).

Pen angles, pen move time and drawing speed are shared with the certificate dashboard (`plotter_settings.json` there). Only one dashboard can print at a time, because the plotter must be Idle to start.

## Claude API key

Paste a Claude API key (one line) into `anthropic_api_key.txt`. The file is readable only by your user and the key is never sent to the browser. The `ANTHROPIC_API_KEY` environment variable also works.

- Model: `claude-opus-5-5`, with the server-side refusal fallback.
- *Pick the style* costs a few cents per call.
- *Draw it* takes 1–3 minutes and costs more (long output).

## Files

| File | What |
|---|---|
| `draw_dashboard.py` / `.html` | server (stdlib HTTP) and page |
| `plotlib.py` | all geometry: G-code/SVG parsing, centre lines (skeleton tracing), the four picture styles, outline detection and repair, path ordering, sheet layout, time estimate, G-code and PNG output |
| `library.py` | library store; `python library.py import` adds new files from `../GCODE` and `../SVG` (it skips anything with "cert" or "template" in the name, and files already imported); `python library.py estimates` recomputes times |
| `ai.py` | Claude calls |
| `generators.py` | the generative pattern designs |
| `library/<id>/` | `meta.json`, `lines.npz` (polylines in mm), `fixed.npz`, thumbnails, a copy of the source |
| `uploads/` | uploads of the current session (safe to delete when the dashboard is closed) |
| `print_files/` | the last G-code sent for each drawing |
| `fonts/HersheySans1.svg` | single-stroke font for the title block (Hershey fonts; licence text inside the file) |

## G-code

`G21 G90`. Pen up is `G0 Z1` and pen down is `G0 Z-1`; the servo follows Z, at the speed set by `$112`/`$122`. Drawing moves use `G1 … F<drawing speed>`. Y is flipped so that zero is the paper's bottom-left corner. The file ends with `G0 Z1`, `G0 X0 Y0`.

## Time estimate

The estimate simulates GRBL's motion planner: acceleration 100 mm/s², junction deviation 0.01 mm, the drawing speed, rapids at 10000 mm/min, and two pen moves per lift. Once real prints are logged, it is multiplied by the median ratio of real to estimated time over the last 10 prints.

## Library collections (added 2026-12-15)

- **Patterns:** two versions of each generative design.
- **Great Wave:** from the Vecteezy files in `RASTERS/vecteezy_*`. The EPS files were converted with Ghostscript to PDF, then with pdftocairo to SVG:
  - Japanese wave: single line, and a round-seal crop
  - Great Wave: brush lines, outline, engraving (outline plus hatched ink), and spiral
  - These carry `credit: Vecteezy.com`, which is printed as "art: Vecteezy.com" in the title block, as the Vecteezy free licence asks. Keep the title block on when printing them, or credit Vecteezy some other way.
- **Pictures converted:** every picture and SVG in `RASTERS/`, as line-art trace; the camera sketch also hatched and the Tejas also as an outline. Blueprints with light lines on a dark background use the line-art **"Lines are: light on a dark background"** option. These wait in **Review** like the old imports.
- **Not converted:** the three `IMG_2026011…` photos in `Photos-1-001.zip` show earlier plots on the plotter, so they were left out. `Comet-II-Manual-Jan2019.pdf` is a manual.

## Plot optimisation (2026-12-15)

Every drawing goes through `plotlib.optimize` when it is converted, imported or saved. The steps were modelled on vpype and benchmarked against it on 9 drawings: total 33 h 52 → 33 h 05, against vpype's 33 h 10. Ink length is unchanged, so nothing is lost.

1. **Duplicate removal.** Line work drawn twice is removed when that's free: at line ends, or whole repeated lines. A repeat in the middle of a line is only cut out when it is longer than 240 mm, because a pen lift costs about as much time as drawing 240 mm. The optimizer orders the drawing both with and without this step and keeps whichever plots faster. That protects single-line drawings that deliberately retrace themselves, like Woolf.
2. **End merging.** Lines whose ends touch (within 0.15 mm) are joined in any direction, like vpype `linemerge`.
3. **Ordering.** Nearest next line, starting at the paper's bottom-left.
4. **2-opt.** Reverses runs of lines where that shortens the pen-up travel, like vpype `linesort --two-opt`. Live slider conversions get 0.8 s for this, imports and saves 1.5–4 s.

At print time, **Smooth G-code** (in Paper & layout, on by default) drops points that lie within 0.05 mm of the line. That is invisible next to the pen's ~0.4 mm line, and it cuts the number of G-code moves by 2–6× on dense drawings, so GRBL's planner stays fed and curves don't stutter. The stats under the preview show the move count before and after.

vpype itself isn't used: it doesn't install on this PC's Python 3.14, because it pins an older Shapely.

## Repository

- **Local only (not in git):** `library/` (the plotter PC's drawing library; it holds third-party artwork), `uploads/`, `print_files/`, the PIN and API key files.
- **`docs/`** is the GitHub Pages site. Rebuild it with `~/.venvs/certplot/bin/python build_web.py` after changing the page or the Python modules, then commit. Only the library collections in `PUBLISH` (generated patterns) are put online.
- **Dependency on the certificate plotter:** the local dashboard imports `../IS_residency_certificates/cert_plotter/dashboard.py` for the UGS pendant client and the shared pen/speed settings. That folder is on the plotter PC; it is not in this repo.
- **Licence:** GPL-3.0. Hershey Sans font: see the licence text inside `fonts/HersheySans1.svg`.
