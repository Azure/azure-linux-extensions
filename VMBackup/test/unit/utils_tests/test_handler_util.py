"""Tests for main/Utils/HandlerUtil.py."""

import importlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import types
import unittest

try:
    import builtins
except ImportError:
    import __builtin__ as builtins


_HERE = os.path.dirname(os.path.abspath(__file__))
_VMBACKUP_DIR = os.path.abspath(
    os.path.join(_HERE, os.pardir, os.pardir, os.pardir))
_MAIN_DIR = os.path.join(_VMBACKUP_DIR, "main")
if _VMBACKUP_DIR not in sys.path:
    sys.path.insert(0, _VMBACKUP_DIR)

from test.helpers.tools import linux_only_module_stubs, patch_attr

PY3 = sys.version_info[0] >= 3
_ROOTED_PREFIXES = ("/etc/", "/proc", "/var/log/")


class _HandlerUtilTestCase(unittest.TestCase):

    def setUp(self):
        self._saved_modules = {}
        for name in list(sys.modules):
            if self._is_extension_module(name):
                self._saved_modules[name] = sys.modules.pop(name)
        sys.path.insert(0, _MAIN_DIR)
        self.addCleanup(self._restore_imports)

        with linux_only_module_stubs():
            self.module = importlib.import_module("Utils.HandlerUtil")
            self.status = importlib.import_module("Utils.Status")
            self.codes = importlib.import_module("ExtensionErrorCodeHelper")
            self.common = importlib.import_module("common").CommonVariables

    @staticmethod
    def _is_extension_module(name):
        return (name == "Utils" or name.startswith("Utils.") or
                name in ("ExtensionErrorCodeHelper", "common",
                         "MachineIdentity"))

    def _restore_imports(self):
        sys.path.remove(_MAIN_DIR)
        for name in list(sys.modules):
            if self._is_extension_module(name):
                del sys.modules[name]
        sys.modules.update(self._saved_modules)


class HandlerUtilityStatusTests(_HandlerUtilTestCase):
    # Code 556 and one unknown code cover the incident and shared fallback in
    # status writing and exit reporting; enumerating every error code adds no
    # coverage of those paths.

    def setUp(self):
        super(HandlerUtilityStatusTests, self).setUp()
        self._status_dir = tempfile.mkdtemp(prefix="vmbackup-status-test-")
        self.addCleanup(shutil.rmtree, self._status_dir)
        self.logs = []
        class TestHandlerUtility(self.module.HandlerUtility):
            def __init__(self):
                pass

        self.handler = TestHandlerUtility()
        self.handler._context = self.module.HandlerContext("VMSnapshotLinux")
        self.handler._context._status_dir = self._status_dir
        self.handler._context._status_file = os.path.join(
            self._status_dir, "1.status")
        self.handler.log = self.logs.append
        self.handler.eventlogger = None
        self.handler.add_telemetry_data = lambda: None
        self.handler.get_storage_details = lambda *args: None
        self.handler.get_machine_id = lambda: "test-machine"
        self.handler.get_public_settings = lambda: {
            self.common.vmType: self.common.VmTypeV2}
        self.module.HandlerUtility.telemetry_data = {}
        self.module.HandlerUtility.serializable_telemetry_data = []

    def _report_status(self, error_code):
        self.handler.ExtErrorCode = error_code
        return self.handler.do_status_report(
            "Enable", self.common.status_error, error_code, "Snapshot failed")

    def _assert_terminal_status_written(self, error_code, health):
        report, status_file = self._report_status(error_code)
        self.handler.write_to_status_file(status_file)
        with open(self.handler._context._status_file) as status_stream:
            written = json.load(status_stream)[0]["status"]
        # V2 reports terminal success to WALA; the embedded status retains error.
        self.assertEqual(self.common.status_success, written["status"])
        self.assertEqual(error_code, written["code"])
        embedded = json.loads(written["substatus"][0]["name"])[0]["status"]
        self.assertEqual(json.loads(report)[0]["status"], embedded)
        self.assertEqual(self.common.status_error, embedded["status"])
        self.assertEqual(error_code, embedded["code"])
        self.assertEqual(
            {"vmHealthState": health, "vmHealthStatusCode": error_code},
            embedded["vmHealthInfo"])
        return dict((item["Key"], item["Value"])
                    for item in embedded["telemetryData"])

    def test_code_556_writes_terminal_status_with_green_health(self):
        telemetry = self._assert_terminal_status_written(
            self.codes.ExtensionErrorCodeEnum.FailedHostSnapshotRemoteServerError,
            self.status.ExtVmHealthStateEnum.green)
        self.assertNotIn("unmappedExtensionErrorCode", telemetry)

    def test_unknown_code_writes_terminal_status_with_red_health(self):
        telemetry = self._assert_terminal_status_written(
            987654, self.status.ExtVmHealthStateEnum.red)
        self.assertEqual("987654", telemetry["unmappedExtensionErrorCode"])
        self.assertTrue(any("987654" in message and "red" in message
                            for message in self.logs))

    def _assert_exit_reports_status(self, error_code, health):
        self.handler.ExtErrorCode = error_code
        reports = []
        original_report = self.handler.do_status_report

        def capture_report(*args, **kwargs):
            reports.append(original_report(*args, **kwargs))

        self.handler.do_status_report = capture_report
        with self.assertRaises(SystemExit) as raised:
            self.handler.do_exit(
                7, "Enable", self.common.status_error,
                error_code, "Snapshot failed")
        self.assertEqual(7, raised.exception.code)
        self.assertEqual(1, len(reports))
        status = json.loads(reports[0][0])[0]["status"]
        self.assertEqual(error_code, status["vmHealthInfo"]["vmHealthStatusCode"])
        telemetry = dict((item["Key"], item["Value"])
                         for item in status["telemetryData"])
        self.assertEqual(str(health), telemetry["extErrorCode"])
        self.assertFalse(any("Can't update status" in message
                             for message in self.logs))
        return telemetry

    def test_exit_reports_code_556_without_lookup_failure(self):
        self._assert_exit_reports_status(
            self.codes.ExtensionErrorCodeEnum.FailedHostSnapshotRemoteServerError,
            self.status.ExtVmHealthStateEnum.green)

    def test_exit_reports_unknown_code_and_fallback_telemetry(self):
        telemetry = self._assert_exit_reports_status(
            987654, self.status.ExtVmHealthStateEnum.red)
        self.assertEqual("987654", telemetry["unmappedExtensionErrorCode"])


