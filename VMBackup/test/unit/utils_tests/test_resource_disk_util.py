"""Tests for main/Utils/ResourceDiskUtil.py."""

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
    from Utils import ResourceDiskUtil as rd

ResourceDiskUtil = rd.ResourceDiskUtil
DEVICES = rd.STORAGE_DEVICE_PATH
GEN1 = "00000000-0001-8899-0000-000000000000"
GEN2 = rd.GEN2_DEVICE_ID
OTHER = "00000000-0000-8899-0000-000000000000"
MOUNTS = ("/dev/sda1 on / type ext4 (rw)\n"
          "/dev/sdb1 on /mnt/resource type ext4 (rw)\n")


class _Logger(object):
    def __init__(self):
        self.messages = []

    def log(self, message, *args):
        self.messages.append((message,) + args)


class _Path(object):
    def __init__(self, exists):
        self._exists = exists

    def exists(self, path):
        return self._exists

    def join(self, *parts):
        return "/".join(parts)


class _Os(object):
    """Replaces the module's os: ``devices`` maps a vmbus name to the
    os.walk() entries under it."""

    def __init__(self, devices):
        self.path = _Path(devices is not None)
        self.devices = devices or {}

    def listdir(self, path):
        return sorted(self.devices)

    def walk(self, path):
        return iter(self.devices[path[len(DEVICES):]][1])


class _DiskUtil(object):
    def __init__(self, output):
        self.output = output

    def get_mount_output(self):
        if isinstance(self.output, Exception):
            raise self.output
        return self.output


class ResourceDiskUtilTests(unittest.TestCase):

    def test_search_for_resource_disk(self):
        def walk(vmbus, *entries):
            return [(DEVICES + vmbus + "/" + root, dirs, [])
                    for root, dirs in entries]

        cases = [
            # name, devices {vmbus: (guid, walk entries)} or None, expected
            ("no vmbus devices folder", None, None),
            ("gen1 block folder", {
                "v1": (GEN1, walk("v1", ("host0", ["target"]),
                                  ("host0/0:0:0:0/block", ["sdb"]))),
            }, "sdb"),
            ("gen2 skips the OS disk LUN", {
                "v2": (GEN2, walk("v2", ("host0/0:0:0:0/block", ["sda"]),
                                  ("host0/0:0:0:1/block", ["sdb"]))),
            }, "sdb"),
            ("older distros use a block:sdX folder", {
                "v1": (GEN1, walk("v1", ("host0", ["block:sdc"]))),
            }, "sdc"),
            ("other devices are ignored", {
                "v3": (OTHER, walk("v3", ("host0/block", ["sda"]))),
            }, None),
            ("read errors return None", {"v1": (IOError("gone"), [])}, None),
        ]
        for name, devices, expected in cases:
            def read_file(filepath):
                guid = devices[filepath.split("/")[-2]][0]
                if isinstance(guid, Exception):
                    raise guid
                return "{%s}\n" % guid

            patch_attr(self, rd, "os", _Os(devices))
            patch_attr(self, rd, "read_file", read_file)
            self.assertEqual(expected, ResourceDiskUtil.search_for_resource_disk(
                "00000000-0001", GEN2), name)

    def test_resource_disk_mount_point(self):
        cases = [
            # name, option, device, mount output, expected
            ("partition", 0, "sdb", MOUNTS, "sdb1"),
            ("no device, no partition", 0, None, MOUNTS, ""),
            ("mount point", 1, "sdb", MOUNTS, "/mnt/resource"),
            ("no device, no mount point", 1, None, MOUNTS, None),
            ("mount output missing", 1, "sdb", None, None),
            ("device not mounted", 1, "sdc", MOUNTS, None),
            ("short mount line", 1, "sdb", "/dev/sdb1 on\n", None),
            ("mount command error", 1, "sdb", OSError("mount"), None),
        ]
        for name, option, device, output, expected in cases:
            patch_attr(self, ResourceDiskUtil, "search_for_resource_disk",
                       staticmethod(lambda gen1_device_prefix, gen2_device_id,
                                    device=device: device))
            util = ResourceDiskUtil.__new__(ResourceDiskUtil)
            util.logger = _Logger()
            util.disk_util = _DiskUtil(output)
            self.assertEqual(expected,
                             util.get_resource_disk_mount_point(option), name)
            errors = [m for m in util.logger.messages if "Error" in m]
            self.assertEqual(device is None or isinstance(output, Exception),
                             bool(errors), name)


if __name__ == "__main__":
    unittest.main()
