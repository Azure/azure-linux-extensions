"""Tests for main/handle.py, except daemon()."""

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


def _no_getpwuid(uid):
    raise AttributeError("pwd.getpwuid is Linux-only; run this test on Linux")


with linux_only_module_stubs():
    if sys.platform == "win32":
        sys.modules["pwd"].getpwuid = _no_getpwuid
    import handle
    import ExtensionErrorCodeHelper
    from common import CommonVariables
    from Utils import Status

ErrorEnum = ExtensionErrorCodeHelper.ExtensionErrorCodeEnum
TIB = 1099511627776
SERVICE_FILE = "/etc/systemd/system/directsnapshot.service"
PID_FILE = os.path.join(_VMBACKUP_DIR, "directsnapshot.pid")
GOOD_SETTINGS = {"isManagedVm": True, "canTakeCrashConsistentSnapshot": True, "backupRetryCount": 1}


class _Logger(object):
    def __init__(self, hutil=None):
        self.lines = []
        self.commits = []

    def log(self, msg, local=False, level="Info"):
        self.lines.append((level, str(msg)))

    def commit(self, uri):
        self.commits.append(uri)

    def commit_to_local(self):
        self.commits.append("local")

    def text(self, level=None):
        return "\n".join(m for lv, m in self.lines if level is None or lv == level)


class _EventLogger(object):
    def __init__(self):
        self.calls = []

    def dispose(self):
        self.calls.append("dispose")

    def update_properties(self, task_id):
        self.calls.append(("update", task_id))


class _Context(object):
    def __init__(self, handler_settings):
        self._config = {"runtimeSettings": [{"handlerSettings": handler_settings}]}


class _Hutil(object):
    def __init__(self, config=None, event_dir=None, report_error=None):
        self.config = config or {}
        self.event_dir = event_dir
        self.severity_level = "Info"
        self.report_error = report_error
        self.ExtErrorCode = ErrorEnum.success
        self.calls = []
        self.reports = []
        self._context = _Context({"publicSettings": {}})

    def _record(self, *call):
        self.calls.append(call)

    def try_parse_context(self, seq):
        self._record("try_parse", seq)

    def get_intvalue_from_configfile(self, key, default):
        return self.config.get(key, default)

    def get_strvalue_from_configfile(self, key, default):
        return self.config.get(key, default)

    def set_event_logger(self, logger):
        self._record("set_event_logger", logger)

    def do_parse_context(self, operation, seq):
        self._record("parse", operation, seq)

    def do_exit(self, *args):
        self.calls.append(("exit",) + args)

    def write_to_status_file(self, msg):
        self._record("status_file", msg)

    def do_status_report(self, **kwargs):
        if self.report_error:
            raise self.report_error
        self.reports.append(kwargs)
        return "blob:" + kwargs["status"], "file:" + kwargs["status"]

    def SetExtErrorCode(self, code):
        self.ExtErrorCode = code

    def SetSnapshotConsistencyType(self, kind):
        self._record("consistency", kind)

    def exit_if_same_seq(self):
        self._record("exit_if_same_seq")

    def save_seq(self):
        self._record("save_seq")

    def update_settings_file(self):
        self._record("update_settings_file")


class _Parser(object):
    def __init__(self, **kwargs):
        self.statusBlobUri = "https://status"
        self.logsBlobUri = "https://logs"
        self.taskId = "task-1"
        self.commandStartTimeUTCTicks = "123"
        self.includeLunList = []
        self.customSettings = None
        self.wellKnownSettingFlags = {}
        self.__dict__.update(kwargs)


class _Snapshot(object):
    def __init__(self, ok):
        self.isSuccessful = ok


class _Recorder(object):
    def __init__(self, result=None, error=None):
        self.calls = []
        self.result = result
        self.error = error

    def __call__(self, *args, **kwargs):
        self.calls.append(args)
        if self.error:
            raise self.error
        return self.result


class _Subprocess(object):
    """Fake subprocess; ``outputs`` maps the first two argv words to a result or exception."""

    def __init__(self, outputs=None, popen_error=None):
        self.outputs = outputs or {}
        self.popen_error = popen_error
        self.commands = []
        self.popens = []

    def check_output(self, args):
        self.commands.append(" ".join(args))
        result = self.outputs.get(" ".join(args[:2]), b"")
        if isinstance(result, Exception):
            raise result
        return result

    def Popen(self, args, **kwargs):
        if self.popen_error:
            raise self.popen_error
        self.popens.append((args, kwargs))
        return "proc"


