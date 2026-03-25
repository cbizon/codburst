---
name: geo-resolve
description: Resolve and synthesize the geographic location for a WCS fish survey field note record. Use whenever the user mentions a WCS ID (like WCS-3015, WCS-0005, etc.) and wants to know where a collection was made, wants a best-guess lat/lon, wants to resolve conflicts between model transcriptions, wants a map of the location, or wants to assess coordinate accuracy. Also trigger when asked about geocoding validation, waterway proximity, or when the user wants a summary of what multiple models agree on for any WCS record's location. When in doubt, use this skill — it's the right tool for any geo question about WCS records.
---

# Geo-Resolve

Synthesize the best-guess location for a WCS field note record. Most records do NOT have
explicit lat/lon — the primary evidence is the written locality description. Your job is to
read that description carefully, cross-check it against the waterways Overpass found, and
produce the best defensible coordinates. When coordinates do exist, use them to corroborate
or challenge the text; don't treat them as ground truth.

## What this produces

Three outputs in `results_v2/<WCS-ID>/geo_resolve/`:

- **location.json** — your reasoned best-guess location + supporting evidence
- **map.html** — evidence map (candidate points + clusters + waterways, written by script)
- **report.txt** — prose narrative explaining reasoning

## Step 1: Gather evidence (run the script)

```bash
cd /shared/users/bizon/foundry
python <skill_dir>/scripts/geo_resolve.py <WCS-ID> 2>/tmp/geo_stderr.log
```

Capture stdout — it is a JSON object containing:
- `no_coordinates`: true if no model extracted any lat/lon from this record
- `map_center_source`: `"candidates"` | `"locality_geocode"` | `"none"`
- `clusters`: groups of nearby candidate points, labeled A/B/C by size, with geocoding status
- `model_details`: per-model coordinate extractions, their sources, and geocoding results
- `consensus_state`, `consensus_county`, `consensus_locality`, `consensus_river_basin`
- `nearby_waterways`: named waterways within 2km of the map center
- `pdf_path`: path to the original PDF
- `map_html`: path to the evidence map (already written)

