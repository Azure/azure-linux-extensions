"""Tests for main/handle_host_daemon.py."""

import datetime as real_datetime
import json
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


def _no_getpwuid(uid):
    raise AttributeError("pwd.getpwuid is Linux-only; run this test on Linux")


with linux_only_module_stubs():
    if sys.platform == "win32":
        sys.modules["pwd"].getpwuid = _no_getpwuid
    import handle_host_daemon as hhd

PY2 = sys.version_info[0] == 2
CONF_FILE = "/etc/azure/vmbackup.conf"
T0 = real_datetime.datetime(2026, 1, 1, 12, 0, 0)
ORIGINAL_PRINT_FROM_THREAD = hhd.print_from_thread


class _namespace(object):
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _Sink(object):
    def write(self, text):
        pass

    def flush(self):
        pass


class _Stop(Exception):
    pass


class _Handler(hhd.Handler):
    """A Handler that records log calls instead of writing log files (backlog 66)."""

    def __init__(self, config=None):
        self.config = config or {}
        self.logs = []

    def log(self, message, level="Info"):
        self.logs.append((message, level))

    def get_intvalue_from_configfile(self, key, default):
        return self.config.get(key, default)

    def text(self):
        return "\n".join(str(m) for m, _ in self.logs)


class _Proc(object):
    """A child process: poll() walks `polls` and sticks on the last value."""

    def __init__(self, polls=(None,), returncode=0, lines=()):
        self.polls = list(polls)
        self.returncode = returncode
        self.signals = []
        self.closed = False
        self.stdout = self
        self.lines = [l.encode("utf-8") if not PY2 else l for l in lines] + [b"" if not PY2 else ""]

    def poll(self):
        return self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]

    def send_signal(self, sig):
        self.signals.append(sig)

    def readline(self):
        return self.lines.pop(0) if len(self.lines) > 1 else self.lines[0]

    def close(self):
        self.closed = True


class _Subprocess(object):
    """Fake subprocess: check_output answers come from `outputs`, keyed by argv[0]."""

    PIPE = -1

    def __init__(self, outputs=None):
        self.outputs = outputs or {}
        self.popen = []
        self.check = []

    def Popen(self, args, stdin=None, stdout=None):
        self.popen.append(args)
        return _Proc()

    def check_output(self, args, stdin=None):
        self.check.append(args)
        out = self.outputs[args[0]]
        if isinstance(out, Exception):
            raise out
        if callable(out):
            out = out(args)
        return out.encode("utf-8")


class _Clock(object):
    def __init__(self, times):
        self.times = list(times)

    def utcnow(self):
        return self.times.pop(0) if self.times else T0


def _config_class(text):
    base = hhd.ConfigParsers.ConfigParser

    class _Config(base):
        def read(self, path):
            if isinstance(text, Exception):
                raise text
            if hasattr(self, "read_string"):
                self.read_string(text)
            else:
                import io
                self.readfp(io.BytesIO(text))
            return [path]
    return _Config


class HostDaemonTestBase(unittest.TestCase):
    def setUp(self):
        patch_attr(self, sys, "stdout", _Sink())
        self.thread_prints = []
        patch_attr(self, hhd, "print_from_thread", self.thread_prints.append)
        self.handler = _Handler()

    def patch(self, name, value, obj=hhd):
        patch_attr(self, obj, name, value)
        return value

    def request(self, **data):
        data.setdefault("snapshotId", "snap1")
        return hhd.SnapshotRequest(self.handler, data)


