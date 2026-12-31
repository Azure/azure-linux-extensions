"""Tests for main/freezesnapshotter.py."""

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
    import freezesnapshotter as fs_module
    from freezesnapshotter import FreezeSnapshotter
    from common import CommonVariables
    from ExtensionErrorCodeHelper import ExtensionErrorCodeEnum
    from Utils import HandlerUtil


class _FakeLogger(object):
    def log(self, *args, **kwargs):
        pass


class UpdateErrorCodeAllFailedTests(unittest.TestCase):

    def setUp(self):
        # Bypass __init__ (needs a full para_parser / hutil); only set what updateErrorCode uses.
        self.snapshotter = FreezeSnapshotter.__new__(FreezeSnapshotter)
        self.snapshotter.logger = _FakeLogger()
        self.snapshotter.extensionErrorCode = ExtensionErrorCodeEnum.success
        self._saved_telemetry = dict(HandlerUtil.HandlerUtility.telemetry_data)

    def tearDown(self):
        HandlerUtil.HandlerUtility.telemetry_data = self._saved_telemetry

    def _set_host_status(self, do_status, pre_status):
        HandlerUtil.HandlerUtility.telemetry_data[CommonVariables.hostStatusCodeDoSnapshot] = do_status
        HandlerUtil.HandlerUtility.telemetry_data[CommonVariables.hostStatusCodePreSnapshot] = pre_status

    def test_remote_server_error_when_dosnapshot_556_and_presnapshot_200(self):
        self._set_host_status("556", "200")
        run_result, _ = self.snapshotter.updateErrorCode(None, True, False, False)
        self.assertEqual(ExtensionErrorCodeEnum.FailedHostSnapshotRemoteServerError, run_result)
        self.assertEqual(
            ExtensionErrorCodeEnum.FailedHostSnapshotRemoteServerError,
            self.snapshotter.extensionErrorCode)

    def test_retryable_error_when_dosnapshot_504(self):
        self._set_host_status("504", "200")
        run_result, _ = self.snapshotter.updateErrorCode(None, True, False, False)
        self.assertEqual(ExtensionErrorCodeEnum.FailedHostSnapshotRetryableError, run_result)
        self.assertEqual(
            ExtensionErrorCodeEnum.FailedHostSnapshotRetryableError,
            self.snapshotter.extensionErrorCode)

    def test_no_network_error_for_other_dosnapshot_status(self):
        self._set_host_status("555", "200")
        run_result, _ = self.snapshotter.updateErrorCode(None, True, False, False)
        self.assertEqual(ExtensionErrorCodeEnum.FailedRetryableSnapshotFailedNoNetwork, run_result)
        self.assertEqual(
            ExtensionErrorCodeEnum.FailedRetryableSnapshotFailedNoNetwork,
            self.snapshotter.extensionErrorCode)


CV = CommonVariables
EC = ExtensionErrorCodeEnum
TICKS_PER_SECOND = 10 ** 7


def _ticks(when):
    delta = when - datetime.datetime(1, 1, 1)
    return (delta.days * 86400 + delta.seconds) * TICKS_PER_SECOND + delta.microseconds * 10


class _ParaParser(object):
    def __init__(self, custom_settings=None, included_disks=None, lun_list=None,
                 blobs=("https://a/blob?sig",), ade=False, start_ticks=None):
        self.snapshotTaskToken = None
        self.taskId = "task-1"
        self.customSettings = custom_settings
        self.includedDisks = included_disks
        self.includeLunList = lun_list
        self.blobs = list(blobs)
        self.isVMADEEnabled = ade
        self.commandStartTimeUTCTicks = start_ticks


class _HUtil(object):
    def __init__(self, snapshot_method=None, special_uri=False):
        self.snapshot_method = snapshot_method
        self.special_uri = special_uri
        self.error_codes = []

    def get_strvalue_from_configfile(self, key, default):
        return default if self.snapshot_method is None else self.snapshot_method

    def get_intvalue_from_configfile(self, key, default):
        return default

    def UriHasSpecialCharacters(self, blobs):
        return self.special_uri

    def SetExtErrorCode(self, code):
        self.error_codes.append(code)


