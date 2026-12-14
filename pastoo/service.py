"""The app's side of the engine: job status, "check for changes", and one
heavy job at a time in a background thread - a backup, a restore or a verify.

Listeners get plain dicts (called from worker threads):
    {"type": "job", "job": status(job)}              a job's card changed
    {"type": "run", "run": run_info, "line": str}    progress of the running backup
    {"type": "task", "task": task_info, "line": str} progress of a restore or verify
"""
import collections
import logging
import os
import random
import threading
import time

from . import autostart, backuplog, i18n, jobs as jobs_mod, keystore, settings as settings_mod
from .settings import GB, MB
from .engine import blob, manifest, restore as restore_mod, runner, scan, sync as sync_mod
from .engine.plan import plan_units
from .engine.scan import measure
from .engine.verify import verify
from .remote.base import RemoteError
from .remote.filesir import FilesIr, load_key
from .runlock import RunLock
from .store import Store, empty

log = logging.getLogger(__name__)

LOG_LINES = 200             # lines of the current run kept for a window that opens late


def _schedule_from(d):
    """The automatic-backup fields of a job form, checked."""
    mode = d.get("schedule", "off")
    if mode not in jobs_mod.SCHEDULES:
        raise ValueError("automatic backup: off, every day or every few hours")
    at = d.get("schedule_time", "21:00")
    try:
        hh, mm = (int(x) for x in at.split(":"))
        valid = 0 <= hh < 24 and 0 <= mm < 60
    except (AttributeError, ValueError):
        valid = False
    if not valid:
        raise ValueError("automatic backup: a time such as 21:00")
    hours = d.get("schedule_hours", 6)
    if not isinstance(hours, int) or isinstance(hours, bool) or not 1 <= hours <= 168:
        raise ValueError("automatic backup: every 1 to 168 hours")
    return {"schedule": mode, "schedule_time": f"{hh:02d}:{mm:02d}", "schedule_hours": hours}


def next_auto(job, last, now=None):
    """When the job's next automatic backup is due (a time, maybe in the past: due now), or None
    when it has none. last: when it was last backed up or tried (0 = never)."""
    now = now or time.time()
    if job.schedule == "hours":
        return (last or 0) + job.schedule_hours * 3600
    if job.schedule == "daily":
        hh, mm = (int(x) for x in job.schedule_time.split(":"))

        def at(day_offset):                     # that time of day, day_offset days from today
            t = time.localtime(now)
            return time.mktime((t.tm_year, t.tm_mon, t.tm_mday + day_offset, hh, mm, 0, 0, 0, -1))

        slot = at(0) if at(0) <= now else at(-1)        # the latest time that has come
        if (last or 0) < slot:
            return slot                                 # missed (the PC was off) or just reached: due now
        return at(1) if slot == at(0) else at(0)
    return None


