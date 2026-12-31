"""Tests for mount and lsblk parsing in main/Utils/DiskUtil.py."""

import os
import sys
import unittest


_HERE = os.path.dirname(os.path.abspath(__file__))
_VMBACKUP_DIR = os.path.abspath(os.path.join(_HERE, os.pardir, os.pardir, os.pardir))
_MAIN_DIR = os.path.join(_VMBACKUP_DIR, "main")
for _path in (_VMBACKUP_DIR, _MAIN_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from test.helpers.tools import linux_only_module_stubs, patch_attr

with linux_only_module_stubs():
    from Utils import DiskUtil as disk_module
    from Utils.HandlerUtil import HandlerUtility

DiskUtil = disk_module.DiskUtil

CONFIG_FILE = "/etc/azure/vmbackup.conf"
LSBLK_COLUMNS = "NAME,TYPE,FSTYPE,MOUNTPOINT,LABEL,UUID,MODEL,SIZE"
LSBLK_PAIRS = (
    b'NAME="sda" TYPE="disk" FSTYPE="" MOUNTPOINT="" LABEL="" UUID="" MODEL="Virtual Disk" SIZE="1"\n'
    b'NAME="sda1" TYPE="part" FSTYPE="ext4" MOUNTPOINT="/" LABEL="cloudimg-rootfs" UUID="u1" MODEL="" SIZE="1"\n'
    b'\n'
    b'NAME="sdb1" TYPE="part" FSTYPE="xfs" MOUNTPOINT="/mnt/data dir" LABEL="" UUID="u2" MODEL="" SIZE="1"\n'
)
LSBLK_MOUNTED = [
    ("sda1", "part", "ext4", "/", "cloudimg-rootfs", "u1", ""),
    ("sdb1", "part", "xfs", "/mnt/data dir", "", "u2", ""),
]


class _Logger(object):
    def log(self, *args, **kwargs):
        pass


class _Patching(object):
    def __init__(self, distro="Ubuntu", usr_flag=0, mount_path="/bin/mount",
                 lsblk_path="/bin/lsblk"):
        self.distro_info = [distro, "22.04"]
        self.usr_flag = usr_flag
        self.mount_path = mount_path
        self.lsblk_path = lsblk_path


class _FakePopen(object):
    """Replaces Popen. ``outputs`` maps a program (argv[0], or the whole
    command for shell=True) to its stdout; any other program raises OSError,
    like a wrong path does."""

    def __init__(self, outputs):
        self.outputs = outputs
        self.calls = []

    def __call__(self, args, stdout=None, stderr=None, shell=False):
        program = args if shell else args[0]
        self.calls.append(args)
        if program not in self.outputs:
            raise OSError(2, "No such file or directory: " + str(program))
        return _FakeProcess(self.outputs[program])


class _FakeProcess(object):
    def __init__(self, out):
        self._out = out

    def communicate(self):
        return self._out, b""


class _FakeConfigParsers(object):
    """Replaces the ConfigParser module for /etc/azure/vmbackup.conf."""

    def __init__(self, lsblk_user=None, fail=False):
        self.lsblk_user = lsblk_user
        self.fail = fail

    def ConfigParser(self):
        return self

    def read(self, path):
        if self.fail:
            raise IOError("unreadable " + path)

    def has_option(self, section, option):
        return self.lsblk_user is not None and (section, option) == ("lsblkUser", "username")

    def get(self, section, option):
        return self.lsblk_user


class DiskUtilTestCase(unittest.TestCase):

    def setUp(self):
        patch_attr(self, DiskUtil, "__instance__", None)
        patch_attr(self, HandlerUtility, "telemetry_data", {})

    def _disk_util(self, outputs, patching=None, config=None):
        self.popen = _FakePopen(outputs)
        patch_attr(self, disk_module, "Popen", self.popen)
        real_exists = os.path.exists
        patch_attr(self, disk_module.os.path, "exists",
                   lambda p: config is not None if p == CONFIG_FILE else real_exists(p))
        patch_attr(self, disk_module, "ConfigParsers", config)
        return DiskUtil.get_instance(patching or _Patching(), _Logger())

    def _programs(self):
        return [c if isinstance(c, str) else c[0] for c in self.popen.calls]


class MountOutputTests(DiskUtilTestCase):

    def test_get_mount_points(self):
        # (mount output, expected mount_points_info, network fs telemetry)
        cases = [
            ("/dev/sda1 on / type ext4 (rw)\n/dev/sdb1 on /mnt type xfs (rw)\n",
             [("/", "/dev/sda1", "ext4"), ("/mnt", "/dev/sdb1", "xfs")], None),
            # Same mount point twice: the last one wins (it's what is mounted now).
            ("/dev/sdc1 on /data type ext4 (rw)\n/dev/sdd1 on /data type xfs (rw)\n",
             [("/data", "/dev/sdd1", "xfs")], None),
            # No " on /", no " type ", blank line: skipped.
            ("devpts on pts type devpts (rw)\n/dev/sde1 on /boot\n\n", [], None),
            # Nothing after the fstype: fstype is empty.
            ("/dev/sda1 on / type ext4", [("/", "/dev/sda1", "")], None),
            ("srv:/export on /mnt/nfs type nfs4 (rw)\n",
             [("/mnt/nfs", "srv:/export", "nfs4")], "True"),
        ]
        for output, expected_info, telemetry in cases:
            DiskUtil.__instance__ = None
            HandlerUtility.telemetry_data = {}
            disk_util = self._disk_util({})
            disk_util.mount_output = output
            mount_points, info = disk_util.get_mount_points()
            self.assertEqual(expected_info, info, output)
            self.assertEqual([i[0] for i in expected_info], mount_points, output)
            self.assertEqual(telemetry, HandlerUtility.telemetry_data.get(
                "networkFSTypePresentInMount"), output)
            self.assertEqual([], self.popen.calls, output)

    def test_get_mount_file_systems(self):
        disk_util = self._disk_util({})
        disk_util.mount_output = (
            "/dev/sda1 on / type ext4 (rw)\n"
            "/dev/sdc1 on /data type ext4 (rw)\n"
            "/dev/sdd1 on /data type xfs (rw)\n")
        self.assertEqual([("/dev/sda1", "ext4", "/"), ("/dev/sdd1", "xfs", "/data")],
                         disk_util.get_mount_file_systems())

    def test_get_mount_output_fallbacks(self):
        out = b"/dev/sda1 on / type ext4 (rw)\n"
        # (patching, programs that exist, expected programs run, expected output)
        cases = [
            (_Patching(mount_path="/bin/mount"), {"/bin/mount": out},
             ["/bin/mount"], out.decode()),
            (_Patching(usr_flag=1, mount_path="/usr/bin/mount"), {"/bin/mount": out},
             ["/usr/bin/mount", "/bin/mount"], out.decode()),
            (_Patching(usr_flag=0, mount_path="/bin/mount"), {"/usr/bin/mount": out},
             ["/bin/mount", "/usr/bin/mount"], out.decode()),
            (_Patching(mount_path="/sbin/mount"),
             {"which": b"/opt/bin/mount\n", "/opt/bin/mount": out},
             ["/sbin/mount", "/usr/bin/mount", "which", "/opt/bin/mount"], out.decode()),
            (_Patching(mount_path="/sbin/mount"), {},
             ["/sbin/mount", "/usr/bin/mount", "which"], None),
        ]
        for patching, outputs, expected_programs, expected in cases:
            DiskUtil.__instance__ = None
            disk_util = self._disk_util(outputs, patching)
            self.assertEqual(expected, disk_util.get_mount_output(), expected_programs)
            self.assertEqual(expected_programs, self._programs(), expected_programs)

        # Output is cached after the first successful run.
        DiskUtil.__instance__ = None
        disk_util = self._disk_util({"/bin/mount": out})
        disk_util.get_mount_output()
        self.assertEqual(out.decode(), disk_util.get_mount_output())
        self.assertEqual(["/bin/mount"], self._programs())


class LsblkTests(DiskUtilTestCase):

    def _mounted(self, device_items):
        return [(d.name, d.type, d.file_system, d.mount_point, d.label, d.uuid, d.model)
                for d in device_items]

    def test_get_device_items_parses_lsblk_pairs(self):
        disk_util = self._disk_util({"/bin/lsblk": LSBLK_PAIRS})
        self.assertIs(disk_util, DiskUtil.get_instance(_Patching("centos"), _Logger()))

        self.assertEqual(LSBLK_MOUNTED, self._mounted(disk_util.get_device_items(None)))
        self.assertEqual(LSBLK_MOUNTED, self._mounted(disk_util.get_device_items("/dev/sda")))
        self.assertEqual(
            [["/bin/lsblk", "-b", "-n", "-P", "-o", LSBLK_COLUMNS],
             ["/bin/lsblk", "-b", "-n", "-P", "-o", LSBLK_COLUMNS, "/dev/sda"]],
            self.popen.calls)

    def test_get_device_items_lsblk_fallbacks(self):
        su_command = "su - vmadmin -c 'lsblk -b -n -P -o " + LSBLK_COLUMNS + "'"
        # (patching, programs that exist, vmbackup.conf, expected programs run, expected items)
        cases = [
            (_Patching("CentOS", usr_flag=1, lsblk_path="/usr/bin/lsblk"),
             {"/bin/lsblk": LSBLK_PAIRS}, None,
             ["/usr/bin/lsblk", "/bin/lsblk"], LSBLK_MOUNTED),
            (_Patching("redhat", usr_flag=0, lsblk_path="/bin/lsblk"),
             {"/usr/bin/lsblk": LSBLK_PAIRS}, None,
             ["/bin/lsblk", "/usr/bin/lsblk"], LSBLK_MOUNTED),
            # Other distros skip the /usr swap and go straight to `which`.
            (_Patching("Ubuntu", lsblk_path="/bin/lsblk"),
             {"which": b"/usr/local/bin/lsblk\n", "/usr/local/bin/lsblk": LSBLK_PAIRS}, None,
             ["/bin/lsblk", "which", "/usr/local/bin/lsblk"], LSBLK_MOUNTED),
            (_Patching("centos", usr_flag=1, lsblk_path="/usr/bin/lsblk"), {}, None,
             ["/usr/bin/lsblk", "/bin/lsblk", "which"], []),
            # vmbackup.conf [lsblkUser] runs lsblk as that user through a shell.
            (_Patching(), {su_command: LSBLK_PAIRS}, _FakeConfigParsers("vmadmin"),
             [su_command], LSBLK_MOUNTED),
            (_Patching(), {"/bin/lsblk": LSBLK_PAIRS}, _FakeConfigParsers(fail=True),
             ["/bin/lsblk"], LSBLK_MOUNTED),
        ]
        for patching, outputs, config, expected_programs, expected in cases:
            DiskUtil.__instance__ = None
            disk_util = self._disk_util(outputs, patching, config)
            self.assertEqual(expected, self._mounted(disk_util.get_device_items(None)),
                             expected_programs)
            self.assertEqual(expected_programs, self._programs(), expected_programs)


if __name__ == "__main__":
    unittest.main()
