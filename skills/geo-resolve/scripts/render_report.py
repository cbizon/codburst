#!/usr/bin/env python3
"""
render_report.py — Render a self-contained HTML report for a geo-resolved WCS record.

Combines:
  - Cropped excerpts of the original PDF showing the relevant sections
  - The interactive folium map (inlined directly — no iframe)
  - The text report

Usage:
    python render_report.py <WCS-ID> [--results-dir DIR] [--outdir DIR] [--dpi N]

Writes:
    <outdir>/report.html   (self-contained, no external file references)
"""

import argparse
import base64
import io
import json
import os
import re
import sys

FOUNDRY_DIR = "/shared/users/bizon/foundry"
DATA_DIR = "/shared/users/FishNotes_Data/WCS field notes"
sys.path.insert(0, FOUNDRY_DIR)

from openai import OpenAI
from pdf2image import convert_from_path
from PIL import Image


def pdf_page_to_image(pdf_path: str, page: int = 1, dpi: int = 150) -> Image.Image:
    pages = convert_from_path(pdf_path, dpi=dpi, first_page=page, last_page=page)
    return pages[0]


def find_relevant_regions(image: Image.Image, client: OpenAI) -> list[dict]:
    """
    Ask a vision model to return bounding boxes for the relevant sections of the field note.
    Returns a list of {"label": str, "left": int, "top": int, "right": int, "bottom": int}.
    May return multiple regions (e.g. header + locale data separately).
    """
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=85)
    b64 = base64.b64encode(buf.getvalue()).decode()
    w, h = image.size

    prompt = (
        f"This is a scanned biological field data sheet ({w}x{h} pixels). "
        "Find these labeled sections on the form and return a bounding box for each: "
        "(1) LOCALE DATA — the section containing county, locality description, "
        "latitude, longitude. Extend the bounding box all the way to the LAST row "
        "of the section, including the lat/lon line at the bottom. "
        "(2) REGIONAL DATA — the section containing drainage basin and river subbasins. "
        "Include every row from the section header down to the last filled line. "
        "For each region, the bounding box must cover the section header label AND all "
        "the content rows beneath it, not just the first line. "
        "Return a JSON object with key 'regions', an array of objects each having: "
        "label (short string), left, top, right, bottom (pixel integers). "
        "Make the bounding boxes generous — it is better to include too much than to "
        "cut off a row at the bottom."
    )
    try:
        resp = client.chat.completions.create(
            model="gpt-4.1",
            messages=[{
                "role": "user",
                "content": [
                    {"type": "image_url",
                     "image_url": {"url": f"data:image/jpeg;base64,{b64}", "detail": "high"}},
                    {"type": "text", "text": prompt},
                ],
            }],
            response_format={"type": "json_object"},
            max_tokens=400,
        )
        result = json.loads(resp.choices[0].message.content)
        regions = result.get("regions", [])
        # Clamp to image bounds
        clamped = []
        for r in regions:
            clamped.append({
                "label": r.get("label", ""),
                "left":   max(0, int(r.get("left", 0))),
                "top":    max(0, int(r.get("top", 0))),
                "right":  min(w, int(r.get("right", w))),
                "bottom": min(h, int(r.get("bottom", h))),
            })
        for r in clamped:
            print(f"    {r['label']}: ({r['left']},{r['top']}) → ({r['right']},{r['bottom']})", file=sys.stderr)
        return clamped
    except Exception as e:
        print(f"  [regions] failed: {e}", file=sys.stderr)
        return []


def crop_to_base64(image: Image.Image, region: dict, margin: int = 30) -> str:
    w, h = image.size
    left   = max(0, region["left"]   - margin)
    top    = max(0, region["top"]    - margin)
    right  = min(w, region["right"]  + margin)
    bottom = min(h, region["bottom"] + margin)
    crop = image.crop((left, top, right, bottom))
    buf = io.BytesIO()
    crop.save(buf, format="JPEG", quality=88)
    return base64.b64encode(buf.getvalue()).decode()


