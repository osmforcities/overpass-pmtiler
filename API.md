# API

The integration surface. Everything a consumer must know is on this page;
anything not stated here is an implementation detail free to change.

## Endpoints

```
POST   /jobs      { id, query, maxsize?, timeout?, filterableTags?,
                    keepMeta?, ageBandsDays?, formats? }
                  -> 202 { id, state: "queued" }
                  -> 200 { id, state }        idempotent resubmit of a known id
                  -> 400 / 413                validation failures

GET    /status    -> { version, uptimeSeconds, queueDepth, jobStates,
                       spoolBytes, diskFreeBytes }
GET    /jobs      -> [ { id, state, startedAt, progress?, errorKind? } ]
                                                               newest first
GET    /jobs/:id  -> { id, state, startedAt,
                       progress?, error?, errorKind?, stats?,
                       formatErrors?, storeKeys? }
GET    /jobs/:id/output.pmtiles     the archive (Range supported)
GET    /jobs/:id/stats.json         dataset stats (schema below)
GET    /jobs/:id/data.ndjson        the nd-geojson the archive was baked from
GET    /jobs/:id/data.geojson       GeoJSON FeatureCollection, when requested
GET    /jobs/:id/data.gpkg          GeoPackage, when requested
GET    /jobs/:id/data.shp.zip       zipped Shapefiles, when requested
GET    /jobs/:id/data.parquet       GeoParquet, when requested
DELETE /jobs/:id  -> 200 { id, state: "deleted" }
                                    ack: outputs are deleted; aborts if running
GET    /          browser viewer (also /viewer.html): submit, watch, render
```

Every `GET` also answers `HEAD`. Errors are JSON `{ error }` with a
human-readable message: `400` validation (including a body that is not a
JSON object or a missing/invalid `Content-Length`), `413` body too large, `404`
unknown route, unknown job, an output not written yet
(`"output.pmtiles not ready (state baking)"`), a format output the job
did not request (`"data.geojson not requested"`), or a format output whose
writer failed (`"data.gpkg failed: OSError: disk full"`). Range requests take a
single range (a multi-range request gets the full body); an unsatisfiable
one gets `416` with `Content-Range: bytes */<size>`.

No auth: bind to localhost and only let trusted clients reach it.

`GET /status` is the ops snapshot the dashboard polls (and a monitoring
probe can too): `version` is `pmtiler/` plus the running release from
the `VERSION` file (e.g. `pmtiler/0.1.1`), `jobStates` counts jobs per
state, `queueDepth` is jobs waiting for the serial worker, `spoolBytes` is
the spool's current size on disk, `diskFreeBytes` the free space beside it.

## Request fields

- `id` — caller-supplied, `[A-Za-z0-9._-]{1,128}`, not `.` or `..`.
  POSTing an existing id returns its current state and never re-runs,
  so resubmits are free; the other fields of a resubmit are ignored.
- `query` — Overpass QL, at most 65536 characters (a request body over
  68 KiB is refused with `413`). Must produce JSON with inline
  geometry: `[out:json]` settings and `out geom` output statements.
- `maxsize` (bytes, ≤ 4 GiB) / `timeout` (s, ≤ 3600) — positive JSON integers (not floats, booleans or strings). When supplied, the
  service injects `[maxsize:]`/`[timeout:]` into the query's settings
  block, overriding any already present, and prepends `[out:json]` if the
  query has no settings block; when neither is supplied the query passes
  through unchanged.
- `filterableTags` — optional, up to 32 tag keys of 1 to 255 characters; selects the keys
  reported as `filterDimensions` in the stats and the tags z9-z13 tiles
  keep (see Archive contract).
- `keepMeta` — optional boolean. When true, `data.ndjson` features also
  carry `@user`, `@uid`, `@timestamp` (ISO string), `@version`,
  `@changeset` when the element has them. The archive is unaffected —
  the bake excludes these five keys from tiles, so `output.pmtiles` is
  byte-equivalent to a non-keepMeta job.
- `ageBandsDays` — optional, non-empty, strictly ascending list of up to 8
  integer day cutoffs (1–36500). Adds `ageBands` to the stats: per-FEATURE counts, one
  bucket per cutoff plus a final "older" bucket. Undated features
  (member nodes, timestamp-less elements) count in the final bucket —
  unlike `editRecencyBands`, which counts dated elements only.
