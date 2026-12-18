"""The geoparquet download format: data.ndjson -> data.parquet, GeoParquet
1.1 written with struct and gzip, no Arrow, GDAL or DuckDB.

One file, one row per feature, mixed geometry types. Columns: `id`, the
meta keys present in fixed order, `geometry` (2D WKB), `bbox` (the 1.1
covering: a struct of xmin/ymin/xmax/ymax with min/max statistics), one
column per tag key by frequency (INT64 where every value is an integer,
else UTF-8), then `other_tags` (a JSON object) only when some key got no
column. Keys go to `other_tags` by the gpkg rule: empty, NUL-holding,
equal ignoring case to a more frequent key or to `geometry`, `bbox`,
`other_tags`, or past 2000 columns. CRS omitted, so OGC:CRS84.

Rows are Hilbert-sorted by bbox centre over the dataset bbox, in row groups
of 10k, so a reader can skip row groups by bbox and stream one at a time.
Parquet 1.0 data pages, PLAIN values, RLE definition levels, one page per
column chunk; zstd on Python 3.14+, else gzip.

Two passes over the nd-geojson: a sequential scan for key stats, bbox and
each feature's byte offset and centre, then reads in Hilbert order by seek.
Memory: about 60 MB of RSS per 1M features, in flat arrays (byte offset,
centre, 32-bit sort key and index per feature), plus one row group of
features. Columns
are capped at 2000 for readers, which hold a row group's columns at once.
"""
import gzip
import json
import os
import struct
from array import array

from config import META_KEYS
from convert import flat_properties
from gpkg import choose_columns, envelope, positions, wkb

try:
    from compression import zstd
    CODEC, compress = 6, zstd.compress
except ImportError:
    CODEC = 2

    def compress(data: bytes) -> bytes:
        return gzip.compress(data, mtime=0)

LEADING = ("id",) + tuple(key[1:] for key in META_KEYS)
RESERVED = ("geometry", "bbox", "other_tags")
BBOX = ("xmin", "ymin", "xmax", "ymax")
ROW_GROUP_SIZE = 10000
HILBERT_ORDER = 16
INT64, DOUBLE, BYTE_ARRAY = 2, 5, 6
PLAIN, RLE = 0, 3
I32, I64, BINARY, LIST, STRUCT = 5, 6, 8, 9, 12


def write_geoparquet(ndjson_path: str, output_path: str) -> None:
    key_stats, types = {}, set()
    dataset_bbox = [180.0, 90.0, -180.0, -90.0]
    offsets, centre_x, centre_y = array("Q"), array("d"), array("d")
    with open(ndjson_path, "rb") as source:
        offset = 0
        for line in source:
            if line.strip():
                feature = json.loads(line)
                for key, value in flat_properties(
                        feature["properties"]).items():
                    count, all_int = key_stats.get(key, (0, True))
                    key_stats[key] = (count + 1, all_int and type(value) is int)
                types.add(feature["geometry"]["type"])
                min_x, max_x, min_y, max_y = envelope(
                    positions(feature["geometry"]))
                dataset_bbox[:] = (
                    min(dataset_bbox[0], min_x), min(dataset_bbox[1], min_y),
                    max(dataset_bbox[2], max_x), max(dataset_bbox[3], max_y))
                offsets.append(offset)
                centre_x.append((min_x + max_x) / 2)
                centre_y.append((min_y + max_y) / 2)
            offset += len(line)

    columns = choose_columns(key_stats, RESERVED, LEADING)
    overflow = len(columns) < len(key_stats)
    leaves = [((key,), INT64 if is_int else BYTE_ARRAY, True)
              for key, is_int in columns if key in LEADING]
    leaves.append((("geometry",), BYTE_ARRAY, False))
    leaves += [(("bbox", name), DOUBLE, False) for name in BBOX]
    leaves += [((key,), INT64 if is_int else BYTE_ARRAY, True)
               for key, is_int in columns if key not in LEADING]
    if overflow:
        leaves.append((("other_tags",), BYTE_ARRAY, True))
    column_keys = {key for key, _ in columns}

    order = radix_order(array("I", (
        hilbert_key(x, y, dataset_bbox) for x, y in zip(centre_x, centre_y))))
    del centre_x, centre_y

    temp_path = output_path + ".tmp"
    row_groups = []
    with open(ndjson_path, "rb") as source, open(temp_path, "wb") as out:
        out.write(b"PAR1")
        batch = []
        for index in order:
            source.seek(offsets[index])
            feature = json.loads(source.readline())
            properties = flat_properties(feature["properties"])
            min_x, max_x, min_y, max_y = envelope(
                positions(feature["geometry"]))
            row = {name: properties.pop(name) for name in list(properties)
                   if name in column_keys}
            row["geometry"] = wkb(feature["geometry"])
            row["bbox"] = (min_x, min_y, max_x, max_y)
            if overflow and properties:
                row["other_tags"] = json.dumps(properties, ensure_ascii=False)
            batch.append(row)
            if len(batch) == ROW_GROUP_SIZE:
                row_groups.append(write_row_group(out, leaves, batch))
                batch = []
        if batch:
            row_groups.append(write_row_group(out, leaves, batch))
        footer = file_metadata(leaves, row_groups, sum(
            group[2][2] for group in row_groups), geo_metadata(
                dataset_bbox, sorted(types)))
        out.write(footer + struct.pack("<I", len(footer)) + b"PAR1")
    os.replace(temp_path, output_path)


