#!/usr/bin/env python3
"""
Validate lat/lng coordinates from parsed field note JSON against Google Maps
reverse geocoding. Checks that the state and county match what was recorded.

Usage:
    python validate_geo.py results/WCS-0005/gpt-4.1.json
    python validate_geo.py results/WCS-0005/gpt-4.1.json --api-key YOUR_KEY

The API key is read from .api_key in the script directory if not provided.
"""

import argparse
import json
import os
import re
import sys
import requests


GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"

# Map full state names returned by Google to abbreviations used in the notes
STATE_ABBREV = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR",
    "California": "CA", "Colorado": "CO", "Connecticut": "CT", "Delaware": "DE",
    "Florida": "FL", "Georgia": "GA", "Hawaii": "HI", "Idaho": "ID",
    "Illinois": "IL", "Indiana": "IN", "Iowa": "IA", "Kansas": "KS",
    "Kentucky": "KY", "Louisiana": "LA", "Maine": "ME", "Maryland": "MD",
    "Massachusetts": "MA", "Michigan": "MI", "Minnesota": "MN", "Mississippi": "MS",
    "Missouri": "MO", "Montana": "MT", "Nebraska": "NE", "Nevada": "NV",
    "New Hampshire": "NH", "New Jersey": "NJ", "New Mexico": "NM", "New York": "NY",
    "North Carolina": "NC", "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK",
    "Oregon": "OR", "Pennsylvania": "PA", "Rhode Island": "RI", "South Carolina": "SC",
    "South Dakota": "SD", "Tennessee": "TN", "Texas": "TX", "Utah": "UT",
    "Vermont": "VT", "Virginia": "VA", "Washington": "WA", "West Virginia": "WV",
    "Wisconsin": "WI", "Wyoming": "WY",
}


def load_api_key(provided: str | None) -> str:
    if provided:
        return provided
    key_path = os.path.join(os.path.dirname(__file__), ".api_key")
    if os.path.exists(key_path):
        return open(key_path).read().strip()
    raise RuntimeError("No API key provided and .api_key not found")


def parse_latlon(lat_str: str, lon_str: str) -> tuple[float, float] | None:
    """Parse lat/lon strings like '35.5873 N' / '84.046 W' or plain floats."""
    def parse_one(s: str) -> float | None:
        s = s.strip()
        if not s:
            return None
        m = re.match(r"([\d.]+)\s*([NSEW]?)", s, re.IGNORECASE)
        if not m:
            return None
        val = float(m.group(1))
        direction = m.group(2).upper()
        if direction in ("S", "W"):
            val = -val
        return val

    lat = parse_one(lat_str)
    lon = parse_one(lon_str)
    # Longitude West should be negative
    lon_raw = lon_str.strip()
    if lon is not None and lon > 0 and re.search(r"W", lon_raw, re.IGNORECASE):
        lon = -lon
    if lat is None or lon is None:
        return None
    return lat, lon


def forward_geocode(address: str, api_key: str) -> tuple[float, float] | None:
    """Forward-geocode an address string. Returns (lat, lon) or None on failure."""
    resp = requests.get(GEOCODE_URL, params={"address": address, "key": api_key})
    resp.raise_for_status()
    data = resp.json()
    if data["status"] != "OK" or not data["results"]:
        return None
    loc = data["results"][0]["geometry"]["location"]
    return loc["lat"], loc["lng"]


def reverse_geocode(lat: float, lon: float, api_key: str) -> dict:
    """Call Google reverse geocoding and return the parsed address components."""
    resp = requests.get(GEOCODE_URL, params={"latlng": f"{lat},{lon}", "key": api_key})
    resp.raise_for_status()
    data = resp.json()
    if data["status"] != "OK":
        raise RuntimeError(f"Geocoding API error: {data['status']}")

    components = {}
    for result in data["results"]:
        for comp in result["address_components"]:
            for t in comp["types"]:
                if t not in components:
                    components[t] = comp["long_name"]
    return components


def _get(d: dict, *keys, default="") -> str:
    """Safely walk nested dicts, returning a string."""
    for k in keys:
        if not isinstance(d, dict):
            return default
        d = d.get(k, {})
    return (d or default) if isinstance(d, str) else default


