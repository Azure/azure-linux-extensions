"""Tests for reading the backup request settings in main/parameterparser.py."""

import base64
import json
import os
import sys
import unittest


_HERE = os.path.dirname(os.path.abspath(__file__))
_VMBACKUP_DIR = os.path.abspath(os.path.join(_HERE, os.pardir, os.pardir))
_MAIN_DIR = os.path.join(_VMBACKUP_DIR, "main")
for _path in (_VMBACKUP_DIR, _MAIN_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from test.helpers.tools import linux_only_module_stubs

with linux_only_module_stubs():
    from parameterparser import ParameterParser


class _RecordingLogger(object):
    def __init__(self):
        self.messages = []

    def log(self, msg, local=False, level="Info"):
        self.messages.append(msg)


def _object_str(obj, wrap=""):
    text = wrap + json.dumps(obj) + wrap
    return base64.b64encode(text.encode("ascii")).decode("ascii")


def _settings(public_obj=None, protected_obj=None, public=None, protected=None):
    public_settings = {"objectStr": _object_str(public_obj or {"backupMetadata": []})}
    public_settings.update(public or {})
    protected_settings = {}
    if protected_obj is not None:
        protected_settings["objectStr"] = _object_str(protected_obj)
    protected_settings.update(protected or {})
    return protected_settings, public_settings


class ParameterParserTests(unittest.TestCase):

    def _parse(self, protected_settings, public_settings):
        logger = _RecordingLogger()
        return ParameterParser(protected_settings, public_settings, logger), logger

    def test_reads_full_backup_request(self):
        public_obj = {
            "backupMetadata": [{"Key": "TaskId", "Value": "t1"}],
            "snapshotTaskToken": "token-public",
            "includedDisks": {
                "dataDiskLunList": [0, 2],
                "isOSDiskIncluded": True,
                "isVmmdBlobIncluded": True,
                "isVMADEEnabled": True,
                "instantAccessDurationMinutes": 120,
            },
            "dynamicConfigsFromCRP": [
                {"Key": "ISSNAPSHOTTTLENABLED", "Value": True},
                {"Key": "enablevmsnapshotextensionpolling", "Value": True},
            ],
        }
        protected_settings = {"objectStr": _object_str({"blobSASUri": ["https://a/b?sas"]}, wrap=" '")}
        public_settings = {
            "objectStr": _object_str(public_obj, wrap="'"),
            "commandToExecute": "snapshot",
            "taskId": "task-1",
            "locale": "en-us",
            "logsBlobUri": "https://logs",
            "statusBlobUri": "https://status",
            "commandStartTimeUTCTicks": "638000000000000000",
            "vmType": "microsoft.compute/virtualmachines",
        }

        parser, _ = self._parse(protected_settings, public_settings)

        self.assertEqual("snapshot", parser.commandToExecute)
        self.assertEqual("task-1", parser.taskId)
        self.assertEqual("en-us", parser.locale)
        self.assertEqual("https://logs", parser.logsBlobUri)
        self.assertEqual("https://status", parser.statusBlobUri)
        self.assertEqual("638000000000000000", parser.commandStartTimeUTCTicks)
        self.assertEqual("microsoft.compute/virtualmachines", parser.vmType)
        self.assertEqual(public_obj["backupMetadata"], parser.backup_metadata)
        self.assertEqual(["https://a/b?sas"], parser.blobs)
        self.assertEqual("token-public", parser.snapshotTaskToken)
        self.assertEqual([0, 2, -1], parser.includeLunList)
        self.assertTrue(parser.isVMADEEnabled)
        self.assertEqual(120, parser.instantAccessDurationMinutes)
        self.assertEqual({
            "isSnapshotTtlEnabled": True,
            "useMccfToFetchDsasForAllDisks": False,
            "useMccfForLad": False,
            "EnableVMSnapshotExtensionPolling": True,
            "isVmmdBlobIncluded": True,
        }, parser.wellKnownSettingFlags)

    def test_public_settings_win_over_protected(self):
        # (public settings, public objectStr extras, protected settings, expected attributes)
        cases = [
            ({"customSettings": "pub", "logsBlobUri": "pub-logs", "statusBlobUri": "pub-status"},
             {"snapshotTaskToken": "pub-token"},
             {"customSettings": "prot", "logsBlobUri": "prot-logs", "statusBlobUri": "prot-status",
              "snapshotTaskToken": "prot-token"},
             {"customSettings": "pub", "logsBlobUri": "pub-logs", "statusBlobUri": "pub-status",
              "snapshotTaskToken": "pub-token"}),
            ({"customSettings": "", "logsBlobUri": "", "statusBlobUri": None},
             {},
             {"customSettings": "prot", "logsBlobUri": "prot-logs", "statusBlobUri": "prot-status",
              "snapshotTaskToken": "prot-token"},
             {"customSettings": "prot", "logsBlobUri": "prot-logs", "statusBlobUri": "prot-status",
              "snapshotTaskToken": "prot-token"}),
            ({}, {}, {},
             {"customSettings": None, "logsBlobUri": None, "statusBlobUri": None,
              "snapshotTaskToken": "", "blobs": None, "includeLunList": []}),
        ]
        for public, public_obj_extras, protected, expected in cases:
            public_obj = {"backupMetadata": []}
            public_obj.update(public_obj_extras)
            parser, _ = self._parse(*_settings(public_obj, public=public, protected=protected))
            actual = dict((name, getattr(parser, name)) for name in expected)
            self.assertEqual(expected, actual, (public, protected))

    def test_malformed_settings_are_logged_not_raised(self):
        # (includedDisks, dynamicConfigsFromCRP, expected log fragments)
        cases = [
            (None, [{"Key": "unknownSetting", "Value": True}],
             ["The received unknownSetting is not an expected setting name."]),
            (None, [{"Value": True}], ["The received dynamicConfigsFromCRP is not in expected format."]),
            (None, 5, ["Exception occurred while populating settings"]),
            (["not", "a", "dict"], None,
             ["Exception occurred while populating includeLunList",
              "Exception occurred while extracting instantAccessDurationMinutes"]),
        ]
        for included_disks, dynamic_configs, expected_logs in cases:
            public_obj = {"backupMetadata": []}
            if included_disks is not None:
                public_obj["includedDisks"] = included_disks
            if dynamic_configs is not None:
                public_obj["dynamicConfigsFromCRP"] = dynamic_configs
            parser, logger = self._parse(*_settings(public_obj))
            case = (included_disks, dynamic_configs)
            for expected_log in expected_logs:
                self.assertTrue([m for m in logger.messages if expected_log in m], (case, expected_log))
            self.assertFalse(any(parser.wellKnownSettingFlags.values()), case)
            self.assertEqual([], parser.includeLunList, case)


if __name__ == "__main__":
    unittest.main()
