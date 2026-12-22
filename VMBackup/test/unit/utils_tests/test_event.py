"""Tests for main/Utils/Event.py."""

import datetime
import os
import sys
import unittest


_HERE = os.path.dirname(os.path.abspath(__file__))
_VMBACKUP_DIR = os.path.abspath(os.path.join(_HERE, os.pardir, os.pardir, os.pardir))
_MAIN_DIR = os.path.join(_VMBACKUP_DIR, "main")
for _path in (_VMBACKUP_DIR, _MAIN_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from Utils.Event import Event


class EventTests(unittest.TestCase):

    def test_convert_to_dictionary(self):
        event = Event("Warning", "msg", "Snapshot", 1234, "1.0.9")
        result = event.convertToDictionary()

        timestamp = result.pop("Timestamp")
        datetime.datetime.strptime(timestamp[:19], "%Y-%m-%dT%H:%M:%S")
        tid = result.pop("EventTid")
        self.assertTrue(len(tid) >= 8 and tid.isdigit(), tid)
        self.assertEqual({
            "Version": "1.0.9",
            "TaskName": "Snapshot",
            "EventLevel": "Warning",
            "Message": "msg",
            "EventPid": str(os.getpid()),
            "OperationId": "1234",
        }, result)


if __name__ == "__main__":
    unittest.main()
