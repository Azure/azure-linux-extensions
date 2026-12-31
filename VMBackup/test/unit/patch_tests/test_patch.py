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
    """Stands in for the platform module.

    linux_distribution and dist exist only when given, because DistInfo checks
    for them with dir(platform).
    """

    def __init__(self, system, version="", release="",
                 linux_distribution=None, dist=None):
        self._system = system
        self._version = version
        self._release = release
        if linux_distribution is not None:
            self.linux_distribution = linux_distribution
        if dist is not None:
            self.dist = dist

    def system(self):
        return self._system

    def release(self):
        return self._release

    def version(self):
        return self._version


class _FakeFile(object):
    def __init__(self, lines):
        self._lines = lines
        self.closed = False

    def __iter__(self):
        return iter(self._lines)

    def close(self):
        self.closed = True


class _RecordingLogger(object):
    def __init__(self):
        self.messages = []

    def log(self, msg, *args, **kwargs):
        self.messages.append(msg)


class _RecordingPatching(object):
    def __init__(self, logger, distro_info):
        self.logger = logger
        self.distro_info = distro_info


class DistInfoTests(unittest.TestCase):

    def test_distinfo_bsd_and_dist(self):
        # (platform, expected DistInfo)
        cases = [
            (_FakePlatform("FreeBSD", release="13.2-RELEASE-p4"), ["FreeBSD", "13.2"]),
            (_FakePlatform("NS-BSD", release="4.3.2-x86_64"), ["NS-BSD", "4.3.2"]),
            # Neither Linux nor BSD: whatever platform.dist() says.
            (_FakePlatform("SunOS", dist=lambda: ("solaris", "11", "")), ("solaris", "11", "")),
        ]
        for platform, expected in cases:
            patch_attr(self, patch_module, "platform", platform)
            self.assertEqual(expected, patch_module.DistInfo(), platform.system())

    def test_distinfo_linux_distribution(self):
        # Python <= 3.7 path. (linux_distribution(), /etc/os-release lines, expected)
        cases = [
            (("Ubuntu ", "18.04", "bionic"), None, ["Ubuntu", "18.04", "bionic"]),
            (("", "15", ""), ['VERSION="15"\n', 'NAME="SLES"\n'], ["SuSE", "15", ""]),
            (("", "8.6", ""), ['NAME="Red Hat Enterprise Linux"\n'],
             ["Red Hat Enterprise Linux", "8.6", ""]),
        ]
        for result, os_release, expected in cases:
            calls = []
            opened = []

            def linux_distribution(**kwargs):
                calls.append(kwargs)
                return result

            def fake_open(path, mode):
                self.assertEqual(("/etc/os-release", "r"), (path, mode))
                opened.append(_FakeFile(os_release))
                return opened[-1]

            patch_attr(self, patch_module, "open", fake_open)
            patch_attr(self, patch_module, "platform",
                       _FakePlatform("Linux", linux_distribution=linux_distribution))
            self.assertEqual(expected, patch_module.DistInfo(), result)
            self.assertEqual([{"full_distribution_name": 0}], calls, result)
            self.assertEqual(os_release is not None, len(opened) == 1, result)
            self.assertTrue(all(f.closed for f in opened), result)

    def test_distinfo_prefers_azurelinux_os_release(self):
        patch_attr(self, patch_module, "read_os_release",
                   lambda: {"ID": "azurelinux", "VERSION_ID": "3.0"})
        patch_attr(self, patch_module, "platform", _FakePlatform("Linux", "#1 SMP Ubuntu"))
        self.assertEqual(["azurelinux", "3.0"], patch_module.DistInfo())
        instance, class_name, orig_distro = patch_module.GetMyPatching(_RecordingLogger())
        self.assertEqual("AzureLinuxPatching", class_name)
        self.assertEqual("azurelinux", orig_distro)


class GetMyPatchingTests(unittest.TestCase):

    def test_get_my_patching_picks_class(self):
        # (platform.system(), DistInfo()[0], expected class, expected orig_distro)
        cases = [
            # Exact class names
            ("Linux", "Ubuntu", "UbuntuPatching", "Ubuntu"),
            ("Linux", "debian", "debianPatching", "debian"),
            ("Linux", "redhat", "redhatPatching", "redhat"),
            ("Linux", "centos", "centosPatching", "centos"),
            ("Linux", "oracle", "oraclePatching", "oracle"),
            ("Linux", "SuSE", "SuSEPatching", "SuSE"),
            ("Linux", "Kali", "KaliPatching", "Kali"),
            ("Linux", "AzureLinux", "AzureLinuxPatching", "AzureLinux"),
            # Quotes and spaces are stripped
            ("Linux", '"Ubuntu"', "UbuntuPatching", "Ubuntu"),
            ("Linux", " Ubuntu ", "UbuntuPatching", "Ubuntu"),
            # Partial matches
            ("Linux", "SUSE Linux Enterprise Server", "SuSEPatching", "SUSE Linux Enterprise Server"),
            ("Linux", "Ubuntu Pro", "UbuntuPatching", "Ubuntu Pro"),
            ("Linux", "CentOS Linux", "centosPatching", "CentOS Linux"),
            ("Linux", "BIG-IP", "centosPatching", "BIG-IP"),
            ("Linux", "Debian GNU/Linux", "debianPatching", "Debian GNU/Linux"),
            ("Linux", "Oracle Linux Server", "oraclePatching", "Oracle Linux Server"),
            ("Linux", "RedHat", "redhatPatching", "RedHat"),
            ("Linux", "azurelinux", "AzureLinuxPatching", "azurelinux"),
            ("Linux", "Kali GNU/Linux", "KaliPatching", "Kali GNU/Linux"),
            ("Linux", "gaia", "FreeBSDPatching", "gaia"),
            ("Linux", "panos", "FreeBSDPatching", "panos"),
            # No match: "Red Hat" has a space, so it doesn't contain "redhat".
            ("Linux", "Red Hat Enterprise Linux", "DefaultPatching", "Red Hat Enterprise Linux"),
            ("Linux", "Fedora", "DefaultPatching", "Fedora"),
            # BSD systems use platform.system(), not DistInfo
            ("FreeBSD", "ignored", "FreeBSDPatching", "FreeBSD"),
            ("NS-BSD", "ignored", "NSBSDPatching", "NSBSD"),
        ]
        # NSBSDPatching needs dns.resolver and a Stormshield firewall; check only that it's picked.
        patch_attr(self, patch_module, "NSBSDPatching", _RecordingPatching)
        for system, name, expected_class, expected_orig in cases:
            dist_info = [name, "7"]
            patch_attr(self, patch_module, "platform", _FakePlatform(system))
            patch_attr(self, patch_module, "DistInfo", lambda logger=None: dist_info)
            logger = _RecordingLogger()
            instance, class_name, orig_distro = patch_module.GetMyPatching(logger)
            case = (system, name)
            self.assertEqual(expected_class, class_name, case)
            self.assertEqual(expected_class.replace("NSBSDPatching", "_RecordingPatching"),
                             type(instance).__name__, case)
            self.assertEqual(expected_orig, orig_distro, case)
            self.assertIs(logger, instance.logger, case)
            self.assertIs(dist_info, instance.distro_info, case)


if __name__ == "__main__":
    unittest.main()
