"""Tests for main/workloadPatch/WorkloadPatch.py."""

import os
import posixpath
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

from test.helpers.tools import linux_only_module_stubs, patch_attr

with linux_only_module_stubs():
    from workloadPatch import WorkloadPatch as wpm

WORKLOAD_CONF = "/etc/azure/workload.conf"
OUTFILE = "/ipc/azbackupIPC.txt"
OPEN = "STATUS=OPEN\n"
MOUNTED = "STATUS=MOUNTED\n"
ARCH = "LOG_MODE=ARCHIVELOG\n"
NOARCH = "LOG_MODE=NOARCHIVELOG\n"
BEGIN = "2026-01-01 - INFO - AzBackup pre-script v1: BEGIN BACKUP succeeded\n"
END = "2026-01-01 - INFO - AzBackup post-script v1: END BACKUP succeeded\n"
_MISSING = object()
# Without a started daemon, non-IPC postMaster hits a swallowed NameError on
# the daemonProcess global (backlog 53), so these rows stop after pre.
NO_DAEMON_POST = ("pre failed", "unsupported workload")


class _Logger(object):
    def __init__(self):
        self.messages = []

    def log(self, message, local=False):
        self.messages.append(message)

    def text(self):
        return "\n".join(self.messages)


class _Path(object):
    def __init__(self, fake_os):
        self.fake_os = fake_os
        self.join = posixpath.join

    def exists(self, path):
        if path == WORKLOAD_CONF:
            return os.path.exists(self.fake_os.conf)
        return path in self.fake_os.files


class _Os(object):
    """Replaces the module's os with a set of existing paths."""

    devnull = os.devnull

    def __init__(self, conf, files=()):
        self.conf = conf
        self.files = set(files)
        self.path = _Path(self)
        self.removed = []
        self.made = []

    def getcwd(self):
        return "/ext"

    def remove(self, path):
        self.removed.append(path)
        self.files.discard(path)

    def makedirs(self, path):
        self.made.append(path)
        self.files.add(path)


class _Stdout(object):
    def __init__(self, lines):
        self.lines = list(lines)

    def readline(self):
        return self.lines.pop(0).encode("utf-8") if self.lines else b""


class _Proc(object):
    """A process that reports running for ``running_polls`` polls (forever
    when ``returncode`` is None), then exits with ``returncode``."""

    pid = 4242

    def __init__(self, lines=(), running_polls=0, returncode=0,
                 on_start=None):
        self.stdout = _Stdout(lines)
        self.running_polls = running_polls
        self.returncode = returncode
        self.killed = False
        if on_start:
            on_start()

    def poll(self):
        if self.running_polls:
            self.running_polls -= 1
            return None
        return self.returncode

    def kill(self):
        self.killed = True

    def wait(self):
        return 0


class _Subprocess(object):
    PIPE = -1

    def __init__(self, rules=(), fail=False):
        # rules: (substrings that must all be in the command, _Proc kwargs)
        self.rules = list(rules)
        self.fail = fail
        self.procs = []

    def Popen(self, args, **kwargs):
        if self.fail:
            raise OSError("Popen failed")
        command = args if isinstance(args, str) else " ".join(args)
        settings = {}
        for parts, rule in self.rules:
            if all(part in command for part in parts):
                settings = rule
                break
        proc = _Proc(**settings)
        self.procs.append((command, proc))
        return proc

    def commands(self):
        return [command for command, _ in self.procs]

    def find(self, *parts):
        return [proc for command, proc in self.procs
                if all(part in command for part in parts)]


class _Threading(object):
    """Runs the thread target inline, or never when ``runs`` is False."""

    def __init__(self, runs=True):
        self.runs = runs

    def Thread(self, target, args):
        runs = self.runs

        class _Thread(object):
            def start(self):
                if runs:
                    target(*args)

        return _Thread()


