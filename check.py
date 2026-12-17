#!/usr/bin/env python3
"""End-to-end check: one small-city job through POST -> fetch -> convert -> bake.

Starts its own pmtiler on a free port with a scratch spool, runs the job against
a live Overpass, asserts the contract, tears everything down. Exits nonzero on
the first failed assertion.

    PMTILER_OVERPASS=https://localhost:8080/api/interpreter PMTILER_INSECURE=1 \
        python3 check.py

    python3 check.py --offline

Defaults to an Overpass tunnelled to https://localhost:8080 with a self-signed
cert (hence PMTILER_INSECURE=1); set PMTILER_OVERPASS to point elsewhere.
--offline replaces the tunnel with an in-process stub Overpass serving the
selftest fixture, so the whole HTTP contract runs without network or an
Overpass (tippecanoe, rclone and pgrep still required); only the live-data
assertions are dropped, replaced with fixture literals. CI
(.github/workflows/check.yml) runs the selftest and the offline mode on
every push; live stays a manual pre-deploy check.

Canonical test areas (any Overpass instance with area support; also the
one-click buttons in viewer.html):

    case            area                    relation  size            measured
    small           Delft                   324269    39.6k buildings 25s, 3.8 MB
    mid             Amsterdam               271110    197k buildings  ~1 min
    standard metro  Sao Paulo (municipality) 298285   2.14M buildings 9m30s, 53 MB
    street grid     Sao Paulo highway=*     298285    174k ways       ~90s, 10.6 MB
    large state     Sao Paulo (state)       298204    2.71M buildings not yet run
    ceiling         Tokyo Metropolis        1543125   >3 GiB to count fails: too_large

Tokyo stays on purpose: refusing it gracefully is a requirement, so the
ceiling case must be as easy to run as the happy ones. The street grid is
the line-geometry counterpart to the building runs (2026-09 measurement:
173,470 LineStrings + 712 areas, 23,036 lineKm, convert 6.9s at 46 MB
RSS) -- a metro's streets are ~20x cheaper than its buildings.

Reference measurements (2026-09, a multi-core server), Sao Paulo
building=* end to end ~10 min: fetch 2.23 GB in 312s at 768 MiB maxsize
(the default 512 MiB fails metro-scale area evaluation), stream-convert
64s at 13 MB peak RSS, bake 194s at 1.2 GB peak RSS, output 53 MB PMTiles
(42:1 vs wire). Plan ~3 GB transient disk per metro job. Reproduced on a
laptop over the SSH tunnel within 5% at every stage -- the pipeline is not
sensitive to where it runs.
"""
import http.client
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile

LIVE = "--offline" not in sys.argv
HERE = os.path.dirname(os.path.abspath(__file__))
SPOOL = os.path.join(HERE, ".check-spool")
STORE = os.path.join(HERE, ".check-store")
OVERPASS = os.environ.get("PMTILER_OVERPASS", "https://localhost:8080/api/interpreter")
INSECURE = os.environ.get("PMTILER_INSECURE", "1")
DEADLINE = float(os.environ.get("CHECK_TIMEOUT", "900"))
POLL = 2.0 if LIVE else 0.25

