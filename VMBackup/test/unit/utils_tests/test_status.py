"""Tests for the status objects in main/Utils/Status.py."""

import os
import sys
import unittest


_HERE = os.path.dirname(os.path.abspath(__file__))
_VMBACKUP_DIR = os.path.abspath(os.path.join(_HERE, os.pardir, os.pardir, os.pardir))
_MAIN_DIR = os.path.join(_VMBACKUP_DIR, "main")
for _path in (_VMBACKUP_DIR, _MAIN_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from Utils import Status


class StatusTests(unittest.TestCase):

    def test_convert_to_dictionary(self):
        # (object, expected dictionary): the keys are the status wire format.
        cases = [
            (Status.TopLevelStatus("1.0", "2026-01-01T00:00:00Z", "s"),
             {"version": "1.0", "timestampUTC": "2026-01-01T00:00:00Z", "status": "s"}),
            (Status.StatusObj("VMSnapshotLinux", "Enable", "success", "sub", 0, "msg", "tel", "storage",
                              "machine", "task", "ticks", "snaps", "health"),
             {"name": "VMSnapshotLinux", "operation": "Enable", "status": "success", "substatus": "sub",
              "code": 0, "taskId": "task", "formattedMessage": "msg", "storageDetails": "storage",
              "commandStartTimeUTCTicks": "ticks", "telemetryData": "tel", "uniqueMachineId": "machine",
              "snapshotInfo": "snaps", "vmHealthInfo": "health"}),
            (Status.VmHealthInfoObj(Status.ExtVmHealthStateEnum.green, 0),
             {"vmHealthState": 0, "vmHealthStatusCode": 0}),
            (Status.SubstatusObj(1, "n", "error", "m"),
             {"code": 1, "name": "n", "status": "error", "formattedMessage": "m"}),
            (Status.StorageDetails(3, 1024, False, True),
             {"partitionCount": 3, "totalUsedSizeInBytes": 1024, "isStoragespacePresent": False,
              "isSizeComputationFailed": True}),
            (Status.SnapshotInfoObj(True, "snap-uri", None, "blob-uri"),
             {"isSuccessful": True, "snapshotUri": "snap-uri", "errorMessage": None, "blobUri": "blob-uri",
              "directDriveSnapshotIdentifier": None}),
            (Status.DirectDriveSnapshotIdentifier("ct", "id", "tok", 60),
             {"creationTime": "ct", "id": "id", "token": "tok", "instantAccessDurationMinutes": 60}),
            (Status.CreationTime("2026-01-01", 330), {"DateTime": "2026-01-01", "OffsetMinutes": 330}),
            # failure_flag is sent as isSizeComputationFailed.
            (Status.ExtensionResponse("m", Status.SnapshotConsistencyType.applicationConsistent, "job", True),
             {"messageStr": "m", "snapshotConsistency": 2, "jobMessage": "job", "isSizeComputationFailed": True}),
        ]
        for obj, expected in cases:
            self.assertEqual(expected, obj.convertToDictionary(), type(obj).__name__)


if __name__ == "__main__":
    unittest.main()
