"""The gpkg download format: data.ndjson -> data.gpkg, an OGC GeoPackage 1.3
written with sqlite3 and struct, no GDAL.

One feature table per geometry type present: `points` (POINT), `lines`
(LINESTRING), `polygons` (MULTIPOLYGON, a Polygon is promoted), all
EPSG:4326. Columns are `fid`, `geom`, then the flat properties of the geojson
format (`id`, meta keys, one TEXT column per tag key), INTEGER where every
value in the layer is one.

Two passes over the nd-geojson: the first collects each layer's keys and
bbox, the second inserts the rows in one transaction. Memory grows with
the number of distinct keys, not with features.

Ceilings: SQLite caps a table at 2000 columns and compares column names
case-insensitively. Keys past the cap (least frequent first), keys that
collide case-insensitively with a more frequent key or with `fid`, `geom`,
`other_tags`, and keys SQLite cannot name (empty, NUL) go into one
`other_tags` TEXT column as a JSON object, only in layers that need it.
No R-tree spatial index: readers fall back to a full scan.
"""
import json
import os
import sqlite3
import struct

from convert import flat_properties

LAYERS = {"Point": "points", "LineString": "lines",
          "Polygon": "polygons", "MultiPolygon": "polygons"}
GEOMETRY_TYPE_NAMES = {"points": "POINT", "lines": "LINESTRING",
                       "polygons": "MULTIPOLYGON"}
RESERVED = ("fid", "geom", "other_tags")
MAX_COLUMNS = 2000
WGS84_WKT = (
    'GEOGCS["WGS 84",DATUM["WGS_1984",SPHEROID["WGS 84",6378137,298.257223563,'
    'AUTHORITY["EPSG","7030"]],AUTHORITY["EPSG","6326"]],PRIMEM["Greenwich",0,'
    'AUTHORITY["EPSG","8901"]],UNIT["degree",0.0174532925199433,'
    'AUTHORITY["EPSG","9122"]],AUTHORITY["EPSG","4326"]]')

SCHEMA = """
CREATE TABLE gpkg_spatial_ref_sys (
  srs_name TEXT NOT NULL, srs_id INTEGER PRIMARY KEY,
  organization TEXT NOT NULL, organization_coordsys_id INTEGER NOT NULL,
  definition TEXT NOT NULL, description TEXT);
CREATE TABLE gpkg_contents (
  table_name TEXT NOT NULL PRIMARY KEY, data_type TEXT NOT NULL,
  identifier TEXT UNIQUE, description TEXT DEFAULT '',
  last_change DATETIME NOT NULL
    DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  min_x DOUBLE, min_y DOUBLE, max_x DOUBLE, max_y DOUBLE, srs_id INTEGER,
  CONSTRAINT fk_gc_r_srs_id FOREIGN KEY (srs_id)
    REFERENCES gpkg_spatial_ref_sys(srs_id));
CREATE TABLE gpkg_geometry_columns (
  table_name TEXT NOT NULL, column_name TEXT NOT NULL,
  geometry_type_name TEXT NOT NULL, srs_id INTEGER NOT NULL,
  z TINYINT NOT NULL, m TINYINT NOT NULL,
  CONSTRAINT pk_geom_cols PRIMARY KEY (table_name, column_name),
  CONSTRAINT uk_gc_table_name UNIQUE (table_name),
  CONSTRAINT fk_gc_tn FOREIGN KEY (table_name)
    REFERENCES gpkg_contents(table_name),
  CONSTRAINT fk_gc_srs FOREIGN KEY (srs_id)
    REFERENCES gpkg_spatial_ref_sys (srs_id));
INSERT INTO gpkg_spatial_ref_sys VALUES
  ('Undefined cartesian SRS', -1, 'NONE', -1, 'undefined',
   'undefined cartesian coordinate reference system'),
  ('Undefined geographic SRS', 0, 'NONE', 0, 'undefined',
   'undefined geographic coordinate reference system');
"""


def quote(name: str) -> str:
    return '"%s"' % name.replace('"', '""')


def features(ndjson_path: str):
    with open(ndjson_path, encoding="utf-8") as source:
        for line in source:
            if line.strip():
                feature = json.loads(line)
                yield (LAYERS[feature["geometry"]["type"]],
                       flat_properties(feature["properties"]),
                       feature["geometry"])


def positions(geometry: dict):
    coordinates = geometry["coordinates"]
    kind = geometry["type"]
    if kind == "Point":
        return [coordinates]
    if kind == "LineString":
        return coordinates
    if kind == "Polygon":
        return [p for ring in coordinates for p in ring]
    return [p for polygon in coordinates for ring in polygon for p in ring]


def envelope(points) -> tuple:
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return min(xs), max(xs), min(ys), max(ys)


def ring_wkb(ring) -> bytes:
    return struct.pack("<I", len(ring)) + b"".join(
        struct.pack("<dd", x, y) for x, y, *_ in ring)


def polygon_wkb(rings) -> bytes:
    return struct.pack("<BII", 1, 3, len(rings)) + b"".join(
        ring_wkb(ring) for ring in rings)


