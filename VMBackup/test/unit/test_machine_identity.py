"""Tests for main/MachineIdentity.py."""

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

from test.helpers.tools import patch_attr

import MachineIdentity as mi

HOSTING_CONFIG = "/var/lib/waagent/HostingEnvironmentConfig.xml"
CONFIG_XML = ('<?xml version="1.0"?><HostingEnvironmentConfig>'
              '<Deployment><Role guid="role-guid" name="vm"/></Deployment>'
              '</HostingEnvironmentConfig>')


class _Path(object):
    def __init__(self, redirect):
        self.redirect = redirect

    def exists(self, path):
        return os.path.exists(self.redirect(path))


class _Os(object):
    def __init__(self, redirect):
        self.path = _Path(redirect)


class MachineIdentityTests(unittest.TestCase):

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        config = os.path.join(self.root, "HostingEnvironmentConfig.xml")

        def redirect(path):
            return config if path == HOSTING_CONFIG else path

        patch_attr(self, mi, "os", _Os(redirect))
        patch_attr(self, mi, "open",
                   lambda path, mode="r": open(redirect(path), mode))
        self.config = config

    def test_identity(self):
        cases = [
            # name, hosting config, stored identity, expected current,
            # expected stored before and after save
            ("first run stores the role guid", CONFIG_XML, None,
             "role-guid", None, "role-guid"),
            ("changed identity is replaced", CONFIG_XML, "old-guid",
             "role-guid", "old-guid", "role-guid"),
            ("no hosting config", None, None, None, None, None),
        ]
        for name, config, stored, current, before, after in cases:
            store = os.path.join(self.root, "identity")
            for path, text in ((self.config, config), (store, stored)):
                if os.path.exists(path):
                    os.remove(path)
                if text is not None:
                    with open(path, "w") as handle:
                        handle.write(text)
            identity = mi.MachineIdentity()
            identity.store_identity_file = store

            self.assertEqual(current, identity.current_identity(), name)
            self.assertEqual(before, identity.stored_identity(), name)
            if current is not None:
                identity.save_identity()
                self.assertEqual(after, identity.stored_identity(), name)


if __name__ == "__main__":
    unittest.main()
