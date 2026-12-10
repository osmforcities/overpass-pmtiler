"""The Shapefile download format: data.ndjson to flat attribute tables in
two streaming passes, columns first, then rows.

Columns are osmtogeojson's flat properties, as in data.geojson: `id`, the
meta keys a keepMeta job carries, the job's filterableTags, then every
other key, most frequent first, ties by key; each layer has only the
columns some of its features carry.

Shapefile ceilings: one shapefile per geometry type (point, line,
polygon); 255 fields, the least frequent keys past that dropped; values
cut to 254 bytes; a .shp past 4 GB fails the job (32-bit offsets).
"""
import csv
import io
import json
import os
import re
import struct
import tempfile
import time
import zipfile
from collections import Counter

from config import MAX_FILTER_KEYS, META_KEYS
from convert import flat_properties

META_COLUMNS = tuple(key[1:] for key in META_KEYS)
MAX_DBF_FIELDS = 255
assert 1 + len(META_KEYS) + MAX_FILTER_KEYS <= MAX_DBF_FIELDS
MAX_DBF_VALUE = 254
SHAPE_TYPES = {"Point": 1, "LineString": 3, "Polygon": 5, "MultiPolygon": 5}
LAYER_NAMES = {1: "data_point", 3: "data_line", 5: "data_polygon"}
WGS84_PRJ = ('GEOGCS["GCS_WGS_1984",DATUM["D_WGS_1984",'
             'SPHEROID["WGS_1984",6378137.0,298.257223563]],'
             'PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]]')


def read_features(ndjson_path: str):
    with open(ndjson_path, encoding="utf-8") as source:
        for line in source:
            if line.strip():
                feature = json.loads(line)
                yield flat_properties(feature["properties"]), feature["geometry"]


def write_shapefile(ndjson_path: str, output_path: str,
                    filter_keys: list = ()) -> None:
    """A zip with one shapefile set per geometry type present, plus
    fields.txt mapping each DBF field name to its OSM key."""
    widths, records, frequency = {}, Counter(), Counter()
    for properties, geometry in read_features(ndjson_path):
        shape_type = SHAPE_TYPES[geometry["type"]]
        records[shape_type] += 1
        frequency.update(properties.keys())
        layer_widths = widths.setdefault(shape_type, {})
        for key, value in properties.items():
            layer_widths[key] = max(layer_widths.get(key, 1),
                                    len(dbf_value(value)))
    leading = [key for key in dict.fromkeys(
        ("id",) + META_COLUMNS + tuple(filter_keys)) if key in frequency]
    rest = sorted(frequency.keys() - set(leading),
                  key=lambda key: (-frequency[key], key))
    columns = (leading + rest)[:MAX_DBF_FIELDS]
    layer_columns = {shape_type: [key for key in columns
                                  if key in widths[shape_type]]
                     for shape_type in records}
    field_names = short_names(columns)

    work_dir = os.path.dirname(output_path)
    with tempfile.TemporaryDirectory(dir=work_dir) as scratch:
        layers = {shape_type: ShapefileLayer(
            os.path.join(scratch, LAYER_NAMES[shape_type]), shape_type,
            records[shape_type],
            [(key, field_names[key], widths[shape_type][key])
             for key in layer_columns[shape_type]])
            for shape_type in sorted(records)}
        for properties, geometry in read_features(ndjson_path):
            layers[SHAPE_TYPES[geometry["type"]]].write(properties, geometry)
        temp_path = output_path + ".tmp"
        with zipfile.ZipFile(temp_path, "w", zipfile.ZIP_DEFLATED) as archive:
            for layer in layers.values():
                layer.close()
                for extension in (".shp", ".shx", ".dbf"):
                    archive.write(layer.base + extension,
                                  os.path.basename(layer.base) + extension)
                archive.writestr(os.path.basename(layer.base) + ".prj",
                                 WGS84_PRJ)
                archive.writestr(os.path.basename(layer.base) + ".cpg",
                                 "UTF-8")
            archive.writestr("fields.txt", fields_text(field_names))
    os.replace(temp_path, output_path)


def dbf_value(value) -> bytes:
    encoded = str(value).encode("utf-8")
    if len(encoded) <= MAX_DBF_VALUE:
        return encoded
    return encoded[:MAX_DBF_VALUE].decode("utf-8", "ignore").encode("utf-8")


