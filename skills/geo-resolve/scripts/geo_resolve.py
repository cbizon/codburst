#!/usr/bin/env python3
"""
geo_resolve.py — Gather and structure geographic evidence from all model outputs for a WCS record.

This script does the MECHANICAL work only:
  - Extract coordinates from all model JSON outputs
  - Geocode against consensus state/county
  - Cluster the candidates by proximity
  - Query Overpass for nearby waterways
  - Write map.html with all candidate points + waterways

It does NOT choose the best location — that is the agent's job.
The agent reads the stdout JSON, reads the PDF, and synthesizes the evidence.

Usage:
    python geo_resolve.py <WCS-ID> [--results-dir DIR] [--outdir DIR] [--radius N]

Writes:
    <outdir>/map.html    — candidate points + waterways (no best-guess marker yet)
    <outdir>/evidence.json — full structured evidence for agent inspection

Prints to stdout:
    JSON summary for the agent to reason about
"""

import argparse
import json
import os
import statistics
import sys

FOUNDRY_DIR = "/shared/users/bizon/foundry"
DATA_DIR = "/shared/users/FishNotes_Data/WCS field notes"
sys.path.insert(0, FOUNDRY_DIR)

import folium
from openai import OpenAI
from waterway_proximity import query_waterways_by_radius, haversine
from validate_geo import (
    reverse_geocode, forward_geocode, parse_latlon, load_api_key, STATE_ABBREV, normalize_county,
)

MODEL_COLORS = {
    "gpt-4.1": "blue",
    "gpt-4.1-mini": "orange",
    "gpt-4o-mini": "green",
    "gpt-5": "purple",
    "o1-mini": "red",
    "DeepSeek-V3.2": "darkred",
}
DEFAULT_COLOR = "gray"

WATERWAY_COLORS = {
    "river": "#1a6faf",
    "stream": "#4da6e8",
    "creek": "#7ec8f0",
    "canal": "#2ecc71",
    "drain": "#95a5a6",
    "ditch": "#bdc3c7",
}

# Greedy clustering threshold: points within this distance are grouped together
CLUSTER_THRESHOLD_M = 500


def _get(d, *keys, default=""):
    for k in keys:
        if not isinstance(d, dict):
            return default
        d = d.get(k, {})
    return (d or default) if isinstance(d, str) else default


BEARING_DEGREES = {
    "N": 0, "NNE": 22.5, "NE": 45, "ENE": 67.5,
    "E": 90, "ESE": 112.5, "SE": 135, "SSE": 157.5,
    "S": 180, "SSW": 202.5, "SW": 225, "WSW": 247.5,
    "W": 270, "WNW": 292.5, "NW": 315, "NNW": 337.5,
}


def parse_locality_for_map(locality: str, county: str, state: str, client: OpenAI) -> dict:
    """
    Use an LLM to extract structured map-annotation data from a field-note locality description.
    Returns a dict with geocode_query, waterbody, site_name, reference_town, distance_mi, bearing.
    """
    prompt = (
        "A biological field note has this locality description:\n"
        f"  Locality: {locality}\n"
        f"  County: {county}\n"
        f"  State: {state}\n\n"
        "Extract the following as a JSON object:\n"
        "- geocode_query: the best Google Maps query for the PRIMARY collection site "
        "(prefer a named community over a waterbody; include county and state; "
        "strip waterbody prefixes like 'Emory R. at')\n"
        "- waterbody: the named stream/river where the collection was made (canonical name, "
        "e.g. 'Emory River' not 'Emory R.'); empty string if none\n"
        "- site_name: the primary named place at the collection site (community, crossing, "
        "bridge, etc.); empty string if none\n"
        "- reference_town: the town used as a distance/direction reference; empty string if none\n"
        "- reference_town_geocode: Google Maps query for the reference town (include county+state)\n"
        "- distance_mi: distance in miles from the reference town (number or null)\n"
        "- bearing: compass bearing abbreviation, e.g. 'WSW' (string or null)\n"
        "Return only the JSON object."
    )
    fallback = {
        "geocode_query": ", ".join(filter(None, [locality, county, state])),
        "waterbody": "", "site_name": "", "reference_town": "",
        "reference_town_geocode": "", "distance_mi": None, "bearing": None,
    }
    try:
        resp = client.chat.completions.create(
            model="gpt-4.1-mini",
            messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_object"},
        )
        result = json.loads(resp.choices[0].message.content)
        for k, v in fallback.items():
            result.setdefault(k, v)
        print(f"  LLM locality parse: site={result['site_name']!r} "
              f"waterbody={result['waterbody']!r} "
              f"ref={result['reference_town']!r} "
              f"{result['distance_mi']}mi {result['bearing']}", file=sys.stderr)
        return result
    except Exception as e:
        print(f"  [locality parse] failed: {e}", file=sys.stderr)
        return fallback


