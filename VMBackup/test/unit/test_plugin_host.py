"""Tests for main/PluginHost.py."""

import os
import shutil
import sys
import tempfile
import types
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
    import PluginHost as ph_module
    from common import CommonVariables

ETC_CONF = "/etc/azure/VMSnapshotPluginHost.conf"
LOCAL_CONF = "./main/VMSnapshotPluginHost.conf"
PLUGIN_CONF = "/plugins/fake.json"
PLUGIN_MODULE = "vmbackup_fake_prepost_plugin"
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
    """Files map a path to (mode, uid)."""

    def __init__(self, files):
        self.files = files
        self.path = self

    def isfile(self, path):
        return path in self.files

    def stat(self, path):
        if path not in self.files:
            raise OSError("stat failed")
        return _Stat(*self.files[path])


class _PwEntry(object):
    def __init__(self, name):
        self.pw_name = name


def _getpwuid(uid):
    return _PwEntry(OWNERS[uid])


class _FakePlatform(object):
    def __init__(self, system):
        self.name = system

    def system(self):
        return self.name


class _FakeTime(object):
    def __init__(self):
        self.sleeps = []

    def sleep(self, seconds):
        self.sleeps.append(seconds)


class _Thread(object):
    def __init__(self, target, args):
        self.target = target
        self.args = args

    def start(self):
        self.target(*self.args)


class _ScriptResult(object):
    def __init__(self, error_code, continue_backup):
        self.errorCode = error_code
        self.continueBackup = continue_backup


class _Plugin(object):
    """Finishes its scripts with ``result``, or never finishes when None."""

    def __init__(self, result):
        self.result = result

    def _run(self, index, completed, results):
        if self.result is not None:
            completed[index] = True
            results[index] = self.result

    pre_script = _run
    post_script = _run


class _LoadedScriptRunner(object):
    def __init__(self, logger, name, configPath, maxTimeOut):
        self.name = name

    def validate_scripts(self):
        return CommonVariables.PrePost_PluginStatus_Success, False, False, 2


class _ThreadingModule(object):
    Thread = _Thread


