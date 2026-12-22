# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

"""Offline tests; run with Linux Python, never against a real guest's account DB."""

import hashlib
import importlib.util
import io
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile


spec = importlib.util.spec_from_file_location(
    "vmaccess_guest", Path(__file__).with_name("Test-VmAccessGuest.py")
)
guest = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guest)


def package(members):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, value in members.items():
            archive.writestr(name, value)
    buffer.seek(0)
    return zipfile.ZipFile(buffer)


class PayloadTests(unittest.TestCase):
    def test_patch_preserves_linux_source_and_hash(self):
        source = b"#!/bin/bash\ntrue\n"
        with tempfile.TemporaryDirectory() as directory:
            with package({"extension_shim.sh": source, "Utils/test.py": b"pass\n"}) as archive:
                hashes = guest.patch_files(archive, Path(directory))
            target = Path(directory) / "extension_shim.sh"
            self.assertEqual(source, target.read_bytes())
            self.assertEqual(0o755, target.stat().st_mode & 0o777)
            self.assertEqual(hashlib.sha256(source).hexdigest(), hashes["extension_shim.sh"])
            self.assertEqual(0o644, (Path(directory) / "Utils/test.py").stat().st_mode & 0o777)

    def test_rejects_windows_shell_line_endings(self):
        with tempfile.TemporaryDirectory() as directory:
            with package({"extension_shim.sh": b"#!/bin/bash\r\n"}) as archive:
                with self.assertRaisesRegex(RuntimeError, "CRLF"):
                    guest.patch_files(archive, Path(directory))

    def test_rejects_path_traversal(self):
        for name in ("../outside", "/absolute"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                with package({name: b"content"}) as archive:
                    with self.assertRaisesRegex(RuntimeError, "Unsafe ZIP"):
                        guest.patch_files(archive, Path(directory))

    def test_verification_detects_replaced_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "handler").mkdir()
            payload = root / "handler" / "vmaccess.py"
            payload.write_text("original")
            (root / "payload.json").write_text(guest.json.dumps({
                "sha256": "package", "directory": str(payload.parent),
                "files": {"vmaccess.py": hashlib.sha256(b"original").hexdigest()},
            }))
            with patch.object(guest, "ROOT", root), patch.object(guest, "payload_directory", return_value=payload.parent):
                self.assertEqual({"sha256": "package"}, guest.verify_payload({"sha256": "package"}))
                payload.write_text("published replacement")
                with self.assertRaisesRegex(RuntimeError, "Local payload was replaced"):
                    guest.verify_payload({"sha256": "package"})


