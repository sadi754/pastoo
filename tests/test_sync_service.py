"""Syncing a folder between two PCs through the service: one destination, two folders,
two states - like the same person's work PC and home PC."""
import os
import shutil
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pastoo import jobs as jobs_mod, paths  # noqa: E402
from pastoo.jobs import Job  # noqa: E402
from pastoo.remote.fake import FakeDestination  # noqa: E402
from pastoo.runlock import RunLock  # noqa: E402
from pastoo.service import BackupService  # noqa: E402
from pastoo.store import Store  # noqa: E402


class TwoPCs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.folders = {name: os.path.join(self.tmp, name) for name in ("home", "work")}
        for folder in self.folders.values():
            os.makedirs(folder)
        self.jobs = [Job(id=name, name=name.title(), source=folder, remote_root="T backup",
                         bundle_limit=100, big_file=50) for name, folder in self.folders.items()]
        self.saved = jobs_mod.JOBS, paths.DATA_DIR, paths.LOG_FILE
        jobs_mod.JOBS = self.jobs
        paths.DATA_DIR = self.tmp
        paths.LOG_FILE = os.path.join(self.tmp, "backup.log")
        self.dest = FakeDestination()
        self.services = {}
        self.done = threading.Event()
        self.results = {}
        for job in self.jobs:
            svc = BackupService(store_factory=lambda n=job.id: Store(os.path.join(self.tmp, f"{n}.db")),
                                destination_factory=lambda: self.dest,
                                lock_factory=lambda n=job.id: RunLock(os.path.join(self.tmp, f"{n}.lock")))
            svc.listeners.append(self.on_message)
            self.services[job.id] = svc

    def tearDown(self):
        jobs_mod.JOBS, paths.DATA_DIR, paths.LOG_FILE = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---- helpers ----

    def on_message(self, m):
        if m["type"] in ("run", "task") and m[m["type"]]["phase"] == "done":
            self.results[m[m["type"]]["job"]] = m[m["type"]]["result"]
            self.done.set()

    def wait(self, job):
        svc = self.services[job]
        self.assertTrue(self.done.wait(15), f"{job}: did not finish")
        self.done.clear()
        svc.wait_idle(5)
        return self.results.pop(job)

    def write(self, pc, rel, text):
        path = os.path.join(self.folders[pc], *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def read(self, pc, rel):
        with open(os.path.join(self.folders[pc], *rel.split("/"))) as f:
            return f.read()

    def exists(self, pc, rel):
        return os.path.exists(os.path.join(self.folders[pc], *rel.split("/")))

    def backup(self, pc):
        self.assertTrue(self.services[pc].start(pc))
        return self.wait(pc)

    def sync(self, pc, **kw):
        why = self.services[pc].start_sync(pc, **kw)
        self.assertIsNone(why, why)
        return self.wait(pc)

    def setUpTwoFiles(self):
        self.write("home", "a/one.txt", "1" * 30)
        self.write("home", "a/two.txt", "2" * 30)
        self.backup("home")


class FirstSync(TwoPCs):
    def test_a_fresh_pc_gets_the_whole_folder(self):
        self.setUpTwoFiles()
        res = self.sync("work")
        self.assertEqual((res["status"], res["written"]), ("ok", 2))
        self.assertEqual(self.read("work", "a/one.txt"), "1" * 30)
        self.assertEqual(self.read("work", "a/two.txt"), "2" * 30)

    def test_a_second_sync_has_nothing_to_do(self):
        self.setUpTwoFiles()
        self.sync("work")
        res = self.sync("work")
        self.assertEqual((res["status"], res["written"]), ("nothing", 0))

    def test_a_sync_that_finds_no_backup_says_so(self):
        self.assertIsNone(self.services["work"].start_sync("work"))
        res = self.wait("work")
        self.assertEqual(res["status"], "failed")
        self.assertIn("back this folder up once first", res["error"])


class OnlyChanges(TwoPCs):
    def test_only_what_changed_on_the_other_pc_comes_down(self):
        self.setUpTwoFiles()
        self.sync("work")
        self.write("home", "a/one.txt", "1 edited at home")
        self.backup("home")
        res = self.sync("work")
        self.assertEqual(res["written"], 1)
        self.assertEqual(self.read("work", "a/one.txt"), "1 edited at home")

    def test_an_edit_here_waits_for_the_backup_then_reaches_the_other_pc(self):
        self.setUpTwoFiles()
        self.sync("work")
        self.write("work", "a/two.txt", "2 edited at work")
        res = self.sync("work")
        self.assertEqual(res["to_send"], ["a/two.txt"])
        self.assertEqual(res["status"], "nothing")
        self.assertEqual(self.read("home", "a/two.txt"), "2" * 30)     # not sent yet
        self.backup("work")
        self.sync("home")
        self.assertEqual(self.read("home", "a/two.txt"), "2 edited at work")

    def test_the_next_backup_after_a_sync_is_still_incremental(self):
        self.setUpTwoFiles()
        self.sync("work")
        self.write("work", "a/two.txt", "2 edited at work")
        self.sync("work")
        res = self.backup("work")
        self.assertEqual(res["bundles"], 1)                       # only a.zip, not a new full backup
        self.assertNotIn("a new backup", res["report"])


class Conflicts(TwoPCs):
    def setUp(self):
        super().setUp()
        self.setUpTwoFiles()
        self.sync("work")
        self.write("home", "a/one.txt", "1 edited at home")
        self.backup("home")
        self.write("work", "a/one.txt", "1 edited at work")

    def test_asking_leaves_both_copies_alone_and_reports_it(self):
        res = self.sync("work")
        self.assertEqual(res["conflicts"], [["a/one.txt", "both"]])
        self.assertEqual(self.read("work", "a/one.txt"), "1 edited at work")

    def test_taking_theirs_keeps_my_copy_under_a_conflict_name(self):
        res = self.sync("work", resolution="theirs")
        self.assertEqual(res["written"], 1)
        self.assertEqual(self.read("work", "a/one.txt"), "1 edited at home")
        kept = [n for n in os.listdir(os.path.join(self.folders["work"], "a")) if "conflict" in n]
        self.assertEqual(len(kept), 1)
        with open(os.path.join(self.folders["work"], "a", kept[0])) as f:
            self.assertEqual(f.read(), "1 edited at work")

    def test_keeping_mine_sends_it_over_the_other_copy(self):
        res = self.sync("work", resolution="mine")
        self.assertEqual(res["to_send"], ["a/one.txt"])
        self.assertEqual(self.read("work", "a/one.txt"), "1 edited at work")
        self.backup("work")
        self.sync("home")
        self.assertEqual(self.read("home", "a/one.txt"), "1 edited at work")


class Deletions(TwoPCs):
    def setUp(self):
        super().setUp()
        self.setUpTwoFiles()
        self.sync("work")
        os.remove(os.path.join(self.folders["home"], "a", "two.txt"))
        self.backup("home")

    def test_a_deletion_is_only_reported(self):
        res = self.sync("work")
        self.assertEqual(res["deleted_remote"], ["a/two.txt"])
        self.assertTrue(self.exists("work", "a/two.txt"))

    def test_mirroring_it_deletes_here_too(self):
        res = self.sync("work", delete_remote=True)
        self.assertEqual(res["deleted"], ["a/two.txt"])
        self.assertFalse(self.exists("work", "a/two.txt"))
        self.assertTrue(self.exists("work", "a/one.txt"))


if __name__ == "__main__":
    unittest.main()
