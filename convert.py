"""The convert stage: stream Overpass JSON to nd-geojson plus stats, then
the nd-geojson to each requested download format, one line at a time.

One streaming pass (~13 MB RSS at 2.23 GB input, positions aside). Element-boundary
splitting + per-element json.loads is the only approach that survives
metro scale: token-level streaming parsers measured ~40x slower, and
whole-collection converters (osmtogeojson itself) are superlinear.
The one per-feature state held: the first position of every point and
area (16 bytes each) for geometryMix's local density and cell overlap,
which need every position before they can be computed. Cell overlap then
peaks at about 200 MB for 2M features.

Compatibility targets -- the outputs are defined against two ecosystem
standards, not against any consumer:

- Conversion is osmtogeojson-0.9.2-compatible: same polygon-detection
  ruleset (POLYGON_FEATURES below), same multipolygon/boundary relation
  assembly, same member-node emission (bare Points, _ts 0). Anyone
  migrating off client-side osmtogeojson gets identical feature counts
  and geometry types; oracle_compare.py is the drift detector.
- Measures (geometryMix lineKm/areaKm2) are @turf-compatible spherical
  geodesy (haversine + Chamberlain-Duquette, EARTH_R), bit-for-bit.

osmforcities is the first consumer and leaned on this bit-parity while
migrating off client-side conversion; the contracts stand on their own.
"""
import datetime
import json
import math
import os
import resource
import time
from array import array
from collections.abc import Callable, Iterable

from config import BANDS, DAY, EARTH_R, META_KEYS
from errors import StageError

# osm-polygon-features 0.9.2, vendored (27 rules, no dependency): which tags make
# a closed way an area. key -> True (any value) | ("in"|"ex", frozenset(values)).
#
# Pin to the version osmtogeojson resolves (^0.9.1 -> 0.9.2), not to whatever
# is newest: osmtogeojson-compatible output is the contract here (see README
# "Compatibility targets"), so a newer table would break it rather than improve
# it. Upstream master is also 0.9.2 as of 2026-09, so the pin costs nothing
# today.
#
# Check rows against that package's polygon-features.json, never against recall
# -- a past review flagged railway's "platform" as a typo for "traverser",
# which appears in neither 0.9.2 nor upstream master. Regenerate only when the
# pinned compatibility target bumps, then re-run oracle_compare.py; nothing
# else detects the two drifting apart.
POLYGON_FEATURES = {
    "building": True,
    "highway": ("in", frozenset({"services", "rest_area", "escape", "elevator"})),
    "natural": ("ex", frozenset({"coastline", "cliff", "ridge", "arete", "tree_row"})),
    "landuse": True,
    "waterway": ("in", frozenset({"riverbank", "dock", "boatyard", "dam"})),
    "amenity": True,
    "leisure": True,
    "barrier": ("in", frozenset({"city_wall", "ditch", "hedge", "retaining_wall",
                                 "wall", "spikes"})),
    "railway": ("in", frozenset({"station", "turntable", "roundhouse", "platform"})),
    "area": True,
    "boundary": True,
    "man_made": ("ex", frozenset({"cutline", "embankment", "pipeline"})),
    "power": ("in", frozenset({"plant", "substation", "generator", "transformer"})),
    "place": True,
    "shop": True,
    "aeroway": ("ex", frozenset({"taxiway"})),
    "tourism": True,
    "historic": True,
    "public_transport": True,
    "office": True,
    "building:part": True,
    "military": True,
    "ruins": True,
    "area:highway": True,
    "craft": True,
    "golf": True,
    "indoor": True,
}


