"""Tests for the host snapshot request/response objects in main/Utils/HostSnapshotObjects.py."""

import os
import sys
import unittest


_HERE = os.path.dirname(os.path.abspath(__file__))
_VMBACKUP_DIR = os.path.abspath(os.path.join(_HERE, os.pardir, os.pardir, os.pardir))
_MAIN_DIR = os.path.join(_VMBACKUP_DIR, "main")
for _path in (_VMBACKUP_DIR, _MAIN_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from Utils import HostSnapshotObjects


class HostSnapshotObjectsTests(unittest.TestCase):

    def test_convert_to_dictionary(self):
        # (object, expected dictionary)
        cases = [
            (HostSnapshotObjects.HostPreSnapshotRequestBody("task", "token"),
             {"taskId": "task", "snapshotTaskToken": "token"}),
            (HostSnapshotObjects.HostPreSnapshotRequestBody("task", "token", {"isSnapshotTtlEnabled": True}),
             {"taskId": "task", "snapshotTaskToken": "token",
              "preSnapshotSettings": {"isSnapshotTtlEnabled": True}}),
            (HostSnapshotObjects.BlobSnapshotInfo(False, None, "failed", 500),
             {"isSuccessful": False, "snapshotUri": None, "errorMessage": "failed", "statusCode": 500,
              "ddSnapshotIdentifier": None}),
            (HostSnapshotObjects.DDSnapshotIdentifier("ct", "id", "tok"),
             {"creationTime": "ct", "id": "id", "token": "tok", "instantAccessDurationMinutes": None}),
        ]
        for obj, expected in cases:
            self.assertEqual(expected, obj.convertToDictionary(), type(obj).__name__)


if __name__ == "__main__":
    unittest.main()