def _settings(**overrides):
    settings = dict(GOOD_SETTINGS)
    settings.update(overrides)
    return json.dumps(dict((k, v) for k, v in settings.items() if v is not None))


class HandleTestBase(unittest.TestCase):
    def setUp(self):
        self.logger = _Logger()
        self.hutil = _Hutil()
        self.set_globals(backup_logger=self.logger, hutil=self.hutil, para_parser=None, eventlogger=None,
                         MyPatching=None, patch_class_name="P", orig_distro="d", configSeqNo=-1,
                         disable_event_logging=0, total_used_size=0, size_calculation_failed=False,
                         run_result=None, run_status=None, error_msg="", snapshot_info_array=None,
                         g_fsfreeze_on=True, freezer=None, workload_patch=None)

    def set_globals(self, **values):
        for name, value in values.items():
            patch_attr(self, handle, name, value)

    def patch(self, name, value):
        patch_attr(self, handle, name, value)
        return value

    def assert_exits(self, func, *args):
        with self.assertRaises(SystemExit) as raised:
            func(*args)
        self.assertEqual(0, raised.exception.code)


class MainAndStatusTest(HandleTestBase):
    def test_main_dispatch(self):
        install_exit = ("exit", 0, "Install", "success", "0", "Install Succeeded")
        cases = [
            # name, argv, config, event_dir, expected hutil calls (after init), recorder hits, logger made
            ("seq then install", ["-seqNo:7", "-install"], {}, None,
             [("parse", "Install", 7), install_exit], [], True),
            ("bad seq then uninstall", ["-seqNo:x", "-uninstall"], {}, None,
             [("parse", "Uninstall", -1), ("exit", 0, "Uninstall", "success", "0", "Uninstall succeeded")], [], True),
            ("slash disable", ["/disable"], {}, None,
             [("parse", "Disable", -1), ("exit", 0, "Disable", "success", "0", "Disable Succeeded")], [], True),
            ("update", ["-update"], {}, None,
             [("parse", "Update", -1), ("exit", 0, "Update", "success", "0", "Update Succeeded")], [], True),
            ("enable", ["-enable"], {}, None, [], ["enable"], True),
            ("daemon", ["-daemon"], {}, None, [], ["daemon"], True),
            ("unknown", ["-foo"], {}, None, [], [], True),
            ("logging off", ["-foo"], {"disable_logging": 1}, None, [], [], False),
            ("logging off with event dir", ["-foo"], {"disable_logging": 1}, "/events", [], [], True),
        ]
        for name, argv, config, event_dir, hutil_calls, hits, logger_made in cases:
            hutil = _Hutil(config=config, event_dir=event_dir)
            event_logger = _EventLogger()
            made = []
            hit = []
            self.patch("HandlerUtil", _namespace(
                waagent=_namespace(LoggerInit=lambda *a: None, Log=None, Error=None),
                HandlerUtility=lambda *a: hutil))
            self.patch("Backuplogger", _Logger)
            self.patch("GetMyPatching", lambda logger: ("patching", "P", "d"))
            self.patch("EventLogger", _namespace(
                GetInstance=lambda *a: made.append(a) or event_logger))
            self.patch("enable", lambda: hit.append("enable"))
            self.patch("daemon", lambda: hit.append("daemon"))
            patch_attr(self, sys, "argv", ["handle.py"] + argv)
            handle.main()
            self.assertEqual(hutil_calls, [c for c in hutil.calls if c[0] in ("parse", "exit")], name)
            self.assertEqual(hits, hit, name)
            self.assertEqual(logger_made, bool(made), name)
            self.assertIs(event_logger if logger_made else None, handle.eventlogger, name)
            self.assertEqual("patching", hutil.patching, name)

        def failing_enable():
            raise RuntimeError("boom")
        self.patch("enable", failing_enable)
        patch_attr(self, sys, "argv", ["handle.py", "-enable"])
        self.assert_exits(handle.main)
        self.assertEqual(["dispose"], event_logger.calls)

    def test_status_report_to_blob_and_file(self):
        cases = [
            # name, config, parser, message, writer error, written, log text
            ("upload disabled", {"UploadStatusAndLog": "False"}, _Parser(), "m", None, [], None),
            ("upload default", {}, _Parser(), "m", None, [("m", "https://status")], "blob status report message:"),
            ("upload setting missing", {"UploadStatusAndLog": None}, _Parser(), "m", None, [("m", "https://status")], None),
            ("no parser", {}, None, "m", None, [], None),
            ("no status uri", {}, _Parser(statusBlobUri=None), "m", None, [], None),
            ("empty status uri", {}, _Parser(statusBlobUri=""), "m", None, [], None),
            ("no message", {}, _Parser(), None, None, [], "blob_report_msg is none"),
            ("write fails", {}, _Parser(), "m", IOError("down"), [], "cannot write status to the status blob"),
        ]
        for name, config, parser, message, error, written, log_text in cases:
            self.hutil.config = config
            logger = _Logger()
            writes = []

            class _BlobWriter(object):
                def __init__(self, hutil):
                    pass

                def WriteBlob(self, msg, uri):
                    if error:
                        raise error
                    writes.append((msg, uri))
            self.set_globals(para_parser=parser, backup_logger=logger)
            self.patch("BlobWriter", _BlobWriter)
            handle.status_report_to_blob(message)
            self.assertEqual(written, writes, name)
            if log_text:
                self.assertIn(log_text, logger.text(), name)

        self.set_globals(backup_logger=self.logger)
        handle.status_report_to_file("file-msg")
        self.assertEqual(("status_file", "file-msg"), self.hutil.calls[-1])
        self.assertIn("file-msg", self.logger.text())

    def test_get_status_to_report(self):
        cases = [
            # name, total size, parser, calculated size, report error, expected messages, reported size
            ("capped at lun count", -1, _Parser(includeLunList=[0, 1]), 5 * TIB, None, ("blob:s", "file:s"), 2 * TIB),
            ("under the cap", -1, _Parser(includeLunList=[0, 1]), 1024, None, ("blob:s", "file:s"), 1024),
            ("no luns, no cap", -1, _Parser(includeLunList=[]), 5 * TIB, None, ("blob:s", "file:s"), 5 * TIB),
            ("size already known", 100, _Parser(), None, None, ("blob:s", "file:s"), 100),
            ("no parser", 0, None, None, None, (None, None), None),
            ("report fails", 0, _Parser(), None, ValueError("bad"), (None, None), None),
        ]
        for name, total, parser, calculated, error, expected, reported in cases:
            self.hutil.reports = []
            self.hutil.report_error = error

            class _SizeCalculation(object):
                def __init__(self, **kwargs):
                    pass

                def get_total_used_size(self):
                    return calculated, True
            self.set_globals(para_parser=parser, total_used_size=total, size_calculation_failed=False)
            self.patch("SizeCalculation", _namespace(SizeCalculation=_SizeCalculation))
            self.assertEqual(expected, handle.get_status_to_report("s", 1, "msg", ["snap"]), name)
            if reported is None:
                self.assertEqual([], self.hutil.reports, name)
                continue
            report = self.hutil.reports[0]
            self.assertEqual((reported, "1", "msg", "task-1", "123", ["snap"]),
                             (report["total_size"], report["status_code"], report["message"], report["taskId"],
                              report["commandStartTimeUTCTicks"], report["snapshot_info"]), name)
            self.assertEqual(calculated is not None, report["failure_flag"], name)
        self.assertIn("cannot get status report parameters", self.logger.text("Warning"))

    def test_exit_paths(self):
        cases = [
            # name, parser, event logger, expected commits
            ("logs uri", _Parser(), _EventLogger(), ["https://logs"]),
            ("empty logs uri", _Parser(logsBlobUri=""), _EventLogger(), []),
            ("no logs uri", _Parser(logsBlobUri=None), None, []),
            ("no parser", None, None, []),
        ]
        for name, parser, event_logger, commits in cases:
            logger = _Logger()
            reports = []
            self.set_globals(backup_logger=logger, eventlogger=event_logger)
            self.patch("get_status_to_report", lambda *a: reports.append(a) or ("blob", "file"))
            self.patch("status_report_to_file", lambda msg: reports.append(msg))
            self.patch("status_report_to_blob", lambda msg: reports.append(msg))
            self.assert_exits(handle.exit_with_commit_log, "error", 2, "failed", parser)
            self.assertEqual(commits, logger.commits, name)
            self.assertEqual([("error", 2, "failed", None), "file", "blob"], reports, name)
            self.assertIn(("Error", "failed"), logger.lines, name)
            if event_logger:
                self.assertEqual(["dispose"], event_logger.calls, name)

        for name, stored, exits in [("same task", "t1", True), ("new task", "t0", False), ("no task", None, False)]:
            event_logger = _EventLogger()
            self.hutil.ExtErrorCode = ErrorEnum.success
            self.set_globals(eventlogger=event_logger)
            self.patch("TaskIdentity", lambda: _namespace(stored_identity=lambda: stored))
            if exits:
                self.assert_exits(handle.exit_if_same_taskId, "t1")
            else:
                self.assertIsNone(handle.exit_if_same_taskId("t1"), name)
            self.assertEqual(ErrorEnum.SuccessAlreadyProcessedInput if exits else ErrorEnum.success,
                             self.hutil.ExtErrorCode, name)
            self.assertEqual(["dispose"] if exits else [], event_logger.calls, name)


