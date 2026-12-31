"""Tests for main/fsfreezer.py."""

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
    import fsfreezer as fs_module
    from common import CommonVariables

X64_BINARY = "safefreeze/bin/safefreeze"
ARM64_BINARY = "safefreezeArm64/bin/safefreeze"
LOCK_DIRS = ["/etc/azure", "/etc/azure/MicrosoftRecoverySvcsSafeFreezeLock"]
LOCK_FILE = "/etc/azure/MicrosoftRecoverySvcsSafeFreezeLock/SafeFreezeLockFile"


class _Logger(object):
    def __init__(self):
        self.local_flags = []

    def log(self, *args, **kwargs):
        pass

    def enforce_local_flag(self, value):
        self.local_flags.append(value)


class _HUtil(object):
    def __init__(self, mounts_to_skip="", wait_seconds=66):
        self.mounts_to_skip = mounts_to_skip
        self.wait_seconds = wait_seconds

    def get_strvalue_from_configfile(self, key, default):
        return self.mounts_to_skip

    def get_intvalue_from_configfile(self, key, default):
        return self.wait_seconds


class _Mount(object):
    def __init__(self, mount_point, fstype="xfs", mount_type="disk"):
        self.mount_point = mount_point
        self.fstype = fstype
        self.type = mount_type


class _FakeOs(object):
    """Replaces the os module: tracks directories, lock-file removal and uname."""

    def __init__(self, uname=("Linux", "vm", "5.15", "#1", "x86_64"), remove_error=None):
        self._uname = uname
        self.remove_error = remove_error
        self.dirs = set()
        self.made = []
        self.removed = []
        self.checked = []
        fake = self

        class _Path(object):
            def __getattr__(self, name):
                return getattr(os.path, name)

            def isdir(self, path):
                return path in fake.dirs

            def exists(self, path):
                fake.checked.append(path.replace("\\", "/"))
                return True

        self.path = _Path()

    def __getattr__(self, name):
        return getattr(os, name)

    def uname(self):
        if isinstance(self._uname, Exception):
            raise self._uname
        return self._uname

    def mkdir(self, path):
        self.made.append(path)
        self.dirs.add(path)

    def remove(self, path):
        self.removed.append(path)
        if self.remove_error is not None:
            raise self.remove_error


class _FakeFcntl(object):
    LOCK_EX, LOCK_NB, LOCK_UN = 2, 4, 8

    def __init__(self, lock_error=None, unlock_error=None):
        self.lock_error = lock_error
        self.unlock_error = unlock_error
        self.calls = []

    def lockf(self, lock_file, operation):
        self.calls.append(operation)
        error = self.unlock_error if operation == self.LOCK_UN else self.lock_error
        if error is not None:
            raise error


class _File(object):
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _FakeTime(object):
    def __init__(self, on_sleep=None):
        self.sleeps = []
        self.on_sleep = on_sleep

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        if self.on_sleep is not None:
            self.on_sleep(seconds)


class _FakeSignal(object):
    SIGUSR1, SIGCHLD = 10, 17

    def __init__(self):
        self.handlers = {}

    def signal(self, signum, handler):
        self.handlers[signum] = handler


class _Thread(object):
    def __init__(self, target, args):
        self.target = target
        self.args = args

    def start(self):
        self.target(*self.args)


class _FakeThreading(object):
    Thread = _Thread


class _Child(object):
    """A safefreeze process: poll() walks `polls` and sticks on the last value."""

    def __init__(self, polls=(None,), output=(), returncode=None):
        self.polls = list(polls)
        self.returncode = returncode
        self.stdout = self
        self.lines = list(output) + [b""]
        self.signals = []

    def poll(self):
        value = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
        if value is not None:
            self.returncode = value
        return value

    def readline(self):
        return self.lines.pop(0)

    def send_signal(self, signum):
        self.signals.append(signum)


class _FakeSubprocess(object):
    PIPE = -1

    def __init__(self):
        self.started = []

    def Popen(self, args, stdout=None):
        self.started.append(args)
        return _Child()


