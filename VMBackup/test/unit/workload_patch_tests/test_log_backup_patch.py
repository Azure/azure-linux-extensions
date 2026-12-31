"""Tests for main/workloadPatch/LogBackupPatch.py."""

import os
import shutil
import sys
import tempfile
import unittest


_HERE = os.path.dirname(os.path.abspath(__file__))
_VMBACKUP_DIR = os.path.abspath(os.path.join(_HERE, os.pardir, os.pardir, os.pardir))
_MAIN_DIR = os.path.join(_VMBACKUP_DIR, "main")
for _path in (_VMBACKUP_DIR, _MAIN_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from test.helpers.tools import patch_attr

from workloadPatch import LogBackupPatch as lbp

WORKLOAD_CONF = "/etc/azure/workload.conf"
FULL = ("[workload]\nworkload_name = oracle\ncommand = sqlplus\n"
        "credString = / as sysdba\n"
        "[logbackup]\nparameterFilePath = /p\nbaseLocation = /b\n"
        "crontabLocation = %s\n")


class _Path(object):
    def __init__(self, redirect):
        self.redirect = redirect
        self.join = os.path.join

    def exists(self, path):
        return os.path.exists(self.redirect(path))


class _Os(object):
    """Replaces the module's os: redirects workload.conf and records
    os.system commands."""

    def __init__(self, redirect):
        self.path = _Path(redirect)
        self.commands = []

    def system(self, command):
        self.commands.append(command)

    def getcwd(self):
        return "/ext"


class LogBackupPatchTests(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.conf = os.path.join(self.root, "workload.conf")
        self.crontab = os.path.join(self.root, "root")
        conf = self.conf

        def redirect(path):
            return conf if path == WORKLOAD_CONF else path

        base = lbp.ConfigParsers.ConfigParser

        class _ConfigParser(base):
            def read(self, filenames, *args, **kwargs):
                return base.read(self, redirect(filenames), *args, **kwargs)

        class _ConfigParsers(object):
            ConfigParser = _ConfigParser

        self.os = _Os(redirect)
        patch_attr(self, lbp, "os", self.os)
        patch_attr(self, lbp, "ConfigParsers", _ConfigParsers)

    def _write(self, path, text):
        if os.path.exists(path):
            os.remove(path)
        if text is not None:
            with open(path, "w") as handle:
                handle.write(text)

    def test_log_backup_patch(self):
        full = FULL % self.crontab
        cases = [
            # name, workload.conf, crontab, expected (name, command,
            # cred_string, parameterFilePath, baseLocation), cron added
            ("no workload.conf", None, None, ("", "", "", "", ""), False),
            ("no logbackup section", "[workload]\nworkload_name = oracle\n",
             None, ("", "", "", "", ""), False),
            ("no workload_name", "[workload]\n[logbackup]\n"
             "parameterFilePath = /p\n", None, ("", "", "", "", ""), False),
            ("no parameterFilePath", "[workload]\nworkload_name = mysql\n"
             "command = mysql\ncredString = c\n[logbackup]\n", None,
             ("mysql", "mysql", "c", "", ""), False),
            ("no baseLocation", "[workload]\nworkload_name = mysql\n"
             "[logbackup]\nparameterFilePath = /p\n", None,
             ("mysql", "", "", "/p", ""), False),
            ("non-Oracle workload adds no cron job",
             "[workload]\nworkload_name = mysql\n[logbackup]\n"
             "parameterFilePath = /p\nbaseLocation = /b\n", None,
             ("mysql", "", "", "/p", "/b"), False),
            ("Oracle with the cron job already present", full,
             "*/15 * * * * python /ext/OracleLogBackup.py\n",
             ("oracle", "sqlplus", "/ as sysdba", "/p", "/b"), False),
            ("Oracle adds the cron job", full, "",
             ("oracle", "sqlplus", "/ as sysdba", "/p", "/b"), True),
        ]
        for name, conf, crontab, expected, cron_added in cases:
            self._write(self.conf, conf)
            self._write(self.crontab, crontab)
            del self.os.commands[:]
            patch = lbp.LogBackupPatch()

            self.assertEqual(expected, (
                patch.name, patch.command, patch.cred_string,
                patch.parameterFilePath, patch.baseLocation), name)
            if cron_added:
                self.assertEqual(1, len(self.os.commands), name)
                self.assertIn("OracleLogBackup.py", self.os.commands[0], name)
                self.assertTrue(self.os.commands[0].endswith(
                    ">> /var/spool/cron/root"), name)
            else:
                self.assertEqual([], self.os.commands, name)


if __name__ == "__main__":
    unittest.main()
