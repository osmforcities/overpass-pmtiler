# Glossary

The service's own vocabulary, one line per term.

- **Job**: one submitted Overpass query, identified by a caller-supplied id, run through the stages by the serial worker. _Avoid:_ task, request, build.
- **Spool**: the directory holding one subdirectory per job (its `job.json` record plus stage files and outputs); the only state the service has. _Avoid:_ cache, database, workdir.
- **Stage**: one step of a job: fetch, convert or bake, run in that order. _Avoid:_ step, phase.
- **Fetch**: the stage that streams the Overpass response to `raw.json` on disk. _Avoid:_ download, query.
- **Convert**: the stage that streams `raw.json` into `data.ndjson` (osmtogeojson-compatible nd-geojson) plus stats. _Avoid:_ parse, transform.
- **Bake**: the stage that runs tippecanoe over `data.ndjson` (plus tippecanoe-decode and tile-join to rebake it: a split bake for an archive reaching z14, a sparse bake below) to produce the archive. _Avoid:_ build, tile, render.
- **Archive**: the `output.pmtiles` file a finished job produces. _Avoid:_ tileset, tiles, pmtiles file.
- **Store**: the object storage a done job's outputs are uploaded to, any rclone remote or a local directory (`PMTILER_STORE`). _Avoid:_ bucket, cloud, R2.
- **Store key**: where one output sits in the store, `<prefix>/<job id>/<output name>`. _Avoid:_ path, URL.
- **Stats**: the `stats.json` dataset summary written by convert (counts, measures, tag coverage, recency). _Avoid:_ metadata, report, summary.
- **Local density**: how many points, or areas, sit in the same cell of about 500 m as a typical one, per km2 (`pointsPerKm2`, `areasPerKm2`). _Avoid:_ crowding (that is `cellOverlap`), point density.