def inline_folium_map(map_html_path: str) -> tuple[str, str]:
    """
    Extract the map div and all scripts/styles from a folium HTML file
    and return (head_content, body_content) suitable for injecting into a report page.

    Strips folium's page-level CSS (html/body height:100%, #map position:absolute)
    which would break the report layout, and replaces them with a targeted rule
    that sizes the map div to fill its container div.
    """
    with open(map_html_path, encoding="utf-8") as f:
        content = f.read()

    # Extract <head> contents (scripts + styles)
    head_match = re.search(r"<head>(.*?)</head>", content, re.DOTALL | re.IGNORECASE)
    head_content = head_match.group(1) if head_match else ""

    # Extract everything from <body> to </html> — folium places its init <script>
    # block AFTER </body>, so a simple <body>...</body> match misses it entirely.
    body_match = re.search(r"<body>(.*)</html>", content, re.DOTALL | re.IGNORECASE)
    body_content = body_match.group(1) if body_match else content
    # Strip the folium </body> tag — when injected into the report it would close
    # the report's own <body> early, putting the init script outside the document.
    body_content = re.sub(r'</body\s*>', '', body_content, flags=re.IGNORECASE)

    # Strip CSS blocks that set page-level layout (html/body height, #map position:absolute).
    # These conflict with the report page layout when inlined.
    head_content = re.sub(
        r'<style>\s*html\s*,\s*body\s*\{[^}]*\}\s*</style>',
        '', head_content, flags=re.DOTALL | re.IGNORECASE)
    head_content = re.sub(
        r'<style>\s*#map\s*\{[^}]*\}\s*</style>',
        '', head_content, flags=re.DOTALL | re.IGNORECASE)

    # Find the map div id (usually "map_XXXXXXX") and inject a sizing rule so it
    # fills the .map-container div in the report (which has an explicit height).
    map_div_match = re.search(r'id="(map_[a-f0-9]+)"', body_content)
    if map_div_match:
        map_div_id = map_div_match.group(1)
        # Replace the CSS rule that sets height:100% (relative to body) with one
        # that fills the container; also strip any inline style on the div itself.
        head_content = re.sub(
            rf'(#{re.escape(map_div_id)}\s*\{{)[^}}]*(\}})',
            rf'\1 position: relative; width: 100%; height: 460px; \2',
            head_content,
        )
        body_content = re.sub(
            rf'(id="{re.escape(map_div_id)}"[^>]*?)(\s+style="[^"]*")',
            rf'\1',
            body_content,
        )

    return head_content, body_content


def report_txt_to_html(text: str) -> str:
    lines = text.split("\n")
    html_lines = []
    for line in lines:
        stripped = line.rstrip()
        if stripped and stripped == stripped.upper() and not stripped.startswith(" "):
            html_lines.append(f'<h3 class="section-head">{stripped}</h3>')
        elif stripped:
            # Escape HTML special chars
            safe = stripped.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            html_lines.append(f'<p>{safe}</p>')
        else:
            html_lines.append('<br>')
    return "\n".join(html_lines)


# Form types in priority order for geo rendering (most to least relevant)
GEO_FORM_PRIORITY = ["ncsm_sheet", "si_806a", "collection_card", "starnes_card",
                     "species_list", "freeform", "unknown"]

CLASSIFICATIONS_PATH = os.path.join(FOUNDRY_DIR, "form_classifications.json")


def pick_geo_page(wcs_id: str) -> int:
    """Return the 1-indexed PDF page number for the most geo-relevant form type."""
    try:
        with open(CLASSIFICATIONS_PATH) as f:
            classifications = json.load(f)
        pages = classifications.get(wcs_id, {})
        best_page, best_priority = 1, len(GEO_FORM_PRIORITY)
        for page_key, form_type in pages.items():
            if not page_key.startswith("page_"):
                continue
            page_num = int(page_key.split("_")[1])
            priority = GEO_FORM_PRIORITY.index(form_type) if form_type in GEO_FORM_PRIORITY else best_priority
            if priority < best_priority:
                best_priority = priority
                best_page = page_num
        return best_page
    except Exception as e:
        print(f"  [pick_geo_page] {e} — defaulting to page 1", file=sys.stderr)
        return 1