- `formats` — optional list of extra download outputs, each written from
  `data.ndjson` during converting. An unknown value is a `400`; without
  `formats` the outputs are unchanged. Accepted values:
  - `geojson` → `data.geojson`, one FeatureCollection with
    osmtogeojson's flat properties: the raw OSM tags, plus `id`
    (`"way/123"`, also the feature's top-level `id`), plus, for a
    `keepMeta` job, `user`, `uid`, `timestamp`, `version`, `changeset`.
    `_ts` is dropped. A tag sharing a meta key's name wins over the
    meta value; `id` wins over both.
  - `gpkg` → `data.gpkg`, an OGC GeoPackage 1.3 in EPSG:4326 with one
    feature table per geometry type present: `points` (`POINT`), `lines`
    (`LINESTRING`), `polygons` (`MULTIPOLYGON`; a Polygon is stored as a
    one-part MultiPolygon). Columns: `fid`, `geom`, then the `geojson`
    properties, one column per key (`INTEGER` when every value in the
    table is an integer, else `TEXT`), ordered `id` first, then by how
    many features carry the key. Keys past SQLite's 2000-column limit,
    keys equal ignoring case to a more frequent key or to `fid`, `geom`
    or `other_tags`, and empty or NUL-holding keys go into an
    `other_tags` JSON object column, present only in a table that needs
    it. No spatial index.
  - `shapefile` → `data.shp.zip`, one shapefile per geometry type
    present: `data_point` (Point), `data_line` (LineString),
    `data_polygon` (Polygon and MultiPolygon), each `.shp`, `.shx`,
    `.dbf`, a WGS84 `.prj` and a `.cpg` (`UTF-8`). Fields, in this
    order: `id`, the meta keys, the job's `filterableTags` in job order,
    then every other key, most frequent across the job first, ties by
    key. A shapefile holds only the fields at least one of its features
    has. Past 255 fields the least frequent keys are left out, with no
    catch-all field; `geojson` and `gpkg` carry every tag. Every field is
    text (`C`). Field names are the key with every character outside
    `A-Z a-z 0-9 _` replaced by `_`, cut to 10 characters, and given a
    `_1`, `_2`… suffix when that collides (ignoring case) with an
    earlier key in that order, so the same key has the same name in
    every shapefile. `fields.txt`, tab-separated with a `field`/`key`
    header, maps each field name to its key. Values are cut to 254
    bytes on a UTF-8 character boundary.
  - `geoparquet` → `data.parquet`, one GeoParquet 1.1 file, one row per
    feature, all geometry types mixed, CRS OGC:CRS84 (lon/lat). Columns,
    in this order: `id`, the meta keys present (`user`, `uid`,
    `timestamp`, `version`, `changeset`); `geometry`, 2D WKB (a Polygon
    stays a Polygon); `bbox`, a struct of `xmin`, `ymin`, `xmax`, `ymax`
    doubles declared as the 1.1 bbox covering, with min/max statistics
    per row group; one column per other key, most frequent first, ties
    by key; `other_tags`. A key's column is INT64 when every value is an
    integer, else a UTF-8 string (`timestamp` stays the ISO string).
    `other_tags` is a JSON object string holding the keys that got no
    column, by the `gpkg` rule with `geometry`, `bbox` and `other_tags`
    reserved, and is present only when some key needs it. Rows are
    sorted along a Hilbert curve by bbox centre, in row groups of 10,000,
    so a reader can skip row groups by bbox and stream one at a time.
    Pages are gzip-compressed (zstd when the service runs on Python
    3.14+). Opens in DuckDB, pyarrow and GDAL builds with the Parquet
    driver, which some distro GDAL builds leave out.

## Job lifecycle

States: `queued → fetching → converting → baking → done`, or `failed`.

- `progress` appears only while a stage runs and is cleared on every state
  change: `{stage, bytes}` while fetching (no total — Overpass answers
  chunked), `{stage, features, bytes, total, pct}` while converting,
  `{stage, pct}` while baking. Poll it; nothing is pushed.
- Outputs appear as their stage finishes: `stats.json`, `data.ndjson` and
  the requested `formats` outputs after converting, `output.pmtiles` after
  baking. `done` guarantees `output.pmtiles`, `stats.json` and
  `data.ndjson`; a requested format may be missing instead (see
  `formatErrors` below). An output not yet written answers `404` "not
  ready"; a failed format answers `404` "failed".
- A requested format that fails to write does not fail the job: its
  output is left out, the job goes on to bake and can still end `done`.
  `formatErrors` maps each failed format name to its error text
  (`{"gpkg": "OSError: disk full"}`); it is absent when every format was
  written.
- `failed` carries the Overpass (or stage) error text in `error`. When a
  fetch-stage failure is recognizably an over-the-ceiling refusal
  (areas-dispatcher refusal or `[maxsize:]` out-of-memory),
  `errorKind: "too_large"` is also set — permanent for that query, do not
  retry. A failure without `errorKind` is unclassified and may be
  transient. An Overpass `429` (rate limit) or `504` (server busy) never
  classifies, whatever its text.
- A query that matches nothing fails after converting with
  `error: "query matched no elements"`; its empty `stats` are kept.
- The archive's max zoom is guessed from feature density. Input whose
  features all sit on one location (a single node, or nodes stacked on one
  spot) has no density to guess from and bakes at a fixed max zoom 14;
  `baking` progress restarts from 0 for that second pass.
- Every archive gets a further pass that keeps every feature: z9-z13 and
  z14+ for an archive reaching z14 (see Archive contract), every zoom
  otherwise. One or more passes follow per zoom that has to be thinned:
  `baking` progress restarts from 0 for each, then holds while the
  archive is assembled.
- With a store set (see Store), a job uploads its outputs at the end of
  `baking`, after the archive is built, and only then turns `done`. An
  upload failure, including a missing `rclone`, fails the job with
  `error` starting `rclone: ` and no `storeKeys`.
- `DELETE` aborts a running job (the stage unwinds at its next progress
  write; a mid-bake abort kills tippecanoe) and immediately re-POSTing the
  same id is safe.
- A restart re-queues any interrupted job FIFO and replays its stages from
  the start; outputs are rewritten, so replays are invisible to consumers.
- A sweep deletes jobs not written to for `PMTILER_MAX_AGE_DAYS` (default
  7) whether or not they were acked — pull outputs promptly. It runs at
  startup and after each job, not on a timer.

## Store

Optional. When `PMTILER_STORE` is set, every done job's outputs are
uploaded there with [rclone](https://rclone.org), which must be on PATH.
Without it, outputs and responses are unchanged.

- `PMTILER_STORE` — an rclone remote path (`remote:bucket`) or a local
  directory. A remote is configured the rclone way, for example with
  `RCLONE_CONFIG_<NAME>_*` environment variables, which the service
  passes through to rclone.
- `PMTILER_STORE_PREFIX` — optional key prefix, leading and trailing `/`
  ignored.

Each output present when the job finishes (`output.pmtiles`,
`stats.json`, `data.ndjson` and the requested `formats` outputs) is
uploaded to the store key `<prefix>/<job id>/<output name>`
(`<job id>/<output name>` without a prefix). A done job lists them in
`GET /jobs/:id`:

```
"storeKeys": {
  "data.ndjson": "bakes/delft/data.ndjson",
  "output.pmtiles": "bakes/delft/output.pmtiles",
  "stats.json": "bakes/delft/stats.json"
}
```

`storeKeys` appears only on a done job of a service with a store set.
The outputs stay in the spool and on their routes as well. Objects are
uploaded with `Content-Disposition: attachment`, so a browser saves them
rather than opening them. Only HTTP object stores (S3 and compatible)
keep that header; a local directory store has nowhere to keep it. An
upload that fails part way leaves the objects it already wrote.

## Archive contract

- Single tile layer named `features`.
- Every feature's properties are its raw OSM tags (treat them as text when
  rendering — anyone can author them) plus `@id` (`"way/123"`) and `_ts`,
  a numeric epoch of the element's last edit (`0` for undated relation
  member nodes) — numeric so tile-side style expressions can bucket on it.