class SnapshotDecisionTest(HandleTestBase):
    def test_crash_consistent_decision(self):
        cases = [
            # name, parser, expected
            ("no parser", None, False),
            ("no custom settings", _Parser(customSettings=None, includeLunList=[0]), False),
            ("empty custom settings", _Parser(customSettings="", includeLunList=[0]), False),
            ("all conditions met", _Parser(customSettings=_settings(), includeLunList=[0]), True),
            ("managed flag missing", _Parser(customSettings=_settings(isManagedVm=None), includeLunList=[0]), False),
            ("crash flag missing",
             _Parser(customSettings=_settings(canTakeCrashConsistentSnapshot=None), includeLunList=[0]), False),
            ("retry count missing", _Parser(customSettings=_settings(backupRetryCount=None), includeLunList=[0]), False),
            ("unmanaged vm", _Parser(customSettings=_settings(isManagedVm=False), includeLunList=[0]), False),
            ("crash not allowed",
             _Parser(customSettings=_settings(canTakeCrashConsistentSnapshot=False), includeLunList=[0]), False),
            ("first attempt", _Parser(customSettings=_settings(backupRetryCount=0), includeLunList=[0]), False),
            ("two disks", _Parser(customSettings=_settings(), includeLunList=[0, 1]), False),
            ("no lun list", _Parser(customSettings=_settings(), includeLunList=None), False),
        ]
        for name, parser, expected in cases:
            self.assertEqual(expected, handle.can_take_crash_consistent_snapshot(parser), name)

        arrays = [
            ("none", None, False),
            ("empty", [], False),
            ("all good", [_Snapshot(True), _Snapshot(True)], False),
            ("second failed", [_Snapshot(True), _Snapshot(False)], True),
        ]
        for name, snapshots, expected in arrays:
            self.set_globals(snapshot_info_array=snapshots)
            self.assertEqual(expected, handle.check_snapshot_array_fail(), name)

    def test_freeze_snapshot(self):
        crash_ok = _Parser(customSettings=_settings(), includeLunList=[0])
        no_crash = _Parser(includeLunList=[0])
        ok, bad = _Snapshot(True), _Snapshot(False)
        error = CommonVariables.error
        success = CommonVariables.success
        app_ok = CommonVariables.success_appconsistent
        cases = [
            # name, parser, snapshotter result or exception, expected (result, status), crash-consistent set
            ("success", crash_ok, (success, "success", [ok]), (success, "success"), False),
            ("app consistent", crash_ok, (app_ok, "success", [ok]), (app_ok, "success"), False),
            ("fallback to crash consistent", crash_ok, (error, "error", [ok]), (success, "success"), True),
            ("fallback, no snapshots", crash_ok, (error, "error", None), (error, "error"), False),
            ("fallback, empty snapshots", crash_ok, (error, "error", []), (error, "error"), False),
            ("fallback, snapshot failed", crash_ok, (error, "error", [bad]), (error, "error"), False),
            ("fallback, two snapshots", crash_ok, (error, "error", [ok, ok]), (error, "error"), False),
            ("crash consistent not allowed", no_crash, (error, "error", [ok]), (error, "error"), False),
            ("snapshotter raises", no_crash, RuntimeError("boom"), (error, "error"), False),
        ]
        for name, parser, outcome, expected, crash in cases:
            hutil = _Hutil()
            made = []

            class _Snapshotter(object):
                def __init__(self, *args):
                    made.append(args)

                def doFreezeSnapshot(self):
                    if isinstance(outcome, Exception):
                        raise outcome
                    return outcome
            self.set_globals(hutil=hutil, para_parser=parser, g_fsfreeze_on=False, error_msg="")
            self.patch("FreezeSnapshotter", _Snapshotter)
            handle.freeze_snapshot(60)
            self.assertEqual(expected, (handle.run_result, handle.run_status), name)
            self.assertEqual(crash, ("consistency", Status.SnapshotConsistencyType.crashConsistent) in hutil.calls,
                             name)
            self.assertEqual((False, parser), (made[0][3], made[0][4]), name)
            if isinstance(outcome, Exception):
                self.assertEqual(ErrorEnum.error, hutil.ExtErrorCode, name)
                self.assertIn("exception in safe freeze or snapshot", handle.error_msg, name)

        self.set_globals(hutil=self.hutil, para_parser=None)
        self.hutil.ExtErrorCode = ErrorEnum.FailedInvalidDataDiskLunList
        exits = _Recorder(error=SystemExit(0))
        self.patch("exit_with_commit_log", exits)
        self.patch("FreezeSnapshotter", lambda *a: _namespace(doFreezeSnapshot=self.fail))
        self.assert_exits(handle.freeze_snapshot, 60)
        self.assertEqual(("error", CommonVariables.FailedInvalidDataDiskLunList), exits.calls[0][:2])
        self.assertIn("input LUN list received from CRP is empty", exits.calls[0][2])