if not LIVE:
    import http.server
    import urllib.parse

    import pmtiler

    # Offline expectations are literals pinned to pmtiler.FIXTURE (7 features).
    # Never derive them from convert() -- that would make the check tautological.
    OFFLINE_FEATURES = 7
    OFFLINE_BBOX = [-1.0, -1.0, 24.5, 14.5]
    OFFLINE_RELATIONS = (3, 3)      # (relations, relationsSkipped)
    OFFLINE_UNDATED = 3             # two timestamp-less relations + member node

    # query marker -> (status, the tail of Overpass's own load-refusal text)
    LOAD_PAGES = {
        "rate_limited": (429, "rate_limited. Please check /api/status for"
                              " the quota of your IP address."),
        "server_busy": (504, "timeout. The server is probably too busy to"
                             " handle your request."),
    }

    class StubOverpass(http.server.BaseHTTPRequestHandler):
        """Answers like Overpass: the fixture for any query with an out clause,
        an Overpass-shaped HTML error page for anything the service rejects."""

        protocol_version = "HTTP/1.0"  # Content-Length framing, no keep-alive

        def reply(self, status, content_type, body):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
            query = form.get("data", [""])[0]
            # Drop the leading [out:json][...]; settings statement the service
            # prepends (apply_settings) before looking for an out clause --
            # otherwise "out:json" satisfies any query.
            end = query.find(";")
            if query.startswith("[") and end != -1:
                query = query[end + 1:]
            load_page = next((page for marker, page in LOAD_PAGES.items()
                              if marker in query), None)
            if "huge_area" in query:
                # over-ceiling: Overpass answers 200 with a runtime remark
                body = pmtiler.OVER_CEILING_BODY.encode()
                self.reply(200, "application/json", body)
            elif "dispatcher_error" in query:
                # the other over-ceiling shape: status 200, but the body is
                # Overpass's HTML error page rather than [out:json] data
                body = pmtiler.ERROR_PAGE.encode()
                self.reply(200, "text/html", body)
            elif load_page:
                # load refusals, worded like the real pages: both name
                # Dispatcher_Client, the same token as an areas refusal
                status, reason = load_page
                body = ('<html><p>copyright boilerplate</p><p><strong>Error'
                        '</strong>: runtime error: open64: 0 Success'
                        ' /osm3s_osm_base Dispatcher_Client::'
                        'request_read_and_idx::%s</p></html>' % reason).encode()
                self.reply(status, "text/html", body)
            elif "nothing_matches" in query:
                body = b'{\n  "elements": [\n  ]\n}\n'  # valid, zero elements
                self.reply(200, "application/json", body)
            elif "dense_points" in query:
                # 400k nodes packed into one city-sized box: tippecanoe bakes
                # them for seconds, long enough to DELETE the job mid-bake
                elements = ",\n".join(
                    '{"type":"node","id":%d,"lat":%.5f,"lon":%.5f,'
                    '"tags":{"amenity":"bench"}}'
                    % (i + 1, 52 + i % 500 * 0.0001, 4.3 + i // 500 * 0.00025)
                    for i in range(400000))
                body = ('{\n  "elements": [\n%s\n  ]\n}\n' % elements).encode()
                self.reply(200, "application/json", body)
            elif "out" in query:
                # Pad past 1 MB: the service reads in 1 MiB chunks and a
                # buffered read blocks until the chunk is full, so the first
                # write below must satisfy a whole read() for a progress tick
                # to land mid-fetch where a poll can sample it. Trailing
                # newlines are inert to the converter (it stops at the
                # elements array's closing bracket).
                body = pmtiler.FIXTURE.encode() + b"\n" * (2 * 1024 * 1024)
                split = 1024 * 1024 + 512
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body[:split])
                self.wfile.flush()
                # hold fetching open for the polls; hold_fetch outlasts the
                # 1s progress throttle so a DELETE lands on the next tick
                time.sleep(3 if "hold_fetch" in query else 0.5)
                try:
                    self.wfile.write(body[split:])
                except ConnectionError:
                    pass  # the recovery scenario kills the service mid-read
            else:
                body = ('<html><p>copyright boilerplate</p>'
                        '<p><b>Error</b>: line 1: parse error - Unknown type '
                        '&quot;this&quot;</p></html>').encode()
                self.reply(400, "text/html", body)

        def log_message(self, *a):
            pass

    def start_stub():
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StubOverpass)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        return "http://127.0.0.1:%d/api/interpreter" % httpd.server_address[1], httpd

