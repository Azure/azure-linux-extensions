"""Tests for daemon() in main/handle.py."""

import io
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

ErrorEnum = ExtensionErrorCodeHelper.ExtensionErrorCodeEnum
SNAPSHOT_ERROR = ErrorEnum.FailedSnapshotLimitReached
CV = CommonVariables
SUCCESS = CV.PrePost_PluginStatus_Success
APP_OK_MSG = "Enable Succeeded with App Consistent Snapshot"


class _namespace(object):
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _Logger(object):
    def __init__(self, commit_error=None):
        self.lines = []
        self.commits = []
        self.commit_error = commit_error

    def log(self, msg, local=False, level="Info"):
        self.lines.append((level, str(msg)))

    def commit(self, uri):
        if self.commit_error:
            raise self.commit_error
        self.commits.append(("commit", uri))

    def commit_to_blob(self, uri):
        self.commits.append(("blob", uri))

    def commit_to_local(self):
        self.commits.append(("local",))

    def text(self, level=None):
        return "\n".join(m for lv, m in self.lines if level is None or lv == level)


class _Hutil(object):
    def __init__(self, handler_settings, status_file):
        self._context = _namespace(_config={"runtimeSettings": [{"handlerSettings": handler_settings}]})
        self.status_file = status_file
        self.ExtErrorCode = ErrorEnum.success
        self.calls = []

    def do_parse_context(self, operation, seq):
        self.calls.append(("parse", operation, seq))

    def set_last_seq(self, seq):
        self.calls.append(("set_last_seq", seq))

    def update_settings_file(self):
        self.calls.append(("update_settings_file",))

    def save_seq(self):
        self.calls.append(("save_seq",))

    def set_pre_post_enabled(self):
        self.calls.append(("pre_post_enabled",))

    def is_status_file_exists(self):
        return self.status_file

    def SetExtErrorCode(self, code):
        # Like HandlerUtility: the first error code wins.
        if self.ExtErrorCode == ErrorEnum.success:
            self.ExtErrorCode = code


class _PluginResult(object):
    def __init__(self, continueBackup=True, anyScriptFailed=False, errors=()):
        self.continueBackup = continueBackup
        self.anyScriptFailed = anyScriptFailed
        self.errors = list(errors)


def _plugin_error(code, name):
    return _namespace(errorCode=code, pluginName=name)


def _config_class(text):
    base = handle.ConfigParsers.ConfigParser

    class _Config(base):
        def read(self, path):
            if isinstance(text, Exception):
                raise text
            if text is None:
                return []
            if hasattr(self, "read_string"):
                self.read_string(text)
            else:
                self.readfp(io.BytesIO(text))
            return [path]
    return _Config


DEFAULTS = {
    "stored_identity": "id", "current_identity": "id", "identity_error": None,
    "conf": None, "arch_error": None,
    "public": {"p": 1}, "protected": {}, "parser": {}, "parser_error": None,
    "safefreeze": True, "mounts": ["a", "b"], "invalid_luns": False, "timed_out": False,
    "workload": None, "wl_init_errors": [], "wl_pre_errors": [], "wl_error": None, "wl_ctor_error": None,
    "freeze_result": (CV.success, "success"),
    "precheck": (SUCCESS, True, True), "pre": None, "post": None,
    "status_file": True, "report_error": None, "commit_error": None, "eventlogger": True,
}

PARSER_DEFAULTS = {
    "taskId": "", "commandStartTimeUTCTicks": "", "commandToExecute": "snapshot", "backup_metadata": {},
    "public_config_obj": {}, "logsBlobUri": "https://logs", "statusBlobUri": "https://status",
    "customSettings": None, "includeLunList": [0],
}


