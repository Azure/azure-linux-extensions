"""Tests for main/hostsnapshotter.py."""

import datetime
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

from test.helpers.tools import linux_only_module_stubs, patch_attr

with linux_only_module_stubs():
    import hostsnapshotter as hs
    from common import CommonVariables

HOST = "168.63.129.16"
DO_SNAPSHOT = CommonVariables.hostStatusCodeDoSnapshot
PRE_SNAPSHOT = CommonVariables.hostStatusCodePreSnapshot
KEY = CommonVariables.key
VALUE = CommonVariables.value


class _Logger(object):
    def __init__(self):
        self.messages = []

    def log(self, message, *args):
        self.messages.append(message)

    def text(self):
        return "\n".join(str(message) for message in self.messages)


class _Response(object):
    def __init__(self, status):
        self.status = status


class _Http(object):
    """Replaces HttpUtil: returns the queued host answer and records requests."""

    calls = []
    answer = (200, "")

    def __init__(self, logger):
        pass

    def HttpCallGetResponse(self, method, uri_obj, body, headers=None,
                            responseBodyRequired=False, isHostCall=False):
        _Http.calls.append((uri_obj.path, json.loads(body), isHostCall))
        if isinstance(_Http.answer, Exception):
            raise _Http.answer
        status, text = _Http.answer
        if status is None:
            return CommonVariables.error_http_failure, None, "refused", ""
        return CommonVariables.success, _Response(status), None, text


class _ThawResult(object):
    def __init__(self, errors):
        self.errors = errors


class _Freezer(object):
    def __init__(self, thaw_errors=(), unable_to_sleep=False):
        self.thaw_errors = list(thaw_errors)
        self.unable_to_sleep = unable_to_sleep
        self.thawed = 0

    def thaw_safe(self):
        self.thawed += 1
        return _ThawResult(self.thaw_errors), self.unable_to_sleep


class _Paras(object):
    def __init__(self, luns=None, flags=None, ade=False, ade_settings=None,
                 metadata=None, iad=None):
        self.includeLunList = luns
        self.wellKnownSettingFlags = flags
        self.isVMADEEnabled = ade
        self.diskEncryptionSettings = ade_settings
        self.isOsDiskADEEncrypted = True if ade_settings else None
        self.areDataDisksADEEncrypted = False if ade_settings else None
        self.backup_metadata = metadata if metadata is not None else []
        self.snapshotTaskToken = "token"
        self.instantAccessDurationMinutes = iad


def _snapshot_body(*infos):
    return json.dumps({"snapshotInfo": [
        {"isSuccessful": ok, "snapshotUri": "snap%d" % index,
         "errorMessage": None if ok == "true" else "failed",
         "statusCode": 200 if ok == "true" else 500}
        for index, ok in enumerate(infos)]})