When `map_center_source` is `"locality_geocode"`, the script used an LLM to parse the
locality description (e.g. "Emory R. at Nemo @ 4 air mi WSW Wartburg" → "Nemo, Morgan
County, Tennessee") before forward-geocoding. The nearby waterways reflect the correct area.

## Step 2: Read the PDF yourself

Use the Read tool on `pdf_path` to view the original field note. Look specifically at:
- The locality description — named waterbody, distance and direction to a named town,
  upstream/downstream notes, road crossings, habitat type
- The coordinate fields (lat/lon) — read each digit carefully if present
- Any map sheet reference, waypoint numbers, or sketch

## Step 3: Synthesize the location

**The locality description is the primary evidence.** Work through it systematically:

1. **Named place**: Is a specific community, crossing, or landmark named as the site?
   If so, that name (not the reference town) is the anchor. "Emory R. at Nemo @ 4 air mi
   WSW Wartburg" means the site is AT Nemo — Wartburg just tells you where Nemo is.

2. **Named waterbody**: Does the named stream or river appear in `nearby_waterways`?
   If the script's forward geocode was accurate, the target waterbody should show up
   within the search radius. A match is strong confirmation. Absence suggests the
   geocode landed slightly off — note this and adjust your chosen coordinates toward
   the named waterbody.

3. **Distance + bearing**: If only a distance and bearing from a town are given (no named
   site), apply the offset mentally: convert bearing to compass degrees, apply ~1.6 km
   per air mile, and reason about which waterway that reaches.

4. **Habitat description**: Depth, current, substrate, and vegetation constrain the site
   type (e.g. "zero current, silt, SAV" → backwater pool vs. main channel). Use this to
   choose between candidate locations on the same waterbody.

**When coordinates exist**, treat them as additional evidence, not ground truth:

- **Cluster analysis**: The script groups points within 500m. Larger clusters with more
  distinct models are stronger evidence — but three models making the same digit error
  form a convincing cluster that is still wrong.
- **Geocoding**: Points that pass state+county geocoding are in the right administrative
  area. Points failing state entirely are likely hallucinations.
- **Your own PDF read**: Add your coordinate reading as one more vote. Note any digit
  that could be misread, and flag if your reading disagrees with a cluster.
- **Cross-check against text**: Does the chosen cluster land on or near the named
  waterbody in the right direction from the reference town? A cluster that passes
  geocoding but lands on the wrong watershed is still wrong.

**Confidence**:
- **high**: coordinates from multiple models agree AND text description is consistent
  AND the named waterbody appears in nearby waterways
- **medium**: no coordinates but locality is specific (named site + distance/direction
  + county + drainage); OR coordinates exist but with some disagreement
- **low**: locality is vague (county and waterbody name only, no distance/landmark);
  OR significant coordinate conflict with no clear resolution

## Step 4: Write location.json

Write `results_v2/<WCS-ID>/geo_resolve/location.json`:

```json
{
  "wcs_id": "WCS-NNNN",
  "lat": <your chosen lat>,
  "lon": <your chosen lon>,
  "confidence": "high|medium|low",
  "chosen_basis": "brief description of what evidence drove the choice",
  "state": "...",
  "county": "...",
  "river_basin": "...",
  "locality": "...",
  "nearest_waterway": "...",
  "waterway_distance_m": <number or null>,
  "nearby_waterways": [...],
  "cluster_summary": [...],
  "model_votes": [...]
}
```

For text-derived locations, `lat`/`lon` should be your best estimate of the named site
coordinates (e.g. the geocoded position of the named community, or a point on the named
waterbody nearest the description). Do not leave them null — even an approximate point
on the right river segment is more useful than nothing.

## Step 5: Write report.txt

```
RECORD
  WCS ID, date, collectors, locality as recorded

LOCALITY ANALYSIS
  Parse the locality description: named site, reference town, distance, direction,
  waterbody. Explain what the script's forward geocode produced and whether the
  nearby waterways match. Describe how you derived the chosen coordinates from the text.
  (For records with coordinates, include model extractions and cluster analysis here.)

YOUR PDF READ
  Your own reading of the locality text and/or coordinates from the PDF.
  Note any ambiguities or legibility issues.

CHOSEN LOCATION
  The chosen lat/lon, confidence, and explicit reasoning.

GEOGRAPHIC CONTEXT
  State, county, river basin, nearest named waterways and distances.

CAVEATS
  What could make this wrong? What additional information would pin it down?
```

300–500 words. Scientific, factual, no padding.

## Step 6: Add chosen location to map, then render the HTML report

```bash
python <skill_dir>/scripts/add_marker.py <WCS-ID>
python <skill_dir>/scripts/render_report.py <WCS-ID>
```

This produces `results_v2/<WCS-ID>/geo_resolve/report.html` — a self-contained file
containing cropped PDF excerpts, the interactive evidence map, and the text report.

Tell the user the path to report.html.

## Step 7: Tell the user

Report:
- Chosen coordinates and confidence
- How the location was determined (coordinates vs. text-derived)
- Named waterbody confirmed or not by Overpass
- Path to report.html

## Consistent output fields

`location.json` always has: `wcs_id, lat, lon, confidence, chosen_basis, state, county,
river_basin, locality, nearest_waterway, waterway_distance_m, nearby_waterways, cluster_summary,
model_votes`

Map color scheme:
- gpt-4.1 → blue | gpt-4.1-mini → orange | gpt-4o-mini → green
- gpt-5 → purple | o1-mini → red | DeepSeek-V3.2 → dark red | unknown → gray

## Key principle

Most field notes were recorded before GPS was common. The written locality description —
named waterbody, distance and direction to a known landmark, habitat notes — is the primary
record of where a biologist stood. Coordinates, when present, are a useful check. When
absent, the text is not a fallback: it is the data.
