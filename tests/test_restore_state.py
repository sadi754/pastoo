"""A restore-only job (a folder picked on files.ir) reads the destination, never a leftover
local state - a job removed and added again gets the same id and would otherwise restore the
old copy."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pastoo.engine import manifest  # noqa: E402
from pastoo.jobs import Job  # noqa: E402
from pastoo.remote.fake import FakeDestination  # noqa: E402
from pastoo.service import BackupService  # noqa: E402
from pastoo.store import Store, empty  # noqa: E402


class RestoreOnly(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.dest = FakeDestination()
        root = self.dest._add("R backup", "folder", None)
        self.job = Job(id="j", name="J", source="", remote_root="R backup", restore_only=True)
        fresh = empty()
        fresh["files"] = {"new.txt": {"size": 3, "mtime": 1, "sha1": "new"}}
        self.dest.upload("_backup.json", manifest.build(self.job, fresh, "2026-12-14 10:00"), root)
        self.db = os.path.join(self.tmp, "s.db")
        self.service = BackupService(store_factory=lambda: Store(self.db),
                                     destination_factory=lambda: self.dest)

    def stale(self):
        store = Store(self.db)
        state = empty()
        state["files"] = {"old.txt": {"size": 3, "mtime": 1, "sha1": "old"}}
        store.save(self.job, state)
        return store

    def test_the_destination_wins_over_an_old_local_state(self):
        self.stale().close()
        state = self.service._restore_state(self.job)
        self.assertIn("new.txt", state["files"])
        self.assertNotIn("old.txt", state["files"])

    def test_drop_forgets_everything_kept_for_the_job(self):
        store = self.stale()
        store.drop(self.job.id)
        self.assertEqual(store.load(self.job)["files"], {})
        self.assertEqual(store.runs(self.job), [])
        store.close()


if __name__ == "__main__":
    unittest.main()