class SudoPermissionTests(unittest.TestCase):
    def validate(self, specification, passwordless=True, returncode=0, stderr=""):
        listing = ("Matching Defaults entries for vmaccess-test on guest:\n"
                   "    env_reset\n\n"
                   "User vmaccess-test may run the following commands on guest:\n"
                   "    " + specification + "\n")
        with patch.object(guest.pwd, "getpwnam", return_value=SimpleNamespace(pw_name="vmaccess-test")), \
                patch.object(guest, "run", return_value=listing), \
                patch.object(guest.subprocess, "run",
                             return_value=SimpleNamespace(returncode=returncode, stderr=stderr)) as probe:
            result = guest.validate_account({"username": "vmaccess-test", "passwordless": passwordless})
            probe.assert_called_once_with(
                ["su", "-", "vmaccess-test", "-c", "sudo -k; sudo -n true"],
                stdout=guest.subprocess.PIPE, stderr=guest.subprocess.PIPE,
                universal_newlines=True, timeout=30,
            )
            return result

    def test_rejects_restricted_commands_or_non_root_run_as(self):
        for specification in (
            "(ALL) NOPASSWD: /usr/bin/true",
            "(ALL : ALL) NOPASSWD: /usr/bin/true",
            "(daemon) NOPASSWD: ALL",
            "(daemon : root) NOPASSWD: ALL",
            "(ALL, !root) NOPASSWD: ALL",
            "(ALL, !#0) NOPASSWD: ALL",
            "(root, !ALL) NOPASSWD: ALL",
            "(ALL) NOPASSWD: ALL, !/bin/sh",
            "(ALL) NOPASSWD: /usr/bin/ALL",
        ):
            with self.subTest(specification=specification):
                with self.assertRaisesRegex(RuntimeError, "Missing administrator sudo permissions"):
                    self.validate(specification)

    def test_accepts_all_commands_as_root(self):
        for run_as in ("ALL", "ALL : ALL", "root", "#0", "daemon, root : staff"):
            with self.subTest(run_as=run_as):
                self.assertEqual({}, self.validate("(" + run_as + ") NOPASSWD: ALL"))
                self.assertEqual({}, self.validate(
                    "(" + run_as + ") ALL", passwordless=False, returncode=1,
                    stderr="sudo: a password is required",
                ))

    def test_preserves_password_policy_probe(self):
        for passwordless, returncode, stderr, message in (
            (True, 1, "sudo: a password is required", "Passwordless sudo failed"),
            (False, 0, "", "Sudo must require a password"),
            (False, 1, "sudo: command not allowed", "Sudo must require a password"),
        ):
            with self.subTest(passwordless=passwordless, returncode=returncode, stderr=stderr):
                with self.assertRaisesRegex(RuntimeError, message):
                    self.validate("(ALL) NOPASSWD: ALL", passwordless, returncode, stderr)

    def test_passwordless_tag_must_apply_to_administrator_commands(self):
        with self.assertRaisesRegex(RuntimeError, "Passwordless sudo failed"):
            self.validate("(ALL) ALL\n    (ALL) NOPASSWD: /usr/bin/true")


class AccountStateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = self.root / "accounts"
        self.database.mkdir()
        records = {
            "passwd": "validationadmin:x:1000:1000::/home/validationadmin:/bin/bash\n",
            "shadow": "validationadmin:$6$baseline:20000:0:99999:7:::\n",
            "group": "validationadmin:x:1000:\n",
            "gshadow": "validationadmin:!::\n",
            "login.defs": "UID_MIN 1000\nGID_MIN 1000\n",
        }
        for name, value in records.items():
            (self.database / name).write_text(value)
        self.users = [SimpleNamespace(pw_name="validationadmin", pw_uid=1000,
                                      pw_gid=1000, pw_shell="/bin/bash")]
        self.groups = [SimpleNamespace(gr_name="validationadmin", gr_gid=1000)]

        def fixture_path(value):
            if str(value).startswith("/etc/"):
                return self.database / Path(value).name
            return Path(value)

        for replacement in (
            patch.object(guest, "ROOT", self.root),
            patch.object(guest, "Path", side_effect=fixture_path),
            patch.object(guest.pwd, "getpwall", return_value=self.users),
            patch.object(guest.grp, "getgrall", return_value=self.groups),
        ):
            replacement.start()
            self.addCleanup(replacement.stop)
        directory = self.root / "state-baseline"
        directory.mkdir()
        (directory / "state.json").write_text(guest.json.dumps({
            "users": ["validationadmin"], "groups": ["validationadmin"],
            "fingerprint": guest.account_fingerprint(["validationadmin"], ["validationadmin"]),
        }))
        self.request = {"snapshot": str(directory)}

    def test_unchanged_accounts_pass(self):
        self.assertEqual({"backgroundSystemUsers": [], "backgroundSystemGroups": []},
                         guest.validate_unchanged_accounts(self.request))

    def test_concurrent_clamav_installation_does_not_change_existing_accounts(self):
        self.users.append(SimpleNamespace(pw_name="clamav", pw_uid=113,
                                          pw_gid=122, pw_shell="/bin/false"))
        self.groups.append(SimpleNamespace(gr_name="clamav", gr_gid=122))
        additions = {
            "passwd": "clamav:x:113:122::/var/lib/clamav:/bin/false\n",
            "shadow": "clamav:!:20000:0:99999:7:::\n",
            "group": "clamav:x:122:\n", "gshadow": "clamav:!::\n",
        }
        for name, record in additions.items():
            path = self.database / name
            path.write_text(record + path.read_text())
        self.assertEqual({"backgroundSystemUsers": ["clamav"],
                          "backgroundSystemGroups": ["clamav"]},
                         guest.validate_unchanged_accounts(self.request))

    def test_changes_to_any_existing_account_record_fail(self):
        for name in ("passwd", "shadow", "group", "gshadow"):
            path = self.database / name
            original = path.read_text()
            with self.subTest(database=name):
                path.write_text(original.replace("validationadmin:", "validationadmin:changed", 1))
                try:
                    with self.assertRaisesRegex(RuntimeError, "changed existing account records"):
                        guest.validate_unchanged_accounts(self.request)
                finally:
                    path.write_text(original)

    def test_new_regular_test_interactive_and_root_accounts_fail(self):
        for name, uid, gid, shell in (
            ("unexpected", 1000, 1000, "/bin/false"),
            ("vmaccess-unexpected", 113, 122, "/bin/false"),
            ("interactive", 113, 122, "/bin/bash"),
            ("root-alias", 0, 122, "/bin/false"),
            ("root-group", 113, 0, "/bin/false"),
            ("regular-group", 113, 1000, "/bin/false"),
        ):
            with self.subTest(name=name):
                self.users.append(SimpleNamespace(pw_name=name, pw_uid=uid,
                                                  pw_gid=gid, pw_shell=shell))
                try:
                    with self.assertRaisesRegex(RuntimeError, "unexpected users/groups"):
                        guest.validate_unchanged_accounts(self.request)
                finally:
                    self.users.pop()

    def test_new_regular_test_and_root_groups_fail(self):
        for name, gid in (("unexpected", 1000), ("vmaccess-group", 122), ("root-alias", 0)):
            with self.subTest(name=name):
                self.groups.append(SimpleNamespace(gr_name=name, gr_gid=gid))
                try:
                    with self.assertRaisesRegex(RuntimeError, "unexpected users/groups"):
                        guest.validate_unchanged_accounts(self.request)
                finally:
                    self.groups.pop()

    def test_missing_or_nonpositive_account_limits_fail(self):
        for value in ("UID_MIN 1000\n", "UID_MIN 0\nGID_MIN 1000\n",
                      "UID_MIN 1000\nGID_MIN -1\n"):
            with self.subTest(limits=value):
                (self.database / "login.defs").write_text(value)
                with self.assertRaisesRegex(RuntimeError, "Missing positive UID_MIN/GID_MIN"):
                    guest.validate_unchanged_accounts(self.request)

    def test_unchanged_account_check_refuses_unowned_snapshot(self):
        with self.assertRaisesRegex(RuntimeError, "Invalid state path"):
            guest.validate_unchanged_accounts({"snapshot": "/etc"})