class DaemonTestBase(unittest.TestCase):
    def patch(self, name, value):
        patch_attr(self, handle, name, value)

    def run_daemon(self, **options):
        unknown = set(options) - set(DEFAULTS)
        self.assertFalse(unknown)
        env = dict(DEFAULTS)
        env.update(options)
        r = _namespace(identity=[], telemetry={}, monitors=[], terminated=[], exits=[], reports=[],
                       status_files=[], status_blobs=[], freezes=[], workload=[], plugin=[], events=[])
        r.logger = _Logger(env["commit_error"])
        r.hutil = _Hutil({"publicSettings": env["public"], "protectedSettings": env["protected"]}, env["status_file"])
        parser_values = dict(PARSER_DEFAULTS)
        parser_values.update(env["parser"])
        event_logger = _namespace(update_properties=lambda task: r.events.append(("update", task)),
                                  dispose=lambda: r.events.append("dispose")) if env["eventlogger"] else None
        for name, value in [("backup_logger", r.logger), ("hutil", r.hutil), ("para_parser", None),
                            ("eventlogger", event_logger), ("configSeqNo", 3), ("MyPatching", None),
                            ("patch_class_name", "P"), ("orig_distro", "d"), ("run_result", CV.success),
                            ("run_status", "success"), ("error_msg", ""), ("snapshot_info_array", None),
                            ("g_fsfreeze_on", None), ("total_used_size", 0), ("freezer", None),
                            ("workload_patch", None), ("snapshot_done", False)]:
            self.patch(name, value)

        def machine_identity():
            if env["identity_error"]:
                raise env["identity_error"]
            return _namespace(stored_identity=lambda: env["stored_identity"],
                              current_identity=lambda: env["current_identity"],
                              save_identity=lambda: r.identity.append("save"))
        self.patch("MachineIdentity", machine_identity)
        self.patch("FsFreezer", lambda **kw: _namespace(
            file_exists=env["safefreeze"], safeFreezeFolderPath="safefreeze/bin/safefreeze",
            mounts=_namespace(mounts=env["mounts"]) if env["mounts"] is not None else None))
        self.patch("HandlerUtil", _namespace(HandlerUtility=_namespace(
            add_to_telemetery_data=lambda key, value: r.telemetry.__setitem__(key, value))))

        def architecture():
            if env["arch_error"]:
                raise env["arch_error"]
            return ("64bit", "ELF")
        self.patch("platform", _namespace(architecture=architecture))
        self.patch("ConfigParsers", _namespace(ConfigParser=_config_class(env["conf"])))

        def spawn_monitor(**kwargs):
            r.monitors.append(kwargs)
            return _namespace(terminate=lambda: r.terminated.append(1))
        self.patch("spawn_monitor", spawn_monitor)

        def parameter_parser(protected, public, logger):
            if env["parser_error"]:
                raise env["parser_error"]
            return _namespace(**parser_values)
        self.patch("ParameterParser", parameter_parser)

        def exit_with_commit_log(*args):
            r.exits.append(args)
            raise SystemExit(0)
        self.patch("exit_with_commit_log", exit_with_commit_log)

        def freeze_snapshotter(logger, hutil, freezer, fsfreeze_on, para_parser, crash_consistent):
            if env["invalid_luns"]:
                hutil.ExtErrorCode = ErrorEnum.FailedInvalidDataDiskLunList
            return _namespace(is_command_timedout=lambda parser: env["timed_out"])
        self.patch("FreezeSnapshotter", freeze_snapshotter)

        def get_status_to_report(*args):
            if env["report_error"] and args[1] != CV.ExtensionTempTerminalState:
                raise env["report_error"]
            r.reports.append(args)
            return "blob", "file:" + args[2]
        self.patch("get_status_to_report", get_status_to_report)
        self.patch("status_report_to_file", r.status_files.append)
        self.patch("status_report_to_blob", r.status_blobs.append)

        def freeze_snapshot(timeout):
            r.freezes.append((timeout, handle.g_fsfreeze_on))
            handle.run_result, handle.run_status = env["freeze_result"]
            if handle.run_result != CV.success:
                # FreezeSnapshotter.doFreezeSnapshot records its error code on failure.
                r.hutil.SetExtErrorCode(SNAPSHOT_ERROR)
        self.patch("freeze_snapshot", freeze_snapshot)

        class _Workload(object):
            def __init__(self, logger):
                if env["wl_ctor_error"]:
                    raise env["wl_ctor_error"]
                self.name = env["workload"]
                self.error_details = list(env["wl_init_errors"])

            def pre(self):
                r.workload.append("pre")
                self.error_details.extend(env["wl_pre_errors"])

            def post(self):
                r.workload.append("post")

            def populateErrors(self):
                return env["wl_error"]
        self.patch("WorkloadPatch", _namespace(WorkloadPatch=_Workload))

        class _PluginHost(object):
            def __init__(self, logger):
                pass

            def pre_check(self):
                return env["precheck"]

            def pre_script(self):
                r.plugin.append("pre")
                return env["pre"] or _PluginResult()

            def post_script(self):
                r.plugin.append("post")
                return env["post"] or _PluginResult()
        self.patch("PluginHost", _PluginHost)
        self.patch("PluginHostResult", _PluginResult)

        with self.assertRaises(SystemExit) as raised:
            handle.daemon()
        self.assertEqual(0, raised.exception.code)
        r.run_result, r.run_status, r.error_msg = handle.run_result, handle.run_status, handle.error_msg
        return r