# Delft, rel 324269 -- ~39.5k buildings: small enough for a ~1 min run, big
# enough to exercise the real area-query path. nwr matches the app's query
# shape (all three element types), so relation assembly runs end-to-end.
JOB = {
    "id": "check-delft-buildings",
    "query": '[out:json];area(3600324269)->.a;nwr["building"](area.a);out geom meta;',
    "timeout": 300,
    "maxsize": 536870912,
    "filterableTags": ["building", "amenity"],
    "keepMeta": True,
    "ageBandsDays": [7, 30, 90],
    "formats": ["geojson", "gpkg", "shapefile", "geoparquet"],
}
EXPECTED_FEATURES = 39627
STATES = {"queued", "fetching", "converting", "baking", "done", "failed"}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def call(base, method, path, body=None, headers=None):
    req = urllib.request.Request(
        base + path, method=method,
        data=(body if body is None or isinstance(body, bytes)
              else json.dumps(body).encode()),
        headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def get_json(base, path):
    status, _, body = call(base, "GET", path)
    return status, json.loads(body)


def poll(base, jid):
    """Poll to a terminal state, collecting states and progress seen on the way."""
    seen, progress = [], []
    end = time.time() + DEADLINE
    while time.time() < end:
        status, job = get_json(base, "/jobs/" + jid)
        assert status == 200, (status, job)
        if job.get("progress"):
            progress.append(job["progress"])
        if not seen or seen[-1] != job["state"]:
            seen.append(job["state"])
            print("  state:", job["state"], flush=True)
        if job["state"] in ("done", "failed"):
            job["_progress"] = progress
            return job, seen
        time.sleep(POLL)
    raise AssertionError("job %s stuck in %s after %ss" % (jid, seen[-1], DEADLINE))


def wait_until(condition, what, timeout=DEADLINE):
    end = time.time() + timeout
    while not condition():
        assert time.time() < end, "%s never happened" % what
        time.sleep(0.05)


def tippecanoe_running(job_dir):
    # tippecanoe's argv carries the job dir: its input and output live there
    return subprocess.run(["pgrep", "-f", job_dir],
                          stdout=subprocess.DEVNULL).returncode == 0


def main():
    stub = None
    overpass = OVERPASS
    if not LIVE:
        overpass, stub = start_stub()
    shutil.rmtree(SPOOL, ignore_errors=True)
    shutil.rmtree(STORE, ignore_errors=True)
    os.makedirs(SPOOL)
    port = free_port()
    base = "http://127.0.0.1:%d" % port
    service_env = dict(os.environ, PMTILER_SPOOL=SPOOL, PMTILER_PORT=str(port),
                       PMTILER_OVERPASS=overpass, PMTILER_INSECURE=INSECURE)

    service_log = []

    def tee(stream):
        for line in stream:
            sys.stdout.write(line)
            service_log.append(line)

    def spawn_service():
        started = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "pmtiler.py")],
            env=service_env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True)
        threading.Thread(target=tee, args=(started.stdout,),
                         daemon=True).start()
        for _ in range(50):
            try:
                call(base, "GET", "/jobs/nope")
                return started
            except OSError:
                time.sleep(0.2)
        raise AssertionError("service did not come up on %s" % base)

    proc = spawn_service()
    try:
        print("pmtiler up on", base, "overpass:", overpass)

        # --- happy path
        status = call(base, "POST", "/jobs", JOB)[0]
        assert status == 202, "POST /jobs returned %s" % status
        print("submitted", JOB["id"])
        job, seen = poll(base, JOB["id"])
        assert job["state"] == "done", "job failed: %s" % job.get("error")
        assert set(seen) <= STATES, seen
        assert "fetching" in seen and "done" in seen, seen

        # progress is reported per stage, and cleared on the state change
        assert job["_progress"], "no progress was ever reported"
        assert any(p["stage"] == "fetching" and p["bytes"] > 0
                   for p in job["_progress"]), job["_progress"]
        # convert may be too fast to sample here; when caught it must be a true pct
        assert all(0 <= p["pct"] <= 100 for p in job["_progress"] if "pct" in p), \
            job["_progress"]
        assert "progress" not in job, "progress must be cleared on a terminal state"
        assert "storeKeys" not in job, "no store is set for this service"
        print("progress samples:", len(job["_progress"]),
              "stages:", sorted({p["stage"] for p in job["_progress"]}))

        stats = job["stats"]
        if LIVE:
            assert abs(stats["features"] - EXPECTED_FEATURES) < EXPECTED_FEATURES * 0.2, \
                "unexpected feature count %s" % stats["features"]
        else:
            assert stats["features"] == OFFLINE_FEATURES, stats["features"]
        assert stats["nodes"] + stats["ways"] + stats["relations"] \
            == stats["features"], stats
        # a nonzero skipped means the element splitter lost data silently
        assert stats["skipped"] == 0, stats
        assert stats["relations"] > 0, "nwr query must assemble relations"
        if LIVE:
            assert stats["relationsSkipped"] < stats["relations"], stats
        else:
            assert (stats["relations"], stats["relationsSkipped"]) \
                == OFFLINE_RELATIONS, stats
        assert stats["editorsCount"] > 0 and stats["changesetsCount"] > 0, stats
        w, s, e, n = stats["bbox"]
        if LIVE:
            assert 4.2 < w < e < 4.5 and 51.9 < s < n < 52.1, stats["bbox"]
        else:
            assert [w, s, e, n] == OFFLINE_BBOX, stats["bbox"]
        # only emitted member nodes (no meta) may be undated; the fixture also
        # carries two timestamp-less relations, hence the literal offline
        undated = stats["features"] - sum(stats["editRecencyBands"])
        if LIVE:
            assert 0 <= undated <= stats["nodes"], stats
        else:
            assert undated == OFFLINE_UNDATED, stats
        print("stats: %d features, %d editors, %d changesets" % (
            stats["features"], stats["editorsCount"], stats["changesetsCount"]))

        # filterDimensions follow the job's filterableTags, in order
        dims = stats["filterDimensions"]
        assert [d["key"] for d in dims] == JOB["filterableTags"], dims
        building = dims[0]
        assert building["kind"] == "tag" and building["values"], building
        assert building["values"] == sorted(
            building["values"], key=lambda v: -v["count"]), "not sorted desc"
        # every non-missing feature contributes at least one value bucket
        assert sum(v["count"] for v in building["values"]) \
            >= stats["features"] - building["missing"], building["values"][:3]
        # every feature matched building=* except emitted member nodes
        if LIVE:  # the fixture's corpus is not building=*
            assert building["missing"] <= stats["nodes"], building["missing"]
        assert dims[1]["missing"] > 0, dims[1]  # amenity: sparse, entry kept
        mix = stats["geometryMix"]
        assert mix["points"] + mix["lines"] + mix["areas"] == stats["features"], mix
        assert mix["areas"] > mix["lines"] and mix["areas"] > mix["points"], mix
        assert mix["areaKm2"] > 0 and mix["lineKm"] >= 0, mix
        assert mix["areasPerKm2"] > 0 and mix["pointsPerKm2"] >= 0, mix
        assert [size for size, _ in mix["cellOverlap"]] == \
            [1024, 512, 256, 128, 64, 32, 16], mix
        assert all(0 <= share < 1 for _, share in mix["cellOverlap"]), mix
        print("dims: building top=%s(%d) missing=%d; mix: %d areas, %.2f km2" % (
            building["values"][0]["value"], building["values"][0]["count"],
            building["missing"], mix["areas"], mix["areaKm2"]))

        # --- outputs
        status, _, sj = call(base, "GET", "/jobs/%s/stats.json" % JOB["id"])
        assert status == 200 and json.loads(sj)["features"] == stats["features"]
        # the served file is the cross-repo surface the app consumer will pin
        assert json.loads(sj)["schemaVersion"] == 1, sj[:200]
        # ageBandsDays was requested: cutoffs+1 per-feature buckets
        age_bands = json.loads(sj)["ageBands"]
        assert len(age_bands) == 4, age_bands
        assert sum(age_bands) == stats["features"], age_bands

        status, _, nd = call(base, "GET", "/jobs/%s/data.ndjson" % JOB["id"])
        assert status == 200, status
        first = json.loads(nd.split(b"\n", 1)[0])
        assert first["type"] == "Feature", first
        assert isinstance(first["properties"]["_ts"], int), "_ts must be numeric epoch"
        # keepMeta was requested: editor metadata rides in the ndjson
        assert b'"@user"' in nd and b'"@timestamp"' in nd, "keepMeta absent"

        # formats: ["geojson"] was requested: flat osmtogeojson keys, no _ts
        status, headers, gj = call(base, "GET",
                                   "/jobs/%s/data.geojson" % JOB["id"])
        assert status == 200, status
        assert headers["Content-Type"] == "application/geo+json", headers
        collection = json.loads(gj)
        assert collection["type"] == "FeatureCollection", gj[:200]
        assert len(collection["features"]) == stats["features"]
        for feature in collection["features"]:
            properties = feature["properties"]
            assert feature["id"] == properties["id"], feature
            assert not any(key == "_ts" or key.startswith("@")
                           for key in properties), feature
        assert any("user" in feature["properties"]
                   and "timestamp" in feature["properties"]
                   for feature in collection["features"]), "meta not mapped"

        # formats: ["gpkg"] too: a GeoPackage, one layer per geometry type
        status, headers, gpkg = call(base, "GET",
                                     "/jobs/%s/data.gpkg" % JOB["id"])
        assert status == 200, status
        assert headers["Content-Type"] == "application/geopackage+sqlite3"
        db = sqlite3.connect(":memory:")
        db.deserialize(gpkg)
        assert db.execute("PRAGMA application_id").fetchone() == (0x47504B47,)
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        layers = dict(db.execute("SELECT table_name, geometry_type_name"
                                 " FROM gpkg_geometry_columns"))
        assert set(layers) <= {"points", "lines", "polygons"} and layers
        assert sum(db.execute("SELECT count(*) FROM %s" % layer).fetchone()[0]
                   for layer in layers) == stats["features"], layers
        for layer in layers:
            for (blob,) in db.execute("SELECT geom FROM %s" % layer):
                assert blob[:4] == b"GP\x00\x03", blob[:8]
        db.close()
        # shapefile: one .shp/.shx/.dbf set per geometry type, fields.txt
        status, headers, body = call(base, "GET",
                                     "/jobs/%s/data.shp.zip" % JOB["id"])
        assert status == 200, status
        assert headers["Content-Type"] == "application/zip", headers
        with zipfile.ZipFile(io.BytesIO(body)) as shp_zip:
            names = shp_zip.namelist()
            layers = {name[:-4] for name in names if name.endswith(".shp")}
            assert layers and layers <= {"data_point", "data_line",
                                         "data_polygon"}, names
            assert sorted(names) == sorted(
                ["fields.txt"] + [layer + extension for layer in layers
                                  for extension in (".shp", ".shx", ".dbf",
                                                    ".prj", ".cpg")]), names
            records = 0
            for layer in layers:
                assert shp_zip.read(layer + ".shp")[:4] == b"\x00\x00\x27\x0a"
                records += int.from_bytes(
                    shp_zip.read(layer + ".dbf")[4:8], "little")
            assert records == stats["features"], records
            field_lines = shp_zip.read("fields.txt").decode().splitlines()
            assert field_lines[0] == "field\tkey", field_lines[:2]
            assert "id\tid" in field_lines, field_lines[:2]

        # geoparquet: Parquet magic both ends, GeoParquet 1.1 geo metadata
        status, headers, body = call(base, "GET",
                                     "/jobs/%s/data.parquet" % JOB["id"])
        assert status == 200, status
        assert headers["Content-Type"] == "application/vnd.apache.parquet"
        assert body[:4] == body[-4:] == b"PAR1", body[:8]
        footer_size = int.from_bytes(body[-8:-4], "little")
        footer = body[-8 - footer_size:-8]
        assert b'"version": "1.1.0"' in footer, footer[-300:]
        assert b'"primary_column": "geometry"' in footer, footer[-300:]

        arc = "/jobs/%s/output.pmtiles" % JOB["id"]
        status, headers, archive = call(base, "GET", arc)
        assert status == 200, status
        assert archive[:7] == b"PMTiles" and archive[7] == 3, archive[:8]
        assert int.from_bytes(archive[72:80], "little") > 0, "archive has no tiles"
        assert headers.get("Accept-Ranges") == "bytes"
        job_path = "/jobs/" + JOB["id"]
        _, _, job_body = call(base, "GET", job_path)
        # raw socket: urllib and http.client discard a HEAD body unread
        for path, get_body in ((job_path, job_body), (arc, archive)):
            with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
                s.sendall(b"HEAD %s HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"
                          % path.encode())
                raw = b"".join(iter(lambda: s.recv(65536), b""))
            head, _, body = raw.partition(b"\r\n\r\n")
            assert head.startswith(b"HTTP/1.1 200 ") and body == b"", (path, raw[:300])
            assert b"\r\nContent-Length: %d\r\n" % len(get_body) in head + b"\r\n", \
                (path, head)
        print("archive: %d bytes, %d tiles" % (
            len(archive), int.from_bytes(archive[72:80], "little")))

        # --- range requests (every pmtiles client is nothing but these)
        status, headers, part = call(base, "GET", arc,
                                     headers={"Range": "bytes=0-99"})
        assert status == 206, status
        assert len(part) == 100 and part == archive[:100], len(part)
        assert headers["Content-Range"] == "bytes 0-99/%d" % len(archive)

        # the edges real clients hit: suffix, open-ended, unsatisfiable,
        # malformed (full body per RFC)
        status, headers, part = call(base, "GET", arc,
                                     headers={"Range": "bytes=-100"})
        assert status == 206 and part == archive[-100:], status
        assert headers["Content-Range"] == "bytes %d-%d/%d" % (
            len(archive) - 100, len(archive) - 1, len(archive))
        status, _, part = call(base, "GET", arc,
                               headers={"Range": "bytes=100-"})
        assert status == 206 and part == archive[100:], status
        status, headers, part = call(base, "GET", arc,
                                     headers={"Range": "bytes=-0"})
        assert status == 416, status
        assert headers["Content-Range"] == "bytes */%d" % len(archive)
        status, _, part = call(base, "GET", arc,
                               headers={"Range": "bytes=nope"})
        assert status == 200 and part == archive, status

        # --- idempotent resubmit: same id, current state, no re-run
        status, _, body = call(base, "POST", "/jobs", JOB)
        assert status == 200 and json.loads(body)["state"] == "done", body

        # --- validation at the trust boundary
        assert call(base, "POST", "/jobs", {"id": "../escape", "query": "x"})[0] == 400
        # "." and ".." match the id charset but resolve outside the spool:
        # DELETE /jobs/.. would rmtree the spool's PARENT if these passed
        assert call(base, "POST", "/jobs", {"id": "..", "query": "x"})[0] == 400
        assert call(base, "POST", "/jobs", {"id": ".", "query": "x"})[0] == 400
        assert call(base, "DELETE", "/jobs/..")[0] == 404
        assert os.path.isdir(SPOOL), "spool parent must survive DELETE /jobs/.."
        status, _, body = call(base, "POST", "/jobs", {"id": "ok", "query": ""})
        assert status == 400 and "error" in json.loads(body), body
        assert call(base, "POST", "/jobs",
                    {"id": "ok", "query": "x", "timeout": 99999})[0] == 400
        assert call(base, "POST", "/jobs",
                    {"id": "ok", "query": "x",
                     "filterableTags": "building"})[0] == 400
        assert call(base, "POST", "/jobs",
                    {"id": "ok", "query": "x", "keepMeta": "yes"})[0] == 400
        assert call(base, "POST", "/jobs",
                    {"id": "ok", "query": "x",
                     "ageBandsDays": [30, 7]})[0] == 400  # must ascend
        assert call(base, "POST", "/jobs",
                    {"id": "ok", "query": "x",
                     "ageBandsDays": []})[0] == 400  # empty list is a mistake
        for bad_formats in ("geojson", ["kml"], ["csv"], [1]):
            status, _, body = call(base, "POST", "/jobs",
                                   {"id": "ok", "query": "x",
                                    "formats": bad_formats})
            assert status == 400 and "formats" in json.loads(body)["error"], body
        # int() would truncate 100.5 and turn true into 1
        for bad_int in (100.5, True, "100"):
            for key in ("maxsize", "timeout"):
                status, _, body = call(base, "POST", "/jobs",
                                       {"id": "ok", "query": "x", key: bad_int})
                assert status == 400 and "error" in json.loads(body), body
        # a valid non-object body used to drop the connection
        for not_object in ([], "x", 1, b"null"):
            status, _, body = call(base, "POST", "/jobs", not_object)
            assert status == 400 and "error" in json.loads(body), body
        # a negative length used to block on rfile.read(-1)
        for bad_length in ("abc", "-1"):
            status, _, body = call(base, "POST", "/jobs", {"id": "ok", "query": "x"},
                                   {"Content-Length": bad_length})
            assert status == 400 and "error" in json.loads(body), body
        # no Content-Length at all: urllib always sends one, so go raw
        conn = http.client.HTTPConnection(base.split("//")[1], timeout=10)
        conn.putrequest("POST", "/jobs")
        conn.endheaders()
        response = conn.getresponse()
        assert response.status == 400 and "error" in json.loads(response.read())
        conn.close()
        # the oversize length is declared, not sent: the service refuses on the
        # header, and an unread 68 KiB body can reset the socket before the reply
        for body, headers, expected in (
                ({"id": "ok", "query": "x"}, {"Content-Length": str(68 * 1024 + 1)},
                 (413, "body too large")),
                (b"{not json", None, (400, "invalid json")),
                ({"id": "ok", "query": "x" * 65537}, None,
                 (400, "query exceeds 65536 bytes")),
                ({"id": "ok", "query": "x", "maxsize": 0}, None,
                 (400, "maxsize out of range")),
                ({"id": "ok", "query": "x", "maxsize": 4 * 1024 ** 3 + 1}, None,
                 (400, "maxsize out of range"))):
            status, _, reply = call(base, "POST", "/jobs", body, headers)
            assert (status, json.loads(reply).get("error")) == expected, \
                (str(body)[:100], status, reply)

        # --- unknown routes, outputs and jobs
        for method, path, expected in (
                ("POST", "/status", "not found"),
                ("GET", "/jobs/%s/nope.txt" % JOB["id"], "not found"),
                ("DELETE", "/jobs/no-such-job", "no such job")):
            status, _, reply = call(base, method, path)
            assert (status, json.loads(reply).get("error")) == (404, expected), \
                (method, path, status, reply)

        # --- overpass errors surface verbatim
        bad = {"id": "check-broken", "query": "this is not overpass ql", "timeout": 30}
        assert call(base, "POST", "/jobs", bad)[0] == 202
        job, _ = poll(base, bad["id"])
        assert job["state"] == "failed", job
        assert job.get("error", "").startswith("Error"), job  # not the boilerplate
        assert "parse error" in job["error"], job
        status, _, body = call(base, "GET", "/jobs/check-broken/output.pmtiles")
        assert status == 404 and json.loads(body) == {
            "error": "output.pmtiles not ready (state failed)"}, body
        print("failure path:", job["error"][:120])

        # --- zero-feature query fails with the real cause, not a bake error
        if not LIVE:
            empty = {"id": "check-empty",
                     "query": "nothing_matches out;", "timeout": 30}
            assert call(base, "POST", "/jobs", empty)[0] == 202
            job, _ = poll(base, empty["id"])
            assert job["state"] == "failed", job
            assert job.get("error") == "query matched no elements", job

        # --- over-ceiling failures carry a machine-readable errorKind;
        # unclassified failures (check-broken above) carry none
        if not LIVE:
            huge = {"id": "check-huge",
                    "query": "huge_area out;", "timeout": 30}
            assert call(base, "POST", "/jobs", huge)[0] == 202
            job, _ = poll(base, huge["id"])
            assert job["state"] == "failed", job
            assert job.get("errorKind") == "too_large", job
            assert "out of memory" in job.get("error", ""), job
            broken_job = json.loads(call(base, "GET", "/jobs/check-broken")[2])
            assert "errorKind" not in broken_job, broken_job

            # a 200 HTML error page must fail in the fetch stage with
            # Overpass's own text (and classify), not reach the converter
            page = {"id": "check-html-error",
                    "query": "dispatcher_error out;", "timeout": 30}
            assert call(base, "POST", "/jobs", page)[0] == 202
            job, seen = poll(base, page["id"])
            assert job["state"] == "failed", job
            assert job.get("errorKind") == "too_large", job
            assert "Dispatcher_Client" in job.get("error", ""), job
            assert "response format" not in job.get("error", ""), job
            assert "converting" not in seen, seen

            # 429/504 are load, not the query: fail with Overpass's text
            # but no errorKind, so the caller retries
            for marker, text in (("rate_limited", "rate_limited"),
                                 ("server_busy", "too busy")):
                load = {"id": "check-" + marker.replace("_", "-"),
                        "query": marker + " out;", "timeout": 30}
                assert call(base, "POST", "/jobs", load)[0] == 202
                job, _ = poll(base, load["id"])
                assert job["state"] == "failed", job
                assert job.get("error", "").startswith("Error"), job
                assert text in job["error"], job
                assert "errorKind" not in job, job

        # --- one malformed job.json must not 500 the list endpoint
        os.makedirs(os.path.join(SPOOL, "malformed"), exist_ok=True)
        with open(os.path.join(SPOOL, "malformed", "job.json"), "w") as f:
            f.write('{"x": 1}')
        status, _, body = call(base, "GET", "/jobs")
        assert status == 200, status
        rows = json.loads(body)
        assert any(row["id"] == JOB["id"] for row in rows), body[:200]
        # optional fields are omitted when absent, never null -- the same
        # shape as GET /jobs/:id
        for row in rows:
            assert "progress" not in row or row["progress"], row
            assert "errorKind" not in row or row["errorKind"], row
        if not LIVE:  # check-huge (the too_large job) only exists offline
            assert any(row.get("errorKind") == "too_large"
                       for row in rows), rows
        shutil.rmtree(os.path.join(SPOOL, "malformed"))

        # --- /status: the dashboard + monitoring surface
        status, snapshot = get_json(base, "/status")
        assert status == 200, status
        with open(os.path.join(HERE, "VERSION")) as f:
            release = f.read().strip()
        assert re.fullmatch(r"\d+\.\d+\.\d+", release), release
        assert snapshot["version"] == "pmtiler/" + release, snapshot
        assert snapshot["queueDepth"] == 0, snapshot
        assert snapshot["jobStates"].get("done", 0) >= 1, snapshot
        assert snapshot["jobStates"].get("failed", 0) >= 1, snapshot
        assert snapshot["spoolBytes"] > 0, snapshot
        assert snapshot["diskFreeBytes"] > 0, snapshot
        assert snapshot["uptimeSeconds"] >= 0, snapshot

        # --- crash recovery: kill mid-run, restart, jobs resume FIFO
        if not LIVE:
            # seed a job that "crashed mid-bake long ago": recover() must
            # run it FIRST (FIFO by startedAt) and tippecanoe -f must
            # overwrite the partial archive the crash left behind
            seeded = "check-recover-bake"
            os.makedirs(os.path.join(SPOOL, seeded), exist_ok=True)
            with open(os.path.join(SPOOL, seeded, "job.json"), "w") as f:
                json.dump({"id": seeded, "query": JOB["query"],
                           "maxsize": None, "timeout": 30,
                           "filterableTags": None, "state": "baking",
                           "startedAt": "2000-01-01T00:00:00+00:00",
                           "error": None, "stats": None}, f)
            with open(os.path.join(SPOOL, seeded, "output.pmtiles"), "wb") as f:
                f.write(b"partial junk left by the interrupted bake")

            killed = "check-recover-fetch"
            assert call(base, "POST", "/jobs",
                        {"id": killed, "query": JOB["query"],
                         "timeout": 30})[0] == 202
            wait_until(lambda: get_json(base, "/jobs/" + killed)[1]["state"]
                       != "queued", "job start")
            proc.kill()  # SIGKILL: no goodbye, like a crash or an OOM kill
            proc.wait()
            with open(os.path.join(SPOOL, killed, "job.json")) as f:
                interrupted = json.load(f)["state"]
            assert interrupted in ("fetching", "converting", "baking"), \
                interrupted  # exactly the limbo recover() exists to fix

            proc = spawn_service()  # same spool, same port
            job, _ = poll(base, seeded)
            assert job["state"] == "done", job
            job, _ = poll(base, killed)
            assert job["state"] == "done", job
            # FIFO: the seeded job (older startedAt) baked first
            assert (os.path.getmtime(os.path.join(SPOOL, seeded, "stats.json"))
                    <= os.path.getmtime(os.path.join(SPOOL, killed,
                                                     "stats.json")))
            with open(os.path.join(SPOOL, seeded, "output.pmtiles"), "rb") as f:
                assert f.read(7) == b"PMTiles", \
                    "partial archive must be overwritten on replay"
            print("recovery: %s replayed from %s, both done, FIFO held"
                  % (killed, interrupted))

        # --- DELETE of a running job: the stage unwinds, the job dir stays
        # gone, tippecanoe is not orphaned, and the serial worker moves on
        # to the next queued job each time
        if not LIVE:
            fetching = {"id": "check-delete-fetching",
                        "query": "hold_fetch out;", "timeout": 30}
            baking = {"id": "check-delete-baking",
                      "query": "dense_points out;", "timeout": 30}
            next_job = {"id": "check-after-delete", "query": JOB["query"],
                        "timeout": 30}
            for job in (fetching, baking, next_job):
                assert call(base, "POST", "/jobs", job)[0] == 202

            def deleted_mid_run(job_id, running):
                # stub jobs run in seconds: fail fast, not after DEADLINE
                wait_until(running, job_id + " running", timeout=30)
                assert call(base, "DELETE", "/jobs/" + job_id)[0] == 200
                wait_until(lambda: any("job %s aborted (deleted)" % job_id
                                       in line for line in service_log),
                           job_id + " abort", timeout=30)

            def progress_stage(job_id):
                return get_json(base, "/jobs/" + job_id)[1].get(
                    "progress", {}).get("stage")

            deleted_mid_run(fetching["id"], lambda: progress_stage(
                fetching["id"]) == "fetching")
            baking_dir = os.path.join(SPOOL, baking["id"])
            # wait for a bake tick: a DELETE before tippecanoe opens its
            # input fails the bake ("No such file") instead of aborting it
            deleted_mid_run(baking["id"], lambda: progress_stage(
                baking["id"]) == "baking" and tippecanoe_running(baking_dir))
            # checked the moment the abort is logged: an unkilled tippecanoe
            # would still be baking here
            assert not tippecanoe_running(baking_dir), "tippecanoe orphaned"

            job, _ = poll(base, next_job["id"])
            assert job["state"] == "done", job
            # no formats requested: no extra output, and the route says why
            status, _, body = call(base, "GET",
                                   "/jobs/%s/data.geojson" % next_job["id"])
            assert status == 404 and b"not requested" in body, body
            assert sorted(os.listdir(os.path.join(SPOOL, next_job["id"]))) == [
                "data.ndjson", "job.json", "output.pmtiles", "stats.json"]
            for deleted in (fetching, baking):
                assert call(base, "GET", "/jobs/" + deleted["id"])[0] == 404
                assert not os.path.exists(os.path.join(SPOOL, deleted["id"]))
            print("delete mid-run: fetching and baking aborted, next job done")

        # --- a failed format: the record the runner leaves (selftest forces
        # the writer failure), served as formatErrors and a "failed" 404
        failed_format = {"id": "check-format-failed", "state": "done",
                         "startedAt": "2026-01-01T00:00:00+00:00",
                         "formats": ["gpkg"],
                         "formatErrors": {"gpkg": "OSError: disk full"}}
        os.makedirs(os.path.join(SPOOL, failed_format["id"]))
        with open(os.path.join(SPOOL, failed_format["id"], "job.json"),
                  "w") as f:
            json.dump(failed_format, f)
        status, job = get_json(base, "/jobs/" + failed_format["id"])
        assert status == 200 and job["state"] == "done", job
        assert job["formatErrors"] == {"gpkg": "OSError: disk full"}, job
        status, _, body = call(base, "GET",
                               "/jobs/%s/data.gpkg" % failed_format["id"])
        assert status == 404 and json.loads(body) == {
            "error": "data.gpkg failed: OSError: disk full"}, body
        assert "formatErrors" not in get_json(base, "/jobs/" + JOB["id"])[1]
        print("failed format: job done, formatErrors and 404 served")

        # --- store: a local directory, an S3 store (rclone serve s3 over a
        # local directory, anonymous, loopback) and a store rclone cannot
        # write to, each with its own service run
        if not LIVE:
            s3_port = free_port()
            os.makedirs(os.path.join(STORE, "s3", "bucket"))
            s3 = subprocess.Popen(
                ["rclone", "serve", "s3", "--addr", "127.0.0.1:%d" % s3_port,
                 os.path.join(STORE, "s3")],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                def s3_listening():
                    try:
                        socket.create_connection(("127.0.0.1", s3_port)).close()
                        return True
                    except OSError:
                        return False

                wait_until(s3_listening, "rclone serve s3", timeout=30)
                blocker = os.path.join(STORE, "not-a-directory")
                open(blocker, "w").close()
                names = ["data.geojson", "data.ndjson", "output.pmtiles",
                         "stats.json"]
                for jid, store, extra in (
                        ("check-store-local", os.path.join(STORE, "local"), {}),
                        ("check-store-s3", "checks3:bucket", {
                            "RCLONE_CONFIG_CHECKS3_TYPE": "s3",
                            "RCLONE_CONFIG_CHECKS3_PROVIDER": "Rclone",
                            "RCLONE_CONFIG_CHECKS3_ENDPOINT":
                                "http://127.0.0.1:%d" % s3_port}),
                        ("check-store-fails", os.path.join(blocker, "store"),
                         {})):
                    proc.terminate()
                    proc.wait(timeout=10)
                    service_env.update(extra, PMTILER_STORE=store,
                                       PMTILER_STORE_PREFIX="bakes")
                    proc = spawn_service()
                    assert call(base, "POST", "/jobs",
                                {"id": jid, "query": JOB["query"],
                                 "formats": ["geojson"], "timeout": 30})[0] \
                        == 202
                    job, _ = poll(base, jid)
                    if jid == "check-store-fails":
                        assert job["state"] == "failed", job
                        assert job["error"].startswith("rclone: "), job
                        assert "storeKeys" not in job, job
                        continue
                    assert job["state"] == "done", job
                    assert job["storeKeys"] == {
                        name: "bakes/%s/%s" % (jid, name) for name in names}, job
                    for name, key in job["storeKeys"].items():
                        served = call(base, "GET",
                                      "/jobs/%s/%s" % (jid, name))[2]
                        if jid == "check-store-s3":
                            status, headers, stored = call(
                                "http://127.0.0.1:%d" % s3_port, "GET",
                                "/bucket/" + key)
                            assert status == 200, (key, status)
                            assert headers["Content-Disposition"] \
                                == "attachment", (key, headers)
                        else:
                            with open(os.path.join(store, key), "rb") as f:
                                stored = f.read()
                        assert stored == served, key
                print("store: local and s3 hold every output, s3 serves them"
                      " as attachments, an unwritable store fails the job")
            finally:
                s3.terminate()
                s3.wait(timeout=10)

        # --- delete = ack + cleanup
        status, _, body = call(base, "DELETE", "/jobs/" + JOB["id"])
        assert status == 200 and json.loads(body) == {
            "id": JOB["id"], "state": "deleted"}, body
        assert call(base, "GET", "/jobs/" + JOB["id"])[0] == 404
        assert not os.path.exists(os.path.join(SPOOL, JOB["id"]))

        print("\nOK: POST -> fetch -> convert -> bake -> done, outputs served")
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        if stub:
            stub.shutdown()
            stub.server_close()
        shutil.rmtree(SPOOL, ignore_errors=True)
        shutil.rmtree(STORE, ignore_errors=True)


if __name__ == "__main__":
    main()