- Exception, archives whose max zoom is 14 or more: at z9-z13 features
  carry only the requested `filterableTags` keys, `@id` and `_ts`, with
  coarser geometry, so tiles keep many more features at city zooms. z0-z8
  and z14+ carry every tag. A consumer that needs all of a feature's tags
  reads them at z14+ (`@id` matches across zooms). Archives with a max
  zoom below 14 carry every tag at every zoom.
- Every zoom keeps every feature unless its largest tile is over the
  500 KB tile limit. Archives reaching z14 apply this from z9 up; their
  z0-z8 keep tippecanoe's default thinning. An over-limit zoom is
  thinned by one rate for the whole zoom, so density stays even across
  tiles. No zoom keeps a bigger share of the features than the zoom above
  it, so the feature count never drops when zooming in: a zoom under a
  thinned one is thinned too, even when it fits. A dense dataset gets
  zooms above 14, up to 16, until one holds every feature; a z16 still
  over the limit is thinned. An archive below z14 keeps its guessed max
  zoom, so an over-limit max zoom there is thinned. A zoom one rate
  cannot bring under the limit
  falls back to per-tile dropping, which is uneven.
- Conversion is osmtogeojson-0.9.2-compatible (see `convert.py` /
  `oracle_compare.py`): tag-driven polygon detection,
  `type=multipolygon|boundary` relation assembly (other relation types are
  counted in `relationsSkipped`, never emitted), member nodes as bare
  Points.