class DaemonSetupTest(DaemonTestBase):
    def test_daemon_setup(self):
        monitor_conf = "[SnapshotThread]\ntimeout = 30\n[Monitor]\nRun = true\nStrace = %s\nLocation = %s\n"
        cases = [
            # name, options, identity calls, set_last_seq, thread timeout, monitor kwargs, log text
            ("first run", {"stored_identity": None}, ["save"], False, "60", [], None),
            ("same machine", {}, [], False, "60", [], None),
            ("restored machine", {"current_identity": "other"}, ["save"], True, "60", [], None),
            ("identity fails", {"identity_error": IOError("no xml")}, [], False, "60", [],
             "Failed to validate sequence number"),
            ("monitor at location", {"conf": monitor_conf % ("false", "/opt/mon")}, [], False, "30",
             [{"location": "/opt/mon"}], None),
            ("monitor with strace", {"conf": monitor_conf % ("true", "")}, [], False, "30",
             [{"location": "", "strace_pid": os.getpid()}], None),
            ("monitor off", {"conf": "[Monitor]\nRun = false\n"}, [], False, "60", [], None),
            ("unreadable config", {"conf": ValueError("bad")}, [], False, "60", [],
             "cannot read config file or file not present"),
            ("architecture fails", {"arch_error": OSError("no file")}, [], False, "60", [],
             'Failed to do retrieve "platform architecture"'),
        ]
        for name, options, identity, reset, timeout, monitors, log_text in cases:
            r = self.run_daemon(**options)
            self.assertEqual(identity, r.identity, name)
            self.assertEqual(reset, ("set_last_seq", -1) in r.hutil.calls, name)
            self.assertIn("final thread timeout" + timeout, r.logger.text(), name)
            self.assertEqual(monitors, r.monitors, name)
            self.assertEqual(bool(monitors), bool(r.terminated), name)
            self.assertEqual(("parse", "Executing", 3), r.hutil.calls[0], name)
            self.assertEqual("%d.%d.%d" % sys.version_info[:3], r.telemetry["pythonVersion"], name)
            self.assertEqual(None if options.get("arch_error") else "64bit", r.telemetry.get("platformArchitecture"),
                             name)
            self.assertEqual(2, r.hutil.partitioncount, name)
            if log_text:
                self.assertIn(log_text, r.logger.text(), name)

        r = self.run_daemon(mounts=None, parser={"taskId": "t1"})
        self.assertFalse(hasattr(r.hutil, "partitioncount"))
        self.assertEqual([("update", "t1"), "dispose"], r.events)
        r = self.run_daemon(eventlogger=False, parser={"taskId": "t1"})
        self.assertEqual([], r.events)

    def test_daemon_early_exits(self):
        ticks = {"commandStartTimeUTCTicks": "123"}
        cases = [
            # name, options, expected exit (status, code, message prefix) or None
            ("no settings", {"public": {}, "protected": {}},
             ("error", CV.FailedHandlerGuestAgentCertificateNotFound, "unable to load certificate")),
            ("protected settings only", {"public": {}, "protected": {"k": 1}}, None),
            ("safefreeze missing", {"safefreeze": False},
             ("error", CV.FailedSafeFreezeBinaryNotFound, "safefreeze binary is missing in the following path")),
            ("invalid lun list", {"parser": ticks, "invalid_luns": True},
             ("error", CV.FailedInvalidDataDiskLunList, "Invalid Input. IsAnyDiskExcluded")),
            ("crp timeout", {"parser": ticks, "timed_out": True},
             ("error", CV.FailedGuestAgentInvokedCommandTooLate, "CRP timeout limit has reached")),
            ("in time", {"parser": ticks}, None),
            ("no start time", {"parser": {"commandStartTimeUTCTicks": None}, "timed_out": True}, None),
            ("empty start time", {"timed_out": True, "invalid_luns": True}, None),
        ]
        for name, options, expected in cases:
            r = self.run_daemon(**options)
            if expected is None:
                self.assertEqual([], r.exits, name)
                self.assertEqual(1, len(r.freezes), name)
                continue
            self.assertEqual(1, len(r.exits), name)
            status, code, message, parser = r.exits[0]
            self.assertEqual(expected[:2], (status, code), name)
            self.assertEqual(code, r.hutil.ExtErrorCode, name)
            self.assertTrue(message.startswith(expected[2]), name)
            self.assertEqual([], r.freezes, name)
            self.assertNotIn(("save_seq",), r.hutil.calls, name)

    def test_daemon_commands(self):
        cases = [
            # name, parser, run result, error message, transitioning status sent, log commits before snapshot
            ("install", {"commandToExecute": "Install"}, CV.success, "Install Succeeded", False, []),
            ("no backup metadata", {"backup_metadata": None}, CV.error_parameter,
             "required field empty or not correct", False, []),
            ("no public config", {"public_config_obj": None}, CV.error_parameter,
             "required field empty or not correct", False, []),
            ("unknown command", {"commandToExecute": "restore"}, CV.error_parameter, "command is not correct",
             False, []),
            ("snapshot", {}, CV.success_appconsistent, APP_OK_MSG, True, [("blob", "https://logs")]),
            ("snapshot, empty logs uri", {"logsBlobUri": ""}, CV.success_appconsistent, APP_OK_MSG, True, []),
            ("snapshot, no logs uri", {"logsBlobUri": None}, CV.success_appconsistent, APP_OK_MSG, True, []),
        ]
        for name, parser, result, message, transitioning, blob_commits in cases:
            r = self.run_daemon(parser=parser)
            self.assertEqual((result, message), (r.run_result, r.error_msg), name)
            self.assertIn(("save_seq",), r.hutil.calls, name)
            self.assertEqual(transitioning,
                             ("success", CV.ExtensionTempTerminalState, "Transitioning state in extension", None)
                             in r.reports, name)
            self.assertEqual(blob_commits, [c for c in r.logger.commits if c[0] == "blob"], name)
            if transitioning and not blob_commits:
                self.assertIn("the logs blob uri is not there", r.logger.text(), name)


