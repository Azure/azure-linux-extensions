"""Tests for main/Utils/LogHelper.py."""

import os
import shutil
import sys
import tempfile
import time
import unittest


_HERE = os.path.dirname(os.path.abspath(__file__))
_VMBACKUP_DIR = os.path.abspath(os.path.join(_HERE, os.pardir, os.pardir, os.pardir))
_MAIN_DIR = os.path.join(_VMBACKUP_DIR, "main")
for _path in (_VMBACKUP_DIR, _MAIN_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

try:
    from StringIO import StringIO
except ImportError:
    from io import StringIO

from test.helpers.tools import patch_attr
from Utils.LogHelper import FileHelpers

DAY = 24 * 60 * 60


def _retry(outcomes):
    """Operation for execute_with_retries: raises or returns each outcome in
    turn."""
    def operation():
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome
    return lambda root: FileHelpers().execute_with_retries(
        3, 0, "ok", "retry", "gave up", operation)


class FileHelpersTests(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        patch_attr(self, sys, "stdout", StringIO())

    def _make(self, files):
        for rel, (text, age_days) in files.items():
            path = os.path.join(self.root, *rel.split("/"))
            if not os.path.isdir(os.path.dirname(path)):
                os.makedirs(os.path.dirname(path))
            with open(path, "w") as handle:
                handle.write(text)
            stamp = time.time() - age_days * DAY
            os.utime(path, (stamp, stamp))

    def _remaining(self):
        found = set()
        for root, dirs, files in os.walk(self.root):
            for name in files:
                rel = os.path.relpath(os.path.join(root, name), self.root)
                found.add(rel.replace(os.sep, "/"))
        return found

    def test_file_helpers(self):
        def at(rel):
            return lambda root: os.path.join(root, *rel.split("/"))

        two_files = {"a.json": ("12", 0), "sub/b.json": ("345", 0)}
        statuses = {"1.status": ("", 3), "2.status": ("", 2),
                    "3.status": ("", 1), "x.settings": ("", 9)}
        cases = [
            # name, files, operation, expected result, expected remaining
            ("getSizeOfDir sums nested files", two_files,
             lambda root: FileHelpers.getSizeOfDir(root), 5,
             {"a.json", "sub/b.json"}),
            ("deleteFile removes the file", two_files,
             lambda root: FileHelpers.deleteFile(at("a.json")(root)), None,
             {"sub/b.json"}),
            ("deleteFile ignores a missing file", two_files,
             lambda root: FileHelpers.deleteFile(at("none.json")(root)), None,
             {"a.json", "sub/b.json"}),
            ("deleteFile on a directory logs the failure", two_files,
             lambda root: FileHelpers.deleteFile(at("sub")(root)), None,
             {"a.json", "sub/b.json"}),
            ("deleteDirectory removes the tree", two_files,
             lambda root: FileHelpers.deleteDirectory(at("sub")(root)), None,
             {"a.json"}),
            ("deleteDirectory ignores a missing directory", two_files,
             lambda root: FileHelpers.deleteDirectory(at("none")(root)), None,
             {"a.json", "sub/b.json"}),
            ("deleteDirectory on a file logs the failure", two_files,
             lambda root: FileHelpers.deleteDirectory(at("a.json")(root)),
             None, {"a.json", "sub/b.json"}),
            ("clearOldJsonFilesInDirectory keeps files under a day old",
             {"old.json": ("", 2), "new.json": ("", 0)},
             lambda root: FileHelpers.clearOldJsonFilesInDirectory(root),
             None, {"new.json"}),
            ("clearOldFilesInDirectory ignores a missing directory", statuses,
             lambda root: FileHelpers.clearOldFilesInDirectory(
                 at("none")(root), ".status", 1), None, set(statuses)),
            ("clearOldFilesInDirectory deletes the oldest over the limit",
             statuses,
             lambda root: FileHelpers.clearOldFilesInDirectory(
                 root, ".status", 1), None, {"3.status", "x.settings"}),
            ("clearOldFilesInDirectory keeps files within the limit",
             statuses,
             lambda root: FileHelpers.clearOldFilesInDirectory(
                 root, ".status", 3), None, set(statuses)),
            ("execute_with_retries returns after a retry", {},
             _retry([IOError("busy"), "done"]), "done", set()),
            ("execute_with_retries gives up with None", {},
             _retry([IOError("busy")] * 3), None, set()),
        ]
        for name, files, operation, result, remaining in cases:
            shutil.rmtree(self.root)
            os.makedirs(self.root)
            self._make(files)
            self.assertEqual(result, operation(self.root), name)
            self.assertEqual(remaining, self._remaining(), name)


if __name__ == "__main__":
    unittest.main()
