"""Tests for main/taskidentity.py."""

import os
import shutil
import sys
import tempfile
import unittest


_HERE = os.path.dirname(os.path.abspath(__file__))
_VMBACKUP_DIR = os.path.abspath(os.path.join(_HERE, os.pardir, os.pardir))
_MAIN_DIR = os.path.join(_VMBACKUP_DIR, "main")
for _path in (_VMBACKUP_DIR, _MAIN_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from taskidentity import TaskIdentity


class TaskIdentityTests(unittest.TestCase):

    def test_save_and_read_identity(self):
        temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, temp_dir)
        identity = TaskIdentity()
        identity.store_identity_file = os.path.join(temp_dir, "task_identity")

        self.assertIsNone(identity.stored_identity())
        identity.save_identity("task-1")
        self.assertEqual("task-1", identity.stored_identity())
        identity.save_identity("task-2")
        self.assertEqual("task-2", identity.stored_identity())


if __name__ == "__main__":
    unittest.main()
