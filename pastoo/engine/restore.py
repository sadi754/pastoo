"""Getting files back - from the latest backup or from an old version of a bundle.

From the latest backup only the bundles holding the chosen files are
downloaded, only the chosen files are taken out of them, and each one is
checked against its sha1 before it is written. Old versions have no sha1 list;
zip's own checksum (CRC) is checked instead.
"""
import hashlib
import io
import os
import time
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed

from ..util import join
from . import blob

JOBS = 4        # bundles downloaded at the same time; files.ir takes ~4 s per request


class RestoreError(Exception):
    pass


def select(state, wanted):
    """Relative paths in the backup matching `wanted` (files or folders, "" = everything)."""
    out = []
    for w in wanted:
        w = w.replace("\\", "/").strip("/")
        hits = [r for r in state["files"] if not w or r == w or r.startswith(w + "/")]
        if not hits:
            raise RestoreError(f"not in the backup: {w or '(everything)'}")
        out += hits
    return sorted(set(out))


def plan(state, rels):
    """{bundle key: [rel, ...]} for the chosen files."""
    where = {}
    for key, u in state["units"].items():
        for rel in u.get("members") or []:
            where[rel] = key
    by_unit = {}
    for rel in rels:
        if rel not in where:
            raise RestoreError(f"no bundle known for {rel} - run a backup once with this version first")
        by_unit.setdefault(where[rel], []).append(rel)
    return by_unit


def restore(job, state, dest, rels, to_dir, overwrite=False, emit=lambda kind, msg, **d: None):
    """Write the files under to_dir/<their relative path>. Existing files are
    skipped unless overwrite. Up to JOBS bundles are downloaded at the same time -
    files.ir takes a few seconds per request, so this is most of the wait.
    Returns {"written", "skipped", "bad"}."""
    written, bad = 0, []
    by_unit = plan(state, rels)
    todo_units, skipped = [], []
    for key, members in sorted(by_unit.items()):
        u = state["units"][key]
        targets = {rel: os.path.join(to_dir, *rel.split("/")) for rel in members}
        todo = [rel for rel in members if overwrite or not os.path.exists(targets[rel])]
        skipped += [rel for rel in members if rel not in todo]
        if todo:
            todo_units.append((key, u, todo, targets))
    total = len(todo_units)
    with ThreadPoolExecutor(max_workers=max(1, min(JOBS, total))) as pool:
        futures = {pool.submit(_one_unit, dest, state, u, todo, targets): (key, u, len(todo))
                   for key, u, todo, targets in todo_units}
        for n, fut in enumerate(as_completed(futures), 1):
            key, u, count = futures[fut]
            done, failed = fut.result()     # a download error (RemoteError) ends the restore here
            written += done
            bad += failed
            for rel in failed:
                emit("bad", f"   CHECK FAILED, not written: {rel}", rel=rel)
            emit("bundle", f"[{n}/{total}] {key}  (in parts)" if u.get("parts") else f"[{n}/{total}] {key}  ({count} files)",
                 key=key, files=1 if u.get("parts") else count, bytes=u.get("size", 0))
    return {"written": written, "skipped": skipped, "bad": bad}


def _one_unit(dest, state, u, todo, targets):
    """Download one bundle and write its files: (written, files whose checksum failed)."""
    if u.get("parts"):              # one big file in parts: straight to the disk, checked as it comes
        rel = todo[0]
        return (1, []) if _write_parts(dest, u, targets[rel], state["files"][rel]) else (0, [rel])
    data = dest.download(u["id"])
    z = zipfile.ZipFile(io.BytesIO(data)) if u["zip"] else None
    cut = len(u["dir"]) + 1 if u["dir"] else 0
    written, bad = 0, []
    for rel in todo:
        content = z.read(rel[cut:]) if z else data
        if hashlib.sha1(content).hexdigest() != state["files"][rel]["sha1"]:
            bad.append(rel)
            continue
        os.makedirs(os.path.dirname(targets[rel]), exist_ok=True)
        with open(targets[rel], "wb") as f:
            f.write(content)
        mtime = state["files"][rel]["mtime"]
        os.utime(targets[rel], ns=(mtime, mtime))
        written += 1
    return written, bad


