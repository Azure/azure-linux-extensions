"""Tests for main/ScriptRunner.py."""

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
    import ScriptRunner as sr_module
    from common import CommonVariables
    from Utils import HandlerUtil

PRE = "/scripts/pre.sh"
POST = "/scripts/post.sh"
OWNERS = {0: "root", 1000: "azureuser"}


class _Logger(object):
    def log(self, *args, **kwargs):
        pass


class _Stat(tuple):
    def __new__(cls, mode, uid):
        stat = tuple.__new__(cls, (mode,))
        stat.st_uid = uid
        return stat


class _FakeOs(object):
    """Files map a path to (mode, uid), or to None when stat fails."""

    def __init__(self, files):
        self.files = files
        self.path = self

    def isfile(self, path):
        return path in self.files

    def stat(self, path):
        if self.files.get(path) is None:
            raise OSError("stat failed")
        return _Stat(*self.files[path])


class _PwEntry(object):
    def __init__(self, name):
        self.pw_name = name


def _getpwuid(uid):
    return _PwEntry(OWNERS[uid])


class _File(object):
    def __init__(self, text):
        self.text = text

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, *args):
        return self.text


class _Child(object):
    def __init__(self, polls, returncode):
        self.polls = list(polls)
        self.returncode = returncode

    def poll(self):
        if len(self.polls) > 1:
            return self.polls.pop(0)
        return self.polls[0]


class _FakeSubprocess(object):
    PIPE = -1

    def __init__(self, child):
        self.child = child
        self.args = []

    def Popen(self, args, **kwargs):
        self.args.append(args)
        return self.child


class _FakeTime(object):
    def __init__(self):
        self.sleeps = []

    def sleep(self, seconds):
        self.sleeps.append(seconds)