def parse_other_coords(text: str, client: OpenAI) -> list[dict]:
    """Use LLM to extract a list of {lat, lon} pairs from free-form text."""
    if not text or not text.strip():
        return []
    prompt = (
        "Extract all GPS coordinates from the following text. "
        "Return a JSON object with a single key 'coordinates' containing an array of objects, "
        "each with 'lat' and 'lon' as decimal degrees (negative for S/W). "
        "Return only the JSON, no explanation.\n\n"
        f"Text: {text}"
    )
    try:
        resp = client.chat.completions.create(
            model="gpt-4.1-mini",
            messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_object"},
        )
        parsed = json.loads(resp.choices[0].message.content)
        coords = parsed.get("coordinates", [])
        return [c for c in coords if "lat" in c and "lon" in c]
    except Exception as e:
        print(f"  [coord parse] failed: {e}", file=sys.stderr)
        return []


def extract_coords_from_model_output(data: dict, client: OpenAI) -> list[dict]:
    """Extract all coordinate candidates from a model's JSON output."""
    results = []
    page_keys = sorted(k for k in data if k.startswith("page") and isinstance(data[k], dict))

    for page_key in page_keys:
        page = data[page_key]

        lat_str = _get(page, "locale", "lat") or _get(page, "lat") or ""
        lon_str = _get(page, "locale", "lon") or _get(page, "lon") or ""

        if not lat_str:
            loc_old = page.get("LOCALE DATA/COLLECTING INFORMATION", {})
            lat_str = loc_old.get("LAT") or loc_old.get("LATITUDE") or ""
            lon_str = loc_old.get("LONG") or loc_old.get("LONGITUDE") or ""

        if lat_str and lon_str:
            coords = parse_latlon(str(lat_str), str(lon_str))
            if coords:
                results.append({"lat": coords[0], "lon": coords[1], "source": f"{page_key}.lat_lon"})
            else:
                combined = f"lat: {lat_str}, lon: {lon_str}"
                print(f"    LLM-parsing lat/lon: {combined!r}", file=sys.stderr)
                for p in parse_other_coords(combined, client):
                    results.append({"lat": p["lat"], "lon": p["lon"],
                                    "source": f"{page_key}.lat_lon_llm", "raw": combined})

        other = _get(page, "locale", "other_coords") or _get(page, "other_coords") or ""
        if other:
            print(f"    LLM-parsing other_coords: {other!r}", file=sys.stderr)
            for p in parse_other_coords(other, client):
                results.append({"lat": p["lat"], "lon": p["lon"],
                                "source": f"{page_key}.other_coords", "raw": other})

    return results


def validate_coords(lat, lon, api_key, expected_state, expected_county):
    try:
        components = reverse_geocode(lat, lon, api_key)
        google_state_full = components.get("administrative_area_level_1", "")
        google_county_full = components.get("administrative_area_level_2", "")
        google_state_abbrev = STATE_ABBREV.get(google_state_full, google_state_full)
        state_ok = bool(expected_state) and expected_state.upper() == google_state_abbrev.upper()
        county_ok = (not expected_county or
                     normalize_county(expected_county) == normalize_county(google_county_full))
        return {
            "google_state": google_state_abbrev,
            "google_county": google_county_full,
            "state_ok": state_ok,
            "county_ok": county_ok,
            "passes": state_ok and county_ok,
        }
    except Exception as e:
        return {"error": str(e), "passes": False, "state_ok": False, "county_ok": False}


