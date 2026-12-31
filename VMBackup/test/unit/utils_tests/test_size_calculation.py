"""Tests for used-size calculation in main/Utils/SizeCalculation.py."""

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
    from Utils import SizeCalculation as size_module
    from Utils.HandlerUtil import HandlerUtility
    from common import DeviceItem

KB = 1024
DF_HEADER = "Filesystem     1K-blocks    Used Available Use% Mounted on"


class _Logger(object):
    def log(self, *args, **kwargs):
        pass


class _ParaParser(object):
    def __init__(self, custom_settings=None, included_disks=None, lun_list=None):
        self.customSettings = custom_settings
        self.includedDisks = included_disks
        self.includeLunList = lun_list


class _HUtil(object):
    def __init__(self, config=None):
        self.config = config or {}

    def get_strvalue_from_configfile(self, key, default):
        return self.config.get(key, default)

    def get_intvalue_from_configfile(self, key, default):
        return self.config.get(key, default)


class _FakeDf(object):
    def __init__(self, output):
        self.returncode = 0
        self.stdout = self
        self._output = output

    def poll(self):
        return 0

    def read(self):
        return self._output.encode()


class _FakeSubprocess(object):
    """Replaces the subprocess module; Popen runs `df`."""
    PIPE = -1

    def __init__(self, df_output):
        self.df_output = df_output
        self.calls = []

    def Popen(self, args, stdout=None):
        self.calls.append(args)
        if self.df_output is None:
            raise OSError(2, "No such file or directory: df")
        return _FakeDf(self.df_output)


class _FakeOs(object):
    """Replaces the os module; popen runs lsscsi, lsblk and pvs."""

    def __init__(self, outputs):
        self.outputs = outputs
        self.commands = []

    def popen(self, command):
        self.commands.append(command)
        return _FakeOutput(self.outputs.get(command.replace("sudo ", ""), ""))


class _FakeOutput(object):
    def __init__(self, text):
        self._text = text

    def read(self):
        return self._text


class _FakeDiskUtil(object):
    def __init__(self, file_systems, device_names):
        self.file_systems = file_systems
        self.device_names = device_names

    def get_instance(self, patching, logger):
        return self

    def get_mount_file_systems(self):
        return list(self.file_systems)

    def get_device_items(self, dev_path):
        items = []
        for name in self.device_names:
            item = DeviceItem()
            item.name = name
            items.append(item)
        return items


def _resource_disk(name):
    class _FakeResourceDiskUtil(object):
        def __init__(self, patching, logger):
            pass

        def get_resource_disk_mount_point(self, option=1):
            return name
    return _FakeResourceDiskUtil


def _df(*rows):
    return "\n".join((DF_HEADER,) + rows) + "\n"


def _row(device, used, mount_point):
    return "%s 100000 %d 90000 5%% %s" % (device, used, mount_point)