class PluginHostTests(unittest.TestCase):
    def setUp(self):
        patch_attr(self, ph_module, "getpwuid", _getpwuid)
        patch_attr(self, ph_module, "platform", _FakePlatform("Linux"))

    def _host(self):
        return ph_module.PluginHost(logger=_Logger())

    def test_pre_check(self):
        good = (0o100600, 0)
        loaded = ("loaded", True, True)
        cases = [
            # case, system, files, expected result, config used
            ("NS-BSD skips checks", "NS-BSD", {},
             (CommonVariables.PrePost_PluginStatus_Success, True, False), ETC_CONF),
            ("no config anywhere", "Linux", {},
             (CommonVariables.FailedPrepostPluginhostConfigNotFound, True, True), LOCAL_CONF),
            ("falls back to local config", "Linux", {LOCAL_CONF: good}, loaded, LOCAL_CONF),
            ("group can write", "Linux", {ETC_CONF: (0o100620, 0)},
             (CommonVariables.FailedPrepostPluginhostConfigPermissionError, True, True), ETC_CONF),
            ("owner lookup fails", "Linux", {ETC_CONF: (0o100644, 4242)},
             (CommonVariables.FailedPrepostPluginhostConfigPermissionError, True, True), ETC_CONF),
            ("checks pass", "Linux", {ETC_CONF: good}, loaded, ETC_CONF),
        ]
        for case, system, files, expected, config in cases:
            patch_attr(self, ph_module, "platform", _FakePlatform(system))
            patch_attr(self, ph_module, "os", _FakeOs(files))
            host = self._host()
            host.load_modules = lambda: loaded
            self.assertEqual((expected, config),
                             (host.pre_check(), host.configLocation), case)

    def _write_config(self, text):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        path = os.path.join(directory, "host.conf")
        with open(path, "w") as config:
            config.write("[pre_post]\n" + text)
        return path

    def test_load_modules(self):
        plugin = ("numberOfPlugins = 1\npluginName0 = " + PLUGIN_MODULE +
                  "\npluginPath0 = /plugins\npluginConfigPath0 = " + PLUGIN_CONF + "\n")
        module = types.ModuleType(PLUGIN_MODULE)
        module.ScriptRunner = _LoadedScriptRunner
        sys.modules[PLUGIN_MODULE] = module
        self.addCleanup(sys.modules.pop, PLUGIN_MODULE, None)
        patch_attr(self, sys, "path", list(sys.path))
        success = CommonVariables.PrePost_PluginStatus_Success
        cases = [
            # case, config text, plugin config file, expected result,
            #   (timeout, plugins loaded, poll time)
            ("no options", "", None, (success, True, True), (1800, [], 3)),
            ("plugin loads, timeout under the limit", "timeoutInSeconds = 600\n" + plugin,
             (0o100600, 0), (success, False, False), (600, [PLUGIN_MODULE], 2)),
            ("timeout above the limit is capped", "timeoutInSeconds = 3600\n" + plugin,
             (0o100600, 0), (success, False, False), (1800, [PLUGIN_MODULE], 2)),
            ("plugin config missing", plugin, None,
             (CommonVariables.FailedPrepostPluginConfigNotFound, True, True), (1800, [], 3)),
            ("plugin config executable", plugin, (0o100700, 0),
             (CommonVariables.FailedPrepostPluginConfigPermissionError, True, True), (1800, [], 3)),
            ("plugin config not owned by root", plugin, (0o100600, 1000),
             (CommonVariables.FailedPrepostPluginConfigPermissionError, True, True), (1800, [], 3)),
            ("plugin keys missing", "numberOfPlugins = 1\n", None,
             (CommonVariables.FailedPrepostPluginhostConfigParsing, True, True), (1800, [], 3)),
        ]
        for case, text, plugin_conf, expected, state in cases:
            files = {PLUGIN_CONF: plugin_conf} if plugin_conf else {}
            patch_attr(self, ph_module, "os", _FakeOs(files))
            host = self._host()
            host.configLocation = self._write_config(text)
            self.assertEqual(expected, host.load_modules(), case)
            self.assertEqual(state, (host.timeoutInSeconds, host.pluginName, host.pollTime), case)
            self.assertEqual(bool(state[1]), host.modulesLoaded, case)

    def test_run_plugins(self):
        ok = _ScriptResult(CommonVariables.PrePost_PluginStatus_Success, True)
        failed = _ScriptResult(CommonVariables.FailedPrepostPreScriptFailed, False)
        cases = [
            # case, plugin results, loaded, (codes, any failed, continue), sleeps
            ("all succeed", [ok, ok], True, ([0, 0], False, True), 1),
            ("one fails", [ok, failed], True,
             ([0, CommonVariables.FailedPrepostPreScriptFailed], True, False), 1),
            ("times out", [ok, None], True, (["timeout"], True, True), 4),
            ("post without modules", [ok], False, ([], False, True), 0),
        ]
        phases = [
            ("pre", CommonVariables.FailedPrepostPluginhostPreTimeout),
            ("post", CommonVariables.FailedPrepostPluginhostPostTimeout),
        ]
        for phase, timeout_code in phases:
            for case, results, loaded, expected, sleeps in cases:
                if phase == "pre" and not loaded:
                    continue
                name = phase + ": " + case
                time = _FakeTime()
                patch_attr(self, ph_module, "time", time)
                patch_attr(self, ph_module, "threading", _ThreadingModule())
                host = self._host()
                host.timeoutInSeconds = 6
                host.modulesLoaded = loaded
                host.plugins = [_Plugin(result) for result in results]
                host.noOfPlugins = len(results)
                host.pluginName = ["p%d" % i for i in range(len(results))]
                completed = [False] * len(results)
                outputs = [None] * len(results)
                setattr(host, phase + "ScriptCompleted", completed)
                setattr(host, phase + "ScriptResult", outputs)

                result = getattr(host, phase + "_script")()
                codes = [timeout_code if code == "timeout" else code for code in expected[0]]
                self.assertEqual(
                    (codes, expected[1], expected[2], [3] * sleeps),
                    ([error.errorCode for error in result.errors], result.anyScriptFailed,
                     result.continueBackup, time.sleeps), name)


if __name__ == "__main__":
    unittest.main()