class HandlerTest(HostDaemonTestBase):
    def setUp(self):
        super(HandlerTest, self).setUp()
        self.cwd = os.getcwd()
        self.tmp = tempfile.mkdtemp()
        os.chdir(self.tmp)
        self.addCleanup(shutil.rmtree, self.tmp)
        self.addCleanup(os.chdir, self.cwd)

    def make_handler(self, env):
        if env is not None:
            with open("HandlerEnvironment.json", "w") as f:
                f.write(json.dumps(env))
        errors = []
        h = hhd.Handler(lambda m: None, errors.append, "VMSnapshotLinux")
        return h, errors

    def test_handler_env_and_config(self):
        env = {"name": "Ext", "version": 1.5,
               "handlerEnvironment": {"configFolder": "/cfg", "logFolder": "/logs"}}
        cases = [
            # name, HandlerEnvironment.json content, errors expected, context name
            ("no environment file", None, True, "VMSnapshotLinux"),
            ("environment object", env, False, "Ext"),
            ("environment list", [env], False, "Ext"),
        ]
        for name, content, error, ctx_name in cases:
            if os.path.exists("HandlerEnvironment.json"):
                os.remove("HandlerEnvironment.json")
            h, errors = self.make_handler(content)
            self.assertEqual(ctx_name, h._context._name, name)
            if error:
                self.assertEqual(1, len(errors), name)
                self.assertIn("Unable to locate ./HandlerEnvironment.json", errors[0], name)
                self.assertFalse(hasattr(h, "logging_file"), name)
                continue
            self.assertEqual([], errors, name)
            self.assertEqual(("1.5", "/cfg", "/logs"), (h._context._version, h._context._config_dir,
                                                         h._context.log_dir), name)
            self.assertEqual(os.path.join("/logs", "host_based_extension.log"), h.logging_file, name)
            self.assertEqual("[Ext-1.5]", h._get_log_prefix(), name)

        handler, _ = self.make_handler(env)
        real_exists = os.path.exists
        conf_cases = [
            # name, config text (None = no file), str value, int value
            ("no config file", None, "dflt", 60),
            ("option missing", "[SnapshotThread]\nother = 1\n", "dflt", 60),
            ("empty value", "[SnapshotThread]\ntimeout =\n", "dflt", 60),
            ("value set", "[SnapshotThread]\ntimeout = 30\n", "30", 30),
            ("not a number", "[SnapshotThread]\ntimeout = abc\n", "abc", 60),
            ("unreadable config", IOError("denied"), "dflt", 60),
        ]
        for name, text, str_value, int_value in conf_cases:
            self.patch("exists", lambda p, t=text: t is not None if p == CONF_FILE else real_exists(p), os.path)
            self.patch("ConfigParsers", _namespace(ConfigParser=_config_class(text)))
            self.assertEqual(str_value, handler.get_strvalue_from_configfile("timeout", "dflt"), name)
            self.assertEqual(int_value, handler.get_intvalue_from_configfile("timeout", "60"), name)

        self.patch("ConfigParsers", _namespace(ConfigParser=_config_class("[SnapshotThread]\nWriteLog = False\n")))
        self.patch("exists", lambda p: p == CONF_FILE or real_exists(p), os.path)
        handler.log("hello")
        handler.log(" world")
        self.assertEqual("hello world", handler.log_message)


class FreezeHandlerTest(HostDaemonTestBase):
    def test_freeze_handler(self):
        fh = hhd.FreezeHandler(self.handler)
        fh.sigusr1_handler(None, None)
        self.assertEqual(1, fh.sig_handle)
        fh.reset_signals()
        self.assertEqual((0, None), (fh.sig_handle, fh.child))
        for name, child, sig in [("no child", None, 0), ("child running", _Proc(polls=[None]), 0),
                                 ("child exited", _Proc(polls=[0]), 2)]:
            fh.reset_signals()
            fh.child = child
            fh.sigchld_handler(None, None)
            self.assertEqual(sig, fh.sig_handle, name)

        threads = []
        self.patch("threading", _namespace(Thread=lambda target, args: threads.append((target, args)) or
                                           _namespace(start=lambda: None)))
        cases = [
            # name, SafeFreezeWaitInSeconds, sleeps before the signal (None = never), result, sleeps
            ("signal before loop", 10, 0, 1, 0),
            ("signal after two waits", 10, 2, 1, 2),
            ("binary failed", 10, 1, 2, 1),
            ("timeout", 6, None, 0, 3),
            ("default wait", None, None, 0, 33),
        ]
        for name, wait, signal_after, result, sleeps in cases:
            handler = _Handler({} if wait is None else {"SafeFreezeWaitInSeconds": wait})
            fh = hhd.FreezeHandler(handler)
            slept = []

            def sleep(seconds, fh=fh, slept=slept, signal_after=signal_after, result=result):
                slept.append(seconds)
                if len(slept) == signal_after:
                    fh.sig_handle = result
            self.patch("time", _namespace(sleep=sleep))
            if signal_after == 0:
                fh.sig_handle = result
            self.assertEqual(result, fh.startproc(["sf", "30", "/"]), name)
            self.assertEqual([2] * sleeps, slept, name)
            self.assertEqual((hhd.thread_for_binary, [fh, ["sf", "30", "/"]]), threads[-1], name)

        registered = []
        self.patch("signal", _namespace(SIGUSR1="usr1", SIGCHLD="chld",
                                        signal=lambda sig, fn: registered.append((sig, fn))))
        fh.signal_receiver()
        self.assertEqual([("usr1", fh.sigusr1_handler), ("chld", fh.sigchld_handler)], registered)

        sub = self.patch("subprocess", _Subprocess())
        self.patch("time", _namespace(sleep=lambda s: None))
        hhd.thread_for_binary(fh, ["sf", "30"])
        self.assertEqual([["sf", "30"]], sub.popen)
        self.assertIsInstance(fh.child, _Proc)

        written = []
        self.patch("os", _namespace(write=lambda fd, data: written.append((fd, data))))
        self.patch("stdout", _namespace(fileno=lambda: 7), sys)
        ORIGINAL_PRINT_FROM_THREAD("hi\n")
        self.assertEqual([(7, b"hi\n")], written)