class DaemonBackupFlowTest(DaemonTestBase):
    def test_daemon_workload_flow(self):
        warning = _namespace(errorCode=CV.FailedPrepostPreScriptFailed, errorMsg="db not quiesced")
        cases = [
            # name, options, run result, error code, workload calls, freezes (fsfreeze on), message prefix
            ("app consistent", {}, CV.success_appconsistent, ErrorEnum.success_appconsistent,
             ["pre", "post"], [True], APP_OK_MSG),
            ("config error skips pre and post", {"wl_init_errors": ["bad conf"], "wl_error": warning},
             CV.success, CV.FailedPrepostPreScriptFailed, [], [True], "Workload Patch failed with warning message"),
            ("pre fails", {"wl_pre_errors": ["timeout"], "wl_error": warning},
             CV.success, CV.FailedPrepostPreScriptFailed, ["pre", "post"], [True],
             "Workload Patch failed with warning message: db not quiesced"),
            ("snapshot fails", {"freeze_result": (CV.error, "error")}, CV.error, SNAPSHOT_ERROR,
             ["pre", "post"], [True], "Enable failed in fsfreeze snapshot flow"),
        ]
        for name, options, result, code, workload_calls, freezes, message in cases:
            # Rows that need OnAppFailureDoFsFreeze or OnAppSuccessDoFsFreeze set to False are left out (backlog 60).
            options = dict(options, workload="oracle")
            r = self.run_daemon(**options)
            self.assertEqual(result, r.run_result, name)
            self.assertEqual(code, r.hutil.ExtErrorCode, name)
            self.assertEqual(workload_calls, r.workload, name)
            self.assertEqual(freezes, [f[1] for f in r.freezes], name)
            self.assertTrue(r.error_msg.startswith(message), name)
            self.assertIn(("pre_post_enabled",), r.hutil.calls, name)
            self.assertEqual([], r.plugin, name)

    def test_daemon_plugin_host_flow(self):
        pre_failed = _PluginResult(anyScriptFailed=True, errors=[_plugin_error(SUCCESS, "ok"),
                                                                  _plugin_error(CV.FailedPrepostPreScriptFailed, "p1")])
        post_stop = _PluginResult(continueBackup=False, errors=[_plugin_error(CV.FailedPrepostPostScriptFailed, "p2")])
        post_failed = _PluginResult(anyScriptFailed=True, errors=[_plugin_error(SUCCESS, "ok"),
                                                                   _plugin_error(CV.FailedPrepostPostScriptFailed, "p2")])
        pre_stop = _PluginResult(continueBackup=False, anyScriptFailed=True,
                                 errors=[_plugin_error(CV.FailedPrepostPreScriptFailed, "p1")])
        mismatch = CV.FailedPrepostCheckSumMismatch
        cases = [
            # name, options, run result, error code, plugin calls, snapshot taken, app consistent, message prefix
            ("all scripts succeed", {}, CV.success_appconsistent, ErrorEnum.success_appconsistent,
             ["pre", "post"], True, True, APP_OK_MSG),
            ("pre fails, fs freeze off", {"precheck": (SUCCESS, True, False), "pre": pre_failed},
             CV.FailedPrepostPreScriptFailed, CV.FailedPrepostPreScriptFailed, ["pre", "post"], False, True,
             "PreScript failed for the plugin p1"),
            ("pre fails, fs freeze on", {"pre": pre_failed}, CV.success, CV.FailedPrepostPreScriptFailed,
             ["pre", "post"], True, True, ""),
            # Stopping the backup without a failed script is reported as app consistent (backlog 65), so this row fails one.
            ("pre stops backup", {"pre": pre_stop}, CV.FailedPrepostPreScriptFailed, CV.FailedPrepostPreScriptFailed,
             ["pre", "post"], False, True, "PreScript failed for the plugin p1"),
            ("post stops backup", {"post": post_stop}, CV.FailedPrepostPostScriptFailed,
             CV.FailedPrepostPostScriptFailed, ["pre", "post"], True, True, "PostScript failed for the plugin p2"),
            ("post fails, fs freeze off", {"precheck": (SUCCESS, True, False), "post": post_failed},
             CV.FailedPrepostPostScriptFailed, CV.FailedPrepostPostScriptFailed, ["pre", "post"], True, True,
             "PostScript failed for the plugin p2"),
            ("post stops after failed snapshot", {"post": post_stop, "freeze_result": (CV.error, "error")},
             CV.error, SNAPSHOT_ERROR, ["pre", "post"], True, True, ""),
            ("precheck fails, no backup", {"precheck": (mismatch, False, True)}, mismatch, mismatch, [], False, True,
             "Plugin Host Precheck Failed"),
            ("precheck fails, backup continues", {"precheck": (mismatch, True, True)}, CV.success, mismatch, [],
             True, True, ""),
        ]
        for code in [CV.FailedPrepostPluginhostConfigParsing, CV.FailedPrepostPluginConfigParsing,
                     CV.FailedPrepostPluginhostConfigNotFound, CV.FailedPrepostPluginhostConfigPermissionError,
                     CV.FailedPrepostPluginConfigNotFound]:
            cases.append(("config error %d" % code, {"precheck": (code, True, True)}, CV.success, ErrorEnum.success,
                          [], True, False, ""))
        for name, options, result, code, plugin_calls, snapshot, app_consistent, message in cases:
            r = self.run_daemon(**options)
            self.assertEqual(result, r.run_result, name)
            self.assertEqual(code, r.hutil.ExtErrorCode, name)
            self.assertEqual(plugin_calls, r.plugin, name)
            self.assertEqual(snapshot, bool(r.freezes), name)
            self.assertEqual("true" if app_consistent else None, r.telemetry.get("isPrePostEnabled"), name)
            if message:
                self.assertTrue(r.error_msg.startswith(message), name)
            else:
                self.assertEqual("", r.error_msg, name)
            self.assertEqual([], r.workload, name)