class _FreezeResult(object):
    def __init__(self, errors, text=""):
        self.errors = errors
        self.text = text

    def __str__(self):
        return self.text


class _Freezer(object):
    def __init__(self, calls, freeze=None, thaw_error=None):
        self.calls = calls
        self.freeze = freeze
        self.thaw_error = thaw_error

    def freeze_safe(self, timeout):
        if isinstance(self.freeze, Exception):
            raise self.freeze
        return self.freeze

    def thaw_safe(self):
        self.calls.append("thaw")
        if self.thaw_error is not None:
            raise self.thaw_error


class _SnapInfo(object):
    def __init__(self, ok=True, uri=None, error=None, dd=None):
        self.isSuccessful = ok
        self.snapshotUri = uri
        self.errorMessage = error
        self.ddSnapshotIdentifier = dd


class _DDId(object):
    def __init__(self, minutes=None):
        self.creationTime = "1700000000000"
        self.id = "dd-id"
        self.token = "dd-token"
        self.instantAccessDurationMinutes = minutes


def _fake_snapshotters(calls, pre_status=200, pre_body="", guest=None, host=None):
    """Return fake GuestSnapshotter and HostSnapshotter classes."""

    class Guest(object):
        def __init__(self, logger, hutil):
            pass

        def snapshotall(self, para_parser, freezer, fsfreeze_on):
            calls.append("guest")
            if isinstance(guest, Exception):
                raise guest
            return guest

    class Host(object):
        def __init__(self, logger, host_ip):
            pass

        def pre_snapshot(self, para_parser, task_id, *args):
            if isinstance(pre_status, Exception):
                raise pre_status
            return pre_status, pre_body

        def snapshotall(self, para_parser, freezer, fsfreeze_on, task_id):
            calls.append("host")
            return host

    return Guest, Host


class _HttpUtil(object):
    responses = []
    requests = []

    def __init__(self, logger):
        pass

    def HttpCallGetResponse(self, method, uri, data, headers=None):
        _HttpUtil.requests.append((uri.geturl(), headers))
        return _HttpUtil.responses.pop(0)


class _HttpResponse(object):
    def __init__(self, headers):
        self.headers = headers

    def getheaders(self):
        return self.headers