class SnapshotRequestTest(HostDaemonTestBase):
    def test_snapshot_request_init(self):
        # Invalid requests and extensionSettings are left out: they raise TypeError or KeyError (backlog 68).
        r = self.request(luns=[0, 1])
        self.assertEqual(("snap1", [0, 1], self.handler), (r.snapshotId, r.luns, r.handler))
        self.assertIs(self.handler, r.freeze_handler.handler)
        self.assertFalse(r.freeze_safe_active)
        r = self.request(luns="0,1")
        self.assertFalse(hasattr(r, "luns"))

    def test_device_discovery(self):
        r = self.request()
        sub = self.patch("subprocess", _Subprocess({"grep": "sda\nsdb\n\nnvme0n1\n", "awk": "/mnt/resource\n"}))
        self.patch("is_usb", lambda device: device == "/dev/sdb", r)
        self.assertEqual(["sda", "nvme0n1"], r.get_block_devices())
        self.assertEqual([["lsblk", "-dnl", "-o", "NAME"]], sub.popen)
        self.assertEqual(["grep", "-E", "(sd|nvme)"], sub.check[-1])

        # A USB disk isn't detected: the grep output ends with a newline (backlog 70).
        sub = self.patch("subprocess", _Subprocess({"grep": "ID_BUS=scsi\n"}))
        self.assertFalse(hhd.SnapshotRequest.is_usb(r, "/dev/sda"))
        self.assertEqual([["udevadm", "info", "/dev/sda", "--query=property"]], sub.popen)

        gen2 = hhd.GEN2_DEVICE_ID
        base = hhd.STORAGE_DEVICE_PATH
        cases = [
            # name, storage path exists, {vmbus: guid or error}, {vmbus: os.walk output}, device
            ("no vmbus devices", False, {}, {}, None),
            ("gen1 resource disk", True, {"vm0": "11111111-2222", "vm1": "00000000-0001-aaaa"},
             {"vm1": [(base + "vm1/host1/target/1:0:0:0/block", ["sdb"], [])]}, "sdb"),
            ("gen2 lun 1", True, {"vm2": gen2},
             {"vm2": [(base + "vm2/host0/0:0:0:0/block", ["sda"], []),
                      (base + "vm2/host0/0:0:0:1/block", ["sdb"], [])]}, "sdb"),
            ("older distro", True, {"vm1": "00000000-0001-aaaa"},
             {"vm1": [(base + "vm1/host1", ["power", "port:0", "block:sdc"], [])]}, "sdc"),
            ("no match", True, {"vm1": "00000000-0001-aaaa", "vm2": gen2},
             {"vm1": [(base + "vm1/host1", ["power"], [])], "vm2": [(base + "vm2/host0/0:0:0:0/block", ["sda"], [])]},
             None),
            ("unreadable device id", True, {"vm1": IOError("denied")}, {}, None),
        ]
        for name, exists, guids, walks, device in cases:
            def read_file(filepath, guids=guids):
                value = guids[filepath.split("/")[-2]]
                if isinstance(value, Exception):
                    raise value
                return "{" + value + "}\n"
            self.patch("read_file", read_file)
            self.patch("os", _namespace(
                path=_namespace(exists=lambda p, e=exists: e and p == base, join=lambda *a: "/".join(a)),
                listdir=lambda p, g=guids: sorted(g),
                walk=lambda p, w=walks: iter(w[p[len(base):]])))
            self.assertEqual(device, hhd.SnapshotRequest.search_for_resource_disk(
                gen1_device_prefix="00000000-0001", gen2_device_id=gen2), name)

        searches = []
        self.patch("search_for_resource_disk", lambda **kw: searches.append(kw) or "sdb", r)
        self.assertEqual("sdb", r.device_for_ide_port())
        self.assertEqual([{"gen1_device_prefix": "00000000-0001", "gen2_device_id": gen2}], searches)

        # The "no device" path is left out: it logs with too many arguments (backlog 72).
        cases = [
            # name, option, awk output or error, result
            ("partition only", 0, "", "sdb1"),
            ("mounted", 1, "/mnt/resource\n/mnt/other\n", "/mnt/resource"),
            ("not mounted", 1, "\n", None),
            ("lookup fails", 1, OSError("no awk"), None),
        ]
        for name, option, awk, result in cases:
            sub = self.patch("subprocess", _Subprocess({"awk": awk}))
            self.handler.logs = []
            self.assertEqual(result, r.get_resource_disk_mount_point(option), name)
            if option:
                self.assertEqual([["grep", "-E", "^/dev/sdb1", "/proc/mounts"]], sub.popen, name)
            self.assertEqual(isinstance(awk, Exception), "unexpected error occured" in self.handler.text(), name)

    def test_get_mounts(self):
        r = self.request()
        lines = ("/dev/sda1 on / type ext4\n/dev/sdb1 /mnt/resource\n/dev/sdc1 /data\n/dev/sdd1 /usb\n"
                 "garbage\n/dev/sda2 /a extra\n\n")
        disks = {"/dev/sda1": "sda\n", "/dev/sdb1": "sdb\n", "/dev/sdc1": " sdc\n", "/dev/sdd1": "sdd"}
        cases = [
            # name, resource disk mount, awk output, mounts
            ("resource disk skipped", "/mnt/resource", "/dev/sda1 /\n/dev/sdb1 /mnt/resource\n", ["/"]),
            ("no resource disk", None, "/dev/sda1 /\n/dev/sdb1 /mnt/resource\n", ["/", "/mnt/resource"]),
            ("disk not in block list", None, "/dev/sdc1 /data\n/dev/sdd1 /usb\n", ["/data"]),
            ("malformed lines", None, lines.split("\n", 2)[2] + "\n", ["/data"]),
            ("nothing mounted", None, "", []),
        ]
        for name, resource, awk, mounts in cases:
            sub = self.patch("subprocess", _Subprocess({"awk": awk, "lsblk": lambda args: disks[args[-1]]}))
            self.patch("get_resource_disk_mount_point", lambda: resource, r)
            self.patch("get_block_devices", lambda: ["sda", "sdb", "sdc"], r)
            self.assertEqual(mounts, r.get_mounts(), name)
            self.assertEqual([["mount", "-l"], ["grep", "-E", "(ext4|ext3|btrfs|xfs)"]], sub.popen, name)

        self.patch("subprocess", _Subprocess({"awk": OSError("no awk")}))
        self.assertRaises(Exception, r.get_mounts)
        self.assertIn("[SnapshotRequest.get_mounts] -> Unexpected error: no awk", self.handler.text())

    def test_safefreeze_path(self):
        r = self.request()
        x64 = os.path.join(os.getcwd(), os.path.dirname(hhd.__file__), "safefreeze/bin/safefreeze")
        # The arm64 path is relative to the wrong folder (backlog 71); only the binary choice is checked.
        for machine, arm in [("x86_64", False), ("aarch64", True), ("arm64", True)]:
            self.patch("uname", lambda m=machine: _Uname(m), os)
            path = r.safefreeze_path()
            if arm:
                self.assertTrue(path.endswith("safefreezeArm64/bin/safefreeze"), machine)
            else:
                self.assertEqual(x64, path, machine)


