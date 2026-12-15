#!/usr/bin/env python3
"""
Build the online version into docs/ (served by GitHub Pages from main /docs).

  ~/.venvs/certplot/bin/python build_web.py

docs/index.html   the same page as the local dashboard, in "web" mode (Python runs in the browser via Pyodide)
docs/py/          the Python modules + Hershey font + sources.json
docs/design/      pattern thumbnails      docs/lib/<id>/  published library drawings (meta, lines, thumbnail)

Only collections listed in PUBLISH go online. Converted third-party pictures and imports stay local.
"""
import json
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "docs"
PYODIDE = "https://cdn.jsdelivr.net/pyodide/v0.27.7/full/pyodide.js"
PUBLISH = {"patterns"}                     # library collections that are ours to publish
FILES = ["draw_dashboard.py", "plotlib.py", "generators.py", "library.py", "ai.py", "web_backend.py", "sources.json"]
DROP_META = {"source_path", "prints", "est_settings", "import_stats"}


def main():
    if OUT.exists():
        shutil.rmtree(OUT)
    (OUT / "py" / "fonts").mkdir(parents=True)
    html = (HERE / "draw_dashboard.html").read_text()
    html = html.replace("<head>", f'<head>\n<script>window.DRAWPLOT_WEB = true;</script>\n<script src="{PYODIDE}"></script>', 1)
    (OUT / "index.html").write_text(html)
    for f in FILES:
        shutil.copy2(HERE / f, OUT / "py" / f)
    shutil.copy2(HERE / "fonts" / "HersheySans1.svg", OUT / "py" / "fonts" / "HersheySans1.svg")
    shutil.copytree(HERE / "assets" / "designs", OUT / "design")
    shutil.copy2(HERE / "assets" / "icon.png", OUT / "icon.png")
    if (HERE / "guide").is_dir():                       # screenshots used by the user guide
        shutil.copytree(HERE / "guide", OUT / "guide")
    ids = []
    for meta in sorted((HERE / "library").glob("*/meta.json")):
        m = json.loads(meta.read_text())
        if m.get("collection") not in PUBLISH or m.get("status") != "approved":
            continue
        d = OUT / "lib" / m["id"]
        d.mkdir(parents=True)
        for f in ("lines.npz", "thumb.png"):
            shutil.copy2(meta.parent / f, d / f)
        (d / "meta.json").write_text(json.dumps({k: v for k, v in m.items() if k not in DROP_META}, indent=1))
        ids.append(m["id"])
    (OUT / "lib" / "index.json").write_text(json.dumps(ids))
    (OUT / ".nojekyll").write_text("")
    size = sum(f.stat().st_size for f in OUT.rglob("*") if f.is_file())
    print(f"docs/ built: {len(ids)} library drawings, {size / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