class EnableTest(HandleTestBase):
    def test_enable(self):
        polling = CommonVariables.enableSnapshotExtensionPolling
        cases = [
            # name, parser kwargs or exception, event logger, disable logging, host service error, expected
            ("task id", {}, _EventLogger(), 0, None,
             {"sleep": [2], "same_task": ["task-1"], "saved": ["task-1"], "service": 0}),
            ("empty task id", {"taskId": ""}, _EventLogger(), 0, None,
             {"sleep": [], "same_task": [], "saved": [], "service": 0}),
            ("no task id or event logger", {"taskId": None}, None, 1, None,
             {"sleep": [], "same_task": [], "saved": [], "service": 0}),
            ("polling on", {"wellKnownSettingFlags": {polling: True}}, None, 0, None,
             {"sleep": [2], "same_task": ["task-1"], "saved": ["task-1"], "service": 1}),
            ("polling off", {"wellKnownSettingFlags": {polling: False}}, None, 0, None,
             {"sleep": [2], "same_task": ["task-1"], "saved": ["task-1"], "service": 0}),
            ("host service fails", {"wellKnownSettingFlags": {polling: True}}, None, 0, OSError("no systemd"),
             {"sleep": [2], "same_task": ["task-1"], "saved": ["task-1"], "service": 1}),
        ]
        for name, parser_kwargs, event_logger, disable_logging, service_error, expected in cases:
            logger = _Logger()
            hutil = _Hutil()
            sleeps, saved, reports = [], [], []
            same_task = _Recorder()
            service = _Recorder(error=service_error)
            daemon = _Recorder()
            self.set_globals(backup_logger=logger, hutil=hutil, eventlogger=event_logger,
                             disable_event_logging=disable_logging, configSeqNo=5)
            self.patch("ParameterParser", lambda protected, public, log: _Parser(**parser_kwargs))
            self.patch("create_host_based_service", service)
            self.patch("random", _namespace(randint=lambda low, high: 2000))
            self.patch("time", _namespace(sleep=sleeps.append))
            self.patch("exit_if_same_taskId", same_task)
            self.patch("TaskIdentity", lambda: _namespace(save_identity=saved.append))
            self.patch("get_status_to_report", lambda *a: reports.append(a) or ("blob", "file"))
            self.patch("status_report_to_file", lambda msg: reports.append(msg))
            self.patch("start_daemon", daemon)
            self.assert_exits(handle.enable)
            self.assertEqual(expected, {"sleep": sleeps, "same_task": [c[0] for c in same_task.calls],
                                        "saved": saved, "service": len(service.calls)}, name)
            self.assertEqual([("success", CommonVariables.ExtensionTempTerminalState,
                               "Transitioning state in extension", None), "file"], reports, name)
            self.assertEqual([("parse", "Enable", 5), ("exit_if_same_seq",), ("save_seq",)], hutil.calls, name)
            self.assertEqual(1, len(daemon.calls), name)
            self.assertEqual(disable_logging != 0, "logging via guest agent is turned off" in logger.text(), name)
            if event_logger:
                expected_events = [("update", parser_kwargs.get("taskId", "task-1"))] if expected["saved"] else []
                self.assertEqual(expected_events + ["dispose"], event_logger.calls, name)
            if service_error:
                self.assertIn("error starting new host based daemon", logger.text("Error"), name)

        def bad_parser(*args):
            raise ValueError("bad settings")
        exits = _Recorder(error=SystemExit(0))
        self.set_globals(hutil=self.hutil, backup_logger=self.logger, para_parser=None)
        self.patch("ParameterParser", bad_parser)
        self.patch("exit_with_commit_log", exits)
        self.assert_exits(handle.enable)
        self.assertEqual([("error", CommonVariables.error, "Failed to call the daemon", None)], exits.calls)
        self.assertEqual(ErrorEnum.error, self.hutil.ExtErrorCode)
        self.assertIn(("update_settings_file",), self.hutil.calls)
        self.assertIn("bad settings", self.logger.text("Error"))