class _Uname(tuple):
    def __new__(cls, machine):
        value = tuple.__new__(cls, ("Linux", "host", "5.0", "#1", machine))
        value.machine = machine
        return value


class FreezeThawTest(HostDaemonTestBase):
    def test_freeze_and_thaw(self):
        r = self.request()
        binary_logs = []
        self.patch("log_binary_output", lambda: binary_logs.append(1), r)
        self.patch("signal_receiver", lambda: None, r.freeze_handler)
        cases = [
            # name, sig_handle, child, errors, error codes, timed out, binary output logged
            ("frozen", 1, _Proc(), [], [], False, False),
            ("timed out", 0, None, ["freeze timed-out"], ["FREEZE_TIMED_OUT"], True, False),
            ("timed out with child", 0, _Proc(), ["freeze timed-out"], ["FREEZE_TIMED_OUT"], True, True),
            ("incomplete freeze", 2, _Proc(), ["freeze failed for some mount"], ["INCOMPLETE_FREEZE"], False, True),
        ]
        for name, sig, child, errors, codes, timedout, logged in cases:
            del binary_logs[:]

            def startproc(args, child=child, sig=sig):
                r.freeze_handler.child = child
                return sig
            self.patch("startproc", startproc, r.freeze_handler)
            self.assertEqual((errors, codes, timedout), r.freeze_safe(["sf"]), name)
            self.assertEqual(logged, bool(binary_logs), name)
            self.assertTrue(hasattr(r, "freeze_start_time"), name)

        def broken_startproc(args):
            raise ValueError("boom")
        self.patch("startproc", broken_startproc, r.freeze_handler)
        errors, codes, timedout = r.freeze_safe(["sf"])
        self.assertEqual((["UNEXPECTED_FREEZE_EXC"], False), (codes, timedout))
        self.assertTrue(errors[0].startswith("freeze failed for some mount with exception, Exception boom"))

        sleeps = []
        self.patch("time", _namespace(sleep=sleeps.append))
        self.patch("signal", _namespace(SIGUSR1="usr1"))
        cases = [
            # name, freeze active, child, errors, unable to sleep, signals sent, binary output logged
            ("not frozen", False, _Proc(), [], False, [], False),
            ("no child", True, None, ["snapshot result inconsistent"], False, None, False),
            ("thawed", True, _Proc(polls=[None, None, 0], returncode=0), [], False, ["usr1"], True),
            ("thaw fails", True, _Proc(polls=[None, 1], returncode=1),
             ["[SnapshotRequest.thaw_safe] -> snapshot result inconsistent as child returns with failure"],
             False, ["usr1"], True),
            ("binary could not sleep", True, _Proc(polls=[2], returncode=2),
             ["[SnapshotRequest.thaw_safe] -> Unable to execute sleep"], True, [], True),
            ("binary already exited", True, _Proc(polls=[1], returncode=1),
             ["[SnapshotRequest.thaw_safe] -> snapshot result inconsistent"], False, [], True),
        ]
        for name, active, child, errors, unable, signals, logged in cases:
            del binary_logs[:]
            del sleeps[:]
            r.freeze_safe_active = active
            r.freeze_handler.child = child
            self.assertEqual((errors, unable), r.thaw_safe(), name)
            if child is not None:
                self.assertEqual(signals, child.signals, name)
            self.assertEqual(logged, bool(binary_logs), name)
            self.assertEqual([1] if name == "thawed" else [], sleeps, name)
            self.assertTrue(hasattr(r, "freeze_end_time"), name)

        child = _Proc(lines=["line one\n", "line two\n"])
        r.freeze_handler.child = child
        self.handler.logs = []
        hhd.SnapshotRequest.log_binary_output(r)
        self.assertEqual([("line one", True), ("line two", True)], self.handler.logs)

        # "Nothing to freeze" is left out: freeze_mounts returns False instead of a tuple (backlog 67).
        self.handler.config = {"timeout": 30}
        self.patch("safefreeze_path", lambda: "sf", r)
        self.patch("get_mounts", lambda: ["/", "/data"], r)
        cases = [
            # name, freeze_safe result, freeze_mounts result, frozen
            ("frozen", ([], [], False), ([], []), True),
            ("freeze failed", (["freeze failed for some mount"], ["INCOMPLETE_FREEZE"], False),
             (["freeze failed for some mount"], ["INCOMPLETE_FREEZE"]), False),
        ]
        for name, freeze_result, result, frozen in cases:
            calls = []
            r.freeze_safe_active = False
            self.patch("freeze_safe", lambda args, fr=freeze_result: calls.append(args) or fr, r)
            self.assertEqual(result, r.freeze_mounts(), name)
            self.assertEqual([["sf", "30", "/", "/data"]], calls, name)
            self.assertEqual(frozen, r.freeze_safe_active, name)

        def broken_mounts():
            raise ValueError("no mounts")
        self.patch("get_mounts", broken_mounts, r)
        r.freeze_safe_active = False
        self.assertEqual(([], []), r.freeze_mounts())
        self.assertFalse(r.freeze_safe_active)
        self.assertIn("[SnapshotRequest.freeze_mounts] -> unexpected error occured: no mounts", self.handler.text())


