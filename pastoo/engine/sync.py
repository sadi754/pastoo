"""What has to move before the next backup, when the same folder is used on two PCs.

Three lists of files are compared, never the files themselves:

  base    what this PC knows it has - the local state, sha1 as of the last backup or sync
  mine    the folder on this PC right now
  theirs  the destination's _backup.json

A file that only `theirs` changed is pulled, one that only `mine` changed is left for the
next backup to upload, and one that both changed is a conflict the person decides. Theirs
is never asked to delete anything: a file gone from the destination is reported
(`deleted_remote`) and removed here only when the caller says so.
"""
import os

# why a file needs a decision instead of a plain pull
BOTH = "both"                       # edited on both PCs
REMOTE_DELETED = "remote_deleted"   # gone on the other PC, changed here
LOCAL_DELETED = "local_deleted"     # deleted here, changed on the other PC


def differ(a, b):
    """Does a file record differ from another? None means the file is not there."""
    if a is None or b is None:
        return (a is None) != (b is None)
    return a["sha1"] != b["sha1"]


def decide(base, mine, theirs):
    """{"pull", "push", "conflict", "deleted_remote", "deleted_local"} - relative paths.

    conflict holds (rel, why) with why one of BOTH / REMOTE_DELETED / LOCAL_DELETED.
    deleted_local is what the next backup deletes from the destination; deleted_remote is
    only a report unless the caller mirrors it."""
    out = {"pull": [], "push": [], "conflict": [], "deleted_remote": [], "deleted_local": []}
    for rel in sorted(set(base) | set(mine) | set(theirs)):
        b, m, t = base.get(rel), mine.get(rel), theirs.get(rel)
        mine_changed, theirs_changed = differ(m, b), differ(t, b)
        if not mine_changed and not theirs_changed:
            continue
        if theirs_changed and not mine_changed:
            (out["deleted_remote"] if t is None else out["pull"]).append(rel)
        elif mine_changed and not theirs_changed:
            (out["deleted_local"] if m is None else out["push"]).append(rel)
        elif m is None and t is None:
            continue                                    # deleted on both: nothing to do
        elif m is not None and t is not None and m["sha1"] == t["sha1"]:
            continue                                    # the same edit on both PCs
        else:
            out["conflict"].append(
                (rel, REMOTE_DELETED if t is None else LOCAL_DELETED if m is None else BOTH))
    return out


def summary(d):
    """One line for the log and the task panel."""
    line = f"{len(d['pull'])} to get, {len(d['push'])} to send"
    if d["deleted_remote"]:
        line += f", {len(d['deleted_remote'])} deleted on the destination"
    if d["conflict"]:
        line += f", {len(d['conflict'])} conflict(s)"
    return line


def clean(d):
    """Is there nothing to do at all?"""
    return not any(d[k] for k in ("pull", "push", "conflict", "deleted_remote", "deleted_local"))


def side_by_side(rel, stamp):
    """The name the version that loses a conflict is kept under, so no edit is ever
    thrown away: 'a/report.txt' -> 'a/report (conflict 2026-12-11 15-30-00).txt'."""
    folder, name = os.path.split(rel)
    stem, ext = os.path.splitext(name)
    return f"{folder + '/' if folder else ''}{stem} (conflict {stamp}){ext}"