class ProcessAndServiceTest(HandleTestBase):
    def test_process_launchers(self):
        debughelper = os.path.join(_VMBACKUP_DIR, "debughelper")
        cases = [
            # name, location, strace pid, popen error, expected args
            ("default location", "", 0, None,
             [os.path.join(debughelper, "msft_snap_monit"), "--wd", debughelper]),
            ("custom location", "/opt/mon", 0, None, [os.path.join("/opt/mon", "msft_snap_monit"), "--wd", "/opt/mon"]),
            ("with strace", "/opt/mon", 42, None,
             [os.path.join("/opt/mon", "msft_snap_monit"), "--wd", "/opt/mon", "--strace", "--tracepid", "42"]),
            ("popen fails", "/opt/mon", 0, OSError("missing"), None),
        ]
        for name, location, strace_pid, error, expected in cases:
            proc = self.patch("subprocess", _Subprocess(popen_error=error))
            result = handle.spawn_monitor(location=location, strace_pid=strace_pid)
            self.assertEqual("proc" if expected else None, result, name)
            self.assertEqual([(expected, {})] if expected else [], proc.popens, name)
        self.assertIn("subprocess Popen failed: missing", self.logger.text())

        proc = self.patch("subprocess", _Subprocess())
        self.patch("open", lambda path, mode: "devnull:" + path)
        handle.start_daemon()
        handle.create_host_based_process()
        self.assertEqual([
            ([os.path.join(_MAIN_DIR, "handle.sh"), "daemon"],
             {"stdout": "devnull:" + os.devnull, "stderr": "devnull:" + os.devnull}),
            (["./main/handle_host_daemon.sh"], {"cwd": _VMBACKUP_DIR, "shell": True}),
        ], proc.popens)

    def test_host_based_service(self):
        failed = OSError("failed")
        cases = [
            # name, check_output results, expected, commands run
            ("systemd running", {"systemctl is-system-running": b"running\n"}, True,
             ["systemctl is-system-running"]),
            ("systemd degraded", {"systemctl is-system-running": b"degraded\n"}, False,
             ["systemctl is-system-running"]),
            ("pid 1 is systemd", {"systemctl is-system-running": failed, "ps --no-headers": b"systemd\n"}, True,
             ["systemctl is-system-running", "ps --no-headers -o comm 1"]),
            ("pid 1 is init", {"systemctl is-system-running": failed, "ps --no-headers": b"init\n"}, False,
             ["systemctl is-system-running", "ps --no-headers -o comm 1"]),
            ("both fail", {"systemctl is-system-running": failed, "ps --no-headers": failed}, False,
             ["systemctl is-system-running", "ps --no-headers -o comm 1"]),
        ]
        for name, outputs, expected, commands in cases:
            proc = self.patch("subprocess", _Subprocess(outputs))
            self.assertEqual(expected, handle.can_use_systemd(), name)
            self.assertEqual(commands, proc.commands, name)
        self.assertEqual(4, self.logger.text("Warning").count("error running"))

        for name, systemd, error, expected in [
                ("systemd", True, None, ["systemd"]),
                ("no systemd", False, None, ["process"]),
                ("service fails", True, OSError("denied"), ["systemd"])]:
            ran = []

            def systemd_service():
                ran.append("systemd")
                if error:
                    raise error
            self.patch("can_use_systemd", lambda: systemd)
            self.patch("create_host_based_systemd_service", systemd_service)
            self.patch("create_host_based_process", lambda: ran.append("process"))
            handle.create_host_based_service()
            self.assertEqual(expected, ran, name)
        self.assertIn("error creating service for host based snapshots: denied", self.logger.text("Error"))

    @unittest.skipIf(sys.version_info[0] < 3, "open(encoding=) fails on Python 2 (backlog 63)")
    def test_create_host_based_systemd_service(self):
        failed = OSError("failed")
        enable = ["systemctl daemon-reload", "systemctl enable --now directsnapshot.service"]
        unit = ("[Unit]\n\tDescription=Snapshot service for Microsoft Azure Restore Points\n"
                "\tAfter=multi-user.target\n[Service]\n\tType=simple\n\tRestart=always\n"
                "\tWorkingDirectory=%s\n\tExecStart=/usr/bin/python3 %s\n[Install]\n\tWantedBy=multi-user.target\n"
                % (_VMBACKUP_DIR, os.path.join("main", "handle_host_daemon.py")))
        cases = [
            # name, executable, existing files, live pids, check_output results, written unit, commands, error log
            ("no executable", "", {}, [], {}, None, [], "empty python executable path"),
            ("new unit", "/usr/bin/python3", {}, [], {}, unit, enable, None),
            ("replace unit", "/usr/bin/python3", {SERVICE_FILE: "old"}, [], {}, unit,
             ["systemctl stop directsnapshot.service"] + enable, None),
            ("stop fails", "/usr/bin/python3", {SERVICE_FILE: "old"}, [], {"systemctl stop": failed}, None,
             ["systemctl stop directsnapshot.service"], "error removing existing systemd service"),
            ("kill old daemon", "/usr/bin/python3", {PID_FILE: "1234"}, ["1234"], {}, unit,
             ["kill -9 1234"] + enable, None),
            ("old daemon gone", "/usr/bin/python3", {PID_FILE: "1234"}, [], {}, unit, enable, None),
            ("kill fails", "/usr/bin/python3", {PID_FILE: "1234"}, ["1234"], {"kill -9": failed}, unit,
             ["kill -9 1234"] + enable, "error checking for and killing daemon process"),
            ("enable fails", "/usr/bin/python3", {}, [], {"systemctl daemon-reload": failed}, unit,
             ["systemctl daemon-reload"], "error running systemd service"),
        ]
        for name, executable, files, live_pids, outputs, written, commands, error_log in cases:
            logger = _Logger()
            original = files
            files = dict(files)
            removed = []
            proc = self.patch("subprocess", _Subprocess(outputs))
            path = _namespace(isfile=lambda p: p in files,
                              isdir=lambda p: p in [os.path.join("/proc", pid) for pid in live_pids],
                              join=os.path.join, dirname=os.path.dirname, realpath=os.path.realpath)
            self.patch("os", _namespace(path=path, remove=removed.append))
            self.patch("open", lambda p, mode, encoding: _File(files, p, mode))
            self.set_globals(backup_logger=logger)
            patch_attr(self, sys, "executable", executable)
            handle.create_host_based_systemd_service()
            self.assertEqual(written or original.get(SERVICE_FILE), files.get(SERVICE_FILE), name)
            self.assertEqual(commands, proc.commands, name)
            self.assertEqual([SERVICE_FILE] if written and SERVICE_FILE in original else [],
                             removed, name)
            if error_log:
                self.assertIn(error_log, logger.text("Error"), name)
            else:
                self.assertEqual("", logger.text("Error"), name)


class _File(object):
    def __init__(self, files, path, mode):
        self.files, self.path = files, path
        if "w" in mode:
            files[path] = ""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def write(self, text):
        self.files[self.path] += text

    def read(self):
        return self.files[self.path]


class _namespace(object):
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


if __name__ == "__main__":
    unittest.main()