class HostSnapshotterTests(unittest.TestCase):
    def setUp(self):
        self.logger = _Logger()
        self.telemetry = []
        _Http.calls = []
        _Http.answer = (200, "")
        patch_attr(self, hs, "HttpUtil", _Http)
        for name in ("Log", "Error"):
            patch_attr(self, hs.HandlerUtil.waagent, name, self.logger.log)
        patch_attr(self, hs.HandlerUtil.HandlerUtility,
                   "add_to_telemetery_data",
                   staticmethod(lambda key, value:
                                self.telemetry.append((key, value))))

    def _codes(self, key):
        return [value for name, value in self.telemetry if name == key]

    def test_snapshotall(self):
        secret = {"keyUrl": "secret-key-url"}
        cases = [
            # name, host, paras, answer, freezer, fsfreeze_on,
            # (snapshots, all_failed, is_inconsistent, unable_to_sleep),
            # DoSnapshot telemetry, expected request body fields
            ("200 with a successful snapshot", HOST,
             _Paras(luns=[0, 1], flags={"flag": "on"}, iad=30),
             (200, _snapshot_body("true")), _Freezer(), True,
             (1, False, False, False), ["200"],
             {"taskId": "task", "diskIds": [0, 1],
              "settings": [{KEY: "flag", VALUE: "on"}],
              "snapshotTaskToken": "token", "snapshotMetadata": [],
              "instantAccessDurationMinutes": 30}),
            ("ADE settings go in the body", HOST,
             _Paras(ade=True, ade_settings=secret),
             (200, _snapshot_body("false")), _Freezer(), False,
             (1, True, False, False), ["200"],
             {"diskIds": [],
              "settings": [
                  {KEY: CommonVariables.isOsDiskADEEncrypted, VALUE: True},
                  {KEY: CommonVariables.areDataDisksADEEncrypted,
                   VALUE: False}],
              "snapshotMetadata": [
                  {KEY: CommonVariables.diskEncryptionSettings,
                   VALUE: secret}]}),
            ("200 with an empty body", HOST, _Paras(), (200, ""), _Freezer(),
             False, (0, True, False, False), ["200", "557"], None),
            ("500 without an error body means BHS is down", HOST, _Paras(),
             (500, "busy"), _Freezer(), False, (0, True, False, False),
             ["500", "556"], None),
            ("500 with an error body keeps the status", HOST, _Paras(),
             (500, '{ "error": "bad"}'), _Freezer(), False,
             (0, True, False, False), ["500"], None),
            ("no response", HOST, _Paras(), (None, ""), _Freezer(), False,
             (0, True, False, False), ["555"], None),
            ("http error", HOST, _Paras(), RuntimeError("boom"), _Freezer(),
             False, (0, True, False, False), ["558"], None),
            ("thaw errors make the snapshot inconsistent", HOST, _Paras(),
             (200, _snapshot_body("true")),
             _Freezer(thaw_errors=["sda"], unable_to_sleep=True), True,
             (1, False, True, True), ["200"], None),
            ("empty host IP", "", _Paras(), (200, ""), _Freezer(), True,
             (0, True, False, False), [], None),
        ]
        for (name, host, paras, answer, freezer, fsfreeze_on, expected,
             codes, body) in cases:
            del self.telemetry[:]
            del _Http.calls[:]
            self.logger.messages = []
            _Http.answer = answer
            snapshots, all_failed, is_inconsistent, unable_to_sleep = (
                hs.HostSnapshotter(self.logger, host).snapshotall(
                    paras, freezer, fsfreeze_on, "task"))
            self.assertEqual(expected, (len(snapshots), all_failed,
                                        is_inconsistent, unable_to_sleep),
                             name)
            self.assertEqual(codes, self._codes(DO_SNAPSHOT), name)
            self.assertEqual(1 if fsfreeze_on and host else 0, freezer.thawed,
                             name)
            self.assertEqual(freezer.thawed,
                             len(self._codes("ThawTime")), name)
            if not host:
                self.assertEqual([], _Http.calls, name)
                self.assertIn("Failed to parse the snapshoturi",
                              self.logger.text(), name)
                continue
            path, sent, is_host_call = _Http.calls[0]
            self.assertTrue(path.endswith("/dosnapshot"), name)
            self.assertTrue(is_host_call, name)
            for field, value in (body or {}).items():
                self.assertEqual(value, sent[field], name + ": " + field)
            if paras.isVMADEEnabled:
                self.assertIn("REDACTED", self.logger.text(), name)
                self.assertNotIn("secret-key-url", self.logger.text(), name)

    def test_pre_snapshot(self):
        info = json.dumps({"bhsVersion": "1.2", "nodeId": "node",
                           "responseTime": {"year": 2026}, "result": "ok"})
        ade_answer = json.dumps({
            CommonVariables.isOsDiskADEEncrypted: True,
            CommonVariables.areDataDisksADEEncrypted: False,
            CommonVariables.diskEncryptionSettings: [{"disk": "os"}]})
        no_settings = json.dumps({CommonVariables.isOsDiskADEEncrypted: False})
        cases = [
            # name, paras, fetch_disk_details, answer, status,
            # preSnapshotSettings sent, (isOsDiskADEEncrypted,
            # diskEncryptionSettings) afterwards, log text
            ("plain request logs the response fields", _Paras(), False,
             (200, info), 200, None, (None, None),
             ["bhsVersion: 1.2", "nodeId: node", "result: ok",
              "not ADE Enabled"]),
            ("fetching disk details on an ADE VM", _Paras(ade=True), True,
             (200, ade_answer), 200,
             [{KEY: CommonVariables.isVMADEEnabled, VALUE: True}],
             (True, [{"disk": "os"}]), ["DiskEncryptionSettings: 1"]),
            ("ADE VM without settings fetches them", _Paras(ade=True), False,
             (201, no_settings), 201,
             [{KEY: CommonVariables.isVMADEEnabled, VALUE: True}],
             (False, None),
             ["Fetching disk details", "DiskEncryptionSettings are null"]),
            ("disk details on a non-ADE VM", _Paras(), True, (200, info), 200,
             [{KEY: CommonVariables.isVMADEEnabled, VALUE: False}],
             (None, None), ["not ADE Enabled"]),
            ("non-JSON body", _Paras(), False, (200, "not json"), 200, None,
             (None, None), ["Failed to parse responseBody"]),
            ("200 with an empty body", _Paras(), False, (200, ""), 557, None,
             (None, None), ["responseBody is empty"]),
            ("no response", _Paras(), False, (None, ""), 555, None,
             (None, None), ["Hitting wrong WireServer IP"]),
        ]
        for (name, paras, fetch, answer, status, settings, ade_state,
             texts) in cases:
            del self.telemetry[:]
            del _Http.calls[:]
            self.logger.messages = []
            _Http.answer = answer
            code, body = hs.HostSnapshotter(self.logger, HOST).pre_snapshot(
                paras, "task", fetch)
            self.assertEqual((status, answer[1]), (code, body), name)
            self.assertEqual([str(status)], self._codes(PRE_SNAPSHOT), name)
            path, sent, is_host_call = _Http.calls[0]
            self.assertTrue(path.endswith("/presnapshot"), name)
            self.assertEqual(("task", "token"),
                             (sent["taskId"], sent["snapshotTaskToken"]), name)
            self.assertEqual(settings, sent.get("preSnapshotSettings"), name)
            self.assertEqual(ade_state, (paras.isOsDiskADEEncrypted,
                                         paras.diskEncryptionSettings), name)
            for text in texts:
                self.assertIn(text, self.logger.text(), name)

    def test_get_snapshot_info(self):
        def identifier(created, **extra):
            value = {"creationTime": created, "id": "dd-id", "token": "dd-tok"}
            value.update(extra)
            return value

        def body(*infos):
            return json.dumps({"snapshotInfo": [
                dict({"isSuccessful": ok, "snapshotUri": "snap",
                      "errorMessage": None, "statusCode": 200}, **extra)
                for ok, extra in infos]})

        cases = [
            # name, response body, [(isSuccessful, ddSnapshotIdentifier
            # fields or None)], all_failed
            ("identifier with fractional seconds",
             body(("true", {"ddSnapshotIdentifier": identifier(
                 "1970-01-02T00:00:00.5Z", instantAccessDurationMinutes=30)})),
             [("true", ("86400500", "dd-id", "dd-tok", 30))], False),
            ("identifier without fractional seconds",
             body(("true", {"ddSnapshotIdentifier": identifier(
                 "1970-01-01T00:00:01Z")})),
             [("true", ("1000", "dd-id", "dd-tok", None))], False),
            ("failed snapshot without identifier",
             body(("false", {"ddSnapshotIdentifier": None})),
             [("false", None)], True),
            ("one success is enough", body(("false", {}), ("true", {})),
             [("false", None), ("true", None)], False),
            ("non-JSON body", "not json", [], True),
            ("no body", None, [], True),
        ]
        snapshotter = hs.HostSnapshotter(self.logger, HOST)
        for name, response, expected, all_failed in cases:
            infos, failed = snapshotter.get_snapshot_info(response)
            actual = []
            for info in infos:
                dd = info.ddSnapshotIdentifier
                actual.append((info.isSuccessful, None if dd is None else (
                    dd.creationTime, dd.id, dd.token,
                    dd.instantAccessDurationMinutes)))
            self.assertEqual(expected, actual, name)
            self.assertEqual(all_failed, failed, name)

        class _Delta(object):
            days, seconds, microseconds = 1, 2, 500000

        self.assertEqual(86402.5, snapshotter.get_total_seconds(_Delta()))
        self.assertEqual(3.0, snapshotter.get_total_seconds(
            datetime.timedelta(seconds=3)))


if __name__ == "__main__":
    unittest.main()