class _RootedPath(object):
    def __init__(self, rooted_os):
        self._rooted_os = rooted_os

    def exists(self, path):
        return os.path.exists(self._rooted_os.map(path))

    def isdir(self, path):
        return os.path.isdir(self._rooted_os.map(path))

    def isfile(self, path):
        return os.path.isfile(self._rooted_os.map(path))

    def __getattr__(self, name):
        return getattr(os.path, name)


class _RootedOs(object):
    """HandlerUtil's ``os`` with the Linux paths it hard-codes moved under
    ``root``, so tests never touch /etc/azure, /proc or /var/log."""

    def __init__(self, root):
        self.root = root
        self.path = _RootedPath(self)

    def map(self, path):
        if isinstance(path, str):
            posix = path.replace("\\", "/")
            if posix.startswith(_ROOTED_PREFIXES):
                return os.path.join(self.root, *posix.strip("/").split("/"))
        return path

    def makedirs(self, path, *args):
        return os.makedirs(self.map(path), *args)

    def listdir(self, path):
        return os.listdir(self.map(path))

    def __getattr__(self, name):
        return getattr(os, name)


def _rooted_config_parsers(real, rooted_os):
    class ConfigParser(real.ConfigParser):
        def read(self, filenames, *args, **kwargs):
            return real.ConfigParser.read(
                self, rooted_os.map(filenames), *args, **kwargs)

    class RawConfigParser(real.RawConfigParser):
        def read(self, filenames, *args, **kwargs):
            return real.RawConfigParser.read(
                self, rooted_os.map(filenames), *args, **kwargs)

    parsers = types.ModuleType("rooted_config_parsers")
    parsers.ConfigParser = ConfigParser
    parsers.RawConfigParser = RawConfigParser
    return parsers


class _EventLogger(object):
    def __init__(self, fail=None):
        self.events = []
        self.fail = fail
        self.disposed = False

    def trace_message(self, level, message):
        if self.fail is not None:
            error, self.fail = self.fail, None
            raise error
        self.events.append((level, message))

    def dispose(self):
        self.disposed = True


class _Platform(object):
    def __init__(self, system, release="5.4.0"):
        self._system = system
        self._release = release

    def system(self):
        return self._system

    def release(self):
        return self._release


class _LinuxDistributionPlatform(_Platform):
    """Python 2.7 platform module, which still has linux_distribution."""

    def __init__(self, dist, release="5.4.0"):
        _Platform.__init__(self, "Linux", release)
        self._dist = dist

    def linux_distribution(self, full_distribution_name=1):
        return self._dist


class _Patching(object):
    base64_path = "/usr/bin/base64"
    openssl_path = "/usr/bin/openssl"


class _Logger(object):
    def __init__(self):
        self.messages = []

    def log(self, message, *args):
        self.messages.append(message)