def extract_location_fields(parsed: dict) -> dict:
    """Pull state, county, and lat/lon from a parsed note JSON.

    Tries canonical paths (structured outputs) first, then falls back to the
    old unstructured key names so existing results still work.
    """
    pages = [v for k, v in sorted(parsed.items())
             if k.startswith("page") and isinstance(v, dict)]

    for page in pages:
        # --- Canonical paths (structured outputs) ---
        # ncsm_sheet: state lives in freshwater or marine section
        state = (
            _get(page, "freshwater", "state")
            or _get(page, "marine", "state")
            or _get(page, "state")          # starnes_card / si_806a / collection_card
        )
        county = (
            _get(page, "locale", "county")  # ncsm_sheet
            or _get(page, "county")         # starnes_card / si_806a / collection_card
        )
        lat_str = (
            _get(page, "locale", "lat")     # ncsm_sheet
            or _get(page, "lat")            # si_806a / collection_card
        )
        lon_str = (
            _get(page, "locale", "lon")     # ncsm_sheet
            or _get(page, "lon")
        )

        # --- Legacy fallback: old unstructured key names ---
        if not state:
            regional = page.get("REGIONAL DATA", {})
            state = (
                regional.get("ST/PROV") or regional.get("ST/PROV.")
                or _get(regional, "FOR FRESHWATER ONLY", "ST/PROV")
                or _get(regional, "FOR FRESHWATER ONLY", "ST/PROV.")
                or _get(regional, "FOR FRESHWATER ONLY", "ST./PROV.")
                or _get(regional, "FOR FRESHWATER ONLY", "State/Province")
                or page.get("ST") or page.get("St.") or page.get("St")
                or ""
            )
        if not county:
            locale_old = page.get("LOCALE DATA/COLLECTING INFORMATION", {})
            county = (
                locale_old.get("counties") or locale_old.get("COUNTIES")
                or locale_old.get("county")
                or page.get("Co") or page.get("Co.") or page.get("co")
                or ""
            )
        if not lat_str:
            locale_old = page.get("LOCALE DATA/COLLECTING INFORMATION", {})
            lat_str = (
                locale_old.get("LAT") or locale_old.get("LATITUDE")
                or locale_old.get("LO LAT") or page.get("LAT") or ""
            )
        if not lon_str:
            locale_old = page.get("LOCALE DATA/COLLECTING INFORMATION", {})
            lon_str = (
                locale_old.get("LONG") or locale_old.get("LONGITUDE")
                or page.get("LONG") or ""
            )

        state = (state or "").strip()
        county = (county or "").strip()
        lat_str = (lat_str or "").strip()
        lon_str = (lon_str or "").strip()

        # Return the first page that has at least lat/lon
        if lat_str and lon_str:
            return {"state": state, "county": county, "lat_str": lat_str, "lon_str": lon_str}

    # No page had lat/lon
    return {"state": "", "county": "", "lat_str": "", "lon_str": ""}


def normalize_county(name: str) -> str:
    """Strip ' County' suffix and lowercase for comparison."""
    return re.sub(r"\s+county$", "", name.strip(), flags=re.IGNORECASE).lower()


def validate(json_path: str, api_key: str) -> None:
    with open(json_path) as f:
        parsed = json.load(f)

    loc = extract_location_fields(parsed)
    print(f"File:    {json_path}")
    print(f"State:   {loc['state']}")
    print(f"County:  {loc['county']}")
    print(f"Lat:     {loc['lat_str']}")
    print(f"Lon:     {loc['lon_str']}")

    if not loc["lat_str"] or not loc["lon_str"]:
        print("SKIP: no lat/lon in record")
        return

    coords = parse_latlon(loc["lat_str"], loc["lon_str"])
    if coords is None:
        print(f"SKIP: could not parse lat/lon: {loc['lat_str']!r} / {loc['lon_str']!r}")
        return

    lat, lon = coords
    print(f"Parsed:  {lat:.5f}, {lon:.5f}")

    components = reverse_geocode(lat, lon, api_key)
    google_state_full = components.get("administrative_area_level_1", "")
    google_county_full = components.get("administrative_area_level_2", "")
    google_state_abbrev = STATE_ABBREV.get(google_state_full, google_state_full)

    print(f"Google state:  {google_state_full} ({google_state_abbrev})")
    print(f"Google county: {google_county_full}")

    state_ok = loc["state"].upper() == google_state_abbrev.upper()
    county_ok = (
        not loc["county"]
        or normalize_county(loc["county"]) == normalize_county(google_county_full)
    )

    if state_ok and county_ok:
        print("PASS: state and county match")
    else:
        if not state_ok:
            print(f"FAIL: state mismatch — notes say {loc['state']!r}, Google says {google_state_abbrev!r}")
        if not county_ok:
            print(f"FAIL: county mismatch — notes say {loc['county']!r}, Google says {google_county_full!r}")


def main():
    parser = argparse.ArgumentParser(description="Validate lat/lon against Google Maps")
    parser.add_argument("json_file", help="Path to parsed result JSON")
    parser.add_argument("--api-key", help="Google Maps API key (default: read from .api_key)")
    args = parser.parse_args()

    api_key = load_api_key(args.api_key)
    validate(args.json_file, api_key)


if __name__ == "__main__":
    main()