def short_names(keys: list) -> dict:
    """OSM key -> unique DBF field name: ASCII, at most 10 characters,
    unique ignoring case (DBF readers compare names case-blind)."""
    taken, names = set(), {}
    for key in keys:
        base = re.sub(r"[^A-Za-z0-9_]", "_", key)[:10] or "_"
        name, number = base, 0
        while name.upper() in taken:
            number += 1
            suffix = "_%d" % number
            name = base[:10 - len(suffix)] + suffix
        taken.add(name.upper())
        names[key] = name
    return names


def fields_text(field_names: dict) -> str:
    text = io.StringIO()
    writer = csv.writer(text, dialect="excel-tab")
    writer.writerow(["field", "key"])
    writer.writerows([name, key] for key, name in field_names.items())
    return text.getvalue()


class ShapefileLayer:
    """One .shp/.shx/.dbf set; headers are rewritten on close, once the
    file length and bounding box are known."""

    def __init__(self, base: str, shape_type: int, records: int,
                 fields: list):
        self.base, self.shape_type, self.fields = base, shape_type, fields
        self.shp = open(base + ".shp", "wb")
        self.shx = open(base + ".shx", "wb")
        self.dbf = open(base + ".dbf", "wb")
        self.shp.write(bytes(100))
        self.shx.write(bytes(100))
        self.number = 0
        self.bbox = [float("inf"), float("inf"), -float("inf"), -float("inf")]
        today = time.gmtime()
        self.dbf.write(struct.pack(
            "<4BIHH20x", 3, today.tm_year - 1900, today.tm_mon, today.tm_mday,
            records, 33 + 32 * len(fields),
            1 + sum(width for _, _, width in fields)))
        for _, name, width in fields:
            self.dbf.write(struct.pack("<11sc4xBB14x", name.encode("ascii"),
                                       b"C", width, 0))
        self.dbf.write(b"\r")

    def write(self, properties: dict, geometry: dict) -> None:
        parts = shape_parts(geometry)
        points = [point for part in parts for point in part]
        xs = [x for x, _ in points]
        ys = [y for _, y in points]
        box = (min(xs), min(ys), max(xs), max(ys))
        self.bbox = [min(self.bbox[0], box[0]), min(self.bbox[1], box[1]),
                     max(self.bbox[2], box[2]), max(self.bbox[3], box[3])]
        if self.shape_type == 1:
            content = struct.pack("<i2d", 1, *points[0])
        else:
            starts, start = [], 0
            for part in parts:
                starts.append(start)
                start += len(part)
            content = struct.pack(
                "<i4d2i%di%dd" % (len(parts), 2 * len(points)),
                self.shape_type, *box, len(parts), len(points), *starts,
                *(value for point in points for value in point))
        self.number += 1
        self.shx.write(struct.pack(">2i", self.shp.tell() // 2,
                                   len(content) // 2))
        self.shp.write(struct.pack(">2i", self.number, len(content) // 2))
        self.shp.write(content)
        self.dbf.write(b" " + b"".join(
            dbf_value(properties.get(key, "")).ljust(width, b" ")
            for key, _, width in self.fields))

    def close(self) -> None:
        for handle in (self.shp, self.shx):
            length = handle.tell()
            handle.seek(0)
            handle.write(struct.pack(">7i", 9994, 0, 0, 0, 0, 0, length // 2))
            handle.write(struct.pack("<2i8d", 1000, self.shape_type,
                                     *self.bbox, 0, 0, 0, 0))
            handle.close()
        self.dbf.write(b"\x1a")
        self.dbf.close()


def shape_parts(geometry: dict) -> list:
    """Point lists per shapefile part; polygon outer rings clockwise,
    holes counter-clockwise (the shapefile spec, the reverse of RFC 7946)."""
    kind, coordinates = geometry["type"], geometry["coordinates"]
    if kind == "Point":
        return [[coordinates]]
    if kind == "LineString":
        return [coordinates]
    polygons = [coordinates] if kind == "Polygon" else coordinates
    return [orient(ring, clockwise=index == 0)
            for polygon in polygons for index, ring in enumerate(polygon)]


def orient(ring: list, clockwise: bool) -> list:
    doubled_area = sum(x0 * y1 - x1 * y0
                       for (x0, y0), (x1, y1) in zip(ring, ring[1:]))
    return ring if (doubled_area < 0) == clockwise else ring[::-1]
