#!/usr/bin/env python3
"""
One-time classification of all WCS field note PDFs into canonical form types.

Strategy:
  1. Extract form type strings already captured in gpt-5 JSON results.
  2. Normalize those strings to canonical categories via keyword rules.
  3. For any record still entirely unclassified, send its PDF pages to
     gpt-4o-mini with a targeted classification prompt.
  4. Write form_classifications.json.

Canonical categories
--------------------
  ncsm_sheet        North Carolina State Museum Aquatic/Marine Field Data Sheet
  starnes_card      W.C. Starnes Collections card
  si_806a           Smithsonian SI-806a Field Data Record
  collection_card   Generic collection data card (non-Starnes)
  species_list      Species list card (typed or handwritten)
  freeform          Free-form notes, sketch maps, back-of-card text, etc.
  unknown           Could not determine

Output
------
  form_classifications.json  — { "WCS-NNNN": { "page_1": "ncsm_sheet", ... }, ... }
"""

import argparse
import asyncio
import base64
import io
import json
import os
import re
import sys
import glob

from openai import AsyncOpenAI
from pdf2image import convert_from_path


RESULTS_DIR = os.path.join(os.path.dirname(__file__), "results")
NOTES_DIR = "/shared/users/FishNotes_Data/WCS field notes"
OUTPUT_FILE = os.path.join(os.path.dirname(__file__), "form_classifications.json")

CANONICAL = [
    "ncsm_sheet",
    "starnes_card",
    "si_806a",
    "collection_card",
    "species_list",
    "freeform",
    "unknown",
]

CLASSIFICATION_PROMPT = """\
Look at this scanned field note page and classify it as exactly one of:

  ncsm_sheet      - North Carolina State Museum of Natural Sciences Aquatic/Marine Field Data Sheet
  starnes_card    - W.C. Starnes Collections card (has fields: ST, Co, Locality, Coll'rs, etc.)
  si_806a         - Smithsonian Oceanographic Sorting Center Field Data Record (form SI-806a)
  collection_card - Any other structured collection data card
  species_list    - A species list card (mainly a table of species names and counts)
  freeform        - Free-form handwritten notes, sketch maps, or back-of-card text
  unknown         - Cannot determine

Reply with ONLY the category name, nothing else.
"""


def normalize(form_type_str: str) -> str:
    """Map a raw form type string to a canonical category."""
    s = form_type_str.lower()

    if not s:
        return "unknown"

    # Free-form / notes first (before species_list, since some labels include "notes")
    if re.search(r"free.?form|sketch|back of|back -|handwritten notes", s):
        return "freeform"

    # NCSM sheet
    if re.search(r"ncsm|north carolina state museum", s) and re.search(r"field data|aquatic|marine", s):
        return "ncsm_sheet"

    # Starnes card
    if re.search(r"starnes", s):
        return "starnes_card"

    # SI-806a
    if re.search(r"si.?806|smithsonian", s):
        return "si_806a"

    # Species list (including "typed summary card" which is a species list with header)
    if re.search(r"species list|typed summary card", s):
        return "species_list"

    # Survey field card (structured collection form, different institution)
    if re.search(r"survey field card", s):
        return "collection_card"

    # Generic collection card
    if re.search(r"collection data|collection card", s):
        return "collection_card"

    # Catch-all for anything that looks like just notes on the back
    if re.search(r"\bnotes?\b", s):
        return "freeform"

    return "unknown"


_STARNES_STRUCTURAL_KEYS = {"Locality", "Method", "Coll'rs", "H2O Temp", "Substrate", "Current"}


def extract_form_type_str(page: dict) -> str:
    """Pull the form type string from a page dict, trying all known key variants."""
    for key in ("Form Type", "form_type", "FORM TYPE", "Form type",
                "type", "card_type", "form", "form_title", "card_title"):
        v = page.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()

    # Handle pages where the form name IS a top-level key (value is the nested card data)
    for key in page.keys():
        if re.search(r"starnes", key, re.IGNORECASE):
            return key
        if re.search(r"aquatic.*field data|marine.*field data", key, re.IGNORECASE):
            return "NCSM Aquatic/Marine Field Data Sheet"

    # species_list_card or species_list_card_header as a key → species list card
    if "species_list_card" in page or "species_list_card_header" in page:
        return "species list"

    # form_fields dict that itself contains a Starnes indicator
    ff = page.get("form_fields", {})
    if isinstance(ff, dict) and any(re.search(r"starnes", k, re.IGNORECASE) for k in ff):
        return "W.C. Starnes Collections"
    for hkey in ("Header", "header"):
        h = page.get(hkey, {})
        if isinstance(h, dict):
            for key in ("FormType", "Form Type", "form_type", "Institution"):
                v = h.get(key)
                if isinstance(v, str) and v.strip():
                    return v.strip()
        # header as a plain string that names the form
        if isinstance(h, str) and re.search(r"starnes", h, re.IGNORECASE):
            return "W.C. Starnes Collections"

    # If the only key is 'text', it's free-form prose
    if set(page.keys()) <= {"text"}:
        return "freeform notes"

    # Pages whose primary content is a species list with no other structure
    _SPECIES_LIST_NOISE = {"header", "footer", "trailer", "notes", "Herp",
                           "Determination", "determination", "Det", "Additional notes",
                           "species_list", "species_list_id", "Coll#",
                           "locality_line", "locality_and_date", "locality/date/collectors",
                           "site_info", "other_notes", "other_text", "text",
                           "Date", "Locality", "location",
                           "Collectors", "collectors", "date", "locality",
                           "Determiner", "Header", "Coll'rs"}
    keys = set(page.keys()) - _SPECIES_LIST_NOISE
    if not keys and page.get("species_list"):
        return "species list"

    # Starnes card inferred from structural field names at top level
    if len(_STARNES_STRUCTURAL_KEYS & set(page.keys())) >= 3:
        return "W.C. Starnes Collections"

    # Starnes card data nested under a generic 'form' key
    form_val = page.get("form", {})
    if isinstance(form_val, dict) and len(_STARNES_STRUCTURAL_KEYS & set(form_val.keys())) >= 2:
        return "W.C. Starnes Collections"
    if isinstance(form_val, dict) and {"Co", "St", "System"}.issubset(form_val.keys()):
        return "W.C. Starnes Collections"

    # NCSM sheet inferred from its distinctive top-level section keys
    if {"REGIONAL DATA", "LOCALE DATA/COLLECTING INFORMATION"}.issubset(page.keys()):
        return "NCSM Aquatic/Marine Field Data Sheet"

    return ""


