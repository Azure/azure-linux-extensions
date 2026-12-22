"""Tests for main/guestsnapshotter.py."""

import datetime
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
    import guestsnapshotter as gs
    from common import CommonVariables

BLOB = "https://account.blob.core.windows.net/vhds/disk%d.vhd?sig=abc"
SUCCESS = CommonVariables.success
ERROR = CommonVariables.error


class _Logger(object):
    def __init__(self):
        self.messages = []

    def log(self, message, *args):
        self.messages.append(message)

    def text(self):
        return "\n".join(str(message) for message in self.messages)


class _Response(object):
    def __init__(self, status, snapshot_ts=None):
        self.status = status
        self.snapshot_ts = snapshot_ts

    def getheaders(self):
        return [("x-ms-snapshot", self.snapshot_ts)]

    def getheader(self, name):
        return self.snapshot_ts if name == "x-ms-snapshot" else None


class _Http(object):
    """Replaces HttpUtil: answers per blob and records the requests."""

    calls = []
    answers = {}

    def __init__(self, logger):
        pass

    def HttpCallGetResponse(self, method, sasuri_obj, body, headers=None,
                            responseBodyRequired=False):
        _Http.calls.append((sasuri_obj.path, sasuri_obj.query, headers))
        answer = _Http.answers.get(sasuri_obj.path, 201)
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            return CommonVariables.error_http_failure, None, "refused", ""
        return (SUCCESS, _Response(answer, "2026-12-22T00:00:00Z"), None,
                "body %d" % answer)


class _Queue(object):
    def __init__(self):
        self.items = []

    def put(self, item):
        self.items.append(item)

    def get(self):
        return self.items.pop(0)

    def empty(self):
        return not self.items


class _Multiprocessing(object):
    """Replaces multiprocessing: runs each process in the test process."""

    def __init__(self, error=None):
        self.error = error
        self.started = 0
        fake = self

        class _Process(object):
            def __init__(self, target, args):
                if fake.error is not None:
                    raise fake.error
                self.target = target
                self.args = args

            def start(self):
                fake.started += 1
                self.target(*self.args)

            def join(self):
                pass

        self.Process = _Process
        self.Queue = _Queue


class _Clock(datetime.datetime):
    """datetime.datetime whose now() returns queued times first."""

    times = []

    @classmethod
    def now(cls, tz=None):
        if cls.times:
            return cls.times.pop(0)
        return datetime.datetime.now()


class _DatetimeModule(object):
    datetime = _Clock


class _HUtil(object):
    def __init__(self, seqsnapshot=0):
        self.seqsnapshot = seqsnapshot
        self.config_writes = []

    def get_intvalue_from_configfile(self, key, default):
        return self.seqsnapshot

    def set_value_to_configfile(self, key, value):
        self.config_writes.append((key, value))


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
    def __init__(self, blobs, ade_details=None, settings=None, metadata=None):
        self.blobs = blobs
        self.isVMADEEnabled = ade_details is not None
        self.disk_encryption_details = ade_details or []
        self.wellKnownSettingFlags = settings or {}
        self.backup_metadata = metadata