def radix_order(keys: array) -> array:
    """Indices of 32-bit keys in ascending, stable order: two 16-bit LSD
    counting passes over arrays, 12 bytes per feature."""
    order = array("I", range(len(keys)))
    for shift in (0, 16):
        starts = [0] * 0x10001
        for key in keys:
            starts[(key >> shift & 0xFFFF) + 1] += 1
        for digit in range(0x10000):
            starts[digit + 1] += starts[digit]
        placed = array("I", bytes(4 * len(keys)))
        for index in order:
            digit = keys[index] >> shift & 0xFFFF
            placed[starts[digit]] = index
            starts[digit] += 1
        order = placed
    return order


def hilbert_key(x: float, y: float, bbox: list) -> int:
    span = (1 << HILBERT_ORDER) - 1
    width = (bbox[2] - bbox[0]) or 1
    height = (bbox[3] - bbox[1]) or 1
    return hilbert(int((x - bbox[0]) / width * span),
                   int((y - bbox[1]) / height * span))


def hilbert(x: int, y: int, order: int = HILBERT_ORDER) -> int:
    n = 1 << order
    distance = 0
    s = n >> 1
    while s:
        rx = 1 if x & s else 0
        ry = 1 if y & s else 0
        distance += s * s * ((3 * rx) ^ ry)
        if not ry:
            if rx:
                x, y = n - 1 - x, n - 1 - y
            x, y = y, x
        s >>= 1
    return distance


def geo_metadata(bbox: list, types: list) -> dict:
    return {"version": "1.1.0", "primary_column": "geometry",
            "columns": {"geometry": {
                "encoding": "WKB", "geometry_types": types, "bbox": bbox,
                "covering": {"bbox": {name: ["bbox", name]
                                      for name in BBOX}}}}}


def write_row_group(out, leaves: list, rows: list) -> list:
    chunks, size = [], 0
    for path, physical, optional in leaves:
        if path[0] == "bbox":
            index = BBOX.index(path[1])
            values = [row["bbox"][index] for row in rows]
        else:
            values = [row.get(path[0]) for row in rows]
        chunk, chunk_size = write_column_chunk(
            out, list(path), physical, optional, values)
        chunks.append(chunk)
        size += chunk_size
    return [(1, LIST, (STRUCT, chunks)), (2, I64, size), (3, I64, len(rows))]


