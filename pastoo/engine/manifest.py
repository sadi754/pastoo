"""_backup.json: the whole job state on the destination, so a backup can be
continued or restored from any PC (with only the job's settings and the key)."""
import json

from .. import VERSION
from ..store import empty

FORMAT = 1


def build(job, state, stamp):
    return json.dumps({
        "format": FORMAT,
        "app": f"Pastoo {VERSION}",
        "created": stamp,
        "job": {"id": job.id, "name": job.name, "source": job.source, "remote_root": job.remote_root,
                "bundle_limit": job.bundle_limit, "big_file": job.big_file,
                "keep_versions": job.keep_versions, "keep_days": job.keep_days,
                # so a restore on another PC can make a job with the same rules
                "skip_dir_names": list(job.skip_dir_names), "skip_paths": list(job.skip_paths),
                "skip_files": list(job.skip_files)},
        "folders": state["folders"],
        "units": state["units"],
        # size, date and sha1 only: the journal numbers mean something on this PC alone
        "files": {r: {k: f[k] for k in ("size", "mtime", "sha1")} for r, f in state["files"].items()},
        "versions": state["versions"],
    }, ensure_ascii=False, indent=1).encode("utf8")


def _newer(a, b):
    """files.ir can hold two entries of the same name when deleting the old one failed at the
    wrong moment (a 500, a dropped connection). The newest one is the real manifest - a stale
    one would make a restore on another PC bring back an old copy of the folder."""
    ka = a.get("created_at") or a.get("updated_at") or ""
    kb = b.get("created_at") or b.get("updated_at") or ""
    if ka != kb:
        return ka > kb
    return int(a.get("id") or 0) > int(b.get("id") or 0)


def _by_name(files):
    """{name: entry}, the newest entry when a name appears more than once."""
    out = {}
    for e in files:
        old = out.get(e["name"])
        if old is None or _newer(e, old):
            out[e["name"]] = e
    return out


def read(job, dest, cache=None):
    """(state, settings) rebuilt from the destination's _backup.json, or (None, None).

    cache: optional {job id: (manifest id, state, settings)} kept for the session, so
    browse and restore do not download the same _backup.json again. A new manifest (after
    a backup) has a new id, so the entry is replaced."""
    root = dest.find_root(job.remote_root)
    if root is None:
        return None, None
    entries = _by_name(e for e in dest.entries(root) if e["type"] != "folder")
    if job.manifest_name not in entries:
        return None, None
    manifest_id = int(entries[job.manifest_name]["id"])
    if cache is not None:
        hit = cache.get(job.id)
        if hit and hit[0] == manifest_id:
            return hit[1], hit[2]
    data = json.loads(dest.download(manifest_id))
    fmt = data.get("format")
    if fmt != FORMAT:
        if isinstance(fmt, int) and fmt > FORMAT:       # a backup made by a newer Pastoo
            raise ValueError(f"{job.manifest_name} was written by a newer Pastoo (format {fmt}); "
                             f"this Pastoo reads format {FORMAT} - update Pastoo to open it")
        raise ValueError(f"{job.manifest_name} has format {fmt}; this Pastoo reads format {FORMAT}")
    state = empty()
    state.update(root_id=root, manifest_id=manifest_id,
                 index_id=int(entries[job.index_name]["id"]) if job.index_name in entries else None,
                 folders=data["folders"], units=data["units"], files=data["files"], versions=data["versions"])
    settings = data.get("job") if isinstance(data.get("job"), dict) else {}
    if cache is not None:
        cache[job.id] = (manifest_id, state, settings)
    return state, settings


def fetch(job, dest, cache=None):
    """The job state from the destination's _backup.json, or None."""
    return read(job, dest, cache)[0]
