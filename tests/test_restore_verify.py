"""Restore (latest and old versions) and verify, through the service, against the in-memory destination."""
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pastoo import jobs as jobs_mod, paths  # noqa: E402
from pastoo.jobs import Job  # noqa: E402
from pastoo.remote.fake import FakeDestination  # noqa: E402
from pastoo.runlock import RunLock  # noqa: E402
from pastoo.service import BackupService  # noqa: E402
from pastoo.store import Store  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.src = os.path.join(self.tmp, "src")
        self.out = os.path.join(self.tmp, "out")
        self.write("a/one.txt", "1" * 30)
        self.write("a/two.txt", "2" * 30)
        self.write("b/big.bin", "B" * 120)      # its own bundle (>= big_file); b/ > limit
        self.write("top.txt", "t")
        self.job = Job(id="t", name="Test", source=self.src, remote_root="T backup", bundle_limit=100, big_file=50)
        self.saved = jobs_mod.JOBS, paths.DATA_DIR, paths.LOG_FILE
        jobs_mod.JOBS = [self.job]
        paths.DATA_DIR = self.tmp
        paths.LOG_FILE = os.path.join(self.tmp, "backup.log")
        self.dest = FakeDestination()
        self.db = os.path.join(self.tmp, "state.db")
        self.lock_path = os.path.join(self.tmp, "run.lock")
        self.service = BackupService(
            store_factory=lambda: Store(self.db),
            destination_factory=lambda: self.dest, lock_factory=lambda: RunLock(self.lock_path))
        self.done = threading.Event()
        self.service.listeners.append(self.on_message)

    def tearDown(self):
        jobs_mod.JOBS, paths.DATA_DIR, paths.LOG_FILE = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, rel, text):
        path = os.path.join(self.src, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def read(self, rel, base=None):
        with open(os.path.join(base or self.out, *rel.split("/"))) as f:
            return f.read()

    def on_message(self, m):
        if m["type"] in ("run", "task") and m[m["type"]]["phase"] == "done":
            self.result = m[m["type"]]["result"]
            self.done.set()

    def wait(self, why_not=None):
        self.assertIsNone(why_not)
        self.assertTrue(self.done.wait(10), "did not finish")
        self.service.wait_idle(5)
        self.done.clear()
        return self.result

    def backup(self):
        self.assertTrue(self.service.start("t"))
        return self.wait()


class RestoreTest(Base):
    def test_latest_into_another_folder(self):
        self.backup()
        res = self.wait(self.service.start_restore("t", "latest", ["a/two.txt", "b/big.bin"], self.out))
        self.assertEqual((res["status"], res["written"]), ("ok", 2))
        self.assertEqual(self.read("a/two.txt"), "2" * 30)
        self.assertEqual(self.read("b/big.bin"), "B" * 120)
        self.assertFalse(os.path.exists(os.path.join(self.out, "a", "one.txt")))

    def test_into_the_original_place_skips_or_replaces(self):
        self.backup()
        os.remove(os.path.join(self.src, "a", "one.txt"))       # deleted by mistake
        self.write("a/two.txt", "edited since")
        res = self.wait(self.service.start_restore("t", "latest", ["a/one.txt", "a/two.txt"], ""))
        self.assertEqual((res["written"], res["skipped"]), (1, ["a/two.txt"]))
        self.assertEqual(self.read("a/one.txt", self.src), "1" * 30)
        self.assertEqual(self.read("a/two.txt", self.src), "edited since")
        res = self.wait(self.service.start_restore("t", "latest", ["a/two.txt"], "", overwrite=True))
        self.assertEqual(self.read("a/two.txt", self.src), "2" * 30)

    def test_old_version(self):
        self.backup()
        self.write("a/one.txt", "x" * 30)
        self.backup()
        browse = self.service.browse("t")
        self.assertEqual([v["key"] for v in browse["versions"]], ["a.zip"])
        vid = browse["versions"][0]["id"]
        files = self.service.version_files("t", vid)
        self.assertEqual(sorted(f[0] for f in files), ["a/one.txt", "a/two.txt"])
        res = self.wait(self.service.start_restore("t", vid, ["a/one.txt"], self.out))
        self.assertEqual(res["written"], 1)
        self.assertEqual(self.read("a/one.txt"), "1" * 30)            # as it was before the change

    def test_old_version_of_a_single_file(self):
        self.backup()
        self.write("b/big.bin", "C" * 120)
        self.backup()
        v = next(v for v in self.service.browse("t")["versions"] if v["key"] == "b/big.bin")
        self.assertEqual(self.service.version_files("t", v["id"]), [["b/big.bin", 120, None]])
        self.wait(self.service.start_restore("t", v["id"], ["b/big.bin"], self.out))
        self.assertEqual(self.read("b/big.bin"), "B" * 120)

    def test_old_version_from_before_the_kind_was_kept(self):
        self.backup()
        self.write("a/one.txt", "x" * 30)
        self.backup()
        store = Store(self.db)
        store.db.execute("UPDATE versions SET dir = NULL, zip = NULL")
        store.db.commit()
        store.close()
        vid = self.service.browse("t")["versions"][0]["id"]
        self.assertEqual(sorted(f[0] for f in self.service.version_files("t", vid)), ["a/one.txt", "a/two.txt"])

    def test_bad_requests_fail_cleanly(self):
        self.backup()
        res = self.wait(self.service.start_restore("t", "latest", ["no/such.txt"], self.out))
        self.assertEqual(res["status"], "failed")
        self.assertIn("not in the backup", res["error"])
        res = self.wait(self.service.start_restore("t", "latest", ["top.txt"], "relative\\path"))
        self.assertIn("not a full folder path", res["error"])

    def test_a_bad_download_server_is_reported_before_any_bundle(self):
        self.backup()
        downloads = []
        real = self.dest.download
        self.dest.download = lambda eid: downloads.append(eid) or real(eid)
        self.dest.fail_download_check = "the download server: [SSL: CERTIFICATE_VERIFY_FAILED] certificate has expired"
        try:
            res = self.wait(self.service.start_restore("t", "latest", ["top.txt"], self.out))
        finally:
            self.dest.download = real
        self.assertEqual(res["status"], "failed")
        self.assertIn("CERTIFICATE_VERIFY_FAILED", res["error"])
        self.assertEqual(downloads, [])                     # nothing was downloaded
        self.assertFalse(os.path.exists(os.path.join(self.out, "top.txt")))

    def test_verify_also_tries_the_download_server_first(self):
        self.backup()
        self.dest.fail_download_check = "the download server: no network"
        res = self.wait(self.service.start_verify("t"))
        self.assertEqual(res["status"], "failed")
        self.assertIn("no network", res["error"])

    def test_a_restore_shows_in_the_history(self):
        self.backup()
        self.wait(self.service.start_restore("t", "latest", ["a/one.txt", "top.txt"], self.out))
        run = self.service.history("t")[0]
        self.assertEqual((run["kind"], run["status"], run["new"]), ("restore", "ok", 2))
        detail = self.service.run_detail("t", run["id"])
        self.assertEqual(detail["changes"], {"to": self.out, "source": "latest"})

    def test_a_restore_that_could_not_start_is_recorded_too(self):
        self.backup()
        self.dest.fail_download_check = "the download server: no network"
        self.wait(self.service.start_restore("t", "latest", ["top.txt"], self.out))
        run = self.service.history("t")[0]
        self.assertEqual((run["kind"], run["status"]), ("restore", "failed"))
        self.assertIn("no network", self.service.run_detail("t", run["id"])["error"])

    def test_check_the_backup_on_a_computer_that_never_backed_it_up(self):
        self.backup()
        fresh = self._fresh()
        fresh.listeners.append(self.on_message)
        self.done.clear()
        job = fresh.add_restore_job("T backup")
        self.assertIsNone(fresh.start_verify(job["id"]))     # the manifest, not a local database
        res = self.wait()
        self.assertEqual((res["status"], res["bundles"], res["files"]), ("ok", 3, 4))

    def test_restore_reports_how_much_is_done(self):
        self.backup()
        seen = []
        self.service.listeners.append(lambda m: seen.extend([m["task"]] if m.get("type") == "task" else []))
        rels = [f[0] for f in self.service.browse("t")["files"]]
        self.wait(self.service.start_restore("t", "latest", rels, self.out))
        progress = [t for t in seen if t.get("kind") == "restore" and t.get("bytes_total")]
        self.assertTrue(progress)
        total = progress[0]["bytes_total"]
        self.assertGreater(total, 0)
        done = [t["bytes_done"] for t in progress if t.get("bytes_done")]
        self.assertEqual(done, sorted(done))                       # never goes backwards (4 at a time)
        self.assertEqual(done[-1], total)                          # all of it, once every bundle is in
        self.assertEqual(progress[0]["total"], 3)

    def test_root_info_for_the_restore_picker(self):
        self.backup()
        self.assertEqual(self.service.root_info("T backup"), {"files": 4, "size": 30 + 30 + 120 + 1})
        self.assertEqual(self.service.root_info("no such folder"), {"files": 0, "size": 0})
        with self.assertRaises(ValueError):
            self.service.root_info('bad/name')

    def test_bundles_are_downloaded_at_the_same_time(self):
        self.backup()
        real = self.dest.download
        lock, active, most = threading.Lock(), [0], [0]

        def download(entry_id):
            with lock:
                active[0] += 1
                most[0] = max(most[0], active[0])
            try:
                time.sleep(0.05)                    # a slow request, as files.ir has
                return real(entry_id)
            finally:
                with lock:
                    active[0] -= 1
        self.dest.download = download
        try:
            rels = [f[0] for f in self.service.browse("t")["files"]]
            self.wait(self.service.start_restore("t", "latest", rels, self.out))
        finally:
            self.dest.download = real
        self.assertGreater(most[0], 1)              # more than one bundle in flight at a time

    def test_restore_on_a_fresh_computer_reads_the_manifest(self):
        self.backup()
        # a new computer: nothing in its local database, but the same destination
        fresh = BackupService(
            store_factory=lambda: Store(os.path.join(self.tmp, "fresh.db")),
            destination_factory=lambda: self.dest,
            lock_factory=lambda: RunLock(os.path.join(self.tmp, "fresh.lock")))
        browse = fresh.browse("t")
        self.assertEqual(sorted(f[0] for f in browse["files"]),
                         ["a/one.txt", "a/two.txt", "b/big.bin", "top.txt"])
        self.assertIsNone(fresh.start_restore("t", "latest", ["a/one.txt"], self.out))
        fresh.wait_idle(10)
        self.assertEqual(self.read("a/one.txt"), "1" * 30)

    def test_restore_from_a_folder_picked_in_settings(self):
        self.backup()
        # a new computer: no job yet, the folder picked from the account's folder list
        fresh = BackupService(
            store_factory=lambda: Store(os.path.join(self.tmp, "fresh.db")),
            destination_factory=lambda: self.dest,
            lock_factory=lambda: RunLock(os.path.join(self.tmp, "fresh.lock")))
        job = fresh.add_restore_job("T backup")
        self.assertTrue(job["restore_only"])
        browse = fresh.browse(job["id"])
        self.assertEqual(sorted(f[0] for f in browse["files"]),
                         ["a/one.txt", "a/two.txt", "b/big.bin", "top.txt"])
        self.assertIsNone(fresh.start_restore(job["id"], "latest", ["a/one.txt"], self.out))
        fresh.wait_idle(10)
        self.assertEqual(self.read("a/one.txt"), "1" * 30)

    def test_old_version_on_a_fresh_computer(self):
        self.backup()
        self.write("a/one.txt", "x" * 30)
        self.backup()
        fresh = BackupService(
            store_factory=lambda: Store(os.path.join(self.tmp, "fresh.db")),
            destination_factory=lambda: self.dest,
            lock_factory=lambda: RunLock(os.path.join(self.tmp, "fresh.lock")))
        version = next(v for v in fresh.browse("t")["versions"] if v["key"] == "a.zip")
        self.assertIsNone(fresh.start_restore("t", version["id"], ["a/one.txt"], self.out))
        fresh.wait_idle(10)
        self.assertEqual(self.read("a/one.txt"), "1" * 30)     # restored from before the change

    def _fresh(self, name="fresh"):
        return BackupService(
            store_factory=lambda: Store(os.path.join(self.tmp, f"{name}.db")),
            destination_factory=lambda: self.dest,
            lock_factory=lambda: RunLock(os.path.join(self.tmp, f"{name}.lock")))

    def test_the_manifest_is_read_once_per_session(self):
        self.backup()
        fresh = self._fresh()
        downloads = []
        real = self.dest.download
        self.dest.download = lambda eid: downloads.append(eid) or real(eid)
        try:
            first = fresh.browse("t")
            second = fresh.browse("t")
        finally:
            self.dest.download = real
        self.assertEqual(first["files"], second["files"])
        self.assertEqual(len(downloads), 1)            # the state, not the bundles

    def test_a_new_backup_is_not_served_from_the_cache(self):
        self.backup()
        fresh = self._fresh()
        self.assertNotIn("new.txt", [f[0] for f in fresh.browse("t")["files"]])
        self.write("new.txt", "n")
        self.backup()
        self.assertIn("new.txt", [f[0] for f in fresh.browse("t")["files"]])

    def test_after_a_restore_the_job_carries_on_backing_up(self):
        self.backup()
        fresh = self._fresh()
        fresh.listeners.append(self.on_message)
        job = fresh.add_restore_job("T backup")
        rels = [f[0] for f in fresh.browse(job["id"])["files"]]
        self.wait(fresh.start_restore(job["id"], "latest", rels, self.out))
        self.assertEqual(self.read("a/one.txt"), "1" * 30)
        adopted = fresh.adopt_restore_job(job["id"], self.out)
        self.assertFalse(adopted["restore_only"])
        self.assertEqual(adopted["source"], os.path.normpath(self.out))
        self.assertEqual(adopted["remote_root"], "T backup")
        self.dest.calls.clear()
        self.done.clear()
        self.assertTrue(fresh.start(job["id"]))
        self.assertEqual(self.wait()["status"], "nothing")      # same files, same folders: nothing to send
        self.assertEqual(self.dest.uploads(), [])
        with self.assertRaises(ValueError):
            fresh.adopt_restore_job(job["id"], self.out)        # it backs up a folder now

    def test_adopting_needs_a_restore_job_and_a_folder_that_exists(self):
        self.backup()
        fresh = self._fresh()
        job = fresh.add_restore_job("T backup")
        with self.assertRaises(ValueError):
            fresh.adopt_restore_job(job["id"], os.path.join(self.tmp, "nope"))
        with self.assertRaises(ValueError):
            fresh.adopt_restore_job(job["id"], os.path.join(self.tmp, "backup.log"))     # a file, not a folder


class VerifyTest(Base):
    def test_all_good_and_recorded(self):
        self.backup()
        res = self.wait(self.service.start_verify("t"))
        self.assertEqual((res["status"], res["bundles"], res["files"]), ("ok", 3, 4))
        check = self.service.browse("t")["last_check"]
        self.assertEqual((check["full"], check["bad"]), (1, 0))

    def test_sample(self):
        self.backup()
        res = self.wait(self.service.start_verify("t", sample=2))
        self.assertEqual(res["bundles"], 2)
        self.assertEqual(self.service.browse("t")["last_check"]["full"], 0)

    def test_finds_damage(self):
        self.backup()
        state = Store(self.db).load(self.job)
        self.dest.items[state["units"]["b/big.bin"]["id"]]["data"] = b"X" * 120      # same size, other content
        a = self.dest.items[state["units"]["a.zip"]["id"]]
        a["data"] = a["data"][:-30]                                                 # cut short
        res = self.wait(self.service.start_verify("t"))
        self.assertEqual(res["status"], "failed")
        what = {(p[0], p[1]) for p in res["problems"]}
        self.assertIn(("b/big.bin", "b/big.bin"), what)
        self.assertIn(("a.zip", ""), what)
        self.assertEqual(self.service.browse("t")["last_check"]["bad"], len(res["problems"]))

    def test_one_thing_at_a_time(self):
        self.backup()
        gate = threading.Event()
        real = self.dest.download
        self.dest.download = lambda eid: gate.wait(5) and real(eid)
        self.assertIsNone(self.service.start_verify("t"))
        self.assertIsNotNone(self.service.start_restore("t", "latest", ["top.txt"], self.out))
        self.assertFalse(self.service.start("t"))
        gate.set()
        self.wait()
        other = RunLock(self.lock_path)             # backup.bat running
        self.assertTrue(other.acquire())
        try:
            self.assertIn("command line", self.service.start_verify("t"))
        finally:
            other.release()


if __name__ == "__main__":
    unittest.main()