class BackupService:
    def __init__(self, store_factory=Store, destination_factory=None, lock_factory=RunLock):
        self.store_factory = store_factory          # one Store per thread (SQLite connections are per thread)
        self.destination_factory = destination_factory or (lambda: FilesIr(load_key(), on_retry=self._line))
        self.key_check = lambda key: FilesIr(key).find_root("Pastoo key check")   # raises if files.ir refuses
        self.lock_factory = lock_factory
        self.listeners = []
        self.pending = {}           # job id -> what "check for changes" found
        self.run = None             # info about the running backup, None when idle
        self.task = None            # info about a running restore or verify
        self.last_usage = None      # usage() as last seen
        self._cancel = threading.Event()
        self._busy = threading.Lock()   # one backup / restore / verify at a time (in this app)
        self._versions = collections.OrderedDict()     # version id -> downloaded bytes (a few, for browsing)
        self._manifest_cache = {}   # job id -> (manifest id, state, settings), so browse and restore read it once
        self._root_cache = {}       # the same by folder name, for the Restore-from picker

    # ---- status ----

    def jobs(self):
        return jobs_mod.JOBS

    def status(self, job):
        store = self.store_factory()
        try:
            state = store.load(job)
            runs = store.runs(job, limit=50)
        finally:
            store.close()
        last = runs[0] if runs else None
        last_ok = next((r for r in runs if r["status"] in ("ok", "nothing")), None)
        auto = next_auto(job, self._last_attempt(job, last))
        return {
            "schedule": job.schedule, "schedule_time": job.schedule_time, "schedule_hours": job.schedule_hours,
            "next_auto": auto,
            "id": job.id, "name": job.name, "source": job.source, "remote_root": job.remote_root,
            "restore_only": job.restore_only,
            "files": len(state["files"]),
            "size": sum(f["size"] for f in state["files"].values()),
            "bundles": len(state["units"]),
            "remote_size": sum(u["size"] for u in state["units"].values()),
            "versions": len(state["versions"]),
            "versions_size": sum(v["size"] for v in state["versions"]),
            "last_run": last,
            "last_ok": last_ok["finished"] if last_ok else None,
            "recent": runs[:8],
            "pending": self.pending.get(job.id),
            "running": bool(self.run and self.run["job"] == job.id),
        }

    def statuses(self):
        return [self.status(j) for j in self.jobs()]

    @staticmethod
    def _last_attempt(job, last_run):
        """When the job was last backed up or tried: its latest run, or an automatic check that found
        nothing to do (those aren't kept in the history, so they don't fill it up)."""
        checked = (settings_mod.load().get("auto_checked") or {}).get(job.id) or 0
        return max(checked, last_run["started"] if last_run and last_run["status"] != "busy" else 0)

    def due_job(self, now=None):
        """A job whose automatic backup is due now, or None."""
        now = now or time.time()
        for job in self.jobs():
            if job.restore_only or job.schedule == "off":
                continue
            store = self.store_factory()
            try:
                runs = store.runs(job, limit=1)
            finally:
                store.close()
            when = next_auto(job, self._last_attempt(job, runs[0] if runs else None), now)
            if when is not None and when <= now:
                return job
        return None

    def health(self, reminder_days=None):
        """For the tray: "running", "failed", "held" (an automatic backup waits for a look), "old" (no
        good backup for a while) or "ok"."""
        reminder_days = reminder_days or settings_mod.load()["reminder_days"]
        if self.run:
            return "running", self.run
        statuses = [s for s in self.statuses() if not s["restore_only"]]
        if not statuses:
            return "old", None      # nothing set up yet
        for s in statuses:
            if s["last_run"] and s["last_run"]["status"] == "failed":
                return "failed", s
        for s in statuses:
            if s["last_run"] and s["last_run"]["status"] == "held":
                return "held", s
        oldest = min(statuses, key=lambda s: s["last_ok"] or 0)
        old = not oldest["last_ok"] or time.time() - oldest["last_ok"] > reminder_days * 86400
        return ("old" if old else "ok"), oldest

    def history(self, job_id, before=None, limit=50):
        store = self.store_factory()
        try:
            return store.runs(jobs_mod.get(job_id), limit=limit, before=before)
        finally:
            store.close()

    def run_detail(self, job_id, run_id):
        """One run with its file lists. Runs from before the lists were kept get
        their report text from files.ir instead (report_text)."""
        job = jobs_mod.get(job_id)
        store = self.store_factory()
        try:
            run = store.run(job, run_id)
            state = store.load(job) if run and not run["changes"] and run["report"] else None
        finally:
            store.close()
        if state:
            try:
                dest = self.destination_factory()
                name = run["report"].rpartition("/")[2]
                entry = next(e for e in dest.entries(state["folders"][job.changes_dir]) if e["name"] == name)
                run["report_text"] = dest.download(int(entry["id"])).decode("utf8")
            except (RemoteError, KeyError, StopIteration, OSError) as e:
                run["report_text"] = f"(the report {run['report']} could not be read from files.ir: {e})"
        return run

    def preview(self, job_id):
        """Scan now and list the changes file by file (also refreshes "pending")."""
        job = jobs_mod.get(job_id)
        store = self.store_factory()
        try:
            state = store.load(job)
            sc = runner.scan(job, state)
            runner.annotate(state, sc)          # bundles from the first script: so deleted files show their bundle
            result = dict(runner.changes(state, sc), checked=time.time())
        finally:
            store.close()
        self.pending[job.id] = self._pending(sc)
        self._publish_job(job)
        return result

    # ---- actions ----

    def check(self, job_id):
        """Scan without uploading; the result lands in status()["pending"]."""
        job = jobs_mod.get(job_id)
        threading.Thread(target=self._check, args=(job,), name="check", daemon=True).start()

    def start(self, job_id, auto=False):
        """Start a backup; False if one is already running. auto: an automatic one - it waits for
        a look first when runner.guard() says so."""
        job = jobs_mod.get(job_id)
        if not self._busy.acquire(blocking=False):
            return False
        self._cancel.clear()
        self.run = {"job": job.id, "name": job.name, "phase": "scanning", "started": time.time(), "auto": auto,
                    "i": 0, "total": 0, "sent": 0, "lines": [], "result": None}
        threading.Thread(target=self._run, args=(job, auto), name="backup", daemon=True).start()
        return True

    def stop(self):
        self._cancel.set()

    def wait_idle(self, timeout):
        """After stop(): wait until the run has saved its state and ended."""
        if self._busy.acquire(timeout=timeout):
            self._busy.release()

    # ---- workers ----

    def _publish(self, message):
        for fn in list(self.listeners):
            try:
                fn(message)
            except Exception:
                log.exception("A listener failed")

    def _publish_job(self, job):
        self._publish({"type": "job", "job": self.status(job)})

    def _line(self, msg, **update):
        backuplog.write(msg)
        if self.run is None:
            return
        self.run.update(update)
        self.run["lines"] = (self.run["lines"] + msg.split("\n"))[-LOG_LINES:]
        self._publish({"type": "run", "run": dict(self.run), "line": msg})     # a copy: the run goes on changing

    def _pending(self, sc):
        return {"new": len(sc.new), "changed": len(sc.changed), "deleted": len(sc.gone),
                "todo": len(sc.todo), "stale": len(sc.stale), "bundles": len(sc.units),
                "files": len(sc.files), "busy": sc.busy[:5], "busy_count": len(sc.busy),
                "waiting": len(sc.waiting), "checked": time.time()}

    def _check(self, job):
        store = self.store_factory()
        try:
            state = store.load(job)
            sc = runner.scan(job, state)
            self.pending[job.id] = self._pending(sc)
        except Exception as e:
            log.exception("Checking for changes failed")
            self.pending[job.id] = {"error": str(e), "checked": time.time()}
        finally:
            store.close()
        self._publish_job(job)

    def _run(self, job, auto=False):
        status, fields = "failed", {}
        store = self.store_factory()
        lock = self.lock_factory()
        locked = lock.acquire()
        try:
            if locked:
                self._publish_job(job)          # the card shows "running"
                status, fields = self._backup(job, store, auto)
            else:
                self._line("== another backup is running (the command line?) - try again when it is done")
                status, fields = "busy", {"error": "another backup was running"}
        except runner.SourceMissing as e:       # expected now and then (a drive not plugged in): no traceback
            self._line(f"== {e}")
            fields = dict(fields, error=str(e))
        except Exception as e:
            log.exception("Backup failed")
            self._line(f"== error: {e}")
            fields = dict(fields, error=str(e))
        finally:
            if locked:
                lock.release()
            store.close()
            if auto:
                self._auto_checked(job)         # tried, whatever came of it: next time at the next slot
            if status in ("ok", "nothing"):
                self.pending[job.id] = dict(self.pending.get(job.id) or {}, new=0, changed=0, deleted=0, todo=0,
                                            stale=0, checked=time.time())
            if status == "ok":
                self.refresh_usage()
            self.run.update(phase="done", result={"status": status, **fields})
            self._publish({"type": "run", "run": dict(self.run), "line": ""})
            self.run = None
            self._busy.release()
            self._publish_job(job)

    def _backup(self, job, store, auto=False):
        """One run, recorded in the history (an automatic one that finds nothing to do is not, so
        the history doesn't fill up with them). Returns (status, fields)."""
        state = store.load(job)
        sc = runner.scan(job, state, warn=self._line)
        if runner.annotate(state, sc):
            store.save(job, state)
        self.pending[job.id] = self._pending(sc)
        self._line(sc.summary(job), phase="uploading", total=len(sc.todo))
        fields = {"new": len(sc.new), "changed": len(sc.changed), "deleted": len(sc.gone)}
        details = runner.changes(state, sc)
        if not runner.needs_run(state, sc):
            pruned = runner.due_prune(job, state)   # nothing changed, but old versions are past their time
            if pruned:
                runner.prune(job, state, self.destination_factory(), time.time(), self._emit)
            if pruned or runner.remember(state, sc):
                store.save(job, state)
            self._line("== nothing changed")
            if not auto:
                store.finish_run(store.start_run(job), "nothing", **fields)
            return "nothing", fields
        reason = runner.guard(state, sc) if auto else None
        if reason:
            self._line(f"== held: {reason} - look at the changes, then press Back up now if they are right")
            self.pending[job.id]["held"] = reason
            store.finish_run(store.start_run(job), "held", changes=details, error=reason, **fields)
            return "held", dict(fields, error=reason)
        run_id = store.start_run(job)
        status = "failed"
        try:
            res = runner.upload(job, state, sc, self.destination_factory(), save=lambda: store.save(job, state),
                                emit=self._emit, cancel=self._cancel)
            status = "ok"
            fields.update(bundles=res["bundles"], sent=res["sent"], report=res["report"])
        except runner.Cancelled:
            status = "cancelled"
        except runner.Failed as e:
            fields["error"] = f"{len(e.keys)} bundles failed"
        except RemoteError as e:
            self._line(f"== error: {e}")
            fields["error"] = str(e)
        finally:
            store.finish_run(run_id, status, changes=details, **fields)
        return status, fields

    @staticmethod
    def _auto_checked(job):
        data = settings_mod.load()
        data.setdefault("auto_checked", {})[job.id] = time.time()
        settings_mod.save(data)

    def _emit(self, kind, msg, **data):
        update = {}
        if kind == "bundle":
            update = {"i": data["i"], "sent": (self.run or {}).get("sent", 0) + (
                data["size"] if data["action"] != "adopted" else 0)}
        elif kind == "bundle_failed":
            update = {"i": data["i"]}
        elif kind == "done":
            update = {"phase": "finishing"}
        self._line(msg, **update)

    # ---- restore and verify ----

    def _restore_state(self, job):
        """The job's state for restore: the local database, or _backup.json from the
        destination when this PC has never backed this job up (restore on a new computer).
        A restore-only job always reads the destination: it has no backup of its own, and a
        leftover state from an earlier restore of the same folder would restore that old copy."""
        if job.restore_only:
            return manifest.fetch(job, self.destination_factory(), cache=self._manifest_cache) or empty()
        store = self.store_factory()
        try:
            state = store.load(job)
        finally:
            store.close()
        if state["files"]:
            return state
        return manifest.fetch(job, self.destination_factory(), cache=self._manifest_cache) or state

    def adopt_restore_job(self, job_id, source):
        """After a restore on another PC: make the folder the files now live in this job's folder
        to back up. The rules and the file list come from _backup.json, so the next backup sends
        only what changed instead of uploading everything again."""
        if self.run or self.task:
            raise ValueError("wait until the backup / restore / check has finished")
        try:
            job = jobs_mod.get(job_id)
        except KeyError:
            raise ValueError("that job is gone") from None
        if not job.restore_only:
            raise ValueError("this job backs up a folder already")
        folder = os.path.normpath((source or "").strip())
        if not os.path.isabs(folder) or not os.path.isdir(folder):
            raise ValueError(f"no such folder: {folder}")
        dest = self.destination_factory()
        state, info = manifest.read(job, dest, cache=self._manifest_cache)
        if not state or not state["files"]:
            raise ValueError(f"there is no {job.manifest_name} on {dest.label} to carry on from")
        info = info or {}

        def strings(key):
            v = info.get(key)
            return tuple(s.strip() for s in v if isinstance(s, str) and s.strip())[:500] if isinstance(v, list) else ()

        def number(key, default, low, high):
            v = info.get(key, default)
            return v if isinstance(v, (int, float)) and not isinstance(v, bool) and low <= v <= high else default

        data = settings_mod.load()
        i = next((i for i, j in enumerate(data["jobs"]) if j["id"] == job.id), None)
        if i is None:
            raise ValueError("that job is gone")
        name = info.get("name")
        new = jobs_mod.Job(
            id=job.id,
            name=(name.strip()[:60] if isinstance(name, str) and name.strip() else job.name),
            source=folder, remote_root=job.remote_root,
            skip_dir_names=strings("skip_dir_names"), skip_paths=strings("skip_paths"),
            skip_files=strings("skip_files"),
            bundle_limit=number("bundle_limit", job.bundle_limit, 1, 45 << 20),
            big_file=number("big_file", job.big_file, 1, 45 << 20),
            keep_versions=number("keep_versions", job.keep_versions, 1, 100),
            keep_days=number("keep_days", job.keep_days, 0, 3650))
        data["jobs"][i] = new.to_dict()
        settings_mod.save(data)
        jobs_mod.reload()
        store = self.store_factory()
        try:
            store.save(new, state)          # what is on files.ir now, so the scan finds only changes
        finally:
            store.close()
        self.pending.pop(job.id, None)
        return new.to_dict()

    def browse(self, job_id):
        """What the Restore page shows: every file of the latest backup and the old versions."""
        job = jobs_mod.get(job_id)
        store = self.store_factory()
        try:
            state = self._restore_state(job)
            check = store.last_check(job)
        finally:
            store.close()
        return {
            "source": job.source,
            "restore_only": job.restore_only,
            "files": [[rel, f["size"], f["mtime"] / 1e9] for rel, f in sorted(state["files"].items())],
            "versions": sorted(state["versions"], key=lambda v: (-v["created"], v["key"])),
            "remote_size": sum(u["size"] for u in state["units"].values()),
            "bundles": len(state["units"]),
            "last_check": check,
        }

    def root_info(self, root_name):
        """How many files and bytes a folder on the destination holds - for the Restore-from
        picker, for the folder chosen there (reading its _backup.json, once per session)."""
        name = (root_name or "").strip()
        if not name or len(name) > 100 or any(c in name for c in '/\\:*?"<>|'):
            raise ValueError("that folder name does not look right")
        job = jobs_mod.Job(id=name, name=name, source="", remote_root=name, restore_only=True)
        state = manifest.fetch(job, self.destination_factory(), cache=self._root_cache)
        if not state:
            return {"files": 0, "size": 0}
        return {"files": len(state["files"]), "size": sum(f["size"] for f in state["files"].values())}

    def _version(self, job, version_id):
        state = self._restore_state(job)
        version = next((v for v in state["versions"] if v["id"] == version_id), None)
        if version is None:
            raise KeyError(f"no old version {version_id}")
        if version_id not in self._versions:
            self._versions[version_id] = blob.read(self.destination_factory(), version)
            while len(self._versions) > 3:
                self._versions.popitem(last=False)
        return state, version, self._versions[version_id]

    def version_files(self, job_id, version_id):
        """[[path, size, mtime]] inside an old version (downloads it)."""
        state, version, data = self._version(jobs_mod.get(job_id), version_id)
        return restore_mod.version_files(state, version, data)

    def start_restore(self, job_id, source, rels, to, overwrite=False):
        """source: "latest" or an old version's id; to: a folder ("" = the job's own folder).
        Returns None when started, else why not."""
        job = jobs_mod.get(job_id)
        return self._start_task("restore", job, self._restore, source, list(rels), to or job.source, overwrite)

    def start_verify(self, job_id, sample=None):
        """Check `sample` random bundles, or all of them (None). Returns None when started, else why not."""
        job = jobs_mod.get(job_id)
        return self._start_task("verify", job, self._verify, sample)

    def start_sync(self, job_id, delete_remote=False, resolution="ask"):
        """Bring this folder in line with the destination before the next backup: files only the
        other PC changed are downloaded, files only changed here are left for the backup to send.
        `delete_remote`: also delete here what was deleted on the other PC.
        `resolution`: what to do with a file both PCs changed - "ask" leaves it alone and
        reports it, "mine" keeps this PC's copy (the backup sends it), "theirs" takes theirs
        and keeps this PC's copy as a conflict file. Returns None when started, else why not."""
        if resolution not in ("ask", "mine", "theirs"):
            raise ValueError("a sync decision is ask, mine or theirs")
        job = jobs_mod.get(job_id)
        if job.restore_only:
            raise ValueError("this job only reads a backup; it has no folder to sync")
        return self._start_task("sync", job, self._sync, bool(delete_remote), resolution)

    def _sync(self, job, delete_remote, resolution):
        store = self.store_factory()
        run_id = store.start_run(job, "sync")
        status, fields = "failed", {}
        try:
            dest = self.destination_factory()
            if not os.path.isdir(job.source):
                raise ValueError(f"no such folder: {job.source}")
            self._task_line("== reading the destination's _backup.json (one request) ...")
            theirs, info = manifest.read(job, dest, cache=self._manifest_cache)
            if not theirs or not theirs["files"]:
                raise ValueError(f"there is no {job.manifest_name} on {dest.label} to sync with "
                                 f"- back this folder up once first")
            base = dict(store.load(job)["files"])
            if not base:
                self._task_line("== this PC has no record of this job yet; a copy that is already the "
                                "same counts as unchanged, anything else is one of the conflicts")
            self._task_line(f"== comparing {len(theirs['files'])} file(s) on the destination with "
                            f"{job.source} ...")
            mine, busy = scan.hash_files(job, scan.local_files(job), base)
            if busy:
                raise ValueError(f"{len(busy)} file(s) are being written to - try again in a moment: {busy[0]}")
            plan = sync_mod.decide(base, mine, theirs["files"])
            self._task_line(f"== {sync_mod.summary(plan)}", total=len(plan["pull"]))

            keep_here = list(plan["push"]) + list(plan["deleted_local"])
            pull = list(plan["pull"])
            for rel, why in plan["conflict"]:
                if resolution == "mine":
                    keep_here.append(rel)           # the next backup sends this PC's copy
                elif resolution == "theirs":
                    pull.append(rel)
                    self._keep_aside(job, rel)      # this PC's copy is not thrown away
            delete = [rel for rel in plan["deleted_remote"] if delete_remote]

            written = 0
            if pull:
                self._download_preflight(theirs)
                self._task_line(f"== getting {len(pull)} file(s) from {len(restore_mod.plan(theirs, pull))} bundles",
                                total=len(restore_mod.plan(theirs, pull)), bytes_done=0,
                                bytes_total=sum(theirs["units"][k]["size"]
                                                for k in restore_mod.plan(theirs, pull)))
                res = restore_mod.restore(job, theirs, dest, pull, job.source, overwrite=True, emit=self._task_emit)
                written = res["written"]
            for rel in delete:
                self._remove(job, rel)
            for rel in keep_here:
                self._task_line(f"   to send on the next backup: {rel}")

            state = {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v)
                     for k, v in theirs.items()}
            for rel in keep_here + delete:
                state["files"].pop(rel, None)       # so the next backup sees a change, not a stale sha1
            store.save(job, state)
            status = "ok" if written or delete else "nothing"
            fields = {"new": written, "changed": 0, "deleted": len(delete), "bundles": 0, "sent": 0}
            self._task_line(f"== done: {written} file(s) brought in, {len(keep_here)} change(s) wait for the next "
                            f"backup" + (f", {len(delete)} deleted" if delete else "")
                            + (f", {len(plan['conflict'])} conflict(s)"
                               if plan["conflict"] and resolution == "ask" else ""))
            return {"status": status, "written": written, "deleted": delete[:200],
                    "to_send": keep_here[:200], "to_send_count": len(keep_here),
                    "conflicts": [[rel, why] for rel, why in plan["conflict"][:200]],
                    "conflict_count": len(plan["conflict"]),
                    "deleted_remote": plan["deleted_remote"][:200],
                    "deleted_remote_count": len(plan["deleted_remote"]),
                    "resolution": resolution}
        except Exception as e:                      # also in the History: a sync that could not start
            fields["error"] = str(e)
            raise
        finally:
            store.finish_run(run_id, status, **fields)
            store.close()

    def _keep_aside(self, job, rel):
        """This PC's copy of a file whose other copy is taken from the destination - kept next to
        it under a conflict name, so the edit is still there to compare or merge."""
        path = os.path.join(job.source, *rel.split("/"))
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError as e:
            self._task_line(f"   cannot keep a copy of {rel}: {e.strerror or e}")
            return
        target = os.path.join(job.source, *sync_mod.side_by_side(
            rel, time.strftime("%Y-%m-%d %H-%M-%S")).split("/"))
        with open(target, "wb") as f:
            f.write(data)
        self._task_line(f"   kept this PC's copy as {os.path.relpath(target, job.source)}")

    def _remove(self, job, rel):
        path = os.path.join(job.source, *rel.split("/"))
        try:
            os.remove(path)
        except FileNotFoundError:
            return
        self._task_line(f"   deleted (it was deleted on the destination): {rel}")

    def _start_task(self, kind, job, target, *args):
        if not self._busy.acquire(blocking=False):
            return "A backup, restore or check is running already."
        lock = self.lock_factory()
        if not lock.acquire():
            self._busy.release()
            return "A backup is running (the command line?) - try again when it is done."
        self._cancel.clear()
        self.task = {"kind": kind, "job": job.id, "name": job.name, "phase": "working", "started": time.time(),
                     "i": 0, "total": 0, "lines": [], "result": None}
        threading.Thread(target=self._task_main, args=(job, lock, target, args), name=kind, daemon=True).start()
        return None

    def _task_main(self, job, lock, target, args):
        try:
            result = target(job, *args)
        except (ValueError, KeyError, RemoteError) as e:     # a request that can't be done - no traceback needed
            self._task_line(f"== error: {e}")
            result = {"status": "failed", "error": str(e)}
        except Exception as e:
            log.exception("%s failed", self.task["kind"])
            self._task_line(f"== error: {e}")
            result = {"status": "failed", "error": str(e)}
        finally:
            lock.release()
        self.task.update(phase="done", result=result)
        self._publish({"type": "task", "task": dict(self.task), "line": ""})
        self.task = None
        self._busy.release()
        self._publish_job(job)

    def _task_line(self, msg, **update):
        backuplog.write(msg)
        self.task.update(update)
        self.task["lines"] = (self.task["lines"] + msg.split("\n"))[-LOG_LINES:]
        self._publish({"type": "task", "task": dict(self.task), "line": msg})

    def _task_emit(self, kind, msg, **data):
        update = {}
        if kind == "bundle":
            update["i"] = self.task["i"] + 1
            if isinstance(data.get("bytes"), int):     # how much of the restore is done
                update["bytes_done"] = self.task.get("bytes_done", 0) + data["bytes"]
        self._task_line(msg, **update)

    def _download_preflight(self, state):
        """One small download before a restore or check: a bad certificate, no network or a
        refused download server is one clear message at the start instead of a lost bundle."""
        entry = next((u["id"] for u in state["units"].values()
                      if isinstance(u.get("id"), int) and not u.get("parts")), None) or state["manifest_id"]
        if not entry:
            return
        self._task_line("== trying the download server with one small request ...")
        self.destination_factory().check_download(entry)

    def _restore(self, job, source, rels, to, overwrite):
        if not os.path.isabs(to):
            raise ValueError(f"not a full folder path: {to}")
        store = self.store_factory()
        run_id = store.start_run(job, "restore")
        status = "failed"
        fields = {"changes": {"to": to, "source": "latest" if source == "latest" else int(source)}}
        try:
            self._download_preflight(self._restore_state(job))
            if source == "latest":
                state = self._restore_state(job)
                unknown = [r for r in rels if r not in state["files"]]
                if unknown:
                    raise ValueError(f"not in the backup: {unknown[0]}")
                by_unit = restore_mod.plan(state, rels)
                self._task_line(f"== restore {len(rels)} files from the latest backup ({len(by_unit)} bundles) into {to}",
                                total=len(by_unit), bytes_done=0,
                                bytes_total=sum(state["units"][k]["size"] for k in by_unit))
                res = restore_mod.restore(job, state, self.destination_factory(), rels, to, overwrite=overwrite,
                                          emit=self._task_emit)
            else:
                self._task_line(f"== restore {len(rels)} files from an old version into {to}", total=1)
                state, version, data = self._version(job, int(source))
                known = {f[0] for f in restore_mod.version_files(state, version, data)}
                unknown = [r for r in rels if r not in known]
                if unknown:
                    raise ValueError(f"not in that version: {unknown[0]}")
                res = restore_mod.restore_version(state, version, data, rels, to, overwrite=overwrite,
                                                  emit=self._task_emit)
                self._task_line(f"[1/1] {version['stamp']}/{version['key']}", i=1)
            self._task_line(f"== done: {res['written']} files written"
                            + (f", {len(res['skipped'])} already there (skipped)" if res["skipped"] else "")
                            + (f", {len(res['bad'])} FAILED THE CHECK" if res["bad"] else ""))
            status = "failed" if res["bad"] else "ok"
            fields.update(new=res["written"], changed=len(res["skipped"]), deleted=len(res["bad"]))
            return {"status": status, "written": res["written"], "to": to,
                    "skipped": res["skipped"][:200], "skipped_count": len(res["skipped"]), "bad": res["bad"][:200]}
        except Exception as e:                  # also in the History: a restore that could not start
            fields["error"] = str(e)
            raise
        finally:
            store.finish_run(run_id, status, **fields)
            store.close()

    def _verify(self, job, sample):
        store = self.store_factory()
        try:
            state = self._restore_state(job)     # on a PC that never backed this job up: the manifest
            keys = sorted(state["units"])
            if sample:
                keys = sorted(random.sample(keys, min(sample, len(keys))))
            size = sum(state["units"][k]["size"] for k in keys)
            self._download_preflight(state)
            self._task_line(f"== checking {len(keys)} of {len(state['units'])} bundles ({size / 1048576:.1f} MB)",
                            total=len(keys))
            res = verify(state, self.destination_factory(), keys, emit=self._task_emit, cancel=self._cancel)
            stopped = self._cancel.is_set()
            if not stopped:
                store.add_check(job, sample is None, res["bundles"], res["files"], res["problems"])
        finally:
            store.close()
        for bundle, rel, what in res["problems"][:50]:
            self._task_line(f"   PROBLEM {bundle} {rel}: {what}")
        self._task_line("== stopped" if stopped else
                        f"== checked {res['files']} files in {res['bundles']} bundles: "
                        + (f"{len(res['problems'])} PROBLEMS" if res["problems"] else "all good"))
        return {"status": "cancelled" if stopped else "failed" if res["problems"] else "ok",
                "bundles": res["bundles"], "files": res["files"], "problems": res["problems"][:200]}

    # ---- settings ----

    def _has_backup(self, job):
        store = self.store_factory()
        try:
            state = store.load(job)
        finally:
            store.close()
        return bool(state["root_id"] or state["files"])

    def settings_view(self):
        data = settings_mod.load()
        return {
            "app": {"reminder_days": data["reminder_days"], "start_with_windows": autostart.enabled(),
                    "language": data["language"]},
            "jobs": [dict(j.to_dict(), locked=self._has_backup(j)) for j in jobs_mod.JOBS],
            "key": "stored" if keystore.read() is not None else None,
            "new_job": settings_mod.NEW_JOB_SKIPS,
            "common_skips": settings_mod.COMMON_SKIPS,
        }

    def _job_from(self, d, check_taken=True):
        """A Job from the Settings page's form, checked. Raises ValueError with what is wrong."""
        def text(key, most=200):
            v = d.get(key)
            if not isinstance(v, str) or not v.strip() or len(v) > most:
                raise ValueError(f"{key.replace('_', ' ')}: missing or too long")
            return v.strip()

        def strings(key):
            v = d.get(key) or []
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise ValueError(f"{key}: a list of names")
            return tuple(x.strip().replace("\\", "/").strip("/") if key == "skip_paths" else x.strip()
                         for x in v if x.strip())

        def number(key, low, high, scale=1):
            v = d.get(key)
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not low <= v <= high:
                raise ValueError(f"{key.replace('_', ' ')}: between {low} and {high}")
            return int(v * scale)

        source = os.path.normpath(text("source", 260))
        if not os.path.isabs(source) or not os.path.isdir(source):
            raise ValueError(f"no such folder: {source}")
        remote_root = text("remote_root", 100)
        if any(c in remote_root for c in '/\\:*?"<>|'):
            raise ValueError('the folder on files.ir: a plain name, without / \\ : * ? " < > |')
        if check_taken:
            for other in jobs_mod.JOBS:
                if other.id != d.get("id") and other.remote_root.lower() == remote_root.lower():
                    raise ValueError(f"the folder on files.ir is used by \"{other.name}\" already")
        return jobs_mod.Job(
            id=d.get("id") or "new", name=text("name", 60), source=source, remote_root=remote_root,
            skip_dir_names=strings("skip_dir_names"), skip_paths=strings("skip_paths"),
            skip_files=strings("skip_files"),
            bundle_limit=number("bundle_mb", 1, 45, 1 << 20), big_file=number("big_file_mb", 1, 45, 1 << 20),
            keep_versions=number("keep_versions", 1, 100), keep_days=number("keep_days", 0, 3650),
            **_schedule_from(d))

    def measure(self, form):
        """What a job's rules (as on the form) would back up - for the live numbers on the Settings page."""
        job = self._job_from(form, check_taken=False)
        m = measure(job)
        sizes = m.pop("sizes")
        m["bundles"] = len(plan_units(job, {r: (s, 0) for r, s in sizes.items()}))
        return m

    def save_job(self, form):
        """Add (no id) or change a job. Returns the saved job as a dict."""
        if self.run or self.task:
            raise ValueError("wait until the backup / restore / check has finished")
        job = self._job_from(form)
        data = settings_mod.load()
        if not form.get("id"):
            job = jobs_mod.Job(**{**job.__dict__, "id": jobs_mod.new_id(job.name, {j["id"] for j in data["jobs"]})})
            data["jobs"].append(job.to_dict())
        else:
            i = next((i for i, j in enumerate(data["jobs"]) if j["id"] == job.id), None)
            if i is None:
                raise ValueError("that job is gone")
            old = jobs_mod.Job.from_dict(data["jobs"][i])
            if self._has_backup(old) and (os.path.normcase(old.source) != os.path.normcase(job.source)
                                          or old.remote_root != job.remote_root):
                raise ValueError("this job has backups already - its folder and its folder on files.ir stay as they are")
            data["jobs"][i] = job.to_dict()
        settings_mod.save(data)
        jobs_mod.reload()
        self.pending.pop(job.id, None)
        return job.to_dict()

    def remove_job(self, job_id):
        """Forget a job (its backup on files.ir stays untouched)."""
        if self.run or self.task:
            raise ValueError("wait until the backup / restore / check has finished")
        data = settings_mod.load()
        data["jobs"] = [j for j in data["jobs"] if j["id"] != job_id]
        settings_mod.save(data)
        jobs_mod.reload()
        store = self.store_factory()        # so a job added again with the same id starts clean
        try:
            store.drop(job_id)
        finally:
            store.close()

    def add_restore_job(self, root_name):
        """A job for restoring an existing folder on files.ir (no local source to back up).
        Returns the job's dict; reuses a job already pointing at that folder."""
        if self.run or self.task:
            raise ValueError("wait until the backup / restore / check has finished")
        name = (root_name or "").strip()
        if not name or len(name) > 100 or any(c in name for c in '/\\:*?"<>|'):
            raise ValueError('the folder on files.ir: a plain name, without / \\ : * ? " < > |')
        data = settings_mod.load()
        for j in data["jobs"]:
            if j.get("remote_root") == name:
                return j
        job = jobs_mod.Job(id=jobs_mod.new_id(name, {j["id"] for j in data["jobs"]}),
                           name=name, source="", remote_root=name, restore_only=True)
        data["jobs"].append(job.to_dict())
        settings_mod.save(data)
        jobs_mod.reload()
        return job.to_dict()

    def save_app(self, changes):
        data = settings_mod.load()
        if "language" in changes:
            if changes["language"] not in i18n.LANGUAGES:
                raise ValueError("language: automatic, English or Persian")
            data["language"] = changes["language"]
        if "reminder_days" in changes:
            v = changes["reminder_days"]
            if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 365:
                raise ValueError("reminder: between 1 and 365 days")
            data["reminder_days"] = v
        if "limits_mode" in changes:
            if changes["limits_mode"] not in ("auto", "custom"):
                raise ValueError("limits: automatic or set by hand")
            data["limits_mode"] = changes["limits_mode"]
        if "custom_limits" in changes:
            c = changes["custom_limits"] if isinstance(changes["custom_limits"], dict) else {}

            def number(key, low, high):
                v = c.get(key)
                if not isinstance(v, (int, float)) or isinstance(v, bool) or not low <= v <= high:
                    raise ValueError(f"{key.replace('_', ' ')}: between {low:,} and {high:,}")
                return v
            data["custom_limits"] = {"name": "Set by hand", "space": int(number("space_gb", 1, 1_000_000) * GB),
                                     "files": int(number("files", 10, 100_000_000)),
                                     "file": int(number("file_mb", 1, 1_000_000) * MB)}
        if "start_with_windows" in changes:
            autostart.set_enabled(bool(changes["start_with_windows"]))
            data["start_with_windows"] = bool(changes["start_with_windows"])
        settings_mod.save(data)
        if "limits_mode" in changes or "custom_limits" in changes:
            jobs_mod.reload()           # the part size comes from the limits
            self.refresh_usage()

    def set_key(self, key):
        """Check a new files.ir key with files.ir, then keep it in Credential Manager."""
        key = (key or "").strip()
        if len(key) < 10 or len(key) > 500 or any(c.isspace() for c in key):
            raise ValueError("that does not look like a files.ir key")
        try:
            self.key_check(key)
        except RemoteError as e:
            raise ValueError(f"files.ir did not accept this key: {e}")
        keystore.write(key)

    def test_key(self):
        try:
            self.key_check(load_key())
            return None
        except RemoteError as e:
            return str(e)

    def reminder(self):
        """For the tray, about once an hour: [(job name, days since its last good backup, changed files)]
        of the jobs whose last good backup is older than the reminder and that have changes waiting."""
        days = settings_mod.load()["reminder_days"]
        due = []
        for job in jobs_mod.JOBS:
            if job.restore_only:
                continue                # a folder picked to restore from is not something to back up
            s = self.status(job)
            age = (time.time() - s["last_ok"]) / 86400 if s["last_ok"] else None
            if age is not None and age < days:
                continue
            store = self.store_factory()
            try:
                sc = runner.scan(job, store.load(job))
            finally:
                store.close()
            n = len(sc.new) + len(sc.changed) + len(sc.gone)
            if n:
                due.append((job.name, age, n))
        return due

    def save_fold(self, job_id, folded):
        """Which dashboard cards are folded (the window's own storage changes with the app's port)."""
        data = settings_mod.load()
        data.setdefault("folded", {})[job_id] = folded
        settings_mod.save(data)

    # ---- files.ir usage ----

    def _file_count(self, job, store):
        """Files this job keeps on the destination (folders don't count)."""
        state = store.load(job)
        if not state["root_id"]:
            return 0

        def count(record):
            return -(-record["size"] // job.part_size) if record.get("parts") else 1

        return (sum(count(u) for u in state["units"].values()) + sum(count(v) for v in state["versions"])
                + bool(state["index_id"]) + bool(state["manifest_id"])
                + min(store.report_count(job), job.keep_reports))

    def detect_limits(self, dest):
        """Ask files.ir for the account's plan; keep it in settings.json (so the command line and an
        offline start know it too). Returns an error message or None."""
        try:
            found = dest.plan()
        except RemoteError as e:
            return str(e)
        if not found:
            return None
        data = settings_mod.load()
        old = data.get("detected_limits") or {}
        data["detected_limits"] = dict(found, checked=time.time())
        settings_mod.save(data)
        if {k: old.get(k) for k in found} != found:
            log.info("files.ir plan: %s", found)
            jobs_mod.reload()           # the part size follows the plan
        return None

    def usage(self):
        """Space (from files.ir, whole account) and files (Pastoo's own, counted here)
        against the account's limits - read from files.ir, or set by hand."""
        dest = self.destination_factory()
        data = settings_mod.load()
        plan_error = self.detect_limits(dest) if data["limits_mode"] == "auto" else None
        data = settings_mod.load()
        limits = settings_mod.limits(data)
        result = {"mode": data["limits_mode"], "limits": limits, "detected": data["detected_limits"],
                  "custom": data["custom_limits"], "plan_error": plan_error,
                  "files_total": limits["files"], "space_total": limits["space"], "space_used": None,
                  "part_size": settings_mod.part_size(data), "checked": time.time(), "error": None}
        store = self.store_factory()
        try:
            result["files"] = sum(self._file_count(job, store) for job in jobs_mod.JOBS)
        finally:
            store.close()
        try:
            space = dest.usage()
            if space:
                result["space_used"] = space["used"]
                if data["limits_mode"] == "auto":
                    result["space_total"] = space["total"]
        except RemoteError as e:
            result["error"] = str(e)
        return result

    def refresh_usage(self):
        """usage(), kept in last_usage and sent to the windows; never raises."""
        try:
            self.last_usage = self.usage()
            self._publish({"type": "usage", "usage": self.last_usage})
        except Exception:
            log.exception("Reading the files.ir usage failed")

    def list_roots(self):
        """The account's top-level folders on files.ir, for restoring."""
        return self.destination_factory().list_roots()
