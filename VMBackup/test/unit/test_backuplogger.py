"""Tests for main/backuplogger.py."""

import os
import shutil
import sys
import tempfile
import unittest


_HERE = os.path.dirname(os.path.abspath(__file__))
_VMBACKUP_DIR = os.path.abspath(os.path.join(_HERE, os.pardir, os.pardir))
_MAIN_DIR = os.path.join(_VMBACKUP_DIR, "main")
for _path in (_VMBACKUP_DIR, _MAIN_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from test.helpers.tools import linux_only_module_stubs, patch_attr

with linux_only_module_stubs():
    import backuplogger as bl

PY3 = sys.version_info[0] >= 3
URI = "https://account.blob.core.windows.net/logs/log.txt?sig=abc"
FREEZE_START = "Logs during Freeze Start"
FREEZE_END = "Logs during Freeze End"


class _Patching(object):
    def __init__(self, distro_info):
        self.distro_info = distro_info


class _HUtil(object):
    def __init__(self, config=None, patching=None, fail_log=0,
                 fail_fetch=False):
        self.config = config or {}
        self.patching = patching
        self.fail_log = fail_log
        self.fail_fetch = fail_fetch
        self.logs = []

    def get_intvalue_from_configfile(self, key, default):
        return int(self.config.get(key, default))

    def get_strvalue_from_configfile(self, key, default):
        return self.config.get(key, default)

    def log(self, message, level="Info"):
        if self.fail_log:
            self.fail_log -= 1
            raise IOError("log")
        self.logs.append((message, level))

    def fetch_log_message(self):
        if self.fail_fetch:
            raise IOError("fetch")
        return "handler log;"

    def get_shell_script_log(self):
        return "shell log"


class _BlobWriter(object):
    writes = []
    fail = False

    def __init__(self, hutil):
        pass

    def WriteBlob(self, text, uri):
        if _BlobWriter.fail:
            raise IOError("upload")
        _BlobWriter.writes.append((text, uri))


class BackuploggerTests(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.console = os.path.join(self.root, "console")
        _BlobWriter.writes = []
        _BlobWriter.fail = False
        patch_attr(self, bl, "BlobWriter", _BlobWriter)

    def _logger(self, hutil, console=None):
        logger = bl.Backuplogger(hutil)
        logger.con_path = console or self.console
        return logger

    def _console_text(self):
        if not os.path.exists(self.console):
            return ""
        with open(self.console) as handle:
            return handle.read()

    def test_log_and_freeze(self):
        def log(message):
            return lambda logger: logger.log(message)

        def freeze(logger):
            logger.enforce_local_flag(False)

        def thaw(logger):
            logger.enforce_local_flag(True)

        missing_console = os.path.join(self.root, "missing", "console")
        cases = [
            # name, config, console path, steps, expected hutil logs
            # (substrings in order, level), console text, buffer
            ("WriteLog False skips everything", {"WriteLog": "False"}, None,
             [log("hello")], [], "", ""),
            ("log goes to the console and the handler log", {}, None,
             [log("hello")], [(["hello"], "Info")], "Info  hello", ""),
            ("console errors are ignored", {}, missing_console,
             [log("hello")], [(["hello"], "Info")], "", ""),
            ("logs during freeze are buffered", {}, None,
             [freeze, log("frozen")], [], "", FREEZE_START),
            ("thaw writes the buffer to the handler log", {}, None,
             [freeze, log("frozen"), thaw],
             [([FREEZE_START, "frozen", FREEZE_END], "Info")], "", ""),
            ("LoggingOff drops logs during freeze", {"LoggingOff": "1"}, None,
             [freeze, log("frozen"), thaw], [([FREEZE_END], "Info")], "", ""),
        ]
        if PY3:
            cases.append(("bytes are decoded with escapes", {}, None,
                          [log(b"bytes \xff")], [(["b'bytes \\xff'"], "Info")],
                          "bytes \\xff", ""))
        for name, config, console, steps, logs, console_text, buffer in cases:
            if os.path.exists(self.console):
                os.remove(self.console)
            hutil = _HUtil(config)
            logger = self._logger(hutil, console)
            for step in steps:
                step(logger)

            self.assertEqual(len(logs), len(hutil.logs), name)
            for (parts, level), (message, logged_level) in zip(logs,
                                                               hutil.logs):
                position = 0
                for part in parts:
                    self.assertIn(part, message[position:], name)
                    position = message.index(part, position) + len(part)
                self.assertEqual(level, logged_level, name)
                expected = "".join(parts)
                for unwanted in ("frozen", FREEZE_START):
                    if unwanted not in expected:
                        self.assertNotIn(unwanted, message, name)
            if console_text:
                self.assertIn(console_text, self._console_text(), name)
            else:
                self.assertEqual("", self._console_text(), name)
            if buffer:
                self.assertIn(buffer, logger.msg, name)
            else:
                self.assertEqual("", logger.msg, name)

    def test_commit(self):
        cases = [
            # name, hutil, blob upload fails, expected upload, expected
            # handler logs (substrings)
            ("buffer is logged, then the handler log is uploaded",
             _HUtil(patching=_Patching(["Ubuntu", "22.04"])), False,
             ("handler log;Tail of shell script log:shell log", URI),
             ["buffered"]),
            ("one-part distro info", _HUtil(patching=_Patching(["Ubuntu"])),
             False, ("handler log;Tail of shell script log:shell log", URI),
             ["buffered"]),
            ("local log failure still uploads", _HUtil(fail_log=1), False,
             ("handler log;Tail of shell script log:shell log", URI), []),
            ("upload disabled", _HUtil({"UploadStatusAndLog": "False"}),
             False, None, ["buffered"]),
            ("log fetch failure uploads an empty blob",
             _HUtil(fail_fetch=True), False, ("", URI),
             ["buffered", "Failed to get the waagent log"]),
            ("upload failure is logged", _HUtil(), True, None,
             ["buffered", "commit to blob failed"]),
        ]
        for name, hutil, upload_fails, upload, logs in cases:
            _BlobWriter.writes = []
            _BlobWriter.fail = upload_fails
            logger = self._logger(hutil)
            logger.msg = "buffered"
            logger.commit(URI)

            self.assertEqual([upload] if upload else [], _BlobWriter.writes,
                             name)
            self.assertEqual(len(logs), len(hutil.logs), name)
            for expected, (message, level) in zip(logs, hutil.logs):
                self.assertIn(expected, message, name)


if __name__ == "__main__":
    unittest.main()
