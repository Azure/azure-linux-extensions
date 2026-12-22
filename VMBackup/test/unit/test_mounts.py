"""Tests for how main/mounts.py merges `mount` and lsblk results."""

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
    import mounts as mounts_module
    from common import DeviceItem


class _Logger(object):
    def log(self, *args, **kwargs):
        pass


def _device(name, mount_point, fstype):
    item = DeviceItem()
    item.name = name
    item.type = "part"
    item.file_system = fstype
    item.mount_point = mount_point
    return item


class _FakeDiskUtil(object):
    def __init__(self, mount_points_info, device_items):
        self.mount_points_info = mount_points_info
        self.device_items = device_items

    def get_mount_points(self):
        return [i[0] for i in self.mount_points_info], self.mount_points_info

    def get_device_items(self, dev_path):
        return self.device_items


class MountsTests(unittest.TestCase):

    def test_mounts_merges_mount_and_lsblk(self):
        # (mount points_info, lsblk devices, expected mounts as (mount point, name, fstype))
        cases = [
            # Kept in reverse mount order; the unique name picks sda1 over the
            # loop device that lsblk also shows on "/".
            ([("/", "/dev/sda1", "ext4"), ("/data", "/dev/sdc1", "xfs")],
             [_device("loop0", "/", "squashfs"), _device("sda1", "/", "ext4"),
              _device("sdc1", "/data", "xfs")],
             [("/data", "sdc1", "xfs"), ("/", "sda1", "ext4")]),
            # Only ext3/ext4/xfs/btrfs from `mount` are kept.
            ([("/boot/efi", "/dev/sda15", "vfat")],
             [_device("sda15", "/boot/efi", "vfat")], []),
            # Unique name differs (LVM): fall back to the first device on that mount point.
            ([("/", "/dev/mapper/rootvg-root", "ext4")],
             [_device("rootvg-rootlv", "/", "ext4")],
             [("/", "rootvg-rootlv", "ext4")]),
            # lsblk has no fstype: take it from `mount`.
            ([("/data", "/dev/sdc1", "xfs")], [_device("sdc1", "/data", "")],
             [("/data", "sdc1", "xfs")]),
            # Mounted per lsblk but not in `mount`: appended sorted, then reversed.
            ([], [_device("sdz1", "/z", "ext4"), _device("sda1", "/a", "ext4")],
             [("/z", "sdz1", "ext4"), ("/a", "sda1", "ext4")]),
        ]
        for mount_points_info, device_items, expected in cases:
            disk_util = _FakeDiskUtil(mount_points_info, device_items)
            patch_attr(self, mounts_module, "DiskUtil", _FakeDiskUtilFactory(disk_util))
            result = mounts_module.Mounts(patching=None, logger=_Logger())
            self.assertEqual(expected, [(m.mount_point, m.name, m.fstype) for m in result.mounts],
                             mount_points_info)
            self.assertIs(device_items, result.device_items, mount_points_info)


class _FakeDiskUtilFactory(object):
    def __init__(self, disk_util):
        self._disk_util = disk_util

    def get_instance(self, patching, logger):
        return self._disk_util


if __name__ == "__main__":
    unittest.main()
