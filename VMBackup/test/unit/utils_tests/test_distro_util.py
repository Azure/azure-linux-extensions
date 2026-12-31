"""Tests for main/Utils/DistroUtil.py."""

import os
import shutil
import sys
import tempfile
import unittest


_HERE = os.path.dirname(os.path.abspath(__file__))
_VMBACKUP_DIR = os.path.abspath(os.path.join(_HERE, os.pardir, os.pardir, os.pardir))
_MAIN_DIR = os.path.join(_VMBACKUP_DIR, "main")
for _path in (_VMBACKUP_DIR, _MAIN_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from Utils.DistroUtil import read_os_release


class ReadOsReleaseTests(unittest.TestCase):

    def test_read_os_release(self):
        temp_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, temp_dir)
        path = os.path.join(temp_dir, "os-release")
        with open(path, "w") as f:
            f.write('NAME="Azure Linux"\n'
                    'ID=azurelinux\n'
                    'VERSION_ID="3.0"\n'
                    '\n'
                    '# comment\n'
                    'NO_EQUALS_SIGN\n'
                    '=no-key\n'
                    '  PRETTY_NAME="Azure Linux 3.0"  \n')

        self.assertEqual({
            "NAME": "Azure Linux",
            "ID": "azurelinux",
            "VERSION_ID": "3.0",
            "PRETTY_NAME": "Azure Linux 3.0",
        }, read_os_release(path))
        self.assertEqual({}, read_os_release(os.path.join(temp_dir, "missing")))


if __name__ == "__main__":
    unittest.main()
