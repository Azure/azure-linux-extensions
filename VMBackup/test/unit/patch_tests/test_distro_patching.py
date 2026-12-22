"""Tests for the per-distro patching classes in main/patch/*Patching.py."""

import importlib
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
    import patch  # loads every patching module


def _module(class_name):
    return importlib.import_module("patch." + class_name)


def _patching(class_name, distro_info, logger=None):
    cls = getattr(_module(class_name), class_name)
    if class_name == "AbstractPatching":
        return cls(distro_info)
    return cls(logger, distro_info)


class _RecordingLogger(object):
    def __init__(self):
        self.messages = []

    def log(self, msg, *args, **kwargs):
        self.messages.append(msg)


class _FakeSubprocess(object):
    def __init__(self):
        self.calls = []

    def call(self, args):
        self.calls.append(args)
        return 0


_LEGACY = {"mount_path": "/bin/mount", "blkid_path": "/sbin/blkid", "bash_path": "/bin/bash"}
_USR = {"mount_path": "/usr/bin/mount", "blkid_path": "/usr/bin/blkid", "bash_path": "/usr/bin/bash"}


def _with(base, **overrides):
    paths = dict(base)
    paths.update(overrides)
    return paths


class DistroPatchingTests(unittest.TestCase):

    def test_command_paths_per_distro_version(self):
        # (class, distro_info, expected attributes)
        cases = [
            ("AbstractPatching", ["x", "1"], _with(_USR, bash_path="/bin/bash")),
            ("UbuntuPatching", ["Ubuntu", "22.04"], _LEGACY),
            ("debianPatching", ["debian", "12"], _LEGACY),
            ("KaliPatching", ["Kali", "2024"], _LEGACY),
            ("DefaultPatching", ["Default", ""], _LEGACY),
            ("FreeBSDPatching", ["FreeBSD", "13.2"],
             _with(_LEGACY, mount_path="/sbin/mount", bash_path="/usr/local/bin/bash")),
            ("AzureLinuxPatching", ["azurelinux", "3.0"], _with(_USR, usr_flag=1)),
            ("SuSEPatching", ["SuSE", "11"], _LEGACY),
            ("SuSEPatching", ["SuSE", "15"], _with(_USR, bash_path="/bin/bash")),
            ("redhatPatching", ["redhat", "6.10"], _with(_LEGACY, usr_flag=0)),
            ("redhatPatching", ["redhat", "8.6"], _with(_USR, usr_flag=1)),
            ("redhatPatching", None, _with(_USR, usr_flag=1)),
            ("centosPatching", ["centos", "6.8"], _with(_LEGACY, usr_flag=0)),
            ("centosPatching", ["centos", "7.9"], _with(_USR, usr_flag=1)),
            ("oraclePatching", ["oracle", "6.9"], _with(_LEGACY, usr_flag=0)),
            ("oraclePatching", ["oracle", "8.8"], _with(_USR, usr_flag=1)),
        ]
        for class_name, distro_info, expected in cases:
            logger = _RecordingLogger()
            instance = _patching(class_name, distro_info, logger)
            case = (class_name, distro_info)
            self.assertIs(distro_info, instance.distro_info, case)
            if class_name != "AbstractPatching":
                self.assertIs(logger, instance.logger, case)
            actual = dict((name, getattr(instance, name, None)) for name in expected)
            self.assertEqual(expected, actual, case)

    def test_install_extras_runs_package_manager(self):
        # (class, distro_info, expected subprocess.call args)
        apt = [["apt-get", "install", "-y", "cryptsetup-bin"], ["apt-get", "install", "-y", "lsscsi"]]
        yum = [["yum", "install", "-y", "cryptsetup"], ["yum", "install", "-y", "lsscsi"]]
        cases = [
            ("UbuntuPatching", ["Ubuntu", "12.04"], apt),
            ("UbuntuPatching", ["Ubuntu", "22.04"], apt),
            ("redhatPatching", ["redhat", "8.6"], yum),
            ("centosPatching", ["centos", "7.9"], yum),
            ("oraclePatching", ["oracle", "8.8"], yum),
            ("SuSEPatching", ["SuSE", "15"],
             [["zypper", "install", "-l", "cryptsetup"], ["zypper", "install", "-l", "lsscsi"]]),
            ("AzureLinuxPatching", ["azurelinux", "3.0"],
             [["dnf", "install", "-y", "cryptsetup"], ["dnf", "install", "-y", "lsscsi"]]),
            ("AbstractPatching", ["x", "1"], []),
            ("debianPatching", ["debian", "12"], []),
            ("KaliPatching", ["Kali", "2024"], []),
            ("DefaultPatching", ["Default", ""], []),
            ("FreeBSDPatching", ["FreeBSD", "13.2"], []),
        ]
        for class_name, distro_info, expected_calls in cases:
            fake = _FakeSubprocess()
            patch_attr(self, _module(class_name), "subprocess", fake)
            logger = _RecordingLogger()
            _patching(class_name, distro_info, logger).install_extras()
            case = (class_name, distro_info)
            self.assertEqual(expected_calls, fake.calls, case)
            self.assertEqual(len(expected_calls), len(logger.messages), case)


if __name__ == "__main__":
    unittest.main()
