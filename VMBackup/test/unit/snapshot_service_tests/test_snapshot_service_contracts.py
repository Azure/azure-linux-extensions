"""Tests for the host snapshot service contracts in
main/IaaSExtensionSnapshotService/SnapshotServiceContracts.py."""

import json
import os
import sys
import unittest


_HERE = os.path.dirname(os.path.abspath(__file__))
_VMBACKUP_DIR = os.path.abspath(os.path.join(_HERE, os.pardir, os.pardir, os.pardir))
_MAIN_DIR = os.path.join(_VMBACKUP_DIR, "main")
for _path in (_VMBACKUP_DIR, _MAIN_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from IaaSExtensionSnapshotService import SnapshotServiceContracts as contracts
from Utils.Status import StorageDetails, VmHealthInfoObj


class SnapshotServiceContractsTests(unittest.TestCase):

    def test_convert_to_dictionary(self):
        disk_info = contracts.DiskInfo([contracts.DataDiskInfo("SCSI", 0, 1)], True)
        disk_info_dict = {"dataDiskInfo": [{"controllerType": "SCSI", "controllerId": 0, "lunId": 1}],
                          "isOSDiskIncluded": True}
        error = contracts.Error(500, "boom")
        error_dict = {"code": 500, "message": "boom"}
        provisioning = contracts.ProvisioningDetails(
            1, VmHealthInfoObj(0, 0), StorageDetails(2, 10, False, False), "done")
        provisioning_dict = {
            "code": 1,
            "vmHealthInfo": {"vmHealthState": 0, "vmHealthStatusCode": 0},
            "storageDetails": {"partitionCount": 2, "totalUsedSizeInBytes": 10,
                               "isStoragespacePresent": False, "isSizeComputationFailed": False},
            "message": "done",
        }
        # (object, expected dictionary); nested objects are converted, missing ones become None.
        cases = [
            (contracts.GetSnapshotResponseBody("s1", disk_info, {"k": "v"}),
             {"snapshotId": "s1", "diskInfo": disk_info_dict, "extensionSettings": {"k": "v"}}),
            (contracts.GetSnapshotResponseBody("s1"),
             {"snapshotId": "s1", "diskInfo": None, "extensionSettings": None}),
            (contracts.DiskInfo(), {"dataDiskInfo": [], "isOSDiskIncluded": False}),
            (contracts.StartSnapshotHostResponseBody("s1", error), {"snapshotId": "s1", "error": error_dict}),
            (contracts.StartSnapshotHostResponseBody("s1"), {"snapshotId": "s1", "error": None}),
            (contracts.StartSnapshotHostRequestBody("s1"), {"snapshotId": "s1"}),
            (contracts.EndSnapshotHostRequestBody("s1", contracts.XDiskSvcError(7), provisioning),
             {"snapshotId": "s1", "error": {"code": 7, "message": None},
              "provisioningDetails": provisioning}),
            (contracts.EndSnapshotHostRequestBody("s1"),
             {"snapshotId": "s1", "error": None, "provisioningDetails": None}),
            (contracts.EndSnapshotHostResponseBody("s1", error), {"snapshotId": "s1", "error": error_dict}),
            (contracts.EndSnapshotHostResponseBody("s1"), {"snapshotId": "s1", "error": None}),
            (provisioning, provisioning_dict),
            (contracts.ProvisioningDetails(0),
             {"code": 0, "vmHealthInfo": None, "storageDetails": None, "message": None}),
        ]
        for obj, expected in cases:
            self.assertEqual(expected, obj.convertToDictionary(), type(obj).__name__)

    def test_request_bodies_serialize_to_json(self):
        # (request body, expected JSON object)
        cases = [
            (contracts.StartSnapshotHostRequestBody("s1"), {"snapshotId": "s1"}),
            (contracts.EndSnapshotHostRequestBody("s1", contracts.Error(5, "x"), {"code": 0}),
             {"snapshotId": "s1", "error": {"code": 5, "message": "x"}, "provisioningDetails": {"code": 0}}),
        ]
        for body, expected in cases:
            self.assertEqual(expected, json.loads(body.serialize_to_json_string()), type(body).__name__)


if __name__ == "__main__":
    unittest.main()