class HandlerUtilityTests(_HandlerUtilTestCase):

    def setUp(self):
        super(HandlerUtilityTests, self).setUp()
        self.root = tempfile.mkdtemp(prefix="vmbackup-hutil-test-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.rooted_os = _RootedOs(os.path.join(self.root, "fs"))
        patch_attr(self, self.module, "os", self.rooted_os)
        patch_attr(self, self.module, "open", self._rooted_open)
        patch_attr(self, self.module, "ConfigParsers", _rooted_config_parsers(
            self.module.ConfigParsers, self.rooted_os))
        patch_attr(self, self.module, "platform", _Platform("Linux"))

        waagent = self.module.waagent
        self.waagent_logs = []
        for name in ("Log", "Error", "ErrorWithPrefix"):
            patch_attr(self, waagent, name, self._waagent_log)
        patch_attr(self, waagent, "LoggerInit", lambda *args, **kwargs: None)
        self.module.HandlerUtility.telemetry_data = {}
        self.module.HandlerUtility.serializable_telemetry_data = []

    def _waagent_log(self, *args):
        self.waagent_logs.append(args)

    def _rooted_open(self, path, *args, **kwargs):
        return builtins.open(self.rooted_os.map(path), *args, **kwargs)

    def _handler(self):
        self.errors = []
        handler = self.module.HandlerUtility(
            lambda message: None, self.errors.append, "VMSnapshotLinux")
        handler._context = self.module.HandlerContext("VMSnapshotLinux")
        return handler

    def _fs(self, linux_path):
        return self.rooted_os.map(linux_path)

    def _write(self, path, content, mode="w"):
        folder = os.path.dirname(path)
        if not os.path.isdir(folder):
            os.makedirs(folder)
        with open(path, mode) as stream:
            stream.write(content)
        return path

    def _read(self, path):
        with open(path) as stream:
            return stream.read()

    def _remove(self, path):
        if os.path.isdir(path):
            shutil.rmtree(path)
        elif os.path.exists(path):
            os.remove(path)

    def _cd(self, path):
        if not os.path.isdir(path):
            os.makedirs(path)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(path)

    def _set_vmbackup_conf(self, content):
        conf = self._fs("/etc/azure/vmbackup.conf")
        self._remove(os.path.dirname(conf))
        if content is not None:
            self._write(conf, content)
        return conf

    def test_parse_context(self):
        settings = json.dumps({"runtimeSettings": [{"handlerSettings": {
            "publicSettings": {"vmType": "microsoft.compute/virtualmachines"}}}]})
        cases = [
            # name, HandlerEnvironment.json, {seq: age in seconds}, status
            # files, seqNo, operation, vmbackup.conf, expected
            ("missing HandlerEnvironment.json",
             None, {}, (), -1, "Enable", None, None),
            ("HandlerEnvironment.json is not JSON",
             "{", {}, (), -1, "Enable", None, None),
            ("HandlerEnvironment.json without a name raises",
             '{"version": 1}', {}, (), -1, "Enable", None, KeyError),
            ("no .settings file",
             "list", {}, (), -1, "Enable", None, None),
            ("settings file for the seqNo is missing",
             "list", {"1": 0}, (), 3, "Enable", None, None),
            ("newest .settings wins and enable archives the others",
             "list", {"1": 100, "2": 0, "notanumber": 50}, ("1", "2"), -1,
             "Enable", None,
             {"seq": "2", "events": True,
              "config": ["1_settings", "2.settings", "notanumber_settings"],
              "status": ["1_status", "2.status"]}),
            ("explicit seqNo, no eventsFolder, nothing archived",
             "dict-without-events", {"1": 0, "2": 0}, ("2",), 1, "Disable",
             None,
             {"seq": "1", "events": False,
              "config": ["1.settings", "2.settings"], "status": ["2.status"]}),
            ("disable_logging skips the events folder",
             "list", {"1": 0}, (), 1, "Install",
             "[SnapshotThread]\ndisable_logging = 1\n",
             {"seq": "1", "events": False,
              "config": ["1.settings"], "status": []}),
        ]
        for (name, env, ages, statuses, seq_no, operation, conf,
             expected) in cases:
            self._set_vmbackup_conf(conf)
            ext = tempfile.mkdtemp(dir=self.root)
            folders = dict((key, os.path.join(ext, key))
                           for key in ("config", "status", "log", "events"))
            for folder in folders.values():
                os.makedirs(folder)
            handler_env = {
                "name": "Microsoft.Azure.RecoveryServices.VMSnapshotLinux",
                "version": 1.0,
                "handlerEnvironment": {
                    "logFolder": folders["log"],
                    "configFolder": folders["config"],
                    "statusFolder": folders["status"],
                    "heartbeatFile": os.path.join(ext, "heartbeat.log"),
                    "eventsFolder": folders["events"]}}
            if env == "dict-without-events":
                del handler_env["handlerEnvironment"]["eventsFolder"]
                self._write(os.path.join(ext, "HandlerEnvironment.json"),
                            json.dumps(handler_env))
            elif env == "list":
                self._write(os.path.join(ext, "HandlerEnvironment.json"),
                            json.dumps([handler_env]))
            elif env is not None:
                self._write(os.path.join(ext, "HandlerEnvironment.json"), env)
            now = time.time()
            for seq, age in ages.items():
                path = self._write(os.path.join(
                    folders["config"], seq + ".settings"), settings)
                os.utime(path, (now - age, now - age))
            for seq in statuses:
                self._write(os.path.join(
                    folders["status"], seq + ".status"), "[]")
            self._cd(ext)
            handler = self._handler()
            handler.eventlogger = _EventLogger()

            if expected is KeyError:
                self.assertRaises(KeyError, handler.do_parse_context,
                                  operation, seq_no)
                self.assertIn("Unable to parse context", handler.log_message,
                              name)
                continue
            if expected is None:
                with self.assertRaises(SystemExit) as raised:
                    handler.do_parse_context(operation, seq_no)
                self.assertEqual(0, raised.exception.code, name)
                self.assertTrue(handler.eventlogger.disposed, name)
                continue

            context = handler.do_parse_context(operation, seq_no)
            self.assertEqual(expected["seq"], context._seq_no, name)
            self.assertEqual(
                os.path.join(folders["status"], expected["seq"] + ".status"),
                context._status_file, name)
            self.assertEqual(
                {"vmType": "microsoft.compute/virtualmachines"},
                handler.get_public_settings(), name)
            self.assertEqual(
                os.path.join(folders["log"], "extension.log"),
                handler.logging_file, name)
            self.assertEqual(
                folders["events"] if expected["events"] else None,
                handler.event_dir, name)
            self.assertEqual(expected["config"],
                             sorted(os.listdir(folders["config"])), name)
            self.assertEqual(expected["status"],
                             sorted(os.listdir(folders["status"])), name)
            self.assertFalse(handler.eventlogger.disposed, name)

    def test_protected_settings_decryption(self):
        cases = [
            # name, platform.system(), RunGetOutput results, expected
            # protected settings, expected commands
            ("cms works", "Linux", [(0, '{"a": 1}')], {"a": 1}, ["cms"]),
            ("cms fails, smime works", "Linux",
             [(1, ""), (0, '{"b": 2}')], {"b": 2}, ["cms", "smime"]),
            ("cms raises, smime works on NS-BSD", "NS-BSD",
             [OSError("cms"), (0, '{"c": 3}')], {"c": 3}, ["cms", "smime"]),
            ("both fail", "Linux", [(1, ""), (0, "")], {}, ["cms", "smime"]),
            ("smime raises", "Linux",
             [(1, ""), OSError("smime")], {}, ["cms", "smime"]),
            ("no protected settings", "Linux", [], None, []),
        ]
        waagent = self.module.waagent
        patch_attr(self, waagent, "LibDir", "/var/lib/waagent")
        for name, system, results, expected, expected_commands in cases:
            handler = self._handler()
            handler.patching = _Patching()
            patch_attr(self, self.module, "platform", _Platform(system))
            commands, encrypted = [], []

            def run(cmd, chk_err=True, log_cmd=True):
                commands.append(cmd)
                tokens = cmd.split()
                encrypted_file = tokens[tokens.index("|") - 1]
                with open(encrypted_file) as stream:
                    encrypted.append((encrypted_file, stream.read()))
                result = results[len(commands) - 1]
                if isinstance(result, Exception):
                    raise result
                return result

            patch_attr(self, waagent, "RunGetOutput", run)
            handler_settings = {
                "protectedSettingsCertThumbprint": "THUMB",
                "protectedSettings": None if expected is None else "ENCRYPTED",
                "publicSettings": {}}
            config = handler._parse_config(json.dumps(
                {"runtimeSettings": [{"handlerSettings": handler_settings}]}))

            protected = config["runtimeSettings"][0]["handlerSettings"][
                "protectedSettings"]
            self.assertEqual(expected, protected, name)
            self.assertEqual(
                expected_commands,
                [" cms " in cmd and "cms" or "smime" for cmd in commands],
                name)
            base64 = ("/usr/bin/openssl base64 -d -A -in " if system == "NS-BSD"
                      else "/usr/bin/base64 -d ")
            for cmd in commands:
                self.assertTrue(cmd.startswith(base64), name)
                self.assertIn("-recip /var/lib/waagent/THUMB.crt "
                              "-inkey /var/lib/waagent/THUMB.prv", cmd)
            for encrypted_file, content in encrypted:
                self.assertEqual("ENCRYPTED", content, name)
                self.assertFalse(os.path.exists(encrypted_file), name)
            self.assertEqual(
                expected == {},
                any("Failed to decrypt protected settings" in error
                    for error in self.errors), name)

        handler = self._handler()
        self.assertIsNone(handler._parse_config("{"))
        self.assertTrue(any("JSON error processing settings file" in error
                            for error in self.errors))

    def test_config_file_values(self):
        cases = [
            # name, vmbackup.conf, getter, key, default, expected
            ("no config file", None, "str", "WriteLog", "True", "True"),
            ("key missing", "[SnapshotThread]\nother = 1\n",
             "str", "WriteLog", "True", "True"),
            ("string value", "[SnapshotThread]\nWriteLog = False\n",
             "str", "WriteLog", "True", "False"),
            ("int value", "[SnapshotThread]\nseqsnapshot = 2\n",
             "int", "seqsnapshot", 0, 2),
            ("empty int value", "[SnapshotThread]\nseqsnapshot =\n",
             "int", "seqsnapshot", 1, 1),
            ("int value that is not a number",
             "[SnapshotThread]\nseqsnapshot = two\n",
             "int", "seqsnapshot", 1, 1),
            ("file without a section header", "seqsnapshot = 2\n",
             "int", "seqsnapshot", 0, 0),
        ]
        for name, conf, getter, key, default, expected in cases:
            self._set_vmbackup_conf(conf)
            handler = self._handler()
            get = (handler.get_strvalue_from_configfile if getter == "str"
                   else handler.get_intvalue_from_configfile)
            self.assertEqual(expected, get(key, default), name)
            self.assertEqual(
                "two" in (conf or ""),
                "falling back to default value" in handler.log_message, name)

        set_cases = [
            # name, vmbackup.conf before (or "dir"), expected text kept
            ("creates the file and section", None, None),
            ("replaces an existing option",
             "[SnapshotThread]\nseqsnapshot = 0\nWriteLog = True\n",
             "writelog = True"),
            ("adds a missing section", "[Other]\nkey = v\n", "[Other]"),
            ("write failure is logged", "dir", None),
        ]
        for name, before, kept in set_cases:
            conf = self._set_vmbackup_conf(None if before == "dir" else before)
            if before == "dir":
                os.makedirs(conf)
            handler = self._handler()
            self.assertEqual("1", handler.set_value_to_configfile(
                "seqsnapshot", "1"), name)
            if before == "dir":
                self.assertIn("Unable to set config file", handler.log_message,
                              name)
                continue
            text = self._read(conf)
            self.assertEqual(1, text.count("seqsnapshot"), name)
            self.assertIn("seqsnapshot = 1", text, name)
            if kept:
                self.assertIn(kept, text, name)

    def test_log_routing(self):
        log_file = os.path.join(self.root, "extension.log")
        missing_folder_file = os.path.join(self.root, "missing", "x.log")
        cases = [
            # name, WriteLog, logging_file, event logger error, message,
            # expected file text, events, log_message text
            ("WriteLog False skips file and events", "False", log_file, None,
             "hello", None, [], "hello"),
            ("file and event logger", None, log_file, None,
             "hello", "[VMSnapshotLinux-0.0]hello", [("Info", "hello")],
             "Info  hello"),
            ("no log file", None, None, None, "hello", None,
             [] if PY3 else [("Info", "hello")], "Info  hello"),
            ("log folder missing", None, missing_folder_file, None,
             "hello", None, [("Info", "hello")], "Info  hello"),
            ("IOError from the event logger is dropped", None, log_file,
             IOError("disk"), "hello", "hello", [], ""),
            ("other errors are logged again as a warning", None, log_file,
             ValueError("boom"), "hello", "boomException in hutil.log",
             [("Warning", "boomException in hutil.log")],
             "Warning  boomException in hutil.log"),
        ]
        if PY3:
            cases.append(("bytes message is decoded", None, log_file, None,
                          b"bytes \xff", "bytes \\xff",
                          [("Info", b"bytes \xff")], "bytes"))
        for (name, write_log, logging_file, failure, message, file_text,
             events, log_message) in cases:
            self._set_vmbackup_conf(
                None if write_log is None
                else "[SnapshotThread]\nWriteLog = %s\n" % write_log)
            self._remove(log_file)
            handler = self._handler()
            handler.log_message = ""
            py2_log = []
            handler._log = py2_log.append
            handler.logging_file = logging_file
            handler.set_event_logger(_EventLogger(failure))
            handler.log(message)

            if PY3:
                written = (self._read(log_file) if os.path.exists(log_file)
                           else None)
                if file_text is None:
                    self.assertIsNone(written, name)
                else:
                    self.assertIn(file_text, written, name)
            else:
                self.assertEqual(
                    write_log is None,
                    "[VMSnapshotLinux-0.0]hello" in py2_log, name)
            self.assertEqual(events, handler.eventlogger.events, name)
            if log_message:
                self.assertIn(log_message, handler.fetch_log_message(), name)
            else:
                self.assertEqual("", handler.fetch_log_message(), name)

        handler = self._handler()
        handler.error("failed")
        self.assertEqual(["[VMSnapshotLinux-0.0]failed"], self.errors)

    def test_status_report_contents(self):
        common = self.common
        consistency = self.status.SnapshotConsistencyType
        snapshot_info = [self.status.SnapshotInfoObj(
            True, None, None, "https://blob", self.status.DirectDriveSnapshotIdentifier(
                self.status.CreationTime("\\/Date(1700000000000)\\/", 0),
                "id", "token"))]
        cases = [
            # name, vmType, status, status code, preset consistency,
            # telemetry, snapshot info, expected status in the status file,
            # consistencyType, message fragments
            ("app consistent", common.VmTypeV2, common.status_success,
             common.success_appconsistent, None, {}, None,
             common.status_success, common.consistency_applicationConsistent,
             []),
            ("file-system consistent with snapshot telemetry",
             common.VmTypeV2, common.status_success, common.success, None,
             {common.snapshotCreator: "backupHostService",
              common.hostStatusCodePreSnapshot: 200,
              common.hostStatusCodeDoSnapshot: 201,
              common.statusBlobUploadError: "403"}, None,
             common.status_success, common.consistency_fileSystemConsistent,
             ["statusBlobUploadError=403", "snapshotCreator=backupHostService",
              "hostStatusCodePreSnapshot=200", "hostStatusCodeDoSnapshot=201"]),
            ("classic VM keeps the error status", common.VmTypeV1,
             common.status_error, common.error, None, {}, None,
             common.status_error, common.consistency_none, []),
            ("crash consistent stays crash consistent", common.VmTypeV2,
             common.status_success, common.success, consistency.crashConsistent,
             {}, snapshot_info, common.status_success,
             common.consistency_crashConsistent, []),
        ]
        for (name, vm_type, status, code, preset, telemetry, snapshots,
             file_status, consistency_type, fragments) in cases:
            handler = self._handler()
            handler._context._config = {"runtimeSettings": [{"handlerSettings": {
                "publicSettings": {common.vmType: vm_type}}}]}
            handler.add_telemetry_data = lambda: None
            handler.get_machine_id = lambda: "test-machine"
            if preset is not None:
                handler.SetSnapshotConsistencyType(preset)
            self.module.HandlerUtility.telemetry_data = dict(telemetry)

            report, status_file = handler.do_status_report(
                "Enable", status, code, "done", snapshot_info=snapshots)

            # The extension reports .NET JSON dates; PR 2124 broke this format.
            self.assertTrue(re.search(
                r'"timestampUTC": "\\/Date\(\d+\)\\/"', report), name)
            reported = json.loads(report)[0]["status"]
            self.assertEqual(status, reported["status"], name)
            self.assertEqual(
                file_status, json.loads(status_file)[0]["status"]["status"],
                name)
            self.assertEqual(
                consistency_type,
                self.module.HandlerUtility.telemetry_data["consistencyType"],
                name)
            for fragment in fragments:
                self.assertIn(fragment,
                              reported["formattedMessage"]["message"], name)
            if snapshots:
                self.assertIn('"DateTime": "\\/Date(1700000000000)\\/"',
                              report, name)

    def test_sequence_files(self):
        cases = [
            # name, mrseq, current seq, protected settings, exits
            ("same seq removes protected settings", "4", "4", {"secret": 1},
             True),
            ("same seq without protected settings", "4", "4", None, True),
            ("different seq continues", "3", "4", {"secret": 1}, False),
            ("empty mrseq continues", "", "0", None, False),
            ("no mrseq continues", None, "0", None, False),
        ]
        for name, mrseq, seq_no, protected, exits in cases:
            folder = tempfile.mkdtemp(dir=self.root)
            self._cd(folder)
            if mrseq is not None:
                self._write(os.path.join(folder, "mrseq"), mrseq)
            handler = self._handler()
            handler.set_event_logger(_EventLogger())
            handler._context._seq_no = seq_no
            handler._context._settings_file = os.path.join(
                folder, seq_no + ".settings")
            handler_settings = {"publicSettings": {}}
            if protected is not None:
                handler_settings["protectedSettings"] = protected
            handler._context._config = {
                "runtimeSettings": [{"handlerSettings": handler_settings}]}

            if exits:
                with self.assertRaises(SystemExit) as raised:
                    handler.exit_if_same_seq()
                self.assertEqual(0, raised.exception.code, name)
            else:
                handler.exit_if_same_seq()
            self.assertEqual(exits, handler.eventlogger.disposed, name)
            rewritten = exits and protected is not None
            self.assertEqual(rewritten,
                             os.path.exists(handler._context._settings_file),
                             name)
            if rewritten:
                saved = json.loads(self._read(handler._context._settings_file))
                self.assertEqual({"publicSettings": {}},
                                 saved["runtimeSettings"][0]["handlerSettings"],
                                 name)

        handler._context._seq_no = "5"
        handler.save_seq()
        self.assertEqual(5, handler.get_last_seq())

    def test_get_dist_info(self):
        cases = [
            # name, platform, os-release file or read_os_release result,
            # expected
            ("FreeBSD", _Platform("FreeBSD", "13.2-RELEASE"), None,
             ("FreeBSD", "13.2")),
            ("NS-BSD", _Platform("NS-BSD", "4.3.1-rc"), None,
             ("NS-BSD", "4.3.1")),
            ("linux_distribution", _LinuxDistributionPlatform(
                ("Ubuntu ", "18.04", "bionic")), None,
             ("Ubuntu-18.04", "5.4.0")),
            ("linux_distribution without a name reads os-release",
             _LinuxDistributionPlatform(("", "", "")),
             'NAME="CentOS Linux"\nVERSION="7 (Core)"\n',
             ("CentOS Linux-7 (Core)", "5.4.0")),
            ("os-release", _Platform("Linux", "6.8.0"),
             {"NAME": "Ubuntu", "VERSION": "24.04 LTS"},
             ("Ubuntu-24.04 LTS", "6.8.0")),
            ("no os-release", _Platform("Linux", "6.8.0"), {},
             ("Unknown", "Unknown")),
        ]
        for name, platform, os_release, expected in cases:
            patch_attr(self, self.module, "platform", platform)
            if isinstance(os_release, dict):
                patch_attr(self, self.module, "read_os_release",
                           lambda os_release=os_release: os_release)
            elif os_release is not None:
                self._write(self._fs("/etc/os-release"), os_release)
            self.assertEqual(expected, tuple(self._handler().get_dist_info()),
                             name)

    def test_telemetry_probes(self):
        handler = self._handler()
        start = os.getcwd()
        version_cases = [
            # name, `waagent -version` output, expected
            ("goal state agent line",
             "WALinuxAgent-2.2.53 running on ubuntu 18.04\n"
             "Goal state agent: 2.9.1.1\n", "2.9.1.1"),
            ("legacy version line",
             "WALinuxAgent-2.2.45 running on ubuntu 18.04\n", "2.2.45"),
            ("command fails", OSError("no waagent"), "Unknown"),
        ]
        for name, output, expected in version_cases:
            calls = []

            def command(args, wait, output=output):
                calls.append(args)
                if isinstance(output, Exception):
                    raise output
                return output

            handler.command_output_from_subprocess = command
            self.assertEqual(expected, handler.get_wala_version_from_command(),
                             name)
            self.assertEqual([["/usr/sbin/waagent", "-version"]], calls, name)
            self.assertEqual(start, os.getcwd(), name)

        del handler.command_output_from_subprocess
        self.assertEqual("hello", handler.command_output_from_subprocess(
            [sys.executable, "-c", "print('hello')"], 30).strip())

        self._cd(os.path.join(
            self.root, "Microsoft.Azure.RecoveryServices.VMSnapshotLinux-1.0.9225.0"))
        self.assertEqual("1.0.9225.0", handler.get_extension_version())

        workload_cases = [
            # name, /proc/<pid>/cmdline (None: no cmdline), expected
            ("no /proc", None, []),
            ("each database once", {
                "1": b"/usr/sbin/mysqld\x00--daemonize",
                "22": b"postgres: postgresql main",
                "300": b"mysqld",
                "self": b"ignored"}, ["mysqld", "postgresql"]),
            ("unreadable process", {"2": None}, []),
        ]
        for name, processes, expected in workload_cases:
            proc = self._fs("/proc")
            self._remove(proc)
            for pid, cmdline in (processes or {}).items():
                os.makedirs(os.path.join(proc, pid))
                if cmdline is not None:
                    self._write(os.path.join(proc, pid, "cmdline"), cmdline,
                                "wb")
            handler = self._handler()
            self.assertEqual(expected, sorted(handler.get_workload_running()),
                             name)
            self.assertEqual(
                name == "unreadable process",
                "Unable to fetch running workloads" in handler.log_message,
                name)

        handler.get_dist_info = lambda: ("Ubuntu-22.04", "6.8.0")
        handler.get_workload_running = lambda: ["mysqld"]
        handler.get_wala_version_from_command = lambda: "2.9.1.1"
        handler.get_extension_version = lambda: "1.0.9225.0"
        handler.set_pre_post_enabled()
        handler.add_telemetry_data()
        self.assertEqual({
            "guestAgentVersion": "2.9.1.1",
            "extensionVersion": "1.0.9225.0",
            "osVersion": "Ubuntu-22.04",
            "kernelVersion": "6.8.0",
            "workloads": "['mysqld']",
            "prePostEnabled": "True"}, self.module.HandlerUtility.telemetry_data)

    def test_get_machine_id(self):
        id_file = self._fs(
            "/etc/azure/machine_identity_FD76C85E-406F-4CFA-8EB0-CF18B123358B")
        cases = [
            # name, stored machine id file, VM identity, expected id
            ("stored file wins", "abc-123", "{unused}", "abc-123"),
            ("first run copies the VM identity", None,
             "{5d1c4e2f-0000-4000-8000-000000000001}",
             "5d1c4e2f-0000-4000-8000-000000000001"),
            ("no VM identity", None, None, ""),
            ("identity read fails", None, IOError("denied"), ""),
        ]
        for name, stored, identity, expected in cases:
            self._remove(os.path.dirname(id_file))
            if stored is not None:
                self._write(id_file, stored)

            class MachineIdentity(object):
                def stored_identity(self, identity=identity):
                    if isinstance(identity, Exception):
                        raise identity
                    return identity

            patch_attr(self, self.module, "MachineIdentity", MachineIdentity)
            handler = self._handler()
            self.assertEqual(expected, handler.get_machine_id(), name)
            self.assertEqual(
                expected or None,
                self._read(id_file) if os.path.exists(id_file) else None, name)
            self.assertEqual(
                isinstance(identity, Exception),
                "Failed to retrieve the unique machine id" in handler.log_message,
                name)

    def test_get_severity_level(self):
        cases = [
            # name, main/LogSeverity.json, expected level, log text
            ("setting file", '{"EventLogLevel": 4}', 4, None),
            ("no setting file", None, 2, "Logging level setting file is not present"),
            ("setting file is not JSON", "{", 2, "error in fetching the severity"),
        ]
        for name, content, expected, log_text in cases:
            folder = tempfile.mkdtemp(dir=self.root)
            self._cd(folder)
            if content is not None:
                self._write(os.path.join(folder, "main", "LogSeverity.json"),
                            content)
            handler = self._handler()
            self.assertEqual(expected, handler.severity_level, name)
            # On Python 2, __init__ logs before _context exists, so the
            # message is dropped (backlog 34).
            if log_text and PY3:
                self.assertIn(log_text, handler.log_message, name)

    def test_log_and_status_file_helpers(self):
        folder = tempfile.mkdtemp(dir=self.root)
        long_log = self._write(os.path.join(folder, "long.log"), "".join(
            "line %d\n" % index for index in range(305)))
        short_log = self._write(os.path.join(folder, "short.log"), "a\nb\n")
        shell_log = self._write(os.path.join(folder, "shell.log"), "".join(
            "shell %d\n" % index for index in range(12)))
        status_file = self._write(os.path.join(folder, "1.status"), "[]")
        handler = self._handler()
        context = handler._context

        def with_context(**values):
            def run(method):
                for key, value in values.items():
                    setattr(context, key, value)
                return method()
            return run

        cases = [
            # name, context values, method, expected, log text
            ("status file exists", {"_status_file": status_file},
             handler.is_status_file_exists, True, None),
            ("status file missing",
             {"_status_file": os.path.join(folder, "2.status")},
             handler.is_status_file_exists, False, None),
            ("status file unset", {"_status_file": None},
             handler.is_status_file_exists, False,
             "exception is getting status file"),
            ("long extension log keeps the last 300 lines",
             {"_log_file": long_log}, lambda: handler.get_prev_log().split("\n")[0],
             "line 5", None),
            ("short extension log", {"_log_file": short_log},
             handler.get_prev_log, "a\nb\n", None),
            ("shell log keeps the last 10 lines", {"_shell_log_file": shell_log},
             lambda: handler.get_shell_script_log().split("\n")[0], "shell 2",
             None),
            ("shell log missing",
             {"_shell_log_file": os.path.join(folder, "missing.log")},
             handler.get_shell_script_log, "", "Can't receive shell log file"),
            ("status write fails",
             {"_status_dir": os.path.join(folder, "missing"),
              "_status_file": status_file},
             lambda: handler.write_to_status_file("[]"), None,
             "Status file creation failed"),
        ]
        for name, values, method, expected, log_text in cases:
            handler.log_message = ""
            self.assertEqual(expected, with_context(**values)(method), name)
            if log_text:
                self.assertIn(log_text, handler.log_message, name)

    def test_string_helpers(self):
        handler = self._handler()
        logger = _Logger()
        hutil = self.module.HandlerUtility

        class Request(object):
            snapshotMetadata = [
                {"Key": "DiskEncryptionSettings", "Value": "secret"},
                {"Key": "Other", "Value": "kept"}]

        cases = [
            # name, call, expected, log text
            ("no blobs", lambda: handler.UriHasSpecialCharacters(None), False,
             None),
            ("percent only in the SAS query",
             lambda: handler.UriHasSpecialCharacters(
                 ["https://a.blob/c/disk.vhd?sig=a%2Fb"]), False, None),
            ("percent in the blob path",
             lambda: handler.UriHasSpecialCharacters(
                 ["https://a.blob/c/my%20disk.vhd?sig=x"]), True,
             "URI has special characters"),
            ("quoted words", lambda: hutil.split(logger, 'a "b c"'),
             ["a", "b c"], None),
            ("unbalanced quote falls back to whitespace split",
             lambda: hutil.split(logger, 'a "b'), ["a", '"b'], None),
            ("bytes to text", lambda: hutil.convert_to_string(b"caf\xc3\xa9"),
             u"caf\xe9" if PY3 else "caf\xc3\xa9", None),
            ("encryption settings are redacted",
             lambda: [item["Value"] for item in
                      handler.redact_sensitive_encryption_details(
                          Request()).snapshotMetadata],
             ["REDACTED", "kept"], None),
            ("request without metadata is returned as is",
             lambda: handler.redact_sensitive_encryption_details("request"),
             "request", "Error while redacting"),
        ]
        for name, call, expected, log_text in cases:
            handler.log_message = ""
            self.assertEqual(expected, call(), name)
            if log_text:
                self.assertIn(log_text, handler.log_message, name)
        self.assertTrue(any("Shlex.Split threw" in message
                            for message in logger.messages))

        codes = self.codes.ExtensionErrorCodeEnum
        handler.SetExtErrorCode(codes.FailedRetryableSnapshotFailedNoNetwork)
        handler.SetExtErrorCode(codes.error)
        self.assertEqual(codes.FailedRetryableSnapshotFailedNoNetwork,
                         handler.ExtErrorCode)


if __name__ == "__main__":
    unittest.main()