def write_column_chunk(out, path: list, physical: int, optional: bool,
                       values: list) -> tuple:
    present = [value for value in values if value is not None]
    raw = bytearray(rle_levels([value is not None for value in values])
                    if optional else b"")
    if physical == INT64:
        raw += struct.pack("<%dq" % len(present), *present)
    elif physical == DOUBLE:
        raw += struct.pack("<%dd" % len(present), *present)
    else:
        for value in present:
            if not isinstance(value, bytes):
                value = str(value).encode("utf-8")
            raw += struct.pack("<I", len(value)) + value
    page = compress(raw)
    header = thrift([(1, I32, 0), (2, I32, len(raw)), (3, I32, len(page)),
                     (5, STRUCT, [(1, I32, len(values)), (2, I32, PLAIN),
                                  (3, I32, RLE), (4, I32, RLE)])])
    offset = out.tell()
    out.write(header + page)
    statistics = None
    if physical == DOUBLE:
        maximum = struct.pack("<d", max(present))
        minimum = struct.pack("<d", min(present))
        # legacy max/min too: gpio and DuckDB's stats_min/stats_max read only those
        statistics = [(1, BINARY, maximum), (2, BINARY, minimum),
                      (3, I64, 0), (5, BINARY, maximum), (6, BINARY, minimum)]
    metadata = [(1, I32, physical), (2, LIST, (I32, [PLAIN, RLE])),
                (3, LIST, (BINARY, path)), (4, I32, CODEC),
                (5, I64, len(values)), (6, I64, len(header) + len(raw)),
                (7, I64, len(header) + len(page)), (9, I64, offset),
                (12, STRUCT, statistics)]
    return [(2, I64, offset), (3, STRUCT, metadata)], len(header) + len(page)


def rle_levels(present: list) -> bytes:
    """Definition levels, bit width 1, as RLE runs only."""
    out = bytearray()
    start = 0
    while start < len(present):
        end = start
        while end < len(present) and present[end] == present[start]:
            end += 1
        out += varint((end - start) << 1) + bytes([present[start]])
        start = end
    return struct.pack("<I", len(out)) + bytes(out)


def file_metadata(leaves: list, row_groups: list, rows: int,
                  geo: dict) -> bytes:
    def element(name, physical=None, optional=False, children=None,
                text=False):
        return [(1, I32, physical), (3, I32, 1 if optional else 0),
                (4, BINARY, name), (5, I32, children),
                (6, I32, 0 if text else None)]

    schema = [element("schema", children=len(leaves) - len(BBOX) + 1)]
    for path, physical, optional in leaves:
        if path == ("bbox", BBOX[0]):
            schema.append(element("bbox", children=len(BBOX)))
        schema.append(element(path[-1], physical, optional,
                              text=physical == BYTE_ARRAY
                              and path != ("geometry",)))
    return thrift([
        (1, I32, 1), (2, LIST, (STRUCT, schema)), (3, I64, rows),
        (4, LIST, (STRUCT, row_groups)),
        (5, LIST, (STRUCT, [[(1, BINARY, "geo"),
                             (2, BINARY, json.dumps(geo))]])),
        (6, BINARY, "overpass-pmtiler"),
        (7, LIST, (STRUCT, [[(1, STRUCT, [])]] * len(leaves)))])


def varint(n: int) -> bytes:
    out = bytearray()
    while n > 0x7F:
        out.append(n & 0x7F | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def thrift(fields: list) -> bytes:
    """Thrift compact-protocol struct from [(id, type, value)], ids
    ascending; a None value is left out."""
    out = bytearray()
    last = 0
    for field_id, kind, value in fields:
        if value is None:
            continue
        out += bytes([(field_id - last) << 4 | kind])
        last = field_id
        out += thrift_value(kind, value)
    return bytes(out + b"\x00")


def thrift_value(kind: int, value) -> bytes:
    if kind in (I32, I64):
        return varint((value << 1) ^ (value >> 63))
    if kind == BINARY:
        value = value.encode("utf-8") if isinstance(value, str) else value
        return varint(len(value)) + value
    if kind == STRUCT:
        return thrift(value)
    element_kind, items = value
    head = (bytes([len(items) << 4 | element_kind]) if len(items) < 15
            else bytes([0xF0 | element_kind]) + varint(len(items)))
    return head + b"".join(thrift_value(element_kind, item) for item in items)
