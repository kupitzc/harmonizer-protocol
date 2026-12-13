"""Rebuild the self contained demonstration from checked in assets."""
from base64 import b64encode
from pathlib import Path
import argparse
from html import escape

root = Path(__file__).resolve().parent
page = (root / "index.html").read_text(encoding="utf-8")
css = (root / "page.css").read_text(encoding="utf-8")
for font in sorted((root / "type").glob("*.woff2")):
    css = css.replace("type/" + font.name, "data:font/woff2;base64," + b64encode(font.read_bytes()).decode())
page = page.replace('<link rel="stylesheet" href="page.css">', "<style>" + css + "</style>")
page = page.replace('src="mark.svg"', 'src="data:image/svg+xml;base64,' + b64encode((root / "mark.svg").read_bytes()).decode() + '"')
licenses = "\n\n".join(p.read_text(encoding="utf-8") for p in sorted((root / "type").glob("*-OFL.txt")))
page = page.replace("</body>", "<details><summary>Font licenses</summary><pre>" + escape(licenses) + "</pre></details></body>")
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("output", type=Path, help="Destination for the self-contained HTML")
args = parser.parse_args()
args.output.write_bytes(page.encode("utf-8"))
