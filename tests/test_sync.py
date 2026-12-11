"""The three-way comparison behind a sync: base (this PC's state), mine (its disk),
theirs (the destination's _backup.json). No files, no network."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pastoo.engine import sync  # noqa: E402


def rec(sha1):
    return {"size": 10, "mtime": 1, "sha1": sha1}


class Decide(unittest.TestCase):
    def test_nothing_anywhere_is_nothing_to_do(self):
        d = sync.decide({}, {}, {})
        self.assertTrue(sync.clean(d))

    def test_an_unchanged_file_is_not_listed(self):
        same = {"a.txt": rec("A")}
        d = sync.decide(same, dict(same), dict(same))
        self.assertTrue(sync.clean(d))
        self.assertEqual(sync.summary(d), "0 to get, 0 to send")

    def test_a_new_file_on_the_other_pc_is_pulled(self):
        d = sync.decide({}, {}, {"a.txt": rec("A")})
        self.assertEqual(d["pull"], ["a.txt"])
        self.assertEqual(d["push"], [])

    def test_a_new_file_here_is_left_for_the_next_backup(self):
        d = sync.decide({}, {"a.txt": rec("A")}, {})
        self.assertEqual(d["push"], ["a.txt"])
        self.assertEqual(d["pull"], [])

    def test_changed_only_on_the_other_pc_is_pulled(self):
        d = sync.decide({"a.txt": rec("old")}, {"a.txt": rec("old")}, {"a.txt": rec("new")})
        self.assertEqual(d["pull"], ["a.txt"])

    def test_changed_only_here_is_pushed(self):
        d = sync.decide({"a.txt": rec("old")}, {"a.txt": rec("new")}, {"a.txt": rec("old")})
        self.assertEqual(d["push"], ["a.txt"])

    def test_the_same_edit_on_both_pcs_is_no_conflict(self):
        d = sync.decide({"a.txt": rec("old")}, {"a.txt": rec("new")}, {"a.txt": rec("new")})
        self.assertTrue(sync.clean(d))

    def test_edited_here_and_there_is_a_conflict(self):
        d = sync.decide({"a.txt": rec("old")}, {"a.txt": rec("new here")}, {"a.txt": rec("new there")})
        self.assertEqual(d["conflict"], [("a.txt", sync.BOTH)])

    def test_created_on_both_pcs_differently_is_a_conflict(self):
        d = sync.decide({}, {"a.txt": rec("here")}, {"a.txt": rec("there")})
        self.assertEqual(d["conflict"], [("a.txt", sync.BOTH)])
        self.assertEqual((d["pull"], d["push"]), ([], []))

    def test_deleted_on_the_other_pc_is_only_reported(self):
        d = sync.decide({"a.txt": rec("A")}, {"a.txt": rec("A")}, {})
        self.assertEqual(d["deleted_remote"], ["a.txt"])
        self.assertEqual(d["pull"], [])

    def test_deleted_here_is_left_for_the_next_backup(self):
        d = sync.decide({"a.txt": rec("A")}, {}, {"a.txt": rec("A")})
        self.assertEqual(d["deleted_local"], ["a.txt"])

    def test_deleted_there_but_changed_here_is_a_conflict(self):
        d = sync.decide({"a.txt": rec("old")}, {"a.txt": rec("new")}, {})
        self.assertEqual(d["conflict"], [("a.txt", sync.REMOTE_DELETED)])

    def test_deleted_here_but_changed_there_is_a_conflict(self):
        d = sync.decide({"a.txt": rec("old")}, {}, {"a.txt": rec("new")})
        self.assertEqual(d["conflict"], [("a.txt", sync.LOCAL_DELETED)])

    def test_deleted_on_both_pcs_is_nothing(self):
        d = sync.decide({"a.txt": rec("A")}, {}, {})
        self.assertTrue(sync.clean(d))

    def test_the_list_is_sorted_and_mixed_cases_add_up(self):
        base = {"a.txt": rec("1"), "b/c.txt": rec("2"), "d.txt": rec("3")}
        mine = {"a.txt": rec("1"), "b/c.txt": rec("2"), "d.txt": rec("3b")}
        theirs = {"a.txt": rec("1"), "b/c.txt": rec("2b"), "d.txt": rec("3"), "e.txt": rec("5")}
        d = sync.decide(base, mine, theirs)
        self.assertEqual(d["pull"], ["b/c.txt", "e.txt"])
        self.assertEqual(d["push"], ["d.txt"])
        self.assertEqual(d["conflict"], [])
        self.assertEqual(sync.summary(d), "2 to get, 1 to send")

    def test_summary_counts_conflicts_and_deletions(self):
        base = {"a.txt": rec("1"), "b.txt": rec("2"), "c.txt": rec("3")}
        mine = {"a.txt": rec("9"), "b.txt": rec("2")}
        theirs = {"a.txt": rec("8"), "c.txt": rec("3")}
        d = sync.decide(base, mine, theirs)
        self.assertEqual(d["conflict"], [("a.txt", sync.BOTH)])
        self.assertEqual(d["deleted_remote"], ["b.txt"])
        self.assertEqual(sync.summary(d), "0 to get, 0 to send, 1 deleted on the destination, 1 conflict(s)")


class Names(unittest.TestCase):
    def test_the_losing_version_keeps_its_folder_and_extension(self):
        self.assertEqual(sync.side_by_side("a/report.txt", "2026-12-11 15-30-00"),
                         "a/report (conflict 2026-12-11 15-30-00).txt")

    def test_a_file_without_extension_and_at_the_top(self):
        self.assertEqual(sync.side_by_side("README", "stamp"), "README (conflict stamp)")

    def test_a_name_with_dots_only_loses_the_last_part(self):
        self.assertEqual(sync.side_by_side("x/a.tar.gz", "s"), "x/a.tar (conflict s).gz")


if __name__ == "__main__":
    unittest.main()
