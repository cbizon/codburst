#!/usr/bin/env python3
"""
add_marker.py — Add the agent's chosen best-guess marker to an existing map.html.

Reads location.json, injects a star marker into the existing map.html via a
small appended <script> block (does not re-run folium).

Usage:
    python add_marker.py <WCS-ID> [--results-dir DIR]
"""

import argparse
import json
import os
import sys

FOUNDRY_DIR = "/shared/users/bizon/foundry"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("wcs_id")
    parser.add_argument("--results-dir", default=f"{FOUNDRY_DIR}/results_v2")
    args = parser.parse_args()

    geo_dir = os.path.join(args.results_dir, args.wcs_id, "geo_resolve")
    map_path = os.path.join(geo_dir, "map.html")
    location_path = os.path.join(geo_dir, "location.json")

    if not os.path.exists(location_path):
        print(f"ERROR: {location_path} not found — run geo_resolve first", file=sys.stderr)
        sys.exit(1)
    if not os.path.exists(map_path):
        print(f"ERROR: {map_path} not found", file=sys.stderr)
        sys.exit(1)

    with open(location_path) as f:
        loc = json.load(f)

    lat = loc.get("lat")
    lon = loc.get("lon")
    confidence = loc.get("confidence", "")
    basis = loc.get("chosen_basis", "")[:120]
    waterway = loc.get("nearest_waterway", "")
    dist_m = loc.get("waterway_distance_m", "")

    if lat is None or lon is None:
        print("ERROR: location.json has no lat/lon", file=sys.stderr)
        sys.exit(1)

    conf_color = {"high": "#2ecc71", "medium": "#f39c12", "low": "#e74c3c"}.get(confidence, "#888")
    tooltip = (f"★ Chosen location ({confidence.upper()}) — {waterway} {dist_m}m\\n{basis}"
               .replace('"', '\\"').replace('\n', ' '))

    # Find the map variable name from the existing HTML
    with open(map_path, encoding="utf-8") as f:
        content = f.read()

    import re
    map_var_match = re.search(r'var (map_[a-f0-9]+)\s*=\s*L\.map', content)
    if not map_var_match:
        print("ERROR: could not find Leaflet map variable in map.html", file=sys.stderr)
        sys.exit(1)
    map_var = map_var_match.group(1)

    inject = f"""
<script>
// Chosen location marker (added by add_marker.py)
(function() {{
  var chosenMarker = L.marker([{lat}, {lon}], {{
    icon: L.divIcon({{
      html: '<div style="font-size:22px;line-height:1;text-shadow:0 0 4px white,0 0 4px white">★</div>',
      iconSize: [28, 28],
      iconAnchor: [14, 14],
      className: ''
    }})
  }});
  chosenMarker.bindTooltip("{tooltip}", {{permanent: false, direction: 'top'}});
  chosenMarker.addTo({map_var});

  var chosenCircle = L.circle([{lat}, {lon}], {{
    radius: 150,
    color: "{conf_color}",
    fillColor: "{conf_color}",
    fillOpacity: 0.15,
    weight: 2,
  }}).addTo({map_var});
}})();
</script>
"""

    # Inject just before </html>
    if "</html>" in content:
        content = content.replace("</html>", inject + "</html>", 1)
    else:
        content += inject

    with open(map_path, "w", encoding="utf-8") as f:
        f.write(content)

    print(f"Added chosen location marker ({lat}, {lon}, {confidence}) to {map_path}",
          file=sys.stderr)
    print(map_path)


if __name__ == "__main__":
    main()