def is_area(tags: dict) -> bool:
    """Do these tags make a closed way an area? osmtogeojson's _isPolygonFeature,
    mirrored -- the purely geometric test fills roundabouts and closed cycleway
    loops, diverging from what consumers migrating off client-side conversion
    already render. The key "area" is itself a polygon-features key, so area=yes
    falls out of the generic loop below; only area=no needs a special case.
    """
    if tags.get("area") == "no":
        return False
    for key, value in tags.items():
        rule = POLYGON_FEATURES.get(key)
        if rule is None or value == "no":  # building=no is not an area
            continue
        if rule is True:
            return True
        mode, values = rule
        if (value in values) if mode == "in" else (value not in values):
            return True
    return False


def ring_contains(ring: list, point: list) -> bool:
    """Ray cast: point inside closed ring? Boundary hits are either/or, which is
    fine for assigning inner rings -- they sit strictly inside their outer."""
    x, y = point
    inside = False
    for i in range(len(ring) - 1):
        x1, y1 = ring[i]
        x2, y2 = ring[i + 1]
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def stitch(segments: list) -> list:
    """Join way fragments into closed rings.

    Fragments arrive in arbitrary order and direction, so grow each ring by
    endpoint lookup, reversing segments as needed. Fragments that never close
    are dropped -- broken relations are routine in real OSM data.
    """
    rings, open_segments = [], []
    for segment in segments:
        if len(segment) >= 4 and segment[0] == segment[-1]:
            rings.append(segment)
        elif len(segment) >= 2:
            open_segments.append(segment)
    endpoints = {}
    for i, segment in enumerate(open_segments):
        endpoints.setdefault(tuple(segment[0]), []).append(i)
        endpoints.setdefault(tuple(segment[-1]), []).append(i)
    used = [False] * len(open_segments)
    for i, segment in enumerate(open_segments):
        if used[i]:
            continue
        used[i] = True
        ring = list(segment)
        while ring[0] != ring[-1]:
            # ponytail: greedy pick when 3+ fragments meet at one endpoint --
            # touching rings can mis-stitch. Backtracking join if fixtures hit it.
            match_index = next(
                (k for k in endpoints.get(tuple(ring[-1]), []) if not used[k]),
                None)
            if match_index is None:
                break
            used[match_index] = True
            next_segment = open_segments[match_index]
            ring.extend(next_segment[1:] if next_segment[0] == ring[-1]
                        else reversed(next_segment[:-1]))
        if len(ring) >= 4 and ring[0] == ring[-1]:
            rings.append(ring)
    return rings


def assemble_relation(element: dict) -> tuple | None:
    """type=multipolygon/boundary -> (geometry, flat_coords, member_nodes);
    any other type or an unassemblable relation -> None (callers count it;
    never crash a bake). The blanket except below also turns coding bugs into
    relationsSkipped -- oracle_compare.py is the detector for that.

    Members carry inline geometry under `out geom`, so the element is
    self-contained. Member ways are consumed for ring assembly only, never
    emitted -- a way appears top-level iff it matched the query itself.
    Member nodes (label, admin_centre) come back as (id, lon, lat) and ARE
    emitted as bare Points: osmtogeojson does the same, and count parity with
    osmtogeojson is the contract. Known freak divergence: a
    member node that also matched the query top-level emits twice here where
    osmtogeojson dedups by id -- streaming cannot know without holding every
    node id seen.
    """
    try:
        if (element.get("tags") or {}).get("type") not in ("multipolygon",
                                                           "boundary"):
            return None
        outers, inners, member_nodes = [], [], []
        for member in element.get("members") or []:
            if member.get("type") == "node" and "lat" in member:
                member_nodes.append((member.get("ref"), member["lon"],
                                     member["lat"]))
                continue
            if member.get("type") != "way" or not member.get("geometry"):
                continue
            coordinates = [[p["lon"], p["lat"]] for p in member["geometry"]]
            role = member.get("role") or "outer"
            if role == "outer":
                outers.append(coordinates)
            elif role == "inner":
                inners.append(coordinates)
        polygons = [[outer] for outer in stitch(outers)]
        if not polygons:
            return None
        for ring in stitch(inners):  # inner with no containing outer: dropped
            # ponytail: first containing outer wins -- nested outers (island in
            # lake in island) can misassign the hole. Smallest-containing if hit.
            for polygon in polygons:
                if ring_contains(polygon[0], ring[0]):
                    polygon.append(ring)
                    break
        geometry = ({"type": "Polygon", "coordinates": polygons[0]}
                    if len(polygons) == 1
                    else {"type": "MultiPolygon", "coordinates": polygons})
        flat_coords = [point for polygon in polygons for ring in polygon
                       for point in ring]
        flat_coords += [[lon, lat] for _, lon, lat in member_nodes]
        return geometry, flat_coords, member_nodes
    except Exception:
        return None


