"""Tests for distro detection in main/patch/__init__.py."""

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
    import patch as patch_module
    from patch.DefaultPatching import DefaultPatching


class _FakePlatform(object):
    """Stands in for the platform module; has no linux_distribution or dist."""

    def __init__(self, system, version=""):
        self._system = system
        self._version = version

    def system(self):
        return self._system

    def release(self):
        return ""

    def version(self):
        return self._version


class _RecordingLogger(object):
    def __init__(self):
        self.messages = []

    def log(self, msg, *args, **kwargs):
        self.messages.append(msg)


def _unreadable_os_release():
    raise IOError("/etc/os-release is unreadable")


class DetectionFallbackTests(unittest.TestCase):

    def setUp(self):
        patch_attr(self, patch_module, "read_os_release", _unreadable_os_release)

    def _use_system(self, system):
        patch_attr(self, patch_module, "platform", _FakePlatform(system))

    def test_distinfo_returns_abstract_on_detection_error(self):
        self._use_system("Linux")
        self.assertEqual(["Abstract", "1.0"], patch_module.DistInfo())

        logger = _RecordingLogger()
        self.assertEqual(["Abstract", "1.0"], patch_module.DistInfo(logger))
        self.assertEqual(1, len(logger.messages))
        self.assertIn("Failed to retrieve the distinfo", logger.messages[0])

    def test_get_my_patching_falls_back_to_default(self):
        # (platform.system(), expected orig_distro)
        cases = [
            ("Linux", "Abstract"),   # detection failed on Linux
            ("Darwin", "Default"),   # neither Linux nor BSD
            ("Windows", "Default"),
        ]
        for system, expected_orig in cases:
            self._use_system(system)
            logger = _RecordingLogger()
            instance, class_name, orig_distro = patch_module.GetMyPatching(logger)
            self.assertIsInstance(instance, DefaultPatching, system)
            self.assertEqual("DefaultPatching", class_name, system)
            self.assertEqual(expected_orig, orig_distro, system)
            self.assertIs(logger, instance.logger, system)
            self.assertEqual(["Abstract", "1.0"], instance.distro_info, system)


class KernelVersionDetectionTests(unittest.TestCase):
    """Python 3.8+ Linux path: no linux_distribution, distro read from uname -v."""

    def setUp(self):
        patch_attr(self, patch_module, "read_os_release", lambda: {})

    def test_get_my_patching_from_kernel_version(self):
        # (platform.version(), expected distro name, expected class)
        cases = [
            ("#58-Ubuntu SMP", "Ubuntu", "UbuntuPatching"),
            ("#1 SMP SUSE", "SuSE", "SuSEPatching"),
            ("#1 SMP centos", "centos", "centosPatching"),
            ("#1 SMP Debian", "debian", "debianPatching"),
            ("#2 SMP Oracle", "oracle", "oraclePatching"),
            ("#1 SMP el8 rhel", "redhat", "redhatPatching"),
            ("#1 SMP RedHat", "redhat", "redhatPatching"),
            ("#1 SMP Kali", "Kali", "KaliPatching"),
            ("#1 SMP PREEMPT_DYNAMIC", "Default", "DefaultPatching"),
        ]
        for version, expected_name, expected_class in cases:
            patch_attr(self, patch_module, "platform", _FakePlatform("Linux", version))
            self.assertEqual([expected_name, ""], patch_module.DistInfo(), version)
            instance, class_name, orig_distro = patch_module.GetMyPatching(_RecordingLogger())
            self.assertEqual(expected_class, class_name, version)
            self.assertEqual(expected_class, type(instance).__name__, version)
            self.assertEqual(expected_name, orig_distro, version)


if __name__ == "__main__":
    unittest.main()