def extract_from_gpt5(wcs: str) -> dict[str, str]:
    """Return {page_key: canonical} from existing gpt-5 JSON, or {} if missing."""
    path = os.path.join(RESULTS_DIR, wcs, "gpt-5.json")
    if not os.path.exists(path):
        return {}
    try:
        d = json.load(open(path))
    except Exception:
        return {}

    result = {}
    for k, v in d.items():
        if not k.startswith("page") or not isinstance(v, dict):
            continue
        result[k] = normalize(extract_form_type_str(v))

    # Safe inference: page_2=unknown when page_1=ncsm_sheet → almost always starnes_card
    if result.get("page_1") == "ncsm_sheet" and result.get("page_2") == "unknown":
        result["page_2"] = "starnes_card"

    return result


def pdf_pages_as_base64(pdf_path: str, dpi: int = 150) -> list[str]:
    pages = convert_from_path(pdf_path, dpi=dpi, fmt="jpeg")
    result = []
    for page in pages:
        buf = io.BytesIO()
        page.save(buf, format="JPEG")
        result.append(base64.b64encode(buf.getvalue()).decode("utf-8"))
    return result


async def classify_pdf(client: AsyncOpenAI, wcs: str) -> dict[str, str]:
    """Send each page of the PDF to gpt-4o-mini and return {page_N: canonical}."""
    pdf_path = os.path.join(NOTES_DIR, f"{wcs}.pdf")
    if not os.path.exists(pdf_path):
        print(f"  [{wcs}] PDF not found: {pdf_path}", file=sys.stderr)
        return {}

    print(f"  [{wcs}] classifying via API...", file=sys.stderr)
    try:
        pages_b64 = pdf_pages_as_base64(pdf_path)
    except Exception as e:
        print(f"  [{wcs}] PDF convert error: {e}", file=sys.stderr)
        return {}

    result = {}
    tasks = []

    async def classify_page(idx: int, b64: str):
        try:
            resp = await client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": f"data:image/jpeg;base64,{b64}",
                                    "detail": "low",
                                },
                            },
                            {"type": "text", "text": CLASSIFICATION_PROMPT},
                        ],
                    }
                ],
                max_tokens=20,
            )
            raw = resp.choices[0].message.content.strip().lower()
            canonical = raw if raw in CANONICAL else "unknown"
            result[f"page_{idx + 1}"] = canonical
        except Exception as e:
            print(f"  [{wcs}] page {idx+1} error: {e}", file=sys.stderr)
            result[f"page_{idx + 1}"] = "unknown"

    await asyncio.gather(*[classify_page(i, b) for i, b in enumerate(pages_b64)])
    return result


async def run(force_api: bool):
    all_wcs = sorted(
        os.path.basename(p) for p in glob.glob(os.path.join(RESULTS_DIR, "WCS-*"))
    )
    print(f"Found {len(all_wcs)} records", file=sys.stderr)

    classifications = {}
    needs_api = []

    for wcs in all_wcs:
        pages = extract_from_gpt5(wcs)
        if force_api or not pages or all(v == "unknown" for v in pages.values()):
            needs_api.append(wcs)
        else:
            classifications[wcs] = pages

    print(
        f"From gpt-5 JSON: {len(classifications)} records classified, "
        f"{len(needs_api)} need API call",
        file=sys.stderr,
    )

    if needs_api:
        client = AsyncOpenAI()
        # Process in batches to avoid hammering the API
        batch_size = 10
        for i in range(0, len(needs_api), batch_size):
            batch = needs_api[i : i + batch_size]
            results = await asyncio.gather(
                *[classify_pdf(client, wcs) for wcs in batch]
            )
            for wcs, pages in zip(batch, results):
                classifications[wcs] = pages

    # Sort by WCS number for a stable output
    ordered = dict(sorted(classifications.items()))
    with open(OUTPUT_FILE, "w") as f:
        json.dump(ordered, f, indent=2)
    print(f"Written: {OUTPUT_FILE}", file=sys.stderr)

    # Summary
    from collections import Counter
    counts = Counter(
        cat
        for pages in ordered.values()
        for cat in pages.values()
    )
    print("\nCategory counts:", file=sys.stderr)
    for cat, n in sorted(counts.items(), key=lambda x: -x[1]):
        print(f"  {cat:20s} {n}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description="Classify WCS field note form types")
    parser.add_argument(
        "--force-api",
        action="store_true",
        help="Skip gpt-5 JSON extraction and classify everything via API",
    )
    args = parser.parse_args()
    asyncio.run(run(args.force_api))


if __name__ == "__main__":
    main()