def line_length_m(coordinates: list) -> float:
    """Haversine sum over a coordinate string -- @turf/length parity."""
    total = 0.0
    for i in range(len(coordinates) - 1):
        lon1, lat1 = coordinates[i]
        lon2, lat2 = coordinates[i + 1]
        haversine = (math.sin(math.radians(lat2 - lat1) / 2) ** 2
                     + math.sin(math.radians(lon2 - lon1) / 2) ** 2
                     * math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)))
        total += (2 * math.atan2(math.sqrt(haversine), math.sqrt(1 - haversine))
                  * EARTH_R)
    return total


def ring_area_m2(ring: list) -> float:
    """Chamberlain-Duquette spherical excess (signed) -- @turf/area parity."""
    point_count = len(ring)
    if point_count <= 2:
        return 0.0
    total = 0.0
    for i in range(point_count):
        total += ((math.radians(ring[(i + 2) % point_count][0])
                   - math.radians(ring[i][0]))
                  * math.sin(math.radians(ring[(i + 1) % point_count][1])))
    return total * EARTH_R * EARTH_R / 2


def polygons_area_m2(polygons: list) -> float:
    """Sum of per-polygon (|outer| - sum |inners|), turf's Polygon handling."""
    total = 0.0
    for rings in polygons:
        total += abs(ring_area_m2(rings[0]))
        for hole in rings[1:]:
            total -= abs(ring_area_m2(hole))
    return total


DENSITY_CELL_DEG = 0.005  # about 500 m
LAT_M_PER_DEG = 110_570
LON_M_PER_DEG_AT_EQUATOR = 111_320
# From wider than an icon marker at city zoom down to about one at street zoom
OVERLAP_CELL_SIZES_M = [1024, 512, 256, 128, 64, 32, 16]


def split_positions(positions) -> tuple:
    """Flat [lon, lat, lon, lat, ...] -> (longitudes, latitudes,
    lon_m_per_deg), the last at the positions' mean latitude."""
    longitudes, latitudes = positions[0::2], positions[1::2]
    lon_m_per_deg = LON_M_PER_DEG_AT_EQUATOR * math.cos(
        math.radians(sum(latitudes) / len(latitudes)))
    return longitudes, latitudes, lon_m_per_deg


def local_density_per_km2(positions) -> float:
    """Features per km2 around a typical feature: how many share its ~500 m
    cell, averaged over the features, not the cells, so a town inside a huge
    bbox or a few far outliers do not thin it out."""
    if not positions:
        return 0.0
    longitudes, latitudes, lon_m_per_deg = split_positions(positions)
    cell_counts = {}
    for lon, lat in zip(longitudes, latitudes):
        cell = (math.floor(lon / DENSITY_CELL_DEG), math.floor(lat / DENSITY_CELL_DEG))
        cell_counts[cell] = cell_counts.get(cell, 0) + 1
    cell_km2 = (DENSITY_CELL_DEG * LAT_M_PER_DEG / 1000
                * DENSITY_CELL_DEG * lon_m_per_deg / 1000)
    cell_counts_squared = sum(count * count for count in cell_counts.values())
    return cell_counts_squared / len(latitudes) / cell_km2


