"""The work queue and the serial worker that drives a job through its stages.

One job at a time: the serial queue doubles as contention control on the
box that also serves interactive Overpass queries.
"""
import json
import os
import queue

import config
from bake import stage_bake
from config import FORMATS, RUNNING, log
from convert import convert, write_geojson
from errors import Aborted, StageError
from geoparquet import write_geoparquet
from gpkg import write_gpkg
from overpass import classify_error, stage_fetch
from spool import (job_directory, list_jobs, progress_writer, read_job,
                   set_state, sweep)
from shapefile import write_shapefile
from store import upload

Q = queue.Queue()


def recover() -> None:
    """Crash recovery: running states go back to queued, then re-enqueue FIFO."""
    pending = []
    for job in list_jobs():
        if job.get("state") in RUNNING:
            set_state(job, "queued")  # via set_state so stale progress clears
            log("recovered", job["id"])
        if job.get("state") == "queued":
            pending.append(job)
    for job in sorted(pending, key=lambda j: j.get("startedAt") or ""):
        Q.put(job["id"])


def run_job(job_id: str) -> None:
    job = read_job(job_id)
    if not job:
        return
    job_dir = job_directory(job_id)
    raw_path = os.path.join(job_dir, "raw.json")
    try:
        set_state(job, "fetching")
        stage_fetch(job, raw_path)

        set_state(job, "converting")
        stats = convert(raw_path, os.path.join(job_dir, "data.ndjson"),
                        progress_writer(job, "converting"),
                        filter_keys=job.get("filterableTags") or [],
                        keep_meta=bool(job.get("keepMeta")),
                        age_bands_days=job.get("ageBandsDays") or [])
        with open(os.path.join(job_dir, "stats.json"), "w",
                  encoding="utf-8") as f:
            json.dump(stats, f)
        job["stats"] = stats
        os.remove(raw_path)  # ~2 GB at metro scale; the nd-geojson supersedes it
        if not stats["features"]:
            # fail here with the real cause; tippecanoe would exit nonzero
            # with "Did not read any valid geometries" two stages later
            raise StageError("query matched no elements")
        write_formats(job, job_dir)

        set_state(job, "baking")
        stage_bake(job, job_dir)
        if config.STORE:
            job["storeKeys"] = upload(job, job_dir)
        set_state(job, "done")
    except Aborted:
        log("job", job_id, "aborted (deleted)")
    except StageError as error:
        fail(job, str(error), transient=error.transient)
    except Exception as error:
        fail(job, "%s: %s" % (type(error).__name__, error))


def write_formats(job: dict, job_dir: str) -> None:
    """Each requested format on its own: a failed one is recorded in
    formatErrors, its partial output removed, and the job goes on to bake."""
    ndjson_path = os.path.join(job_dir, "data.ndjson")
    writers = {
        "geojson": lambda path: write_geojson(ndjson_path, path),
        "gpkg": lambda path: write_gpkg(ndjson_path, path),
        "shapefile": lambda path: write_shapefile(
            ndjson_path, path, job.get("filterableTags") or []),
        "geoparquet": lambda path: write_geoparquet(ndjson_path, path),
    }
    job.pop("formatErrors", None)
    for name in job.get("formats") or []:
        output_path = os.path.join(job_dir, FORMATS[name])
        try:
            writers[name](output_path)
        except Aborted:
            raise
        except Exception as error:
            text = "%s: %s" % (type(error).__name__, error)
            job.setdefault("formatErrors", {})[name] = text
            log("job", job["id"], name, "failed:", text[:200])
            for path in (output_path, output_path + ".tmp"):
                if os.path.exists(path):
                    os.remove(path)


def fail(job: dict, error: str, transient: bool = False) -> None:
    # keep the run's own dict: a re-read would adopt the on-disk record's
    # generation and stomp a re-POSTed job (write_job couldn't tell them apart)
    job["error"] = error
    if not transient and job.get("state") == "fetching":
        # only Overpass's own refusals classify -- a bake-stage "out of
        # memory" from tippecanoe is host pressure, not the query ceiling
        kind = classify_error(error)
        if kind:
            job["errorKind"] = kind
    try:
        set_state(job, "failed")
    except Aborted:
        pass
    log("job", job["id"], "failed:", error[:200])


def worker() -> None:
    while True:
        job_id = Q.get()
        try:
            run_job(job_id)
            sweep()
        except Exception as error:
            # a sweep()/fail() error must not kill the only worker thread --
            # the HTTP surface would keep queueing jobs nobody runs
            log("worker error on", job_id, "-",
                "%s: %s" % (type(error).__name__, error))
        finally:
            Q.task_done()