class _Request(object):
    def __init__(self, responses):
        self.responses = list(responses)
        self.opened = []

    def Request(self, url, headers):
        return _namespace(url=url, headers=headers)

    def urlopen(self, req, timeout=None, data=None):
        self.opened.append((req, timeout, data))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        status, body = response
        return _namespace(status=status, read=lambda: body)


def _http_error(code):
    return hhd.HTTPError("http://168.63.129.16", code, "error %d" % code, {}, None)


class XdisksvcTest(HostDaemonTestBase):
    def test_xdisksvc_calls(self):
        r = self.request()
        base = {"snapshotId": "snap1", "errMsg": ""}
        failed = dict(base, errMsg="freeze timed-out", error={"code": "FREEZE_TIMED_OUT", "message": "freeze timed-out"})
        cases = [
            # name, call, args, response, errors, payload sent, url type
            ("start", "start_snapshot", {}, (200, b""), [], base, "startsnapshot"),
            ("start with error", "start_snapshot", {"error_code": "FREEZE_TIMED_OUT", "error_message": "freeze timed-out"},
             (200, b""), [], failed, "startsnapshot"),
            ("start with bad error values", "start_snapshot", {"error_code": 5, "error_message": None}, (200, b""), [],
             dict(base, error={"code": "", "message": ""}), "startsnapshot"),
            ("start unexpected status", "start_snapshot", {}, (500, b"oops"), ["STARTSNAP_UNEXPECTED_STATUS_500"],
             base, "startsnapshot"),
            ("start http error", "start_snapshot", {}, _http_error(503), ["STARTSNAP_HTTP_ERR"], base, "startsnapshot"),
            ("start fails", "start_snapshot", {}, ValueError("down"), ["STARTSNAP_UNEXPECTED_EXC"], base,
             "startsnapshot"),
            ("end", "end_snapshot", {"payload": failed}, (200, b""), [], failed, "publishsnapshot"),
            ("end unexpected status", "end_snapshot", {"payload": base}, (202, b""), ["ENDSNAP_UNEXPECTED_STATUS_202"],
             base, "publishsnapshot"),
            ("end http error", "end_snapshot", {"payload": base}, _http_error(409), ["ENDSNAP_UNEXPECTED_STATUS_409"],
             base, "publishsnapshot"),
            ("end fails", "end_snapshot", {"payload": base}, ValueError("down"), ["ENDSNAP_UNEXPECTED_EXC"], base,
             "publishsnapshot"),
        ]
        for name, call, args, response, errors, payload, kind in cases:
            req = self.patch("request", _Request([response]))
            self.assertEqual(errors, getattr(r, call)(**args), name)
            sent, timeout, data = req.opened[0]
            self.assertEqual("http://168.63.129.16/machine/plugins?comp=xdisksvc&type=" + kind, sent.url, name)
            self.assertEqual(10, timeout, name)
            self.assertEqual(payload, json.loads(data if PY2 else data.decode("utf-8")), name)
            self.assertTrue(sent.headers["Content-Type"].startswith("application/json"), name)
            if not PY2:
                self.assertEqual(len(data), sent.headers["Content-Length"], name)

        cases = [
            # name, response, result
            ("request found", (200, b'{"snapshotId": "s9"}'), {"statusCode": 200, "data": {"snapshotId": "s9"}}),
            ("unexpected status", (204, b""), {"statusCode": 204, "data": {}}),
            ("no request", _http_error(404), {"statusCode": 404, "data": {}}),
            ("request fails", ValueError("down"), {"statusCode": 0, "data": {}}),
        ]
        for name, response, result in cases:
            req = self.patch("request", _Request([response]))
            self.handler.logs = []
            self.assertEqual(result, hhd.get_snapshot_requests(self.handler), name)
            self.assertEqual(("http://168.63.129.16/machine/plugins?comp=xdisksvc&type=checkforsnapshot", 10, None),
                             req.opened[0], name)
            self.assertEqual(isinstance(response, ValueError), bool(self.handler.logs), name)