class FreezeSnapshotterTests(unittest.TestCase):

    def setUp(self):
        patch_attr(self, HandlerUtil.HandlerUtility, "telemetry_data", {})
        patch_attr(self, fs_module, "HttpUtil", _HttpUtil)
        self.calls = []

    def _make(self, para=None, hutil=None, freezer=None, fsfreeze_on=True, crash=False):
        self.hutil = hutil or _HUtil()
        return FreezeSnapshotter(_FakeLogger(), self.hutil, freezer or _Freezer(self.calls),
                                 fsfreeze_on, para or _ParaParser(), crash)

    def _snapshotters(self, **kwargs):
        guest, host = _fake_snapshotters(self.calls, **kwargs)
        patch_attr(self, fs_module, "GuestSnapshotter", guest)
        patch_attr(self, fs_module, "HostSnapshotter", host)

    def test_init_picks_snapshot_mode(self):
        lun_error = EC.FailedInvalidDataDiskLunList
        settings = lambda **extra: json.dumps(dict({"takeSnapshotFrom": CV.onlyHost, "isManagedVm": False}, **extra))
        # (case, customSettings, configured method, includedDisks, LUN list, mode, isManaged, taskId, error codes)
        cases = [
            ("config overrides default", None, CV.onlyGuest, None, [], CV.onlyGuest, False, "task-1", []),
            ("config empty keeps default", None, "", None, [], CV.firstHostThenGuest, False, "task-1", []),
            ("customSettings mode and task id", settings(isManagedVm=True, backupTaskId="b-1"), "",
             None, [], CV.onlyHost, True, "b-1", []),
            ("config overrides customSettings; WA LUN not included", settings(waDiskLunList=[7]),
             CV.firstGuestThenHost, None, [1], CV.firstGuestThenHost, False, "task-1", []),
            ("included WA LUN forces host", settings(waDiskLunList=[1]), CV.onlyGuest, None, [0, 1],
             CV.onlyHost, False, "task-1", []),
            ("bad customSettings json", "{bad", None, None, [], CV.firstHostThenGuest, True, "task-1", []),
            ("excluded disk without LUN list goes guest", None, None, {CV.isAnyDiskExcluded: True},
             None, CV.onlyGuest, False, "task-1", []),
            ("excluded disk with DirectDrive fails", None, None,
             {CV.isAnyDiskExcluded: True, CV.isAnyDirectDriveDiskIncluded: True}, None,
             CV.onlyHost, False, "task-1", [lun_error]),
            ("excluded disk with VMGS blob fails", None, None,
             {CV.isAnyDiskExcluded: True, CV.isVmgsBlobIncluded: True}, None,
             CV.onlyHost, False, "task-1", [lun_error]),
            ("excluded disk with WA disk fails", None, None,
             {CV.isAnyDiskExcluded: True, CV.isAnyWADiskIncluded: True}, None,
             CV.onlyHost, False, "task-1", [lun_error]),
            ("flags off and LUN list present", None, None,
             {CV.isAnyDiskExcluded: True, CV.isAnyWADiskIncluded: False, CV.isVmgsBlobIncluded: False,
              CV.isAnyDirectDriveDiskIncluded: False}, [2], CV.firstHostThenGuest, False, "task-1", []),
            ("includedDisks not a dict", None, None, ["unexpected"], [], CV.firstHostThenGuest, False, "task-1", []),
        ]
        for case, custom, method, disks, luns, mode, managed, task_id, codes in cases:
            para = _ParaParser(custom_settings=custom, included_disks=disks, lun_list=luns)
            snapshotter = self._make(para, _HUtil(snapshot_method=method, special_uri=True))
            self.assertEqual((mode, managed, task_id, codes),
                             (snapshotter.takeSnapshotFrom, snapshotter.isManaged, snapshotter.taskId,
                              self.hutil.error_codes), case)
            self.assertEqual("", para.snapshotTaskToken, case)

    def test_do_freeze_snapshot_dispatch(self):
        ok = [_SnapInfo(uri="https://a/blob?snapshot=1")]
        guest_result = (CV.success, "success", ok, False, False, False, False)
        other_result = (CV.success, "success", ok, False, False, False)
        rate = "The rate of snapshot blob calls is exceeded"
        # (case, mode, method called, its result, expected run_result, expected error codes)
        cases = [
            ("only guest", CV.onlyGuest, "takeSnapshotFromGuest", guest_result, CV.success, []),
            ("guest then host", CV.firstGuestThenHost, "takeSnapshotFromFirstGuestThenHost",
             other_result, CV.success, []),
            ("host then guest fails", CV.firstHostThenGuest, "takeSnapshotFromFirstHostThenGuest",
             (CV.error, "error", None, True, False, False), CV.error, [EC.success]),
            ("only host unable to sleep", CV.onlyHost, "takeSnapshotFromOnlyHost",
             (CV.success, "success", ok, False, True, False), CV.error, [EC.success]),
            ("guest then host rate exceeded", CV.firstGuestThenHost, "takeSnapshotFromFirstGuestThenHost",
             (CV.success, "success", [_SnapInfo(ok=False, error=rate)], False, False, False),
             CV.FailedRetryableSnapshotRateExceeded, [EC.FailedRetryableSnapshotRateExceeded]),
            ("unknown mode", "somethingElse", "takeSnapshotFromFirstHostThenGuest",
             other_result, CV.success, []),
        ]
        methods = ("takeSnapshotFromGuest", "takeSnapshotFromFirstGuestThenHost",
                   "takeSnapshotFromFirstHostThenGuest", "takeSnapshotFromOnlyHost")
        for case, mode, method, result, run_result, codes in cases:
            snapshotter = self._make()
            snapshotter.takeSnapshotFrom = mode
            called = []
            for name in methods:
                setattr(snapshotter, name, lambda name=name: called.append(name) or result)
            actual_result, _, infos = snapshotter.doFreezeSnapshot()
            self.assertEqual(([method], run_result, codes, len(result[2] or [])),
                             (called, actual_result, self.hutil.error_codes, len(infos)), case)

    def test_update_error_code(self):
        rate = "The rate of snapshot blob calls is exceeded"
        limit = "The snapshot count against this blob has been exceeded"
        # Host status is set here because get_telemetry_data raises KeyError without it (backlog item 27).
        HandlerUtil.HandlerUtility.telemetry_data.update({CV.hostStatusCodeDoSnapshot: "555", CV.hostStatusCodePreSnapshot: "200"})
        # (case, infos, all_failed, unable_to_sleep, inconsistent, run_result, extensionErrorCode)
        cases = [
            ("unable to sleep", None, False, True, False, CV.error, EC.success),
            ("inconsistent", None, False, False, True, CV.error, EC.success),
            ("rate exceeded", [_SnapInfo(False, error=rate)], False, False, False,
             CV.FailedRetryableSnapshotRateExceeded, EC.FailedRetryableSnapshotRateExceeded),
            ("snapshot limit", [_SnapInfo(False, error=limit)], False, False, False,
             CV.FailedSnapshotLimitReached, EC.FailedSnapshotLimitReached),
            ("some failed", [None, _SnapInfo(True), _SnapInfo(False, error="boom"), _SnapInfo(False)],
             False, False, False, CV.FailedRetryableSnapshotFailedNoNetwork,
             EC.FailedRetryableSnapshotFailedRestrictedNetwork),
            ("all failed", [_SnapInfo(False, error="boom")], True, False, False,
             EC.FailedRetryableSnapshotFailedNoNetwork, EC.FailedRetryableSnapshotFailedNoNetwork),
            ("all good", [_SnapInfo(True, error="warning"), _SnapInfo(True)], False, False, False,
             CV.success, EC.success),
        ]
        for case, infos, all_failed, unable_to_sleep, inconsistent, run_result, code in cases:
            snapshotter = self._make()
            actual, _ = snapshotter.updateErrorCode(infos, all_failed, unable_to_sleep, inconsistent)
            self.assertEqual((run_result, code), (actual, snapshotter.extensionErrorCode), case)

    def test_update_snapshot_info_array(self):
        xstore = "https://acct.blob/c/disk?snapshot=1"
        dd = "https://md-dd.disk/disks/d1/snapshots?snapshotId=S1"
        # (case, infos, expected [(snapshotUri, blobUri, dd id, instant access minutes)])
        cases = [
            ("none", None, []),
            ("xstore and failed", [None, _SnapInfo(uri=xstore), _SnapInfo(False, error="boom")],
             [(xstore, "https://acct.blob/c/disk", None, None), (None, None, None, None)]),
            ("direct drive", [_SnapInfo(uri=dd, dd=_DDId(30))],
             [(None, "https://md-dd.disk/disks/d1", "dd-id", 30)]),
            ("direct drive without snapshots path", [_SnapInfo(uri="https://md-dd.disk/x", dd=_DDId())],
             [(None, "https://md-dd.disk/x", "dd-id", None)]),
        ]
        for case, infos, expected in cases:
            actual = []
            for info in self._make().update_snapshotinfoarray(infos):
                dd_info = info.directDriveSnapshotIdentifier
                actual.append((info.snapshotUri, info.blobUri, dd_info and dd_info.id,
                               dd_info and dd_info.instantAccessDurationMinutes))
                if dd_info is not None:
                    self.assertEqual("\\/Date(1700000000000)\\/", dd_info.creationTime.DateTime, case)
            self.assertEqual(expected, actual, case)

    def test_freeze_results(self):
        # (case, freeze_safe result, run_result, extensionErrorCode)
        cases = [
            ("timed out", (None, True), CV.FailedFsFreezeTimeout, EC.FailedRetryableFsFreezeTimeout),
            ("unable to open mount", (_FreezeResult(["e"], CV.unable_to_open_err_string), False),
             CV.FailedUnableToOpenMount, EC.FailedRetryableUnableToOpenMount),
            ("freeze errors", (_FreezeResult(["e"], "other"), False),
             CV.FailedFsFreezeFailed, EC.FailedRetryableFsFreezeFailed),
            ("frozen", (_FreezeResult([]), False), CV.success, EC.success),
            ("freeze raised", RuntimeError("boom"), CV.error, EC.success),
        ]
        for case, freeze, run_result, code in cases:
            snapshotter = self._make(freezer=_Freezer(self.calls, freeze=freeze))
            actual, _ = snapshotter.freeze()
            self.assertEqual((run_result, code), (actual, snapshotter.extensionErrorCode), case)
        self.assertIn("FreezeTime", HandlerUtil.HandlerUtility.telemetry_data)

    def test_snapshot_flows(self):
        ok = [_SnapInfo(uri="https://a/b?s")]
        guest_ok = (CV.success, ok, False, False, False, False)
        guest_all_failed = (CV.success, ok, True, False, False, True)
        host_ok = (ok, False, False, False)
        frozen, freeze_failed = (CV.success, "success"), (CV.FailedFsFreezeFailed, "error")
        no_blobs = {"blobs": ()}
        # (case, method, para kwargs, snapshotter kwargs, freeze result, timed out, crash consistent,
        #  thaw error, run_result, calls, extensionErrorCode)
        cases = [
            ("guest: no blobs", "takeSnapshotFromGuest", no_blobs, {}, frozen, False, False, None,
             CV.FailedRetryableSnapshotFailedNoNetwork, [], EC.success),
            ("guest: ADE disks", "takeSnapshotFromGuest", {"ade": True}, {"guest": guest_ok}, frozen,
             False, False, None, CV.success, ["metadata", "freeze", "guest"], EC.success),
            ("guest: freeze failed", "takeSnapshotFromGuest", {}, {}, freeze_failed, False, False, None,
             CV.FailedFsFreezeFailed, ["freeze"], EC.success),
            ("guest: crash consistent", "takeSnapshotFromGuest", {}, {"guest": guest_ok}, freeze_failed,
             False, True, None, CV.FailedFsFreezeFailed, ["freeze", "guest"], EC.success),
            ("guest: CRP timeout", "takeSnapshotFromGuest", {}, {}, frozen, True, False, None,
             CV.FailedGuestAgentInvokedCommandTooLate, ["freeze", "thaw"], EC.success),
            ("guest: snapshot raised", "takeSnapshotFromGuest", {}, {"guest": RuntimeError("x")}, frozen,
             False, False, None, CV.error, ["freeze", "guest"], EC.success),
            ("host", "takeSnapshotFromOnlyHost", {}, {"host": host_ok}, frozen, False, False, None,
             CV.success, ["freeze", "host"], EC.success),
            ("host: freeze failed", "takeSnapshotFromOnlyHost", {}, {}, freeze_failed, False, False, None,
             CV.FailedFsFreezeFailed, ["freeze"], EC.success),
            ("host: CRP timeout", "takeSnapshotFromOnlyHost", {}, {}, frozen, True, False, None,
             CV.FailedGuestAgentInvokedCommandTooLate, ["freeze", "thaw"], EC.success),
            ("host first: pre-snapshot ok", "takeSnapshotFromFirstHostThenGuest", {}, {"host": host_ok},
             frozen, False, False, None, CV.success, ["freeze", "host"], EC.success),
            ("host first: guest fallback", "takeSnapshotFromFirstHostThenGuest", {},
             {"pre_status": 500, "guest": guest_ok}, frozen, False, False, None, CV.success,
             ["freeze", "guest"], EC.success),
            ("host first: guest fallback, no blobs", "takeSnapshotFromFirstHostThenGuest", no_blobs,
             {"pre_status": 500}, frozen, False, False, None, CV.FailedRetryableSnapshotFailedNoNetwork,
             [], EC.FailedRetryableSnapshotFailedNoNetwork),
            ("host first: guest fallback, freeze failed", "takeSnapshotFromFirstHostThenGuest", {},
             {"pre_status": 500}, freeze_failed, False, False, None, CV.FailedFsFreezeFailed,
             ["freeze"], EC.FailedRetryableSnapshotFailedRestrictedNetwork),
            ("guest first: ok", "takeSnapshotFromFirstGuestThenHost", {}, {"guest": guest_ok}, frozen,
             False, False, None, CV.success, ["freeze", "guest"], EC.success),
            ("guest first: all failed, thaw raised, host", "takeSnapshotFromFirstGuestThenHost", {},
             {"guest": guest_all_failed, "host": host_ok}, frozen, False, False, RuntimeError("x"),
             CV.success, ["freeze", "guest", "thaw", "freeze", "host"], EC.success),
        ]
        for (case, method, para_kwargs, snap_kwargs, freeze, timed_out, crash, thaw_error,
             run_result, calls, code) in cases:
            del self.calls[:]
            self._snapshotters(**snap_kwargs)
            snapshotter = self._make(_ParaParser(**para_kwargs),
                                     freezer=_Freezer(self.calls, thaw_error=thaw_error), crash=crash)
            snapshotter.freeze = lambda: self.calls.append("freeze") or freeze
            snapshotter.is_command_timedout = lambda para_parser: timed_out
            snapshotter.fetchDiskBlobMetadata = lambda: self.calls.append("metadata")
            result = getattr(snapshotter, method)()
            self.assertEqual((run_result, calls, code),
                             (result[0], self.calls, snapshotter.extensionErrorCode), case)

    def test_is_command_timedout(self):
        host_now = datetime.datetime(2026, 1, 2, 12, 0, 0)
        body = json.dumps({"responseTime": {"year": 2026, "month": 1, "day": 2, "hour": 12,
                                            "minute": 0, "second": 0}})
        utc_now = datetime.datetime.utcnow()
        # (case, pre_snapshot status, body, command start ticks, timed out)
        cases = [
            ("host time, 2h ago", 200, body, _ticks(host_now - datetime.timedelta(hours=2)), False),
            ("host time, 3h ago", 201, body, str(_ticks(host_now - datetime.timedelta(hours=3))), True),
            ("host call failed, local time", RuntimeError("down"), "",
             _ticks(utc_now - datetime.timedelta(hours=3)), True),
            ("no start time", 500, "", "", False),
            ("bad start time", 500, "", "not-a-number", False),
        ]
        for case, status, response, ticks, expected in cases:
            self._snapshotters(pre_status=status, pre_body=response)
            para = _ParaParser(start_ticks=ticks)
            self.assertEqual(expected, self._make(para).is_command_timedout(para), case)

    def test_fetch_disk_blob_metadata(self):
        key = CV.diskEncryptionKey
        para = _ParaParser(blobs=("https://a/d1?sig", "https://a/d2?sig", "https://a/d3?sig"))
        patch_attr(self, _HttpUtil, "requests", [])
        patch_attr(self, _HttpUtil, "responses", [
            (CV.success, _HttpResponse([("x-other", "1"), (key, "settings-1")]), None),
            (CV.success, _HttpResponse([]), None),
            (CV.error, None, "failed"),
        ])
        self._make(para).fetchDiskBlobMetadata()
        self.assertEqual([(key, "settings-1"), (key, "")], para.disk_encryption_details)
        self.assertEqual("https://a/d1?sig&comp=metadata", _HttpUtil.requests[0][0])
        self.assertEqual("2018-03-28", _HttpUtil.requests[0][1]["x-ms-version"])

if __name__ == "__main__":
    unittest.main()