def render(wcs_id: str, results_dir: str, dpi: int) -> str:
    geo_dir = os.path.join(results_dir, wcs_id, "geo_resolve")
    pdf_path = os.path.join(DATA_DIR, f"{wcs_id}.pdf")

    with open(os.path.join(geo_dir, "location.json")) as f:
        location = json.load(f)
    with open(os.path.join(geo_dir, "report.txt")) as f:
        report_text = f.read()

    client = OpenAI()

    # --- PDF crops: pick the most geo-relevant page ---
    page_num = pick_geo_page(wcs_id)
    print(f"Converting PDF page {page_num} at {dpi} DPI...", file=sys.stderr)
    page_img = pdf_page_to_image(pdf_path, page=page_num, dpi=dpi)

    print("Locating relevant sections...", file=sys.stderr)
    regions = find_relevant_regions(page_img, client)
    print(f"  Found {len(regions)} region(s): {[r['label'] for r in regions]}", file=sys.stderr)

    if not regions:
        # Fallback: two fixed crops — top third (header) and middle third (locale)
        w, h = page_img.size
        regions = [
            {"label": "Header", "left": 0, "top": 0, "right": w, "bottom": h // 3},
            {"label": "Locale Data", "left": 0, "top": h // 3, "right": w, "bottom": h * 2 // 3},
        ]

    crop_blocks = ""
    for region in regions:
        b64 = crop_to_base64(page_img, region)
        label = region["label"]
        crop_blocks += f"""
        <div class="crop-block">
          <div class="crop-label">{label}</div>
          <img class="pdf-crop" src="data:image/jpeg;base64,{b64}" alt="{label}">
        </div>"""

    # --- Inline the folium map (may not exist for no-coordinates records) ---
    map_path = os.path.join(geo_dir, "map.html")
    if os.path.exists(map_path):
        print("Inlining folium map...", file=sys.stderr)
        map_head, map_body = inline_folium_map(map_path)
    else:
        print("No map.html found — skipping map panel", file=sys.stderr)
        map_head = ""
        map_body = "<p style='color:#999;padding:20px'>No evidence map available for this record.</p>"

    # --- Report HTML ---
    report_html_body = report_txt_to_html(report_text)

    conf = location.get("confidence", "")
    conf_color = {"high": "#2ecc71", "medium": "#f39c12", "low": "#e74c3c"}.get(conf, "#888")
    lat = location.get("lat", "")
    lon = location.get("lon", "")

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>{wcs_id} — Geo-Resolve Report</title>
{map_head}
<style>
  body {{ font-family: Georgia, serif; margin: 0; padding: 0; background: #f5f5f0; color: #222; }}
  header {{ background: #2c3e50; color: white; padding: 16px 24px; }}
  header h1 {{ margin: 0; font-size: 1.4em; }}
  header .sub {{ font-size: 0.88em; color: #bdc3c7; margin-top: 4px; }}
  .badges {{ display: flex; gap: 10px; margin-top: 10px; flex-wrap: wrap; }}
  .badge {{ background: rgba(255,255,255,0.12); border-radius: 5px; padding: 4px 10px; font-size: 0.8em; }}
  .badge strong {{ display: block; font-size: 0.75em; text-transform: uppercase; color: #95a5a6; margin-bottom: 1px; }}
  .conf-badge {{ background: {conf_color}33; border: 1px solid {conf_color}; border-radius: 5px;
                  padding: 4px 10px; font-size: 0.8em; color: {conf_color}; font-weight: bold; }}
  .top-grid {{ display: grid; grid-template-columns: 1fr 1fr; min-height: 480px; }}
  .panel {{ padding: 16px 20px; overflow-y: auto; }}
  .panel h2 {{ font-size: 0.85em; text-transform: uppercase; letter-spacing: 0.08em;
               color: #7f8c8d; margin: 0 0 10px 0; border-bottom: 1px solid #ddd; padding-bottom: 5px; }}
  .crop-block {{ margin-bottom: 14px; }}
  .crop-label {{ font-size: 0.75em; color: #999; text-transform: uppercase; margin-bottom: 4px; }}
  .pdf-crop {{ width: 100%; border: 1px solid #ccc; border-radius: 3px; display: block; }}
  .map-container {{ width: 100%; height: 460px; position: relative; border: 1px solid #ccc; border-radius: 3px; }}
  .report-section {{ border-top: 2px solid #ddd; background: #fff; padding: 16px 24px; }}
  .report-section h2 {{ font-size: 0.85em; text-transform: uppercase; letter-spacing: 0.08em;
                        color: #7f8c8d; margin: 0 0 10px 0; border-bottom: 1px solid #eee; padding-bottom: 5px; }}
  h3.section-head {{ font-size: 0.78em; text-transform: uppercase; letter-spacing: 0.1em;
    color: #7f8c8d; margin: 18px 0 3px 0; border-bottom: 1px solid #eee; padding-bottom: 3px; }}
  p {{ margin: 2px 0 2px 10px; font-size: 0.86em; line-height: 1.55; }}
  @media (max-width: 800px) {{ .top-grid {{ grid-template-columns: 1fr; }} }}
</style>
</head>
<body>
<header>
  <h1>{wcs_id} — Geographic Location Report</h1>
  <div class="sub">{location.get('locality', '')}</div>
  <div class="badges">
    <div class="conf-badge">Confidence: {conf.upper()}</div>
    <div class="badge"><strong>Best-Guess Coords</strong>{lat}&nbsp;N,&nbsp;{lon}&nbsp;W</div>
    <div class="badge"><strong>State / County</strong>{location.get('state','')} / {location.get('county','')}</div>
    <div class="badge"><strong>River Basin</strong>{location.get('river_basin','')}</div>
    <div class="badge"><strong>Nearest Waterway</strong>{location.get('nearest_waterway','')} ({location.get('waterway_distance_m','')}m)</div>
  </div>
</header>

<div class="top-grid">
  <div class="panel">
    <h2>Original Field Note</h2>
    {crop_blocks}
  </div>
  <div class="panel">
    <h2>Evidence Map</h2>
    <div class="map-container">
      {map_body}
    </div>
  </div>
</div>

<div class="report-section">
  <h2>Analysis Report</h2>
  {report_html_body}
</div>

</body>
</html>"""

    return html


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("wcs_id")
    parser.add_argument("--results-dir", default=f"{FOUNDRY_DIR}/results_v2")
    parser.add_argument("--dpi", type=int, default=150)
    parser.add_argument("--outdir", default=None)
    args = parser.parse_args()

    html = render(args.wcs_id, args.results_dir, args.dpi)

    geo_dir = os.path.join(args.results_dir, args.wcs_id, "geo_resolve")
    out_dir = args.outdir or geo_dir
    out_path = os.path.join(out_dir, "report.html")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"Wrote: {out_path}", file=sys.stderr)
    print(out_path)


if __name__ == "__main__":
    main()