class WorkloadPatchTests(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.conf = os.path.join(self.root, "workload.conf")
        conf = self.conf
        base = wpm.ConfigParsers.ConfigParser

        class _ConfigParser(base):
            def read(self, filenames, *args, **kwargs):
                if filenames == WORKLOAD_CONF:
                    filenames = conf
                return base.read(self, filenames, *args, **kwargs)

        class _ConfigParsers(object):
            ConfigParser = _ConfigParser

        patch_attr(self, wpm, "ConfigParsers", _ConfigParsers)
        patch_attr(self, wpm, "sleep", lambda seconds: None)
        # Like a fresh module, keep the daemonProcess global absent until a
        # timeout daemon starts.
        self.addCleanup(self._restore_daemon, vars(wpm).get("daemonProcess",
                                                             _MISSING))
        self.log_backups = []
        log_backups = self.log_backups

        class _LogBackupPatch(object):
            def __init__(self):
                log_backups.append(self)

        patch_attr(self, wpm, "LogBackupPatch", _LogBackupPatch)

    def _patch(self, files=(), subprocess=None, threading=None):
        self.os = _Os(self.conf, files)
        self.subprocess = subprocess or _Subprocess()
        patch_attr(self, wpm, "os", self.os)
        patch_attr(self, wpm, "subprocess", self.subprocess)
        patch_attr(self, wpm, "threading", threading or _Threading())
        vars(wpm).pop("daemonProcess", None)
        self.logger = _Logger()

    def _restore_daemon(self, original):
        vars(wpm).pop("daemonProcess", None)
        if original is not _MISSING:
            wpm.daemonProcess = original

    def _workload(self, **attrs):
        patch = wpm.WorkloadPatch(self.logger)
        for name, value in attrs.items():
            setattr(patch, name, value)
        return patch

    def _codes(self, patch):
        return [error.errorCode for error in patch.error_details]

    def test_conf_parser(self):
        full = ("[workload]\nworkload_name = mysql\ncommand_path = /usr/bin\n"
                "credString = -uroot\nrole = slave\nenforceSlaveOnly = 1\n"
                "ipc_folder = /ipc\ntimeout = 60\nlinux_user = mysqluser\n"
                "dbnames = a;b\ncustomScriptEnabled = 1\n"
                "configuration_path = /oratab\n[logbackup]\n")
        cases = [
            # name, workload.conf, expected attributes, expected errors
            ("no config file", None, {"name": None}, []),
            ("file without a section header", "garbage\n",
             {"name": None}, []),
            ("no workload section", "[other]\n", {"name": None}, []),
            ("no workload_name stops parsing",
             "[workload]\nrole = slave\n", {"name": None, "role": "master"},
             []),
            ("unsupported workload name",
             "[workload]\nworkload_name = sqlserver\n", {"name": None}, []),
            ("every option", full, {
                "name": "mysql", "command": "/usr/bin/",
                "cred_string": "-uroot", "role": "slave",
                "enforce_slave_only": "1", "ipc_folder": "/ipc",
                "timeout": "60", "linux_user": "mysqluser",
                "sudo_user": "sudo -u mysqluser", "dbnames": ["a", "b"],
                "scriptpath": "CustomScripts",
                "configuration_path": "/oratab", "logbackup": "enable"}, []),
            ("empty timeout and disabled custom scripts keep the defaults",
             "[workload]\nworkload_name = oracle\ncredString = c\n"
             "timeout =\ncustomScriptEnabled = 0\n",
             {"name": "oracle", "timeout": "90",
              "scriptpath": "DefaultScripts", "logbackup": ""}, []),
            ("linux_user without credString is enough",
             "[workload]\nworkload_name = oracle\nlinux_user = oracle\n",
             {"linux_user": "oracle", "sudo_user": "sudo -u oracle"}, []),
            ("no credString or linux_user",
             "[workload]\nworkload_name = postgres\n", {"name": "postgres"},
             [505]),
            ("parse error after the name is reported",
             "[workload]\nworkload_name = mysql\ncredString = c\n"
             "customScriptEnabled = yes\n", {"name": "mysql"}, [501]),
        ]
        for name, conf, expected, errors in cases:
            if os.path.exists(self.conf):
                os.remove(self.conf)
            if conf is not None:
                with open(self.conf, "w") as handle:
                    handle.write(conf)
            self._patch()
            patch = self._workload()

            for attr, value in expected.items():
                self.assertEqual(value, getattr(patch, attr), name)
            self.assertEqual(errors, self._codes(patch), name)

    def test_pre_and_post_routing(self):
        steps = ["createTempScriptsFolder", "removeTempScriptsFolder",
                 "preMaster", "postMaster", "preInstance", "postInstance",
                 "preMasterDB", "postMasterDB", "preSlave", "postSlave",
                 "preSlaveDB", "postSlaveDB"]
        create, remove = "createTempScriptsFolder", "removeTempScriptsFolder"
        cases = [
            # name, attributes, steps that raise, expected calls, errors
            ("master runs at server level", {}, (),
             [create, "preMaster", "postMaster", remove], []),
            ("master with configuration_path runs per instance",
             {"configuration_path": "/oratab", "instance_list": [{}]}, (),
             [create, "preInstance", "postInstance", remove], []),
            ("master with dbnames", {"dbnames": ["a"]}, (),
             [create, "preMasterDB", "postMasterDB", remove], []),
            ("slave runs at server level", {"role": "slave"}, (),
             [create, "preSlave", "postSlave", remove], []),
            ("slave with dbnames", {"role": "slave", "dbnames": ["a"]}, (),
             [create, "preSlaveDB", "postSlaveDB", remove], []),
            ("invalid role", {"role": "primary"}, (), [create, remove],
             [502, 502]),
            ("pre and post exceptions are reported", {},
             ("preMaster", "postMaster"),
             [create, "preMaster", "postMaster", remove], [500, 504]),
        ]
        for name, attrs, raises, expected, errors in cases:
            self._patch()
            patch = self._workload(**attrs)
            calls = []

            def recorder(step):
                def record():
                    calls.append(step)
                    if step in raises:
                        raise RuntimeError(step)
                return record

            for step in steps:
                setattr(patch, step, recorder(step))
            patch.pre()
            patch.post()

            self.assertEqual(expected, calls, name)
            self.assertEqual(errors, self._codes(patch), name)
            first = patch.populateErrors()
            self.assertEqual(errors[0] if errors else None,
                             first.errorCode if first else None, name)

    def test_temp_scripts_folder(self):
        default = "/etc/azure/DefaultScripts"
        custom = "/etc/azure/CustomScripts"
        cases = [
            # name, existing paths, scriptpath, linux_user, Popen fails,
            # step, expected commands, created dirs, expected log
            ("create makes the parent and copies the scripts", (),
             "DefaultScripts", "root", False, "create",
             ["cp -ar /ext/main/workloadPatch/DefaultScripts /etc/azure",
              "chown -R root " + default, "chmod -R 500 " + default],
             ["/etc/azure"], "copied to temporary scripts folder"),
            ("create replaces an existing copy", ("/etc/azure", custom),
             "CustomScripts", "oracle", False, "create",
             ["rm -rf " + custom,
              "cp -ar /ext/main/workloadPatch/CustomScripts /etc/azure",
              "chown -R oracle " + custom, "chmod -R 500 " + custom],
             [], "copied to temporary scripts folder"),
            ("create logs a failure", ("/etc/azure",), "DefaultScripts",
             "root", True, "create", [], [],
             "exception in creating temporary scripts folder"),
            ("remove deletes the copy", (), "DefaultScripts", "root", False,
             "remove", ["rm -rf " + default], [],
             "Removed temporary scripts folder"),
            ("remove logs a failure", (), "DefaultScripts", "root", True,
             "remove", [], [],
             "exception in removing temporary scripts folder"),
        ]
        for (name, files, scriptpath, user, fail, step, commands, made,
             log) in cases:
            self._patch(files, _Subprocess(fail=fail))
            patch = self._workload(scriptpath=scriptpath, linux_user=user)
            if step == "create":
                patch.createTempScriptsFolder()
            else:
                patch.removeTempScriptsFolder()

            self.assertEqual(commands, self.subprocess.commands(), name)
            self.assertEqual(made, self.os.made, name)
            self.assertIn(log, self.logger.text(), name)

    def test_mysql_master_and_slave(self):
        cases = [
            # name, workload, role, ipc_folder, stale IPC file, thread
            # runs, IPC file appears, child exits before post, errors,
            # child killed, post script runs
            ("master quiesces, then post kills the child", "mysql",
             "master", "/ipc", True, True, True, False, [], True, True),
            ("mariadb slave", "mariadb", "slave", "/ipc", False, True, True,
             False, [], True, True),
            ("master without an IPC folder", "mysql", "master", None, False,
             True, False, False, [507], False, False),
            ("slave without an IPC folder", "mariadb", "slave", None, False,
             True, False, False, [507], False, False),
            ("child never starts", "mysql", "master", "/ipc", False, False,
             False, False, [506, 510], False, True),
            ("IPC file never appears", "mysql", "slave", "/ipc", False, True,
             False, False, [509], True, True),
            ("child exits before post, so slave skips the post script",
             "mysql", "slave", "/ipc", False, True, True, True, [510], False,
             False),
            ("unsupported slave workload", "postgres", "slave", "/ipc", False,
             True, True, False, [503, 510], False, False),
            ("unsupported master workload", "db2", "master", "/ipc", False,
             True, True, False, [503, 510, 503], False, False),
        ]
        for (name, workload, role, ipc, stale, runs, appears, exits, errors,
             killed, post_runs) in cases:
            files = [OUTFILE] if stale else []

            def create_outfile():
                if appears:
                    self.os.files.add(OUTFILE)

            subprocess = _Subprocess([
                (("preMysql",), {"returncode": None,
                                 "on_start": create_outfile})])
            self._patch(files, subprocess, _Threading(runs))
            patch = self._workload(name=workload, role=role, ipc_folder=ipc,
                                   cred_string="-uroot")
            patch.pre()
            self.assertEqual(stale, OUTFILE in self.os.removed, name)
            for proc in subprocess.find("preMysql"):
                proc.returncode = 0 if exits else None
            if ipc:
                # Without an IPC folder post reads the daemonProcess global
                # (backlog 53).
                patch.post()

            script = "preMysqlMaster.sql" if role == "master" else \
                "preMysqlSlave.sql"
            pre_commands = [c for c in subprocess.commands() if "preMysql" in c]
            started = ipc and runs and workload in ("mysql", "mariadb")
            self.assertEqual(1 if started else 0, len(pre_commands), name)
            for command in pre_commands:
                self.assertIn("set @timeout=90;", command, name)
                self.assertIn("source /etc/azure/DefaultScripts/" + script,
                              command, name)
            self.assertEqual(errors, self._codes(patch), name)
            self.assertEqual(killed, any(
                proc.killed for proc in subprocess.find("preMysql")), name)
            self.assertEqual(post_runs, bool(subprocess.find("postMysql")),
                             name)

    def test_server_level_master(self):
        pre, daemon, post = ("preOracleMaster", "timeoutDaemon",
                             "postOracleMaster")
        success = [OPEN, ARCH, BEGIN], [OPEN, ARCH, END]
        cases = [
            # name, workload, (pre output, post output), daemon exits
            # before post, logbackup, errors, scripts run, daemon killed,
            # log backup started
            ("oracle begin and end backup succeed", "oracle", success, False,
             "", [], [pre, daemon, post], True, False),
            ("no archive log while open", "oracle",
             ([OPEN, NOARCH, BEGIN], [OPEN, NOARCH, END]), False, "", [511],
             [pre, daemon, post], True, False),
            ("closed database is app consistent", "oracle",
             ([MOUNTED], [MOUNTED]), False, "", [], [pre, post], False,
             False),
            ("database opened during backup", "oracle",
             ([MOUNTED], [OPEN, ARCH]), False, "", [508], [pre, post], False,
             False),
            ("log mode changed during backup", "oracle",
             ([OPEN, ARCH, BEGIN], [OPEN, NOARCH, END]), False, "", [512],
             [pre, daemon, post], True, False),
            ("pre failed", "oracle", ([OPEN, ARCH], [OPEN, ARCH, END]), False,
             "", [500], [pre], False, False),
            ("post failed", "oracle", ([OPEN, ARCH, BEGIN], [OPEN, ARCH]),
             False, "", [504], [pre, daemon, post], True, False),
            ("daemon exits before post", "oracle", success, True, "", [510],
             [pre, daemon, post], False, False),
            ("log backup enabled", "oracle", success, False, "enable", [],
             [pre, daemon, post], True, True),
            ("postgres", "postgres", (["pg_backup_start\n"], []), False, "",
             [], ["prePostgresMaster", daemon, "postPostgresMaster"], True,
             False),
            ("unsupported workload", "db2", ([], []), False, "",
             [503], [], False, False),
        ]
        scripts = [pre, daemon, post, "prePostgresMaster",
                   "postPostgresMaster"]
        for (name, workload, (pre_out, post_out), exits, logbackup, errors,
             expected_scripts, killed, log_backup) in cases:
            subprocess = _Subprocess([
                ((daemon,), {"returncode": None}),
                (("pre",), {"lines": pre_out, "running_polls": 1}),
                (("post",), {"lines": post_out, "running_polls": 1}),
            ])
            self._patch((), subprocess)
            del self.log_backups[:]
            patch = self._workload(name=workload, linux_user="oracle",
                                   logbackup=logbackup)
            patch.pre()
            for proc in subprocess.find(daemon):
                proc.returncode = 0 if exits else None
            if name not in NO_DAEMON_POST:
                patch.post()

            ran = [script for command in subprocess.commands()
                   for script in scripts if script in command]
            self.assertEqual(expected_scripts, ran, name)
            self.assertEqual(errors, self._codes(patch), name)
            self.assertEqual(killed, any(
                proc.killed for proc in subprocess.find(daemon)), name)
            self.assertEqual(log_backup, bool(self.log_backups), name)

    def test_oracle_instances(self):
        ok = [OPEN, ARCH, BEGIN], [OPEN, ARCH, END]
        two = "ORCL1:/u01/db1:Y\n# ORCLX:/x\nnot an entry\nORCL2:/u01/db2\n"
        cases = [
            # name, oratab, {sid: (pre output, post output)}, daemons exit
            # before post, errors, expected text in the first error,
            # SIDs whose daemon was killed
            ("two instances succeed, other lines are skipped", two,
             {"ORCL1": ok, "ORCL2": ok}, False, [], None, ["ORCL1", "ORCL2"]),
            ("closed instance is app consistent", "ORCL1:/u01/db1\n",
             {"ORCL1": ([MOUNTED], [MOUNTED])}, False, [], None, []),
            ("pre failure names the SID", two,
             {"ORCL1": ok, "ORCL2": ([OPEN, ARCH], [])}, False, [500],
             "SID: ORCL2", ["ORCL1"]),
            ("no archive log fails pre", "ORCL1:/u01/db1\n",
             {"ORCL1": ([OPEN, NOARCH], [])}, False, [511, 500], None, []),
            ("database opened during backup", "ORCL1:/u01/db1\n",
             {"ORCL1": ([MOUNTED], [OPEN, ARCH])}, False, [508], None, []),
            ("log mode changed during backup", "ORCL1:/u01/db1\n",
             {"ORCL1": ([OPEN, ARCH, BEGIN], [OPEN, NOARCH, END])}, False,
             [512], None, ["ORCL1"]),
            ("post failed", "ORCL1:/u01/db1\n",
             {"ORCL1": ([OPEN, ARCH, BEGIN], [OPEN, ARCH])}, False, [504],
             None, ["ORCL1"]),
            ("daemon exits before post", "ORCL1:/u01/db1\n", {"ORCL1": ok},
             True, [510], None, []),
        ]
        oratab = os.path.join(self.root, "oratab")
        for name, text, outputs, exits, errors, message, killed in cases:
            with open(oratab, "w") as handle:
                handle.write(text)
            rules = []
            for sid, (pre_out, post_out) in outputs.items():
                marker = "ORACLE_SID=%s;" % sid
                rules += [
                    ((marker, "timeoutDaemon"), {"returncode": None}),
                    ((marker, "preOracleMaster"),
                     {"lines": pre_out, "running_polls": 1}),
                    ((marker, "postOracleMaster"),
                     {"lines": post_out, "running_polls": 1}),
                ]
            subprocess = _Subprocess(rules)
            self._patch(["/usr/bin/su"], subprocess)
            patch = self._workload(name="oracle", linux_user="oracle",
                                   configuration_path=oratab)
            patch.pre()
            for proc in subprocess.find("timeoutDaemon"):
                proc.returncode = 0 if exits else None
            patch.post()

            self.assertEqual(sorted(outputs),
                             [i["sid"] for i in patch.instance_list], name)
            self.assertEqual(errors, self._codes(patch), name)
            if message:
                self.assertIn(message, patch.error_details[0].errorMsg, name)
            self.assertEqual(killed, [
                sid for sid in sorted(outputs)
                if any(proc.killed for proc in subprocess.find(
                    "ORACLE_SID=%s;" % sid, "timeoutDaemon"))], name)
            for sid in outputs:
                home = "/u01/db1" if sid == "ORCL1" else "/u01/db2"
                pre_command = subprocess.find(sid, "preOracleMaster")
                self.assertEqual(1, len(pre_command), name)
                command = [c for c in subprocess.commands()
                           if sid in c and "preOracleMaster" in c][0]
                self.assertIn(home + "/bin/sqlplus", command, name)
            for command in subprocess.commands():
                if "timeoutDaemon" in command:
                    self.assertIn("/usr/bin/su - oracle -c", command, name)

    def test_get_su_path(self):
        cases = [
            # name, existing paths, expected su
            ("/usr/bin/su preferred", ["/usr/bin/su", "/bin/su"],
             "/usr/bin/su"),
            ("/bin/su", ["/bin/su"], "/bin/su"),
            ("falls back to PATH", [], "su"),
        ]
        for name, files, expected in cases:
            self._patch(files)
            self.assertEqual(expected, self._workload().getSuPath(), name)


if __name__ == "__main__":
    unittest.main()
