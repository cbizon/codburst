#!/usr/bin/env python3
"""
Query OpenStreetMap Overpass API for waterways near a lat/lon, compute
distance to the nearest one, and generate a folium map.

Usage:
    python waterway_proximity.py results_v2/WCS-0005/gpt-4.1.json
    python waterway_proximity.py 35.5873 -84.0646            # direct coords
    python waterway_proximity.py results_v2/WCS-0005/gpt-4.1.json --radius 1000
"""

import argparse
import json
import math
import os
import re
import sys
import time

import folium
import requests


OVERPASS_URL = "https://overpass-api.de/api/interpreter"

WATERWAY_TYPES = ["river", "stream", "creek", "canal", "drain", "ditch"]


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------

def haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres."""
    R = 6_371_000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return R * 2 * math.asin(math.sqrt(a))


def point_to_segment_distance(
    px: float, py: float,
    ax: float, ay: float,
    bx: float, by: float,
) -> tuple[float, float, float]:
    """
    Distance (metres) from point P to segment AB, plus the closest point on AB.
    Works in lon/lat space — good enough for short segments.
    """
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return haversine(py, px, ay, ax), ax, ay
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    cx, cy = ax + t * dx, ay + t * dy
    return haversine(py, px, cy, cx), cx, cy


def nearest_point_on_way(lat: float, lon: float, nodes: list[dict]) -> tuple[float, float, float]:
    """
    Return (distance_m, nearest_lat, nearest_lon) for the closest point
    on a polyline defined by a list of {lat, lon} nodes.
    """
    best_dist = float("inf")
    best_lat, best_lon = nodes[0]["lat"], nodes[0]["lon"]
    for i in range(len(nodes) - 1):
        a, b = nodes[i], nodes[i + 1]
        dist, clat, clon = point_to_segment_distance(
            lon, lat, a["lon"], a["lat"], b["lon"], b["lat"]
        )
        if dist < best_dist:
            best_dist, best_lat, best_lon = dist, clat, clon
    return best_dist, best_lat, best_lon


# ---------------------------------------------------------------------------
# Overpass query
# ---------------------------------------------------------------------------

def overpass_query(query: str) -> list[dict]:
    """Execute an Overpass query with retries, return elements list."""
    for attempt in range(3):
        try:
            resp = requests.post(OVERPASS_URL, data={"data": query}, timeout=40)
            resp.raise_for_status()
            return resp.json().get("elements", [])
        except Exception as e:
            if attempt == 2:
                raise
            print(f"  Overpass retry {attempt + 1}: {e}", file=sys.stderr)
            time.sleep(3)
    return []


def elements_to_waterways(elements: list[dict], lat: float, lon: float) -> list[dict]:
    """Convert Overpass elements to sorted waterway dicts with distance."""
    results = []
    for element in elements:
        if element.get("type") != "way":
            continue
        nodes = element.get("geometry", [])
        if len(nodes) < 2:
            continue
        tags = element.get("tags", {})
        dist, nlat, nlon = nearest_point_on_way(lat, lon, nodes)
        results.append({
            "name": tags.get("name", ""),
            "waterway_type": tags.get("waterway", ""),
            "nodes": nodes,
            "distance_m": dist,
            "nearest_lat": nlat,
            "nearest_lon": nlon,
        })
    results.sort(key=lambda x: x["distance_m"])
    return results


def query_waterways_by_radius(lat: float, lon: float, radius: int) -> list[dict]:
    """Find all waterways within radius metres of (lat, lon)."""
    types_filter = "|".join(WATERWAY_TYPES)
    query = f"""
[out:json][timeout:30];
(
  way["waterway"~"^({types_filter})$"](around:{radius},{lat},{lon});
);
out geom;
"""
    return elements_to_waterways(overpass_query(query), lat, lon)


def query_waterways_by_name(name: str, lat: float, lon: float, bbox_deg: float = 0.5) -> list[dict]:
    """Find all OSM ways matching name (case-insensitive) within a bounding box."""
    d = bbox_deg
    # Escape any regex special chars in the name, then do exact-name match
    name_escaped = re.escape(name)
    query = f"""
