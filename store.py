"""Upload a finished job's outputs to the store with rclone.

The store is any rclone remote path, or a local directory, set by
PMTILER_STORE. Every output lands at `<prefix>/<job id>/<output name>`:
the job id is charset-validated and output names come from the OUTPUTS
allowlist, so no data-derived string reaches a key. Objects are uploaded
with `Content-Disposition: attachment`, which only HTTP-based remotes
(S3 and friends) store; a local directory has no headers to carry it.

Ceiling: a failed upload leaves the objects it already wrote in place.
"""
import os

import config
from bake import run_without_progress
from config import OUTPUTS

ATTACHMENT = "Content-Disposition: attachment"


def store_key(job_id: str, name: str) -> str:
    return "/".join(filter(None, (config.STORE_PREFIX, job_id, name)))


def upload(job: dict, job_dir: str) -> dict:
    """Upload every output present and return output name -> store key."""
    names = sorted(name for name in OUTPUTS
                   if os.path.isfile(os.path.join(job_dir, name)))
    includes = []
    for name in names:
        includes += ["--include", "/" + name]
    run_without_progress(job, job_dir, "rclone",
                         ["copy", "--header-upload", ATTACHMENT, *includes,
                          job_dir,
                          config.STORE + "/" + store_key(job["id"], "")])
    return {name: store_key(job["id"], name) for name in names}