def cluster_points(all_candidates: list[dict], threshold_m: int = CLUSTER_THRESHOLD_M) -> list[dict]:
    """
    Greedy clustering: group points within threshold_m of each other.
    Returns list of clusters, each with center, member list, and summary stats.
    """
    clusters = []  # list of {"center_lat", "center_lon", "members": [...]}

    for cand in all_candidates:
        lat, lon = cand["lat"], cand["lon"]
        assigned = False
        for cluster in clusters:
            dist = haversine(lat, lon, cluster["center_lat"], cluster["center_lon"])
            if dist <= threshold_m:
                cluster["members"].append(cand)
                # Update center as mean of all members
                cluster["center_lat"] = statistics.mean(m["lat"] for m in cluster["members"])
                cluster["center_lon"] = statistics.mean(m["lon"] for m in cluster["members"])
                assigned = True
                break
        if not assigned:
            clusters.append({"center_lat": lat, "center_lon": lon, "members": [cand]})

    # Sort clusters by size descending, label them A/B/C...
    clusters.sort(key=lambda c: len(c["members"]), reverse=True)
    result = []
    for i, cluster in enumerate(clusters):
        label = chr(ord("A") + i)
        members = cluster["members"]
        # Tag each candidate with its cluster ID now, while we have the members list
        for m in members:
            m["cluster_id"] = label
        passes = [m.get("validation", {}).get("passes") for m in members]
        state_ok = [m.get("validation", {}).get("state_ok") for m in members]
        result.append({
            "id": label,
            "center_lat": round(cluster["center_lat"], 6),
            "center_lon": round(cluster["center_lon"], 6),
            "point_count": len(members),
            "model_sources": [f"{m['model']} ({m['source']})" for m in members],
            "distinct_models": list(dict.fromkeys(m["model"] for m in members)),
            "passes_geocode": sum(1 for p in passes if p),
            "fails_geocode": sum(1 for p in passes if p is False),
            "state_ok_count": sum(1 for s in state_ok if s),
            "sample_geocode": members[0].get("validation", {}) if members else {},
        })
    return result


def most_common(lst):
    if not lst:
        return ""
    return max(set(lst), key=lst.count)


