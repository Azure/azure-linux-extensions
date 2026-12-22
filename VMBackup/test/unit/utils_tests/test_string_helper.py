"""Tests for main/Utils/StringHelper.py."""

import os
import re
import sys
import unittest


_HERE = os.path.dirname(os.path.abspath(__file__))
_VMBACKUP_DIR = os.path.abspath(os.path.join(_HERE, os.pardir, os.pardir, os.pardir))
_MAIN_DIR = os.path.join(_VMBACKUP_DIR, "main")
for _path in (_VMBACKUP_DIR, _MAIN_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from Utils.StringHelper import StringHelper


class StringHelperTests(unittest.TestCase):

    def test_resolve_string(self):
        timestamp = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?"
        # (severity, message, expected pattern; None means the call returns None)
        cases = [
            ("Info", "hello", timestamp + r"\t\[Info\]:\thello \n$"),
            ("Error", "", timestamp + r"\t\[Error\]:\t\n$"),
            ("Error", "   ", timestamp + r"\t\[Error\]:\t\n$"),
            ("Error", None, timestamp + r"\t\[Error\]:\t\n$"),
            (None, "hello", None),  # errors are swallowed
        ]
        for severity, message, pattern in cases:
            result = StringHelper().resolve_string(severity, message)
            if pattern is None:
                self.assertIsNone(result, (severity, message))
            else:
                self.assertTrue(re.match(pattern, result), (severity, message, result))


if __name__ == "__main__":
    unittest.main()