def cell_overlap(positions) -> list:
    """[[cellSizeM, share], ...]: per cell size, the share of features in a
    cell another feature already holds.

    Each size doubles the next, and halving a float is exact, so the cell at
    2s is the cell at s floor-divided by 2: one pass at the finest size, then
    shrinking sets."""
    if not positions:
        return []
    longitudes, latitudes, lon_m_per_deg = split_positions(positions)
    count = len(latitudes)
    finest = OVERLAP_CELL_SIZES_M[-1]
    # ponytail: about 200 MB transient at 2M features (São Paulo buildings),
    # 40% less than (x, y) tuples. 16 m cells span about +-1.25M across the
    # globe: a 2^23 offset makes both halves non-negative, 25 bits hold them.
    offset, bits = 1 << 23, 25
    cells = {(math.floor(lon * lon_m_per_deg / finest) + offset) << bits
             | (math.floor(lat * LAT_M_PER_DEG / finest) + offset)
             for lon, lat in zip(longitudes, latitudes)}
    low_mask = (1 << bits) - 1
    shares = []
    for size in reversed(OVERLAP_CELL_SIZES_M):
        if size != finest:
            cells = {(cell >> bits >> 1) << bits | (cell & low_mask) >> 1
                     for cell in cells}
        shares.append([size, round(1 - len(cells) / count, 4)])
    return shares[::-1]


def tag_dimension(key: str, counts: dict, casing: dict, missing: int) -> dict:
    """FilterDimension for one key: values sorted desc by count (ties keep
    first-seen order), displayed with the dominant original casing (ties
    first-seen), zero-value keys kept (keepEmpty semantics)."""
    values = [{"value": max(casing[lo].items(), key=lambda vc: vc[1])[0],
               "count": c}
              for lo, c in sorted(counts.items(), key=lambda lc: -lc[1])]
    return {"key": key, "kind": "tag", "values": values, "missing": missing}


def brace_delta(line: bytes) -> int:
    """Net {/} count outside JSON strings for one line. A JSON string cannot
    hold a literal newline, so every line starts and ends outside a string --
    per-line scanning needs no carried state. A naive count() breaks on a
    brace inside a tag value and silently desyncs the element splitter."""
    if b"{" not in line and b"}" not in line:  # fast path: most lines
        return 0
    depth = 0
    in_string = escaped = False
    for byte in line:
        if escaped:
            escaped = False
        elif byte == 0x5C:      # backslash
            escaped = in_string
        elif byte == 0x22:      # quote
            in_string = not in_string
        elif not in_string:
            if byte == 0x7B:    # {
                depth += 1
            elif byte == 0x7D:  # }
                depth -= 1
    return depth