class TakeSnapshotTest(HostDaemonTestBase):
    def test_take_snapshot(self):
        frozen = ([], [])
        timed_out = (["freeze timed-out"], ["FREEZE_TIMED_OUT"])
        later = lambda seconds: T0 + real_datetime.timedelta(seconds=seconds)
        cases = [
            # name, freeze_mounts result, startsnapshot errors, clock, start_snapshot kwargs, error sent
            ("app consistent", frozen, [], [T0, later(2)], {}, None),
            ("too slow", frozen, [], [T0, later(10)], {}, (None, None)),
            ("freeze and start fail", timed_out, ["STARTSNAP_HTTP_ERR"], [T0],
             {"error_code": "FREEZE_TIMED_OUT", "error_message": "freeze timed-out"},
             ("STARTSNAP_HTTP_ERR", "STARTSNAP_HTTP_ERR")),
            ("start fails", frozen, ["STARTSNAP_UNEXPECTED_EXC"], [T0, later(1)], {},
             ("STARTSNAP_UNEXPECTED_EXC", "STARTSNAP_UNEXPECTED_EXC")),
            ("freeze raises", ValueError("boom"), None, [T0], None, ("UNEXPECTED_SNAPSHOT_EXC", "boom")),
        ]
        # Freeze failing while startsnapshot succeeds is left out: publishsnapshot is never sent (backlog 67).
        for name, freeze, start_errors, clock, start_args, error in cases:
            if PY2 and start_errors == []:
                continue  # datetime.timestamp() doesn't exist on Python 2 (backlog 69).
            r = self.request()
            calls = []

            def freeze_mounts(freeze=freeze):
                if isinstance(freeze, Exception):
                    raise freeze
                return freeze
            self.patch("freeze_mounts", freeze_mounts, r)
            self.patch("start_snapshot", lambda **kw: calls.append(("start", kw)) or start_errors, r)
            self.patch("thaw_safe", lambda: calls.append(("thaw",)), r)
            self.patch("end_snapshot", lambda body: calls.append(("end", body)), r)
            self.patch("datetime", _Clock(clock))
            r.take_snapshot()
            body = {"snapshotId": "snap1", "errMsg": ""}
            if error:
                body = dict(body, errMsg=error[1], error={"code": error[0], "message": error[1]})
            expected = [("thaw",), ("end", body)]
            if start_args is not None:
                expected.insert(0, ("start", start_args))
            self.assertEqual(expected, calls, name)