## stats.json

Leads with `schemaVersion` (int, currently `1`): additive fields never
bump it; removals or meaning changes do. Read it first and refuse what you
don't understand.

| field | meaning |
| --- | --- |
| `schemaVersion` | see above |
| `recencyBandsDays` | the cutoffs (currently `[90, 365, 730]`) behind every recency field below — the output is self-describing |
| `features` | emitted feature count = `nodes + ways + relations` |
| `nodes`, `ways`, `relations` | emitted per element type (member nodes count as nodes) |
| `relationsSkipped` | relations not assembled (wrong type or broken geometry) |
| `skipped` | elements the converter could not parse — expect `0` |
| `editorsCount`, `changesetsCount` | distinct users / changesets seen |
| `elementVersionsCount` | sum of element versions |
| `oldestElement`, `mostRecentElement` | ISO timestamps, `null` when nothing is dated |
| `averageElementAge` | days, over dated elements; `null` when nothing is dated |
| `averageElementVersion` | `elementVersionsCount / features` (member nodes count as version 0); `null` when empty |
| `recentActivity` | `{elementsEdited, changesets, editors}` within the first recency band |
| `qualityMetrics` | stale = older than the last band, fresh = within the second; counts + percentages of `features` |
| `editRecencyBands` | element counts per band, plus an "older" bucket (4 entries) |
| `ageBands` | only when `ageBandsDays` was requested: per-feature counts per cutoff plus a final "older" bucket (undated features included there) |
| `mapperRecencyBands` | editors bucketed by their latest edit (4 entries) |
| `tagCounts` | `[{key, count}]`, descending |
| `filterDimensions` | per requested key: `{key, kind:"tag", values:[{value, count}], missing}` — values case-folded with dominant original casing, `;`-split, zero-value keys kept |
| `geometryMix` | `{points, lines, areas, lineKm, areaKm2, pointsPerKm2, areasPerKm2, cellOverlap}` — lengths/areas are `@turf`-compatible spherical geodesy; the last three are defined below |
| `bbox` | `[w, s, e, n]`, `null` when empty |
| `seconds`, `peakRssMB` | informational: convert-stage wall time; peak RSS of the service process so far, not of this job |

Local density and cell overlap take one position per point and per area:
a point's coordinates, an area's first outer-ring vertex. Lines are not
counted.

- `pointsPerKm2`, `areasPerKm2`: local density of that kind. Positions
  are grouped in cells of 0.005° × 0.005° (about 500 m). For each
  feature, count the features in its cell, average that over the
  features (not the cells), and divide by the cell's area in km² at the
  kind's mean latitude. A town inside a large bbox, or a few far
  outliers, does not thin it out. Rounded to 2 decimals, `0` when the
  kind is absent.
- `cellOverlap`: `[[cellSizeM, share], ...]` for cell sizes 1024, 512,
  256, 128, 64, 32 and 16 m, points and areas together. Share = `1 -
  occupiedCells / features`: the share of features in a cell another
  feature already holds, rounded to 4 decimals. Metres map to degrees with 110570 m per degree
  of latitude and 111320 × cos(mean latitude) per degree of longitude.
  `[]` when there are no points or areas.

Stats converted before these fields existed lack them.

Why local density, and what it was compared with: [osmforcities ADR 0003](https://github.com/osmforcities/osmforcities/blob/develop/docs/adr/0003-map-looks-read-local-density.md).

No `age` dimension is emitted: tiles carry raw `_ts` and the stats carry
the bands, so age bucketing stays a consumer concern.