def convert(input_path: str, output_path: str,
            tick: Callable[..., None] | None = None,
            filter_keys: Iterable[str] = (),
            keep_meta: bool = False,
            age_bands_days: Iterable[int] = ()) -> dict:
    """Overpass JSON -> nd-geojson + accumulator stats in one bounded-memory pass.

    Splits the elements array on element boundaries by string-aware brace
    depth (line-based; Overpass pretty-prints -- anything else fails loudly
    below), then json.loads per element: 13 MB RSS at 2.23 GB in.
    Ported from spike/convert_fast.py.
    """
    started_clock = time.time()
    now = int(time.time())
    total = os.path.getsize(input_path)  # input is complete here: pct is honest
    read = 0
    counts = {"nodes": 0, "ways": 0, "relations": 0,
              "relationsSkipped": 0, "skipped": 0}
    editors, changesets = set(), set()
    recent_editors, recent_changesets = set(), set()
    mapper_latest, tag_counts = {}, {}
    edit_bands = [0, 0, 0, 0]
    version_sum = age_sum = dated = recent_edits = stale = fresh = 0
    oldest = newest = None
    bbox = [180.0, 90.0, -180.0, -90.0]
    dim_counts = {k: {} for k in filter_keys}   # key -> lowercased value -> count
    dim_casing = {k: {} for k in filter_keys}   # key -> lower -> {variant: count}
    dim_missing = dict.fromkeys(filter_keys, 0)
    # Consumer-chosen age cutoffs (ageBandsDays): per-FEATURE counts, undated
    # features land in the final "older" bucket -- unlike editRecencyBands,
    # which counts dated elements only.
    age_band_seconds = [days * DAY for days in age_bands_days]
    age_bands = [0] * (len(age_band_seconds) + 1) if age_band_seconds else None
    mix = {"points": 0, "lines": 0, "areas": 0, "lineKm": 0.0, "areaKm2": 0.0}
    point_positions, area_positions = array("d"), array("d")

    # read binary: len(line) is then exact bytes, and json.loads takes bytes, so
    # progress costs nothing (f.tell() is disabled while iterating a text file)
    with open(input_path, "rb") as f, \
            open(output_path, "w", encoding="utf-8") as out:
        found = False
        for line in f:  # skip the header, stop at the elements array
            read += len(line)
            if line.startswith(b'  "elements":'):
                found = True
                break
        if not found:
            # compact or foreign JSON would otherwise convert to 0 features
            # and surface as a tippecanoe error two stages downstream. An
            # Overpass error page never lands here: the fetch stage claims
            # markup carrying an "Error:" line, so this is the caller's own
            # response format (an [out:xml] query, say), not a refusal.
            raise StageError("unexpected overpass response format "
                             "(expected pretty-printed [out:json] output)")
        depth = 0
        buffered_lines = []
        for line in f:
            read += len(line)
            stripped_line = line.strip()
            if depth == 0:
                if stripped_line.startswith(b"{"):
                    depth = brace_delta(stripped_line)
                    buffered_lines = [stripped_line]
                    if depth:
                        continue
                    element_bytes = stripped_line.rstrip(b",")
                elif stripped_line.startswith(b"]"):
                    break
                else:
                    continue
            else:
                buffered_lines.append(stripped_line)
                depth += brace_delta(stripped_line)
                if depth > 0:
                    continue
                element_bytes = b"".join(buffered_lines).rstrip(b",")
            try:
                element = json.loads(element_bytes)
            except ValueError:
                counts["skipped"] += 1
                continue

            kind = element.get("type")
            tags = element.get("tags") or {}
            member_nodes = ()
            if kind == "way" and element.get("geometry"):
                coordinates = [[p["lon"], p["lat"]] for p in element["geometry"]]
                # ponytail: closure by coordinate, not node id as osmtogeojson
                # does -- out geom carries no ids. Degenerate 3-coord rings stay
                # LineStrings here; the >3 guard also protects the ring math.
                closed = (len(coordinates) > 3
                          and coordinates[0] == coordinates[-1]
                          and is_area(tags))
                geometry = ({"type": "Polygon", "coordinates": [coordinates]}
                            if closed
                            else {"type": "LineString",
                                  "coordinates": coordinates})
                counts["ways"] += 1
            elif kind == "node" and "lat" in element:
                coordinates = [[element["lon"], element["lat"]]]
                geometry = {"type": "Point", "coordinates": coordinates[0]}
                counts["nodes"] += 1
            elif kind == "relation":
                assembled = assemble_relation(element)
                if not assembled:
                    counts["relationsSkipped"] += 1
                    continue
                geometry, coordinates, member_nodes = assembled
                counts["relations"] += 1
            else:
                counts["skipped"] += 1
                continue

            geometry_type = geometry["type"]
            if geometry_type == "Point":
                mix["points"] += 1
                point_positions.extend(coordinates[0])
            elif geometry_type == "LineString":
                mix["lines"] += 1
                mix["lineKm"] += line_length_m(coordinates) / 1000.0
            else:
                mix["areas"] += 1
                area_positions.extend(coordinates[0])
                mix["areaKm2"] += polygons_area_m2(
                    geometry["coordinates"] if geometry_type == "MultiPolygon"
                    else [geometry["coordinates"]]) / 1e6

            for lon, lat in coordinates:
                if lon < bbox[0]:
                    bbox[0] = lon
                if lat < bbox[1]:
                    bbox[1] = lat
                if lon > bbox[2]:
                    bbox[2] = lon
                if lat > bbox[3]:
                    bbox[3] = lat

            user = element.get("user")
            if user:
                editors.add(user)
            if element.get("changeset"):
                changesets.add(element["changeset"])
            version_sum += element.get("version") or 0

            timestamp_iso = element.get("timestamp") or ""
            timestamp = 0
            if timestamp_iso:
                timestamp = int(datetime.datetime.fromisoformat(
                    timestamp_iso.replace("Z", "+00:00")).timestamp())
                age = now - timestamp
                dated += 1
                age_sum += age
                oldest = timestamp if oldest is None or timestamp < oldest else oldest
                newest = timestamp if newest is None or timestamp > newest else newest
                edit_bands[sum(age > band for band in BANDS)] += 1
                if age <= BANDS[0]:
                    recent_edits += 1
                    if user:
                        recent_editors.add(user)
                    if element.get("changeset"):
                        recent_changesets.add(element["changeset"])
                if age > BANDS[2]:
                    stale += 1
                if age <= BANDS[1]:
                    fresh += 1
                if user and timestamp > mapper_latest.get(user, 0):
                    mapper_latest[user] = timestamp

            if age_bands is not None:
                if timestamp:
                    age_bands[sum((now - timestamp) > band
                                  for band in age_band_seconds)] += 1
                else:
                    age_bands[-1] += 1

            for key in tags:
                tag_counts[key] = tag_counts.get(key, 0) + 1

            for key in filter_keys:
                raw_value = tags.get(key)
                if raw_value is None:
                    dim_missing[key] += 1
                    continue
                # ";"-split into separate buckets (vending=drinks;food); quirk
                # kept on purpose: all-empty tokens fall back to the raw value
                tokens = [t for t in (p.strip() for p in raw_value.split(";"))
                          if t] or [raw_value]
                for value in tokens:
                    lower = value.lower()
                    key_counts = dim_counts[key]
                    key_counts[lower] = key_counts.get(lower, 0) + 1
                    variants = dim_casing[key].setdefault(lower, {})
                    variants[value] = variants.get(value, 0) + 1

            properties = dict(tags)
            properties["@id"] = "%s/%s" % (kind, element["id"])
            properties["_ts"] = timestamp  # numeric: a string breaks MapLibre `step`
            if keep_meta:
                # Editor metadata rides in the nd-geojson only -- the bake
                # excludes these keys from tiles (bake.py) so archives stay lean
                for meta_key in ("user", "uid", "version", "changeset"):
                    if element.get(meta_key) is not None:
                        properties["@" + meta_key] = element[meta_key]
                if timestamp_iso:
                    properties["@timestamp"] = timestamp_iso
            out.write(json.dumps({"type": "Feature", "properties": properties,
                                  "geometry": geometry},
                                 separators=(",", ":")) + "\n")
            for ref, lon, lat in member_nodes:  # bare Points, osmtogeojson parity
                counts["nodes"] += 1
                mix["points"] += 1
                point_positions.extend((lon, lat))
                if age_bands is not None:  # undated by construction
                    age_bands[-1] += 1
                for key in filter_keys:  # tagless, so missing for every dimension
                    dim_missing[key] += 1
                out.write(json.dumps(
                    {"type": "Feature",
                     "properties": {"@id": "node/%s" % ref, "_ts": 0},
                     "geometry": {"type": "Point", "coordinates": [lon, lat]}},
                    separators=(",", ":")) + "\n")
            if tick:
                tick(features=counts["nodes"] + counts["ways"] + counts["relations"],
                     bytes=read, total=total, pct=round(100.0 * read / total, 1))

    features = counts["nodes"] + counts["ways"] + counts["relations"]
    mix["pointsPerKm2"] = round(local_density_per_km2(point_positions), 2)
    mix["areasPerKm2"] = round(local_density_per_km2(area_positions), 2)
    mix["cellOverlap"] = cell_overlap(point_positions + area_positions)
    mapper_bands = [0, 0, 0, 0]
    for timestamp in mapper_latest.values():
        mapper_bands[sum((now - timestamp) > band for band in BANDS)] += 1
    pct = (lambda n: round(100.0 * n / features, 2)) if features else (lambda n: 0.0)
    return {
        "schemaVersion": 1,  # cross-repo contract: bump on removals/meaning changes
        "recencyBandsDays": [band // DAY for band in BANDS],
        "features": features,
        **counts,
        "editorsCount": len(editors),
        "changesetsCount": len(changesets),
        "elementVersionsCount": version_sum,
        "oldestElement": iso(oldest),
        "mostRecentElement": iso(newest),
        "averageElementAge": round(age_sum / dated / DAY, 2) if dated else None,
        "averageElementVersion": round(version_sum / features, 2) if features else None,
        "recentActivity": {"elementsEdited": recent_edits,
                           "changesets": len(recent_changesets),
                           "editors": len(recent_editors)},
        "qualityMetrics": {"staleElementsCount": stale,
                           "recentlyUpdatedElementsCount": fresh,
                           "staleElementsPercentage": pct(stale),
                           "recentlyUpdatedElementsPercentage": pct(fresh)},
        "editRecencyBands": edit_bands,
        "mapperRecencyBands": mapper_bands,
        # Only when requested: len(ageBandsDays)+1 per-feature counts
        **({"ageBands": age_bands} if age_bands is not None else {}),
        "tagCounts": [{"key": k, "count": c} for k, c in
                      sorted(tag_counts.items(), key=lambda kv: -kv[1])],
        "filterDimensions": [
            tag_dimension(k, dim_counts[k], dim_casing[k], dim_missing[k])
            for k in filter_keys],
        "geometryMix": mix,
        "bbox": bbox if features else None,
        "seconds": round(time.time() - started_clock, 1),
        "peakRssMB": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // (1024 * 1024),
    }


def flat_properties(nd_properties: dict) -> dict:
    """osmtogeojson's flat properties: meta, then tags over it, then `id`."""
    properties = {key[1:]: nd_properties[key] for key in META_KEYS
                  if key in nd_properties}
    properties.update(
        (key, value) for key, value in nd_properties.items()
        if key not in META_KEYS and key not in ("@id", "_ts"))
    properties["id"] = nd_properties["@id"]
    return properties


def write_geojson(ndjson_path: str, output_path: str) -> None:
    """data.ndjson -> one GeoJSON FeatureCollection, a line at a time."""
    temp_path = output_path + ".tmp"
    with open(ndjson_path, encoding="utf-8") as source, \
            open(temp_path, "w", encoding="utf-8") as out:
        out.write('{"type":"FeatureCollection","features":[\n')
        separator = ""
        for line in source:
            if not line.strip():
                continue
            feature = json.loads(line)
            properties = flat_properties(feature["properties"])
            out.write(separator + json.dumps(
                {"type": "Feature", "id": properties["id"],
                 "properties": properties, "geometry": feature["geometry"]},
                separators=(",", ":")))
            separator = ",\n"
        out.write("\n]}\n")
    os.replace(temp_path, output_path)


def iso(timestamp: int | None) -> str | None:
    if not timestamp:
        return None
    return datetime.datetime.fromtimestamp(
        timestamp, datetime.timezone.utc).isoformat().replace("+00:00", "Z")