class DaemonFinalReportTest(DaemonTestBase):
    def test_daemon_final_report(self):
        missing = IOError(2, "No such file")
        cases = [
            # name, options, run result, error code, message part, status file sent, commits, error log
            ("success", {}, CV.success_appconsistent, ErrorEnum.success_appconsistent, APP_OK_MSG, True,
             [("blob", "https://logs"), ("commit", "https://logs")], None),
            ("file not found", {"parser_error": missing}, CV.error_12, ErrorEnum.error_12,
             "Enable failed.[Errno 2] No such file", True, [("local",)], "Failed to enable the extension"),
            ("no parameters", {"parser_error": ValueError("bad json")}, CV.error_parameter, ErrorEnum.error_parameter,
             "Enable failed.bad json", True, [("local",)], "Failed to enable the extension"),
            ("other error", {"wl_ctor_error": RuntimeError("boom")}, CV.error, ErrorEnum.error, "Enable failed.boom",
             True, [("blob", "https://logs"), ("commit", "https://logs")], "Failed to enable the extension"),
            ("no status file", {"status_file": False}, CV.success_appconsistent, ErrorEnum.success_appconsistent,
             APP_OK_MSG, False, [("blob", "https://logs"), ("commit", "https://logs")], None),
            ("no logs uri", {"parser": {"logsBlobUri": ""}}, CV.success_appconsistent,
             ErrorEnum.success_appconsistent, APP_OK_MSG, True, [("local",)], None),
            ("status report fails", {"report_error": ValueError("no status")}, CV.success_appconsistent,
             ErrorEnum.success_appconsistent, APP_OK_MSG, False, [("blob", "https://logs"), ("commit", "https://logs")],
             "Failed to log status in extension"),
            ("log upload fails", {"commit_error": IOError("upload")}, CV.success_appconsistent,
             ErrorEnum.success_appconsistent, APP_OK_MSG, True, [("blob", "https://logs")], "upload"),
        ]
        for name, options, result, code, message, status_file, commits, error_log in cases:
            r = self.run_daemon(**options)
            self.assertEqual(result, r.run_result, name)
            self.assertEqual(code, r.hutil.ExtErrorCode, name)
            self.assertEqual(ExtensionErrorCodeHelper.ExtensionErrorCodeHelper.ExtensionErrorCodeNameDict[code],
                             r.telemetry.get("extErrorCode"), name)
            if message:
                self.assertIn(message, r.error_msg, name)
            else:
                self.assertEqual("", r.error_msg, name)
            self.assertEqual("error" if result in (CV.error, CV.error_12, CV.error_parameter) else "success",
                             r.run_status, name)
            self.assertEqual(["file:" + r.error_msg] if status_file else [],
                             [f for f in r.status_files if f != "file:Transitioning state in extension"], name)
            self.assertEqual(commits, r.logger.commits, name)
            self.assertEqual(["dispose"], r.events, name)
            if error_log:
                self.assertIn(error_log, r.logger.text("Error"), name)
            else:
                self.assertEqual("", r.logger.text("Error"), name)
            if not options.get("report_error"):
                self.assertEqual(("blob",), tuple(r.status_blobs[-1:]), name)
                self.assertEqual(
                    (r.run_status, r.run_result, r.error_msg, None), r.reports[-1], name)

        r = self.run_daemon(eventlogger=False, parser_error=ValueError("bad json"))
        self.assertEqual([], r.events)


if __name__ == "__main__":
    unittest.main()