[out:json][timeout:30];
way["waterway"]["name"~"^{name_escaped}$",i]({lat-d},{lon-d},{lat+d},{lon+d});
out geom;
"""
    return elements_to_waterways(overpass_query(query), lat, lon)


# ---------------------------------------------------------------------------
# Coordinate extraction (reuse validate_geo logic)
# ---------------------------------------------------------------------------

def parse_latlon(lat_str: str, lon_str: str) -> tuple[float, float] | None:
    def parse_one(s: str, is_lon: bool = False) -> float | None:
        s = s.strip()
        if not s:
            return None
        m = re.match(r"([\d.]+)\s*([NSEWnsew]?)", s)
        if not m:
            return None
        val = float(m.group(1))
        direction = m.group(2).upper()
        if direction in ("S", "W"):
            val = -val
        return val

    lat = parse_one(lat_str)
    lon = parse_one(lon_str)
    if lon is not None and lon > 0 and re.search(r"[Ww]", lon_str):
        lon = -lon
    if lat is None or lon is None:
        return None
    return lat, lon


def _get(d, *keys, default=""):
    for k in keys:
        if not isinstance(d, dict):
            return default
        d = d.get(k, {})
    return (d or default) if isinstance(d, str) else default


def extract_coords_and_locality(parsed: dict) -> dict:
    """Pull lat, lon, locality, state, county from a structured JSON result."""
    pages = [v for k, v in sorted(parsed.items())
             if k.startswith("page") and isinstance(v, dict)]
    for page in pages:
        lat_str = _get(page, "locale", "lat") or _get(page, "lat")
        lon_str = _get(page, "locale", "lon") or _get(page, "lon")
        locality = _get(page, "locale", "locality") or _get(page, "locality") or _get(page, "LOCALITY")
        state = _get(page, "freshwater", "state") or _get(page, "state")
        county = _get(page, "locale", "county") or _get(page, "county")

        # legacy fallback
        if not lat_str:
            loc_old = page.get("LOCALE DATA/COLLECTING INFORMATION", {})
            lat_str = loc_old.get("LAT") or loc_old.get("LATITUDE") or ""
            lon_str = loc_old.get("LONG") or loc_old.get("LONGITUDE") or ""
            locality = locality or loc_old.get("LOCALITY") or ""
        if lat_str and lon_str:
            return {
                "lat_str": lat_str.strip(),
                "lon_str": lon_str.strip(),
                "locality": locality.strip(),
                "state": state.strip(),
                "county": county.strip(),
            }
    return {}


# ---------------------------------------------------------------------------
# Map generation
# ---------------------------------------------------------------------------

WATERWAY_COLORS = {
    "river": "#1a6faf",
    "stream": "#4da6e8",
    "creek": "#7ec8f0",
    "canal": "#2ecc71",
    "drain": "#95a5a6",
    "ditch": "#bdc3c7",
}


def make_map(
    lat: float,
    lon: float,
    waterways: list[dict],
    locality: str,
    out_path: str,
    radius: int,
) -> None:
    m = folium.Map(location=[lat, lon], zoom_start=14, tiles="OpenStreetMap")

    # Search radius circle
    folium.Circle(
        location=[lat, lon],
        radius=radius,
        color="#aaaaaa",
        fill=False,
        weight=1,
        dash_array="5",
        tooltip=f"Search radius: {radius}m",
    ).add_to(m)

    # Waterway polylines
    for w in waterways:
        color = WATERWAY_COLORS.get(w["waterway_type"], "#888888")
        label = f"{w['name'] or '(unnamed)'} ({w['waterway_type']}) — {w['distance_m']:.0f}m"
        coords = [[n["lat"], n["lon"]] for n in w["nodes"]]
        folium.PolyLine(
            coords,
            color=color,
            weight=3,
            opacity=0.8,
            tooltip=label,
        ).add_to(m)

    # Line to nearest waterway
    if waterways:
        nearest = waterways[0]
        folium.PolyLine(
            [[lat, lon], [nearest["nearest_lat"], nearest["nearest_lon"]]],
            color="red",
            weight=2,
            dash_array="6",
            tooltip=f"Nearest: {nearest['name'] or nearest['waterway_type']} ({nearest['distance_m']:.0f}m)",
        ).add_to(m)

    # Recorded location marker
    folium.Marker(
        location=[lat, lon],
        tooltip=locality or f"{lat:.5f}, {lon:.5f}",
        icon=folium.Icon(color="red", icon="map-marker"),
    ).add_to(m)

    m.save(out_path)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def extract_stream_name(locality: str) -> str | None:
    """
    Try to extract a stream/creek/river name from a locality string.
    e.g. "Citico Ck. 1 mi above mouth w/ Little Tennessee R." -> "Citico Creek"
    Returns None if nothing recognisable found.
    """
    # Normalise abbreviations before matching
    s = locality
    s = re.sub(r"\bCk\.?\b", "Creek", s, flags=re.IGNORECASE)
    s = re.sub(r"\bBr\.?\b", "Branch", s, flags=re.IGNORECASE)
    s = re.sub(r"\bFk\.?\b", "Fork", s, flags=re.IGNORECASE)
    s = re.sub(r"\bR\.?\b", "River", s, flags=re.IGNORECASE)
    s = re.sub(r"\bSt\.?\b", "Stream", s, flags=re.IGNORECASE)

    m = re.match(
        r"^([A-Z][A-Za-z\s\-'\.]+?(?:Creek|River|Branch|Fork|Stream|Run|Branch|Lake|Pond|Bayou|Slough|Ditch|Canal))",
        s.strip(),
    )
    if m:
        return m.group(1).strip()
    return None


def run(lat: float, lon: float, locality: str, state: str, county: str,
        radius: int, out_path: str, name_override: str | None = None) -> None:

    print(f"Location:    {lat:.5f}, {lon:.5f}")
    print(f"Locality:    {locality}")
    print(f"State/County:{state} / {county}")

    all_waterways = []

    # Named lookup — find the specific stream mentioned in the locality
    stream_name = name_override or extract_stream_name(locality)
    named_waterways = []
    if stream_name:
        print(f"\nQuerying Overpass by name: '{stream_name}'...")
        named_waterways = query_waterways_by_name(stream_name, lat, lon)
        if named_waterways:
            nearest = named_waterways[0]
            name = nearest["name"] or stream_name
            print(f"  Nearest '{name}' segment: {nearest['distance_m']:.0f}m away")
        else:
            print(f"  '{stream_name}' not found in OSM within search area")
        all_waterways.extend(named_waterways)

    # Radius lookup — any waterway nearby
    print(f"\nQuerying Overpass by radius ({radius}m)...")
    radius_waterways = query_waterways_by_radius(lat, lon, radius)
    if radius_waterways:
        print(f"Nearest waterways within {radius}m:")
        for w in radius_waterways[:5]:
            name = w["name"] or "(unnamed)"
            print(f"  {w['distance_m']:6.0f}m  {w['waterway_type']:8s}  {name}")
    else:
        print(f"  No waterways found within {radius}m")

    # Merge: named waterways + radius results, deduplicate by node signature
    seen = set()
    for w in all_waterways + radius_waterways:
        sig = (w["nodes"][0]["lat"], w["nodes"][0]["lon"])
        if sig not in seen:
            seen.add(sig)
            if w not in all_waterways:
                all_waterways.append(w)
    all_waterways.sort(key=lambda x: x["distance_m"])

    make_map(lat, lon, all_waterways, locality, out_path, radius)
    print(f"\nMap saved: {out_path}")


def main():
    parser = argparse.ArgumentParser(description="Find waterways near field note coordinates")
    parser.add_argument("input", help="Path to parsed JSON result, or latitude (with lon as second arg)")
    parser.add_argument("lon_arg", nargs="?", help="Longitude (if input is a latitude)")
    parser.add_argument("--radius", type=int, default=500, help="Search radius in metres (default: 500)")
    parser.add_argument("--name", default=None, help="Override stream name for named lookup (e.g. 'Citico Creek')")
    parser.add_argument("--out", default=None, help="Output HTML map path (default: map_<WCS>.html)")
    args = parser.parse_args()

    # Two calling modes: JSON file or raw coordinates
    if os.path.isfile(args.input):
        with open(args.input) as f:
            parsed = json.load(f)
        info = extract_coords_and_locality(parsed)
        if not info:
            print("ERROR: no coordinates found in JSON", file=sys.stderr)
            sys.exit(1)
        coords = parse_latlon(info["lat_str"], info["lon_str"])
        if not coords:
            print(f"ERROR: could not parse lat/lon: {info['lat_str']!r} / {info['lon_str']!r}", file=sys.stderr)
            sys.exit(1)
        lat, lon = coords
        locality = info.get("locality", "")
        state = info.get("state", "")
        county = info.get("county", "")
        stem = os.path.splitext(os.path.basename(os.path.dirname(args.input)))[0]
        out_path = args.out or f"map_{stem}.html"
    else:
        if not args.lon_arg:
            parser.error("provide a JSON file or both lat and lon")
        lat, lon = float(args.input), float(args.lon_arg)
        locality = state = county = ""
        out_path = args.out or f"map_{lat:.4f}_{lon:.4f}.html"

    if args.name:
        locality = f"{args.name} — {locality}" if locality else args.name
    run(lat, lon, locality, state, county, args.radius, out_path, name_override=args.name)


if __name__ == "__main__":
    main()