class GuestSnapshotterTests(unittest.TestCase):
    def setUp(self):
        self.logger = _Logger()
        self.telemetry = []
        _Http.calls = []
        _Http.answers = {}
        _Clock.times = []
        patch_attr(self, gs, "HttpUtil", _Http)
        patch_attr(self, gs, "datetime", _DatetimeModule)
        patch_attr(self, gs.HandlerUtil.HandlerUtility,
                   "add_to_telemetery_data",
                   staticmethod(lambda key, value: self.telemetry.append(key)))

    def _snapshotter(self, hutil=None):
        return gs.GuestSnapshotter(self.logger, hutil or _HUtil())

    def test_snapshot_response_parsing(self):
        snapshotter = self._snapshotter()
        cases = [
            # name, response, (successful, snapshotTs, statusCode,
            # errorMessage), errorcode, message text
            ("200 is a snapshot", _Response(200, "ts1"),
             (True, "ts1", 200, "body"), SUCCESS, "snapshot api returned: 1"),
            ("201 is a snapshot", _Response(201, "ts2"),
             (True, "ts2", 201, "body"), SUCCESS, "snapshot api returned: 1"),
            ("other status is an error", _Response(409),
             (False, None, 409, "body"), 409, "snapshot api returned: 409"),
            ("no response", None, (False, None, 500, None),
             CommonVariables.error_http_failure, "response is None"),
        ]
        for name, response, info, errorcode, message_text in cases:
            indexer, error, message = snapshotter.httpresponse_get_snapshot_info(
                response, 3, "uri", "body")
            self.assertEqual(3, indexer.index, name)
            self.assertEqual(info, (indexer.isSuccessful, indexer.snapshotTs,
                                    indexer.statusCode, indexer.errorMessage),
                             name)
            self.assertEqual(errorcode, error.errorcode, name)
            self.assertEqual(None if errorcode == SUCCESS else "uri",
                             error.sasuri, name)
            self.assertIn(message_text, message, name)

        info_cases = [
            # name, indexer, expected (isSuccessful, snapshotUri,
            # errorMessage, statusCode)
            ("successful indexer adds the snapshot time",
             gs.SnapshotInfoIndexerObj(0, True, "ts", "ok"),
             (True, "blob?snapshot=ts", "ok", 500)),
            ("failed indexer clears the uri",
             gs.SnapshotInfoIndexerObj(0, False, None, "bad"),
             (False, None, "bad", 500)),
            ("no indexer", None, (False, None, "keep", 1)),
        ]
        for name, indexer, expected in info_cases:
            info = gs.HostSnapshotObjects.BlobSnapshotInfo(False, "blob",
                                                          "keep", 1)
            snapshotter.get_snapshot_info(indexer, info)
            self.assertEqual(expected, (info.isSuccessful, info.snapshotUri,
                                        info.errorMessage, info.statusCode),
                             name)

        result = gs.SnapshotResult()
        error = gs.SnapshotError()
        error.errorcode = 409
        result.errors = [error, error]
        self.assertEqual("errorcode: 409\nerrorcode: 409\n", str(result))

    def test_snapshot_one_blob(self):
        path = "/vhds/disk0.vhd"
        ttl = {CommonVariables.isSnapshotTtlEnabled: True}
        meta = [{"Key": "owner", "Value": "backup"}]
        cases = [
            # name, sasuri, answer, settings, metadata, ADE details,
            # expected errorcode, isSuccessful, expected extra headers,
            # log text
            ("no sasuri", None, 201, {}, None, None, ERROR, False, None, None),
            ("sasuri without a host", "not-a-uri", 201, {}, None, None,
             ERROR, False, None, None),
            ("snapshot with metadata, ADE header and TTL", BLOB % 0, 201,
             ttl, meta, ("x-ms-ade", "key"), SUCCESS, True,
             {"x-ms-meta-owner": "backup", "x-ms-ade": "key"},
             "Not passing the TTL header"),
            ("empty ADE value is not sent", BLOB % 0, 200, {}, None,
             ("x-ms-ade", ""), SUCCESS, True, {}, None),
            ("snapshot rejected", BLOB % 0, 409, {}, None, None, 409, False,
             {}, None),
            ("http call fails", BLOB % 0, None, {}, None, None, ERROR, False,
             {}, None),
            ("http util raises", BLOB % 0, ValueError("boom"), {}, None, None,
             ERROR, False, {}, None),
        ]
        for (name, sasuri, answer, settings, metadata, ade, errorcode,
             successful, headers, log_text) in cases:
            for mode in ("parallel", "sequential"):
                case = "%s (%s)" % (name, mode)
                _Http.calls = []
                _Http.answers = {path: answer}
                self.logger.messages = []
                snapshotter = self._snapshotter()
                if mode == "parallel":
                    queues = [_Queue() for _ in range(4)]
                    snapshotter.snapshot(sasuri, 0, settings, metadata,
                                         queues[0], queues[1], queues[2],
                                         queues[3], ade)
                    error = queues[0].get()
                    indexer = queues[1].get()
                    self.assertEqual(1, len(queues[2].items), case)
                    self.assertEqual(1, len(queues[3].items), case)
                else:
                    error, indexer = snapshotter.snapshot_seq(
                        sasuri, 0, settings, metadata, ade)

                self.assertEqual(errorcode, error.errorcode, case)
                self.assertEqual(None if errorcode == SUCCESS else sasuri,
                                 error.sasuri, case)
                self.assertEqual(successful, indexer.isSuccessful, case)
                if headers is None:
                    self.assertEqual([], _Http.calls, case)
                    continue
                self.assertEqual(1, len(_Http.calls), case)
                called_path, query, sent = _Http.calls[0]
                self.assertEqual((path, "sig=abc&comp=snapshot"),
                                 (called_path, query), case)
                expected_headers = {"Content-Length": "0"}
                expected_headers.update(headers)
                self.assertEqual(expected_headers, sent, case)
                if log_text:
                    self.assertIn(log_text, self.logger.text(), case)

    def test_snapshotall(self):
        cases = [
            # name, seqsnapshot, blob count, answers by blob index, ADE
            # details, mp error, freezer (None means fsfreeze off), slow
            # queue creation, expected (parallel processes, all_failed,
            # is_inconsistent, unable_to_sleep, all_snapshots_failed,
            # error count, thawed), config writes
            ("seqsnapshot 1 runs in sequence", 1, 5, {}, None, None,
             _Freezer(), False, (0, False, False, False, False, 0, 1), []),
            ("seqsnapshot 2 runs in sequence", 2, 5, {}, None, None, None,
             False, (0, False, False, False, False, 0, 0), []),
            ("four blobs run in sequence", 0, 4, {1: 409},
             [("x-ms-ade", "k0")], None,
             _Freezer(unable_to_sleep=True), False,
             (0, False, False, True, False, 1, 1), []),
            ("sequence with every snapshot failed", 0, 2, {0: None, 1: 409},
             None, None, None, False, (0, True, False, False, True, 2, 0), []),
            ("sequence thaw errors make it inconsistent", 0, 2, {}, None,
             None, _Freezer(["thaw failed"]), False,
             (0, False, True, False, False, 1, 1), []),
            ("five blobs run in parallel", 0, 5, {2: 409},
             [("x-ms-ade", "k0"), ("x-ms-ade", "k1")], None, _Freezer(),
             False, (5, False, False, False, False, 1, 1), []),
            ("parallel with every snapshot failed", 0, 5,
             dict((index, None) for index in range(5)), None, None, None,
             False, (5, True, False, False, True, 5, 0), []),
            ("parallel thaw errors return early as inconsistent", 0, 5, {},
             None, None, _Freezer(["thaw failed"]), False,
             (5, True, True, False, False, 1, 1), []),
            ("slow queue creation makes the next backup sequential", 0, 5,
             {}, None, None, _Freezer(), True,
             (5, False, False, False, False, 0, 1), [("seqsnapshot", "1")]),
            ("parallel setup failure falls back to sequence", 0, 5, {}, None,
             ValueError("no processes"), _Freezer(), False,
             (0, False, False, False, False, 0, 1), []),
        ]
        for (name, seqsnapshot, count, answers, ade, mp_error, freezer, slow,
             expected, writes) in cases:
            _Http.calls = []
            _Http.answers = dict(("/vhds/disk%d.vhd" % index, answer)
                                 for index, answer in answers.items())
            self.telemetry = []
            start = datetime.datetime(2026, 12, 22)
            _Clock.times = ([start, start + datetime.timedelta(seconds=11)]
                            if slow else [])
            mp = _Multiprocessing(mp_error)
            patch_attr(self, gs, "mp", mp)
            hutil = _HUtil(seqsnapshot)
            paras = _Paras([BLOB % index for index in range(count)], ade)

            (result, infos, all_failed, is_inconsistent, unable_to_sleep,
             all_snapshots_failed) = self._snapshotter(hutil).snapshotall(
                 paras, freezer, freezer is not None)

            self.assertEqual(expected, (
                mp.started, all_failed, is_inconsistent, unable_to_sleep,
                all_snapshots_failed, len(result.errors),
                freezer.thawed if freezer else 0), name)
            self.assertEqual(writes, hutil.config_writes, name)
            self.assertEqual(["ThawTime"] if freezer else [], self.telemetry,
                             name)
            if expected[2]:
                self.assertIn(["thaw failed"], result.errors, name)
                continue
            self.assertEqual(count, len(infos), name)
            for index, info in enumerate(infos):
                answer = answers.get(index, 201)
                uri = BLOB.split("?")[0] % index
                self.assertEqual(
                    uri + "?snapshot=2026-12-22T00:00:00Z"
                    if answer in (200, 201) else None, info.snapshotUri,
                    "%s: blob %d" % (name, index))
            sent_ade = [headers.get("x-ms-ade") for _, _, headers
                        in _Http.calls]
            self.assertEqual(
                [ade[index][1] if ade and index < len(ade) else None
                 for index in range(count)], sent_ade, name)


if __name__ == "__main__":
    unittest.main()