def wkb(geometry: dict) -> bytes:
    """Little-endian 2D WKB; a Polygon stays a Polygon."""
    coordinates = geometry["coordinates"]
    kind = geometry["type"]
    if kind == "Point":
        return struct.pack("<BIdd", 1, 1, coordinates[0], coordinates[1])
    if kind == "LineString":
        return struct.pack("<BI", 1, 2) + ring_wkb(coordinates)
    if kind == "Polygon":
        return polygon_wkb(coordinates)
    return struct.pack("<BII", 1, 6, len(coordinates)) + b"".join(
        polygon_wkb(polygon) for polygon in coordinates)


def geometry_blob(geometry: dict) -> bytes:
    """GeoPackage binary: little-endian header with an xy envelope, then WKB,
    a Polygon promoted to a one-part MultiPolygon."""
    if geometry["type"] == "Polygon":
        geometry = {"type": "MultiPolygon",
                    "coordinates": [geometry["coordinates"]]}
    return (b"GP" + struct.pack("<BBi4d", 0, 0b011, 4326,
                                *envelope(positions(geometry)))
            + wkb(geometry))


def choose_columns(key_stats: dict, reserved: tuple = RESERVED,
                   leading: tuple = ("id",)) -> list:
    """[(key, every value an int?)] in table order: the leading keys present
    in their order, then by frequency, at most MAX_COLUMNS with reserved."""
    taken = set(reserved)
    columns = []
    for key in sorted(key_stats, key=lambda k: (
            leading.index(k) if k in leading else len(leading),
            -key_stats[k][0], k)):
        if len(columns) >= MAX_COLUMNS - len(reserved):
            break
        if not key or "\x00" in key or key.lower() in taken:
            continue
        taken.add(key.lower())
        columns.append((key, key_stats[key][1]))
    return columns


def write_gpkg(ndjson_path: str, output_path: str) -> None:
    layers = {}
    for layer, properties, geometry in features(ndjson_path):
        key_stats, bbox = layers.setdefault(layer, ({}, [180, 90, -180, -90]))
        for key, value in properties.items():
            count, all_int = key_stats.get(key, (0, True))
            key_stats[key] = (count + 1, all_int and type(value) is int)
        min_x, max_x, min_y, max_y = envelope(positions(geometry))
        bbox[:] = (min(bbox[0], min_x), min(bbox[1], min_y),
                   max(bbox[2], max_x), max(bbox[3], max_y))

    temp_path = output_path + ".tmp"
    if os.path.exists(temp_path):
        os.remove(temp_path)
    connection = sqlite3.connect(temp_path)
    try:
        connection.execute("PRAGMA application_id = %d"
                           % int.from_bytes(b"GPKG", "big"))
        connection.execute("PRAGMA user_version = 10300")
        connection.execute("PRAGMA journal_mode = OFF")
        connection.executescript(SCHEMA)
        connection.execute(
            "INSERT INTO gpkg_spatial_ref_sys VALUES "
            "('WGS 84 geodetic', 4326, 'EPSG', 4326, ?, "
            "'longitude/latitude coordinates in decimal degrees on the WGS 84 "
            "spheroid')", (WGS84_WKT,))
        columns_by_layer = {}
        for layer, (key_stats, bbox) in layers.items():
            columns = choose_columns(key_stats)
            overflow = len(columns) < len(key_stats)
            columns_by_layer[layer] = (columns, overflow)
            definitions = ["fid INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL",
                           "geom " + GEOMETRY_TYPE_NAMES[layer]]
            definitions += ["%s %s" % (quote(key),
                                       "INTEGER" if is_int else "TEXT")
                            for key, is_int in columns]
            if overflow:
                definitions.append("other_tags TEXT")
            connection.execute("CREATE TABLE %s (%s)"
                               % (layer, ", ".join(definitions)))
            connection.execute(
                "INSERT INTO gpkg_contents (table_name, data_type, identifier,"
                " min_x, min_y, max_x, max_y, srs_id)"
                " VALUES (?, 'features', ?, ?, ?, ?, ?, 4326)",
                (layer, layer, *bbox))
            connection.execute(
                "INSERT INTO gpkg_geometry_columns VALUES (?, 'geom', ?, 4326,"
                " 0, 0)", (layer, GEOMETRY_TYPE_NAMES[layer]))

        statements = {}
        for layer, (columns, overflow) in columns_by_layer.items():
            names = ["geom"] + [quote(key) for key, _ in columns]
            names += ["other_tags"] if overflow else []
            statements[layer] = "INSERT INTO %s (%s) VALUES (%s)" % (
                layer, ", ".join(names), ", ".join("?" * len(names)))
        for layer, properties, geometry in features(ndjson_path):
            columns, overflow = columns_by_layer[layer]
            row = [geometry_blob(geometry)]
            row += [properties.pop(key, None) for key, _ in columns]
            if overflow:
                row.append(json.dumps(properties, ensure_ascii=False)
                           if properties else None)
            connection.execute(statements[layer], row)
        connection.commit()
    finally:
        connection.close()
    os.replace(temp_path, output_path)
