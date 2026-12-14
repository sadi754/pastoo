"""When files.ir holds two _backup.json / _index.txt entries (a delete that failed at the wrong
moment), the newest one has to be read - a stale one would restore an old copy of the folder."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pastoo.engine import manifest  # noqa: E402
from pastoo.jobs import Job  # noqa: E402
from pastoo.remote.fake import FakeDestination  # noqa: E402


def data(marker, files=True):
    return json.dumps({"format": 1, "folders": {}, "units": {},
                       "files": {"a.txt": {"size": 1, "mtime": 1, "sha1": marker}} if files else {},
                       "versions": []}).encode("utf8")


class Duplicates(unittest.TestCase):
    def setUp(self):
        self.dest = FakeDestination()
        self.root = self.dest._add("R backup", "folder", None)
        self.job = Job(id="j", name="J", source="", remote_root="R backup", restore_only=True)

    def add(self, name, marker):
        return self.dest._add(name, "file", self.root, data(marker))

    def test_the_newest_by_date_is_read_whatever_the_listing_order(self):
        old, new = self.add("_backup.json", "old"), self.add("_backup.json", "new")
        self.dest.items[old]["created_at"] = "2026-11-25T18:23:04.000000Z"
        self.dest.items[new]["created_at"] = "2026-12-14T10:23:39.000000Z"
        self.dest.items[old] = self.dest.items.pop(old)                    # the old one last
        state, _ = manifest.read(self.job, self.dest)
        self.assertEqual(state["files"]["a.txt"]["sha1"], "new")

    def test_without_dates_the_highest_id_wins(self):
        old, new = self.add("_backup.json", "old"), self.add("_backup.json", "new")
        self.dest.items[old] = self.dest.items.pop(old)
        state, _ = manifest.read(self.job, self.dest)
        self.assertEqual(state["files"]["a.txt"]["sha1"], "new")

    def test_the_newest_index_entry_is_taken_too(self):
        old, new = self.add("_index.txt", "old"), self.add("_index.txt", "new")
        self.dest.items[old]["created_at"] = "2026-11-25T18:23:04.000000Z"
        self.dest.items[new]["created_at"] = "2026-12-14T10:23:39.000000Z"
        self.add("_backup.json", "m")
        self.dest.items = dict(list(self.dest.items.items())[::-1])
        state, _ = manifest.read(self.job, self.dest)
        self.assertEqual(state["index_id"], new)

    def test_a_single_entry_is_read_as_before(self):
        the = self.add("_backup.json", "only")
        state, _ = manifest.read(self.job, self.dest)
        self.assertEqual(state["manifest_id"], the)


if __name__ == "__main__":
    unittest.main()