class CredentialTests(unittest.TestCase):
    def test_provisioning_fixture_seeds_only_the_test_accounts_existing_key(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            home.mkdir()
            ovf = root / "ovf-env.xml"
            ovf.write_text(
                '<LinuxProvisioningConfigurationSet xmlns="http://schemas.microsoft.com/windowsazure">'
                '<UserName>validationadmin</UserName><SSH><PublicKeys /></SSH>'
                '</LinuxProvisioningConfigurationSet>'
            )
            account = SimpleNamespace(pw_dir=str(home), pw_uid=1001, pw_gid=1001)

            def fixture_path(value):
                return ovf if value == "/var/lib/waagent/ovf-env.xml" else Path(value)

            with patch.object(guest, "Path", side_effect=fixture_path), \
                    patch.object(guest, "run", return_value="") as run, \
                    patch.object(guest.pwd, "getpwnam", return_value=account), \
                    patch.object(guest.os, "chown") as chown:
                self.assertEqual({}, guest.provisioning_key({
                    "username": "vmaccess-fallback", "publicKey": "ssh-rsa AAAA",
                }))
            run.assert_called_once_with(["useradd", "-m", "vmaccess-fallback"])
            authorized = home / ".ssh" / "authorized_keys"
            self.assertEqual("ssh-rsa AAAA\n", authorized.read_text())
            self.assertEqual(0o600, authorized.stat().st_mode & 0o777)
            self.assertEqual(0o700, authorized.parent.stat().st_mode & 0o777)
            self.assertEqual(2, chown.call_count)
            for call in chown.call_args_list:
                self.assertEqual((1001, 1001), call.args[1:])
            config = guest.ET.parse(str(ovf)).getroot()
            ns = {"wa": "http://schemas.microsoft.com/windowsazure"}
            self.assertEqual("vmaccess-fallback", config.find("wa:UserName", ns).text)
            self.assertEqual(str(authorized), config.find("wa:SSH/wa:PublicKeys/wa:PublicKey/wa:Path", ns).text)
            self.assertEqual(1, len(config.findall("wa:SSH", ns)))

    def test_provisioning_fixture_rejects_the_real_administrator(self):
        with patch.object(guest, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "Invalid provisioning fixture account"):
                guest.provisioning_key({"username": "validationadmin", "publicKey": "ssh-rsa AAAA"})
            run.assert_not_called()

    def test_key_ownership_accepts_root_or_user_but_rejects_other_users(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / ".ssh").mkdir(mode=0o700)
            (home / ".ssh" / "authorized_keys").write_text("ssh-rsa AAAA\n")
            account = SimpleNamespace(pw_name="vmaccess-test", pw_dir=directory, pw_uid=1001)
            original_stat = Path.stat
            for owner in (0, 1001, 1002):
                def owned_stat(path, *args, **kwargs):
                    fields = list(original_stat(path, *args, **kwargs))
                    fields[4] = owner
                    return os.stat_result(fields)

                with self.subTest(owner=owner), patch.object(guest.pwd, "getpwnam", return_value=account), \
                        patch.object(Path, "stat", owned_stat), patch.object(guest, "run", return_value=""):
                    request = {"username": account.pw_name, "keys": ["ssh-rsa AAAA"], "onlyKeys": True}
                    if owner == 1002:
                        with self.assertRaisesRegex(RuntimeError, "root or the account user"):
                            guest.validate_account(request)
                    else:
                        self.assertEqual({}, guest.validate_account(request))

    def test_password_comparison(self):
        import crypt

        stored = crypt.crypt("old-password", crypt.mksalt(crypt.METHOD_SHA512))
        self.assertTrue(guest.password_matches("old-password", stored))
        self.assertFalse(guest.password_matches("new-password", stored))

    def test_locked_password_rejected(self):
        for stored in ("", "!", "*", "!$6$abc"):
            with self.subTest(stored=stored), self.assertRaisesRegex(RuntimeError, "locked"):
                guest.password_matches("password", stored)

    def test_supported_key_formats(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(guest, "ROOT", Path(directory)):
            for format_ in ("rsa", "ed25519", "ssh2", "certificate"):
                with self.subTest(format_=format_):
                    result = guest.generate_key({"format": format_})
                    self.assertTrue(result["publicKey"].startswith(
                        "ssh-ed25519 " if format_ == "ed25519" else "ssh-rsa "
                    ))
                    if format_ == "certificate":
                        self.assertIn("-----BEGIN CERTIFICATE-----", result["setting"])
                    elif format_ == "ssh2":
                        self.assertIn("---- BEGIN SSH2 PUBLIC KEY ----", result["setting"])
                    else:
                        self.assertEqual(result["publicKey"], result["setting"])
            self.assertEqual([], list(Path(directory).iterdir()))

    def test_unsupported_operation_rejected(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(guest, "ROOT", Path(directory)), patch.object(guest.os, "geteuid", return_value=0):
            with self.assertRaisesRegex(RuntimeError, "Unknown guest operation"):
                guest.main({"operation": "not-supported", "correlationId": "unit-test"})

    def test_restore_refuses_unowned_path(self):
        with self.assertRaisesRegex(RuntimeError, "Invalid state path"):
            guest.restore({"snapshot": "/etc"})


if __name__ == "__main__":
    unittest.main()