class SizeCalculationTests(unittest.TestCase):

    def setUp(self):
        patch_attr(self, HandlerUtility, "telemetry_data", {})

    def _calc(self, para_parser=None, config=None, df_output="", popen_outputs=None,
              file_systems=(), device_names=(), resource_disk="sdb1"):
        HandlerUtility.telemetry_data = {}
        self.subprocess = _FakeSubprocess(df_output)
        self.os = _FakeOs(popen_outputs or {})
        patch_attr(self, size_module, "subprocess", self.subprocess)
        patch_attr(self, size_module, "os", self.os)
        patch_attr(self, size_module, "DiskUtil", _FakeDiskUtil(file_systems, device_names))
        patch_attr(self, size_module, "ResourceDiskUtil", _resource_disk(resource_disk))
        return size_module.SizeCalculation(None, _HUtil(config), _Logger(),
                                           para_parser or _ParaParser())

    def test_init_reads_settings(self):
        # (para_parser, isOnlyOSDiskBackupEnabled, billingType, isAnyDiskExcluded, LunListEmpty)
        cases = [
            (_ParaParser(), False, None, False, True),
            (_ParaParser('{}', {"isAnyDiskExcluded": None}, []), False, None, False, True),
            (_ParaParser('{"isOnlyOSDiskBackupEnabled": true}'), True, "os disk", False, True),
            (_ParaParser('{"isOnlyOSDiskBackupEnabled": false}', {"isAnyDiskExcluded": True}, [1, 2]),
             False, "none", True, False),
            (_ParaParser('not json'), False, None, False, True),
            (_ParaParser('', {}, ''), False, None, False, True),
        ]
        for parser, os_only, billing_type, any_excluded, lun_list_empty in cases:
            calc = self._calc(parser)
            case = (parser.customSettings, parser.includedDisks, parser.includeLunList)
            self.assertEqual(os_only, calc.isOnlyOSDiskBackupEnabled, case)
            self.assertEqual(billing_type, HandlerUtility.telemetry_data.get("billingType"), case)
            self.assertEqual(any_excluded, calc.isAnyDiskExcluded, case)
            self.assertEqual(parser.includeLunList or [], calc.includedLunList, case)
            self.assertEqual(lun_list_empty, calc.LunListEmpty, case)

    def test_df_rows_by_kind(self):
        df_output = _df(
            _row("/dev/sda1", 1000, "/"),
            _row("/dev/sdb1", 2000, "/mnt"),
            _row("tmpfs", 300, "/run"),
            _row("srv:/export", 400, "/mnt/nfs"),
            _row("//server/share", 500, "/mnt/smb"),
            _row("/dev/loop0", 60, "/snap/core"),
            _row("/dev/loop1", 50, "/images"),
            _row("/dev/sdc1", 70, "/run/gluster/snaps/x/brick2"),
            _row("/dev/sdd1", 80, "/boot/efi"),
            # df wraps a long device name onto its own line.
            "/dev/mapper/rootvg-a-very-long-logical-volume-name",
            "               100000  800 90000 5% /data",
            _row("/dev/sde1", 90, "/data2"),
        )
        file_systems = [
            ("/dev/sda1", "ext4", "/"),
            ("/dev/sdb1", "ext4", "/mnt"),
            ("tmpfs", "tmpfs", "/run"),
            ("srv:/export", "nfs4", "/mnt/nfs"),
            # loop1 is mounted, so it's billed; loop0 isn't in the mount list.
            ("/dev/loop1", "ext4", "/images"),
            ("/dev/sdc1", "xfs", "/run/gluster/snaps/x/brick2"),
            ("/dev/sdd1", "vfat", "/boot/efi"),
            ("/dev/mapper/rootvg-a-very-long-logical-volume-name", "ext4", "/data"),
            ("/dev/sde1", "ext4", "/data2"),
        ]
        expected_telemetry = {
            "tempDisksSize": "2000",
            "ramDisksSize": "300",
            "networkFSTypeInDf": "['nfs4']",
            "totalUsedNetworkShare": "900",
            "loopDevicesSize": "60",
            "glusterFSSize": "70",
            "unknownFSTypeInDf": "['vfat']",
            "totalUsedunknownFS": "80",
        }
        # (onlyLocalFilesystems config, expected df command)
        cases = [
            ({}, ["df", "-k"]),
            ({"onlyLocalFilesystems": "True"}, ["df", "-kl"]),
        ]
        for config, expected_command in cases:
            calc = self._calc(config=config, df_output=df_output, file_systems=file_systems)
            self.assertEqual(((1000 + 50 + 80 + 800 + 90) * KB, False), calc.get_total_used_size(),
                             config)
            self.assertEqual([expected_command], self.subprocess.calls, config)
            self.assertEqual(expected_telemetry, HandlerUtility.telemetry_data, config)

    def test_billing_modes(self):
        df_output = _df(
            _row("/dev/sda1", 1000, "/"),
            _row("/dev/sdc1", 300, "/data"),
            _row("/dev/sde1", 50, "/mnt/resource"),
        )
        # sdb1 is skipped as the temp disk, except in OS-disk-only mode.
        root_on_sdb1 = _df(_row("/dev/sdb1", 1000, "/"), _row("/dev/sdc1", 300, "/data"))
        os_only = '{"isOnlyOSDiskBackupEnabled": true}'
        # (para_parser, df output, expected billed KB, expected telemetry);
        # the resource disk is sde1 and is never billed.
        cases = [
            (_ParaParser(os_only), df_output, 1000, {"billingType": "os disk"}),
            (_ParaParser(os_only), root_on_sdb1, 1000, {"billingType": "os disk"}),
            (_ParaParser(), df_output, 1000 + 300, {}),
            (_ParaParser(None, {"isAnyDiskExcluded": False}, [1]), df_output, 1000 + 300, {}),
        ]
        for parser, df, expected_kb, expected_telemetry in cases:
            calc = self._calc(parser, df_output=df, resource_disk="sde1")
            case = (parser.customSettings, parser.includeLunList, df)
            self.assertEqual((expected_kb * KB, False), calc.get_total_used_size(), case)
            self.assertEqual(expected_telemetry, HandlerUtility.telemetry_data, case)
            self.assertEqual([], self.os.commands, case)

    def test_excluded_disks_billed_by_lun(self):
        lsscsi = "\n".join([
            "[0:0:0:0]    disk    Msft     Virtual Disk     1.0   /dev/sda",
            "[1:0:1:0]    disk    Msft     Virtual Disk     1.0   /dev/sdb",
            "[5:0:0:15]   disk    Msft     Virtual Disk     1.0   /dev/sdc",
            "[5:0:0:2]    disk    Msft     Virtual Disk     1.0   /dev/sdd",
        ]) + "\n"
        lsblk = "\n".join([
            "sda", "sda1          /", "sdc", "sdc1          /data", "sdc2",
            "datavg-datalv /lvdata", "sdd", "sdd2          /other",
        ]) + "\n"
        pvs_header = "  PV         VG     Fmt  Attr PSize  PFree\n"
        pvs = pvs_header + "\n".join([
            "  /dev/sdc2  datavg lvm2 a--  10.00g 0",
            "  /dev/sdc3  mixvg  lvm2 a--  10.00g 0",
            "  /dev/sdd1  mixvg  lvm2 a--  10.00g 0",
        ]) + "\n"
        lsblk_command = "lsblk -n --list --output name,mountpoint"
        df_output = _df(
            _row("/dev/sda1", 1000, "/"),
            _row("/dev/sda15", 7, "/boot/efi"),
            _row("/dev/sdb1", 2000, "/mnt"),
            _row("/dev/sdc1", 300, "/data"),
            _row("/dev/mapper/datavg-datalv", 40, "/lvdata"),
            _row("/dev/mapper/mixvg-lv", 5, "/mix"),
            _row("/dev/sdd2", 600, "/other"),
        )
        file_systems = [("/dev/sda1", "ext4", "/"), ("/dev/sda15", "vfat", "/boot/efi")]
        all_but_temp = 1000 + 7 + 300 + 40 + 5 + 600
        expected_telemetry = {
            "totalsdSize": "1900",
            "tempDisksSize": "2000",
            "unknownFSTypeInDf": "['vfat']",
            "totalUsedunknownFS": "7",
        }
        # (LUN list, config, lsscsi, lsblk, pvs output, expected (KB, failed), sudo used)
        cases = [
            # OS disk (LUN -1) and LUN 15: root, its /boot/efi, sdc1, and datavg
            # (all its PVs are on sdc). mixvg is only partly on sdc.
            ([-1, 15], {}, lsscsi, lsblk, pvs, (1000 + 7 + 300 + 40, False), True),
            ([15], {"sudo_off": 1}, lsscsi, lsblk, pvs, (300 + 40, False), False),
            # No volume groups: datavg isn't billed.
            ([-1, 15], {}, lsscsi, lsblk, "", (1000 + 7 + 300, False), True),
            # lsscsi or lsblk returned nothing: marked failed, bill everything.
            ([15], {}, "", lsblk, pvs, (all_but_temp, True), True),
            ([15], {}, lsscsi, "", pvs, (all_but_temp, True), True),
        ]
        for luns, config, lsscsi_out, lsblk_out, pvs_out, expected, sudo in cases:
            parser = _ParaParser(None, {"isAnyDiskExcluded": True}, luns)
            calc = self._calc(parser, config, df_output,
                              {"lsscsi": lsscsi_out, lsblk_command: lsblk_out, "pvs": pvs_out},
                              file_systems, ["sda1", "sdb1", "sdc1", "sdd2", "datavg-datalv"])
            case = (luns, config, lsscsi_out == "", lsblk_out == "", pvs_out)
            self.assertEqual((expected[0] * KB, expected[1]), calc.get_total_used_size(), case)
            prefix = "sudo " if sudo else ""
            self.assertEqual([prefix + "lsscsi", lsblk_command, prefix + "pvs"],
                             self.os.commands, case)
            self.assertEqual(expected_telemetry, HandlerUtility.telemetry_data, case)

    def test_failures(self):
        # df output (None: df can't start); each returns (0, failed).
        cases = [
            _df(_row("/dev/sda1", 1000, "/"), _row("/dev/sdc1", -5, "/data")),
            _df(_row("/dev/sda1", 1000, "/"), "/dev/mapper/rootvg-a-very-long-name"),
            None,
        ]
        for df_output in cases:
            calc = self._calc(df_output=df_output)
            self.assertEqual((0, True), calc.get_total_used_size(), df_output)
            self.assertEqual([["df", "-k"]], self.subprocess.calls, df_output)
            self.assertEqual({}, HandlerUtility.telemetry_data, df_output)


if __name__ == "__main__":
    unittest.main()