class FsFreezerTests(unittest.TestCase):

    def _make(self, machine="x86_64", fake_os=None, mounts=(), hutil=None):
        self.logger = _Logger()
        self.os = fake_os or _FakeOs()
        patch_attr(self, fs_module, "os", self.os)
        patch_attr(self, fs_module, "platform", type("P", (), {"machine": staticmethod(lambda: machine)}))

        def make_mounts(patching, logger):
            if isinstance(mounts, Exception):
                raise mounts
            return type("M", (), {"mounts": list(mounts)})()

        patch_attr(self, fs_module, "Mounts", make_mounts)
        patch_attr(self, fs_module, "ResourceDiskUtil", lambda patching, logger: type(
            "R", (), {"get_resource_disk_mount_point": lambda self: "/mnt"})())
        return fs_module.FsFreezer(patching=None, logger=self.logger, hutil=hutil or _HUtil())

    def test_init_picks_binary(self):
        arm_uname = ("Linux", "vm", "5.15", "#1", "arm64")
        # (case, platform.machine, os.uname, Mounts result, binary, has mounts)
        cases = [
            ("x64", "x86_64", None, (), X64_BINARY, True),
            ("aarch64 from platform", "aarch64", None, (), ARM64_BINARY, True),
            ("arm64 from uname", "", arm_uname, (), ARM64_BINARY, True),
            ("uname fails", "x86_64", AttributeError("uname"), (), X64_BINARY, True),
            ("mounts fail", "x86_64", None, RuntimeError("mount"), X64_BINARY, False),
        ]
        for case, machine, uname, mounts, binary, has_mounts in cases:
            fake_os = _FakeOs(uname=uname) if uname is not None else _FakeOs()
            freezer = self._make(machine=machine, fake_os=fake_os, mounts=mounts)
            self.assertEqual((binary, True, has_mounts, "/mnt"),
                             (freezer.safeFreezeFolderPath, freezer.file_exists,
                              freezer.mounts is not None, freezer.resource_disk_mount_point), case)
            self.assertTrue(fake_os.checked[-1].endswith("/" + binary), case)

    def test_should_skip(self):
        freezer = self._make()
        # (case, mount, skipped)
        cases = [
            ("resource disk", _Mount("/mnt", "ext4"), True),
            ("data disk", _Mount("/data", "xfs"), False),
            ("loop device", _Mount("/snap/core", "ext4", "loop"), True),
            ("network share", _Mount("/share", "nfs"), True),
        ]
        for case, mount, skipped in cases:
            self.assertEqual(skipped, freezer.should_skip(mount), case)

    def _freeze(self, freezer, sig_handle=1, child=None, fcntl=None, open_error=None):
        """Run freeze_safe with startproc replaced; returns (result, timedout, started args)."""
        self.fcntl = fcntl or _FakeFcntl()
        self.time = _FakeTime()
        patch_attr(self, fs_module, "fcntl", self.fcntl)
        patch_attr(self, fs_module, "time", self.time)
        patch_attr(self, fs_module, "signal", _FakeSignal())
        self.opened = []

        def fake_open(path, mode):
            self.opened.append(path)
            if open_error is not None:
                raise open_error
            return _File()

        patch_attr(self, fs_module, "open", fake_open)
        started = []

        def startproc(args):
            started.append(args)
            freezer.freeze_handler.child = child
            return sig_handle

        freezer.freeze_handler.startproc = startproc
        result, timedout = freezer.freeze_safe(30)
        return result, timedout, started

    def test_freeze_safe_mount_args(self):
        mounts = [_Mount("/", "xfs"), _Mount("/data", "ext4"), _Mount("/mnt", "ext4"),
                  _Mount("/boot/efi", "vfat"), _Mount("/skipme", "xfs")]
        # (case, mounts, MountsToSkip, mount args given to the binary or None, local logging flag)
        cases = [
            ("freezable mounts, root last", mounts, "/skipme,/other", ["/data", "/"], [False]),
            ("root not freezable", [_Mount("/", "overlay"), _Mount("/data", "xfs")], "", ["/data"], [False]),
            ("nothing to freeze", [_Mount("/boot/efi", "vfat")], "", None, []),
            ("skip list of / keeps logging local", [_Mount("/", "xfs")], "/", ["/"], [True]),
        ]
        for case, case_mounts, skip, expected, flags in cases:
            freezer = self._make(mounts=case_mounts, hutil=_HUtil(mounts_to_skip=skip))
            result, timedout, started = self._freeze(freezer)
            self.assertEqual(([], False, flags), (result.errors, timedout, self.logger.local_flags), case)
            if expected is None:
                self.assertEqual([], started, case)
            else:
                args = started[0]
                self.assertTrue(args[0].replace("\\", "/").endswith(X64_BINARY), case)
                self.assertEqual(["30"] + expected, args[1:], case)

        freezer = self._make(mounts=RuntimeError("mount"))
        result, _, started = self._freeze(freezer)
        self.assertEqual(([], 1), (started, len(result.errors)), "mounts missing")
        self.assertIn("freeze failed for some mount with exception", str(result), "mounts missing")

    def test_freeze_safe_results(self):
        held = OSError(11, "Resource temporarily unavailable")
        retry_sleeps = [1, 1, 1, 1, 30, 1]
        # (case, sig_handle, child, lockf error, open error, errors, timedout, sleeps, lock taken)
        cases = [
            ("frozen", 1, None, None, None, [], False, [], True),
            ("timed out", 0, _Child(output=[b"still freezing\n"]), None, None,
             ["freeze timed-out"], True, [], True),
            ("mount can't be opened", 2, _Child(output=[b"Failed to open: /data\n"]), None, None,
             [CommonVariables.unable_to_open_err_string], False, [], True),
            ("lock held by another process", 2, None, held, None,
             ["Mount Points already freezed by some other processor"], False, retry_sleeps, False),
            ("lock file can't be opened", 2, None, None, IOError("read-only"),
             ["freeze failed for some mount"], False, retry_sleeps, True),
        ]
        for case, sig, child, lock_error, open_error, errors, timedout, sleeps, locked in cases:
            freezer = self._make(mounts=[_Mount("/data")])
            result, actual_timedout, started = self._freeze(
                freezer, sig, child, _FakeFcntl(lock_error=lock_error), open_error)
            self.assertEqual((errors, timedout, sleeps, locked, 1),
                             (result.errors, actual_timedout, self.time.sleeps,
                              freezer.isAquireLockSucceeded, len(started)), case)
            self.assertEqual(LOCK_DIRS, self.os.made, case)

    def test_thaw_safe(self):
        sigusr1 = _FakeSignal.SIGUSR1
        inconsistent = "snapshot result inconsistent"
        # (case, skip_freeze, child, unlock error, remove error, errors, unable_to_sleep, thaw signals)
        cases = [
            ("freeze skipped", True, None, None, None, [], False, None),
            ("no child", False, None, None, None, [inconsistent], False, None),
            ("thawed", False, _Child(polls=[None, None, 0]), IOError("unlock"), None, [], False, [sigusr1]),
            ("binary failed after thaw", False, _Child(polls=[None, 1]), None, OSError("gone"),
             [inconsistent + " as child returns with failure"], False, [sigusr1]),
            ("binary could not sleep", False, _Child(polls=[2], output=[b"sleep failed\n"]), None, None,
             ["Unable to execute sleep"], True, []),
            ("binary exited early", False, _Child(polls=[1]), None, None, [inconsistent], False, []),
        ]
        for case, skip, child, unlock_error, remove_error, errors, unable_to_sleep, signals in cases:
            freezer = self._make(fake_os=_FakeOs(remove_error=remove_error))
            fcntl = _FakeFcntl(unlock_error=unlock_error)
            patch_attr(self, fs_module, "fcntl", fcntl)
            patch_attr(self, fs_module, "time", _FakeTime())
            patch_attr(self, fs_module, "signal", _FakeSignal())
            lock_file = _File()
            freezer.safeFreezelockFile = lock_file
            freezer.skip_freeze = skip
            freezer.freeze_handler.child = child
            result, actual_unable = freezer.thaw_safe()
            self.assertEqual((errors, unable_to_sleep), (result.errors, actual_unable), case)
            if signals is not None:
                self.assertEqual(signals, child.signals, case)
            self.assertEqual(([fcntl.LOCK_UN], unlock_error is None, [LOCK_FILE]),
                             (fcntl.calls, lock_file.closed, self.os.removed), case)

    def test_freeze_handler_signals(self):
        signal_module = _FakeSignal()
        subprocess_module = _FakeSubprocess()
        patch_attr(self, fs_module, "signal", signal_module)
        patch_attr(self, fs_module, "subprocess", subprocess_module)
        patch_attr(self, fs_module, "threading", _FakeThreading())
        # (case, SafeFreezeWaitInSeconds, wait loops before SIGUSR1 or None, result, sleeps)
        cases = [
            ("frozen", 66, 1, 1, [3, 2]),
            ("timed out", 6, None, 0, [3, 2, 2, 2]),
        ]
        for case, wait, frozen_after, expected, sleeps in cases:
            handler = fs_module.FreezeHandler(_Logger(), _HUtil(wait_seconds=wait))
            handler.signal_receiver()

            def on_sleep(seconds, handler=handler, frozen_after=frozen_after):
                if seconds == 2 and frozen_after is not None and time_module.sleeps.count(2) == frozen_after:
                    signal_module.handlers[_FakeSignal.SIGUSR1](_FakeSignal.SIGUSR1, None)

            time_module = _FakeTime(on_sleep)
            patch_attr(self, fs_module, "time", time_module)
            self.assertEqual((expected, sleeps), (handler.startproc(["safefreeze", "30", "/"]),
                                                  time_module.sleeps), case)
            self.assertEqual(["safefreeze", "30", "/"], subprocess_module.started[-1], case)

        handler = fs_module.FreezeHandler(_Logger(), _HUtil())
        # (case, child, sig_handle after SIGCHLD)
        cases = [
            ("no child", None, 0),
            ("child running", _Child(polls=[None]), 0),
            ("child exited", _Child(polls=[0]), 2),
        ]
        for case, child, expected in cases:
            handler.reset_signals()
            handler.child = child
            handler.sigchld_handler(_FakeSignal.SIGCHLD, None)
            self.assertEqual(expected, handler.sig_handle, case)


if __name__ == "__main__":
    unittest.main()