class MainTest(HostDaemonTestBase):
    def test_take_new_snapshot_and_main(self):
        taken = []
        self.patch("take_snapshot", lambda self: taken.append(self.snapshotId), hhd.SnapshotRequest)
        hhd.take_new_snapshot(self.handler, {"snapshotId": "s1"})
        self.assertEqual(["s1"], taken)
        # Invalid data raises TypeError instead of InvalidSnapshotRequestInitError (backlog 68); only "no snapshot"
        # is checked.
        hhd.take_new_snapshot(self.handler, {})
        self.assertEqual(["s1"], taken)

        self.handler.logs = []
        results = [{"statusCode": 200, "data": {"snapshotId": "s2"}}, {"statusCode": 404, "data": {}},
                   {"statusCode": 500, "data": {}}, ValueError("boom")]
        snapshots = []
        sleeps = []
        loggers = []

        def get_requests(handler):
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        def sleep(seconds):
            sleeps.append(seconds)
            if not results:
                raise _Stop()
        self.patch("HandlerUtil", _namespace(waagent=_namespace(
            LoggerInit=lambda *a: loggers.append(a), Log="log", Error="error")))
        self.patch("Handler", lambda log, error, name: self.handler if (log, error) == ("log", "error") else None)
        self.patch("get_snapshot_requests", get_requests)
        self.patch("take_new_snapshot", lambda handler, data: snapshots.append((handler, data)))
        clock = [1000.0, 1010.0, 1100.0, 1350.0, 1600.0]
        self.patch("time", _namespace(time=lambda: clock.pop(0), sleep=sleep))
        self.assertRaises(_Stop, hhd.main)
        self.assertEqual([("/dev/console", "/dev/stdout")], loggers)
        self.assertEqual([(self.handler, {"snapshotId": "s2"})], snapshots)
        self.assertEqual([290.0, 200.0, 250.0, 300.0], sleeps)
        self.assertEqual(["[main] -> no new snapshot requests at this time", "[main] -> invalid response code: ",
                          "[main] -> Unexpected expcetion occured"], [m for m, _ in self.handler.logs])
        self.assertEqual([500], [lv for m, lv in self.handler.logs if m.startswith("[main] -> invalid")])


if __name__ == "__main__":
    unittest.main()
