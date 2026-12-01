"""Download bundles and check every file in them against the sha1 taken at backup time.
Up to JOBS bundles are downloaded at the same time (files.ir takes a few seconds per request)."""
import hashlib
import io
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed

from ..remote.base import RemoteError
from . import blob

JOBS = 4


def verify(state, dest, keys, emit=lambda kind, msg, **d: None, cancel=None):
    """Returns {"bundles", "files", "problems": [[bundle, file or "", what]]}."""
    problems, files = [], 0
    total = len(keys)
    with ThreadPoolExecutor(max_workers=max(1, min(JOBS, total))) as pool:
        futures = {pool.submit(_check_unit, dest, state, key, state["units"][key]): key for key in keys}
        for i, fut in enumerate(as_completed(futures), 1):
            key = futures[fut]
            if cancel is not None and cancel.is_set():      # stopped: no more waiting for downloads
                pool.shutdown(wait=False, cancel_futures=True)
                break
            found, count = fut.result()
            files += count
            problems += found
            unit = state["units"][key]
            where = " (in parts)" if unit.get("parts") else f"  ({count} files)"
            emit("bundle", f"[{i}/{total}] {'OK     ' if not found else 'PROBLEM'}  {key}{where}",
                 i=i, total=total, key=key, bad=len(found))
    return {"bundles": len(keys), "files": files, "problems": problems}


def _check_unit(dest, state, key, u):
    """(problems, files checked) for one bundle."""
    if u.get("parts"):              # one big file in parts: checked as it streams in
        members = u.get("members") or []
        return _verify_parts(dest, key, u, state), len(members)
    try:
        data = dest.download(u["id"])
    except RemoteError as e:
        return [[key, "", f"download failed: {e}"]], 0
    found = []
    if len(data) != u["size"]:
        found.append([key, "", f"{len(data)} bytes, expected {u['size']}"])
    members = u.get("members") or []
    if u.get("zip"):
        cut = len(u["dir"]) + 1 if u["dir"] else 0
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
            for rel in members:
                try:
                    ok = hashlib.sha1(z.read(rel[cut:])).hexdigest() == state["files"][rel]["sha1"]
                except KeyError:
                    found.append([key, rel, "missing from the zip"])
                    continue
                except (zipfile.BadZipFile, zlib.error) as e:
                    found.append([key, rel, f"damaged ({e})"])
                    continue
                if not ok:
                    found.append([key, rel, "content differs"])
        except zipfile.BadZipFile as e:
            found.append([key, "", f"not a readable zip ({e})"])
    elif members and hashlib.sha1(data).hexdigest() != state["files"][members[0]]["sha1"]:
        found.append([key, members[0], "content differs"])
    return found, len(members)


def _verify_parts(dest, key, u, state):
    h, size = hashlib.sha1(), 0
    try:
        for chunk in blob.chunks(dest, u):
            h.update(chunk)
            size += len(chunk)
    except RemoteError as e:
        return [[key, "", f"download failed: {e}"]]
    found = []
    if size != u["size"]:
        found.append([key, "", f"{size} bytes, expected {u['size']}"])
    members = u.get("members") or []
    if members and h.hexdigest() != state["files"][members[0]]["sha1"]:
        found.append([key, members[0], "content differs"])
    return found