def _write_parts(dest, unit, target, known):
    """A file too big for one upload: its parts are downloaded into a temporary file next to
    the target. Parts an earlier, interrupted restore already finished stay on disk, so that
    restore carries on from the first missing one; the whole file is checked against its sha1
    before it takes the target's name (a bad leftover is thrown away and tried once more)."""
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp = target + ".pastoo-restoring"
    for attempt in (0, 1):
        if attempt:
            _remove(tmp)
        _download_parts(dest, unit, tmp)
        if _sha1_of(tmp) == known["sha1"]:
            os.replace(tmp, target)
            os.utime(target, ns=(known["mtime"], known["mtime"]))
            return True
    _remove(tmp)
    return False


def _download_parts(dest, unit, tmp):
    """All the parts into tmp, skipping the ones already there from an earlier run."""
    parts = blob.part_entries(dest, unit["id"])
    have, start = _done_parts(tmp, parts)
    with open(tmp, "ab" if have else "wb") as f:
        for entry in parts[start:]:
            f.write(dest.download(int(entry["id"])))


def _done_parts(tmp, parts):
    """(bytes already in tmp, index of the first part still to download) - cut a half-written
    part off so the next append starts at a part's edge."""
    try:
        size = os.path.getsize(tmp)
    except OSError:
        return 0, 0
    total, start = 0, 0
    for i, entry in enumerate(parts):
        n = int(entry.get("file_size") or 0)
        if n <= 0 or total + n > size:
            break
        total, start = total + n, i + 1
    if not total:
        return 0, 0
    with open(tmp, "r+b") as f:
        f.truncate(total)               # a part that was cut short is downloaded again
    return total, start


def _sha1_of(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


# ---- old versions (_versions) ----

def version_kind(state, version, data):
    """(folder, is it a zip bundle) of an old version. Versions from before
    this was kept: a bundle with the same key today has the same kind; else a
    .zip that opens as one is taken for a bundle."""
    folder = version["dir"] if version.get("dir") is not None else version["key"].rpartition("/")[0]
    if version.get("zip") is not None:
        return folder, version["zip"]
    if version["key"] in state["units"] and state["units"][version["key"]].get("zip") is not None:
        return folder, state["units"][version["key"]]["zip"]
    return folder, version["key"].lower().endswith(".zip") and zipfile.is_zipfile(io.BytesIO(data))


def version_files(state, version, data):
    """[[relative path, size, mtime]] of what an old version holds."""
    folder, zipped = version_kind(state, version, data)
    if not zipped:
        return [[version["key"], len(data), None]]
    out = []
    for info in zipfile.ZipFile(io.BytesIO(data)).infolist():
        if not info.is_dir():
            out.append([join(folder, info.filename), info.file_size, time.mktime(info.date_time + (0, 0, -1))])
    return out


def restore_version(state, version, data, rels, to_dir, overwrite=False, emit=lambda kind, msg, **d: None):
    """Like restore(), from one old version already downloaded (data)."""
    folder, zipped = version_kind(state, version, data)
    z = zipfile.ZipFile(io.BytesIO(data)) if zipped else None
    cut = len(folder) + 1 if folder else 0
    written, skipped, bad = 0, [], []
    for rel in rels:
        target = os.path.join(to_dir, *rel.split("/"))
        if os.path.exists(target) and not overwrite:
            skipped.append(rel)
            continue
        try:
            if z:
                info = z.getinfo(rel[cut:])
                content = z.read(info)              # raises if the CRC does not match
                mtime = time.mktime(info.date_time + (0, 0, -1))
            else:
                content, mtime = data, None
        except (KeyError, zipfile.BadZipFile, zlib.error) as e:
            bad.append(rel)
            emit("bad", f"   CHECK FAILED, not written: {rel} ({e})", rel=rel)
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as f:
            f.write(content)
        if mtime:
            os.utime(target, (mtime, mtime))
        written += 1
    return {"written": written, "skipped": skipped, "bad": bad}