def make_evidence_map(
    model_votes: list[dict],
    clusters: list[dict],
    waterways: list[dict],
    map_center: tuple,
    out_path: str,
    wcs_id: str,
    radius: int,
    locality_context: dict | None = None,
    site_latlon: tuple | None = None,
    reference_latlon: tuple | None = None,
) -> None:
    m = folium.Map(location=list(map_center), zoom_start=13, tiles="OpenStreetMap")

    named_waterbody = (locality_context or {}).get("waterbody", "").lower()

    # Waterway polylines — highlight the named waterbody
    for w in waterways:
        name = w["name"] or ""
        is_named = named_waterbody and named_waterbody in name.lower()
        if is_named:
            color, weight, opacity = "#1565c0", 6, 0.95
        else:
            color = WATERWAY_COLORS.get(w["waterway_type"], "#888888")
            weight, opacity = 3, 0.7
        label = f"{name or '(unnamed)'} ({w['waterway_type']}) — {w['distance_m']:.0f}m"
        if is_named:
            label = f"★ {label}"
        coords = [[n["lat"], n["lon"]] for n in w["nodes"]]
        folium.PolyLine(coords, color=color, weight=weight, opacity=opacity,
                        tooltip=label).add_to(m)

    # Cluster center markers
    cluster_colors = ["black", "darkblue", "darkgreen", "darkpurple", "cadetblue"]
    for i, cluster in enumerate(clusters):
        cc = cluster_colors[i % len(cluster_colors)]
        folium.Marker(
            location=[cluster["center_lat"], cluster["center_lon"]],
            tooltip=(f"Cluster {cluster['id']}: {cluster['point_count']} points "
                     f"({cluster['passes_geocode']} pass geocode) — "
                     f"{', '.join(cluster['distinct_models'])}"),
            icon=folium.DivIcon(
                html=f'<div style="font-size:14px;font-weight:bold;color:{cc}">{cluster["id"]}</div>',
                icon_size=(20, 20),
            ),
        ).add_to(m)

    # Individual candidate points
    for vote in model_votes:
        model = vote["model"]
        color = MODEL_COLORS.get(model, DEFAULT_COLOR)
        for cand in vote.get("candidates", []):
            lat, lon = cand["lat"], cand["lon"]
            val = cand.get("validation", {})
            cluster_id = cand.get("cluster_id", "?")
            val_str = ""
            if val and not val.get("error"):
                val_str = (f" [{'✓' if val.get('state_ok') else '✗'}{val.get('google_state','')}/"
                           f"{'✓' if val.get('county_ok') else '✗'}{val.get('google_county','')}]")
            note = f" [{cand['note']}]" if cand.get("note") else ""
            tooltip = f"{model} · cluster {cluster_id}{val_str}{note}: {lat:.5f}, {lon:.5f}"
            folium.CircleMarker(
                location=[lat, lon], radius=7, color=color,
                fill=True, fill_color=color, fill_opacity=0.7, tooltip=tooltip,
            ).add_to(m)

    # Named site marker
    if site_latlon and locality_context:
        site_name = locality_context.get("site_name") or "Collection site"
        folium.Marker(
            location=list(site_latlon),
            tooltip=f"Named site: {site_name}",
            icon=folium.DivIcon(
                html=(f'<div style="font-size:12px;font-weight:bold;color:#1a237e;'
                      f'background:white;border:2px solid #1a237e;border-radius:4px;'
                      f'padding:2px 5px;white-space:nowrap">{site_name}</div>'),
                icon_size=(120, 30), icon_anchor=(60, 15),
            ),
        ).add_to(m)

    # Reference town marker + bearing line
    if reference_latlon and site_latlon and locality_context:
        ref_town = locality_context.get("reference_town") or "Reference town"
        dist_mi = locality_context.get("distance_mi")
        bearing = locality_context.get("bearing") or ""
        dist_label = f"{dist_mi} air mi {bearing}" if dist_mi else bearing
        folium.Marker(
            location=list(reference_latlon),
            tooltip=f"Reference: {ref_town} ({dist_label} from collection site)",
            icon=folium.DivIcon(
                html=(f'<div style="font-size:11px;color:#555;background:#fffde7;'
                      f'border:1px solid #aaa;border-radius:3px;'
                      f'padding:2px 5px;white-space:nowrap">{ref_town}</div>'),
                icon_size=(100, 24), icon_anchor=(50, 12),
            ),
        ).add_to(m)
        folium.PolyLine(
            [list(site_latlon), list(reference_latlon)],
            color="#888", weight=2, dash_array="8 4", opacity=0.7,
            tooltip=f"{dist_label} from {ref_town} to {locality_context.get('site_name','site')}",
        ).add_to(m)

    # Search radius circle around map center
    folium.Circle(
        location=list(map_center), radius=radius,
        color="#aaaaaa", fill=False, weight=1, dash_array="5",
        tooltip=f"Overpass search radius: {radius}m",
    ).add_to(m)

    m.save(out_path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("wcs_id")
    parser.add_argument("--results-dir", default=f"{FOUNDRY_DIR}/results_v2")
    parser.add_argument("--outdir", default=None)
    parser.add_argument("--radius", type=int, default=2000)
    parser.add_argument("--api-key", default=None)
    args = parser.parse_args()

    wcs_id = args.wcs_id
    results_dir = os.path.join(args.results_dir, wcs_id)
    out_dir = args.outdir or os.path.join(results_dir, "geo_resolve")
    os.makedirs(out_dir, exist_ok=True)

    pdf_path = os.path.join(DATA_DIR, f"{wcs_id}.pdf")

    try:
        google_key = load_api_key(args.api_key)
    except Exception as e:
        print(f"Warning: no Google API key ({e})", file=sys.stderr)
        google_key = None

    client = OpenAI()

    # --- Pass 1: load all model outputs, extract metadata and coordinates ---
    model_votes = []
    all_states, all_counties = [], []

    json_files = [
        f for f in os.listdir(results_dir)
        if f.endswith(".json") and os.path.isfile(os.path.join(results_dir, f))
    ]
    for fname in sorted(json_files):
        model = fname[:-5]
        fpath = os.path.join(results_dir, fname)
        try:
            with open(fpath) as f:
                data = json.load(f)
        except Exception as e:
            print(f"  [{model}] failed to load: {e}", file=sys.stderr)
            continue

        pages = [v for k, v in sorted(data.items()) if k.startswith("page") and isinstance(v, dict)]
        state = county = locality = river_basin = ""
        for page in pages:
            state = state or _get(page, "freshwater", "state") or _get(page, "state")
            county = county or _get(page, "locale", "county") or _get(page, "county")
            locality = locality or _get(page, "locale", "locality") or _get(page, "locality")
            river_basin = (river_basin or _get(page, "freshwater", "river_subbasins")
                           or _get(page, "river_subbasins"))

        if state:
            all_states.append(state.strip())
        if county:
            all_counties.append(county.strip())

        candidates = extract_coords_from_model_output(data, client)
        for c in candidates:
            c["model"] = model

        coord_strs = [f"{c['lat']:.5f},{c['lon']:.5f}" for c in candidates]
        print(f"  [{model}] state={state!r} county={county!r} → {len(candidates)} coord(s): {coord_strs}",
              file=sys.stderr)

        model_votes.append({
            "model": model,
            "state": state, "county": county, "locality": locality, "river_basin": river_basin,
            "candidates": candidates,
        })

    if not model_votes:
        print("ERROR: no model outputs found", file=sys.stderr)
        sys.exit(1)

    consensus_state = most_common(all_states)
    consensus_county = most_common(all_counties)
    consensus_locality = most_common([v["locality"] for v in model_votes if v["locality"]])
    consensus_river_basin = most_common([v["river_basin"] for v in model_votes if v["river_basin"]])

    # --- Pass 2: geocode all candidates against consensus state/county ---
    US_STATES = set(STATE_ABBREV.values())
    if google_key:
        print(f"\nGeocoding against consensus: {consensus_state!r} / {consensus_county!r}", file=sys.stderr)
        for vote in model_votes:
            for cand in vote["candidates"]:
                cand["validation"] = validate_coords(
                    cand["lat"], cand["lon"], google_key, consensus_state, consensus_county)

        # Auto-correct obvious longitude sign errors for US locations
        if consensus_state.upper() in US_STATES:
            for vote in model_votes:
                for cand in vote["candidates"]:
                    if cand["lon"] > 65:
                        corrected = -cand["lon"]
                        val = validate_coords(cand["lat"], corrected, google_key,
                                             consensus_state, consensus_county)
                        if val.get("state_ok"):
                            print(f"    auto-negating lon {cand['lon']} → {corrected}", file=sys.stderr)
                            cand["lon"] = corrected
                            cand["validation"] = val
                            cand["note"] = "longitude sign auto-corrected"

    # --- Cluster the candidates ---
    all_candidates = [c for vote in model_votes for c in vote["candidates"]]
    no_coordinates = len(all_candidates) == 0
    clusters = cluster_points(all_candidates)  # also tags each candidate with cluster_id

    # --- Determine map center (for Overpass query and map centering) ---
    # Use centroid of geocoding-passing points, fall back to state-ok, fall back to all candidates.
    # If no candidates at all, forward-geocode the consensus locality string.
    passing = [c for c in all_candidates if c.get("validation", {}).get("passes")]
    state_ok = [c for c in all_candidates if c.get("validation", {}).get("state_ok")]
    ref_points = passing or state_ok or all_candidates

    # Only use raw candidates as map center if at least one passes state geocoding.
    # If every candidate fails (e.g. a single hallucinated model), treat it like no-coordinates
    # and fall back to forward-geocoding the locality string.
    map_center_source = "candidates"
    if ref_points and (passing or state_ok):
        map_lat = statistics.mean(c["lat"] for c in ref_points)
        map_lon = statistics.mean(c["lon"] for c in ref_points)
    else:
        map_lat = map_lon = None
        if google_key and (consensus_locality or consensus_county):
            locality_ctx = parse_locality_for_map(
                consensus_locality, consensus_county, consensus_state, client)
            query = locality_ctx["geocode_query"]
            print(f"\nNo coordinates — forward-geocoding locality: {query!r}", file=sys.stderr)
            try:
                result = forward_geocode(query, google_key)
                if result:
                    map_lat, map_lon = result
                    map_center_source = "locality_geocode"
                    print(f"  Locality geocoded to: {map_lat:.4f}, {map_lon:.4f}", file=sys.stderr)
            except Exception as e:
                print(f"  Forward geocoding failed: {e}", file=sys.stderr)
        if map_lat is None:
            print("  No coordinates and locality geocoding failed — map will be unavailable",
                  file=sys.stderr)
            map_center_source = "none"

    # --- Query Overpass for nearby waterways ---
    waterways = []
    nearby_waterways_summary = []
    if map_lat is not None:
        print(f"\nQuerying Overpass within {args.radius}m of ({map_lat:.4f}, {map_lon:.4f})...",
              file=sys.stderr)
        try:
            waterways = query_waterways_by_radius(map_lat, map_lon, args.radius)
        except Exception as e:
            print(f"  Overpass failed: {e}", file=sys.stderr)
        nearby_waterways_summary = [
            {"name": w["name"], "type": w["waterway_type"], "distance_m": round(w["distance_m"], 1)}
            for w in waterways[:8]
        ]

    # --- Parse locality context for map annotations (if not already done above) ---
    if 'locality_ctx' not in dir():
        locality_ctx = None
    if locality_ctx is None and consensus_locality and google_key:
        locality_ctx = parse_locality_for_map(
            consensus_locality, consensus_county, consensus_state, client)

    # --- Geocode reference town for map annotation ---
    site_latlon = (map_lat, map_lon) if map_center_source == "locality_geocode" else None
    reference_latlon = None
    if locality_ctx and locality_ctx.get("reference_town_geocode") and google_key:
        try:
            reference_latlon = forward_geocode(locality_ctx["reference_town_geocode"], google_key)
            if reference_latlon:
                print(f"  Reference town geocoded to: {reference_latlon[0]:.4f}, {reference_latlon[1]:.4f}",
                      file=sys.stderr)
        except Exception as e:
            print(f"  Reference town geocoding failed: {e}", file=sys.stderr)

    # --- Write map.html ---
    map_path = os.path.join(out_dir, "map.html")
    if map_lat is not None:
        make_evidence_map(model_votes, clusters, waterways, (map_lat, map_lon),
                          map_path, wcs_id, args.radius,
                          locality_context=locality_ctx,
                          site_latlon=site_latlon,
                          reference_latlon=reference_latlon)
        print(f"Wrote: {map_path}", file=sys.stderr)
    else:
        map_path = None
        print("Skipping map.html — no map center available", file=sys.stderr)

    # --- Build and write evidence.json ---
    evidence = {
        "wcs_id": wcs_id,
        "pdf_path": pdf_path,
        "no_coordinates": no_coordinates,
        "map_center_source": map_center_source,
        "locality_context": locality_ctx,
        "consensus_state": consensus_state,
        "consensus_county": consensus_county,
        "consensus_river_basin": consensus_river_basin,
        "consensus_locality": consensus_locality,
        "clusters": clusters,
        "model_details": [
            {
                "model": v["model"],
                "state": v["state"], "county": v["county"],
                "locality": v["locality"], "river_basin": v["river_basin"],
                "candidates": [
                    {
                        "lat": round(c["lat"], 6), "lon": round(c["lon"], 6),
                        "source": c["source"], "raw": c.get("raw", ""),
                        "cluster_id": c.get("cluster_id", "?"),
                        "note": c.get("note", ""),
                        "validation": c.get("validation", {}),
                    }
                    for c in v["candidates"]
                ],
            }
            for v in model_votes
        ],
        "nearby_waterways": nearby_waterways_summary,
        "map_html": map_path,
        "out_dir": out_dir,
    }

    evidence_path = os.path.join(out_dir, "evidence.json")
    with open(evidence_path, "w") as f:
        json.dump(evidence, f, indent=2)
    print(f"Wrote: {evidence_path}", file=sys.stderr)

    # Print the same structure to stdout for the agent
    print(json.dumps(evidence, indent=2))


if __name__ == "__main__":
    main()