class ScriptRunnerTests(unittest.TestCase):
    def setUp(self):
        patch_attr(self, HandlerUtil.HandlerUtility, "telemetry_data", {})
        patch_attr(self, sr_module, "getpwuid", _getpwuid)

    def _runner(self, max_timeout=1800):
        return sr_module.ScriptRunner(logger=_Logger(), name="plugin",
                                      configPath="/conf/plugin.json",
                                      maxTimeOut=max_timeout)

    def test_get_config(self):
        required = {"preScriptLocation": PRE, "postScriptLocation": POST}
        full = dict(required, timeoutInSeconds=100, pluginName="oracle",
                    appName="oracleApp", preScriptParams=["a", 1],
                    postScriptParams=["b"], continueBackupOnFailure=False,
                    preScriptNoOfRetries=1, postScriptNoOfRetries=2,
                    fsFreezeEnabled=False, ScriptsExecutionPollTimeSeconds=5)
        cases = [
            # case, config text, loaded, (timeout, poll, count, name, params,
            #   continue, retries, fsfreeze), telemetry
            ("full config, timeout capped", json.dumps(full), True,
             (60, 5, 12, "oracle", (["a", 1], ["b"]), False, (1, 2), False),
             {"appName": "oracleApp"}),
            ("poll time out of range is ignored",
             json.dumps(dict(required, timeoutInSeconds=30,
                             ScriptsExecutionPollTimeSeconds=9)), True,
             (30, 3, 10, "plugin", ([], []), True, (0, 0), True), {}),
            ("missing script location", json.dumps({"preScriptLocation": PRE}),
             False, None, {}),
            ("invalid json", "{not json", False, None, {}),
        ]
        for case, text, loaded, expected, telemetry in cases:
            HandlerUtil.HandlerUtility.telemetry_data.clear()
            patch_attr(self, sr_module, "open",
                       lambda path, mode, text=text: _File(text))
            runner = self._runner(max_timeout=60)
            runner.get_config()
            self.assertEqual(loaded, runner.configLoaded, case)
            self.assertEqual(telemetry, HandlerUtil.HandlerUtility.telemetry_data, case)
            if expected:
                self.assertEqual(expected, (
                    runner.timeoutInSeconds, runner.pollSleepTime,
                    runner.pollTotalCount, runner.pluginName,
                    (runner.preScriptParams, runner.postScriptParams),
                    runner.continueBackupOnFailure,
                    (runner.preScriptNoOfRetries, runner.postScriptNoOfRetries),
                    runner.fsFreeze_on), case)

    def test_validate_scripts(self):
        good = (0o100700, 0)
        cases = [
            # case, config loaded, files, expected error code
            ("config not loaded", False, {}, CommonVariables.FailedPrepostPluginConfigParsing),
            ("prescript missing", True, {}, CommonVariables.FailedPrepostPreScriptNotFound),
            ("prescript permissions", True, {PRE: (0o100770, 0)},
             CommonVariables.FailedPrepostPreScriptPermissionError),
            ("prescript owner", True, {PRE: (0o100700, 1000)},
             CommonVariables.FailedPrepostPreScriptPermissionError),
            ("postscript missing", True, {PRE: good},
             CommonVariables.FailedPrepostPostScriptNotFound),
            ("postscript permissions", True, {PRE: good, POST: (0o100707, 0)},
             CommonVariables.FailedPrepostPostScriptPermissionError),
            ("postscript owner", True, {PRE: good, POST: (0o100700, 1000)},
             CommonVariables.FailedPrepostPostScriptPermissionError),
            ("valid", True, {PRE: good, POST: good},
             CommonVariables.PrePost_PluginStatus_Success),
        ]
        for case, loaded, files, error_code in cases:
            patch_attr(self, sr_module, "os", _FakeOs(files))
            runner = self._runner()
            runner.get_config = lambda: None
            runner.configLoaded = loaded
            runner.preScriptLocation = PRE
            runner.postScriptLocation = POST
            runner.continueBackupOnFailure = False
            runner.fsFreeze_on = False
            runner.pollSleepTime = 2
            # dobackup follows continueBackupOnFailure once the config loads.
            self.assertEqual((error_code, not loaded, False, 2),
                             runner.validate_scripts(), case)

    def test_permissions_and_owner(self):
        cases = [
            # case, stat result, valid permissions, owner
            ("owner only", (0o100700, 0), True, "root"),
            ("group bits", (0o100740, 1000), False, "azureuser"),
            ("other bits", (0o100704, 0), False, "root"),
            ("stat fails", None, False, ""),
        ]
        for case, stat, valid, owner in cases:
            patch_attr(self, sr_module, "os", _FakeOs({PRE: stat}))
            runner = self._runner()
            self.assertEqual((valid, owner),
                             (runner.validate_permissions(PRE), runner.find_owner(PRE)), case)

    def test_run_script(self):
        cases = [
            # case, polls, return code, (error code, continue, sleeps)
            ("succeeds", [None, 0], 0, (None, True, [3])),
            ("fails", [1], 1, ("failed", False, [])),
            ("times out", [None], None, ("timeout", False, [3, 3])),
        ]
        phases = [
            ("pre", PRE, ["x", 1], CommonVariables.FailedPrepostPreScriptFailed,
             CommonVariables.FailedPrepostPreScriptTimeout),
            ("post", POST, ["y"], CommonVariables.FailedPrepostPostScriptFailed,
             CommonVariables.FailedPrepostPostScriptTimeout),
        ]
        for phase, location, params, failed, timeout in phases:
            for case, polls, returncode, expected in cases:
                name = phase + ": " + case
                time = _FakeTime()
                subprocess = _FakeSubprocess(_Child(polls, returncode))
                patch_attr(self, sr_module, "time", time)
                patch_attr(self, sr_module, "subprocess", subprocess)
                runner = self._runner()
                runner.continueBackupOnFailure = False
                runner.pollTotalCount = 2
                setattr(runner, phase + "ScriptLocation", location)
                setattr(runner, phase + "ScriptParams", params)
                completed = [False, False]
                results = [None, None]
                getattr(runner, phase + "_script")(1, completed, results)

                codes = {None: returncode, "failed": failed, "timeout": timeout}
                result = results[1]
                self.assertEqual(
                    ([False, True], codes[expected[0]], expected[1], 0, expected[2]),
                    (completed, result.errorCode, result.continueBackup,
                     result.noOfRetries, time.sleeps), name)
                self.assertEqual([["sh", location] + [str(p) for p in params]],
                                 subprocess.args, name)
                if phase == "pre":
                    self.assertEqual(expected[0] is None,
                                     runner.PreScriptCompletedSuccessfully, name)


if __name__ == "__main__":
    unittest.main()
