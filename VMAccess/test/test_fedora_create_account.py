import unittest
from unittest import mock

from Utils import distroutils, extensionutils, logger


WHEEL_COMMAND = ['/sbin/usermod', 'testuser', '-G', 'wheel']


class StubConfig(object):
    def get(self, key):
        return None


class TestFedoraCreateAccount(unittest.TestCase):
    """
    FedoraDistro.create_account must create the account and set the password like
    the other distros do, and must not report success when a step fails.
    """

    def setUp(self):
        self.patch(logger, 'global_shared_context_logger', new=logger.TestLogger())
        # System calls are mocked, no account is created on the test machine.
        self.getpwnam = self.patch(distroutils.pwd, 'getpwnam', side_effect=KeyError)
        self.failing_command = None
        self.commands = []
        self.patch(extensionutils, 'run', side_effect=self.fake_run)
        self.run_output = self.patch(extensionutils, 'run_command_get_output', return_value=(0, ''))
        self.patch(extensionutils, 'get_line_starting_with', side_effect=self.fake_get_line)
        self.set_file_contents = self.patch(extensionutils, 'set_file_contents')
        self.patch(distroutils.os.path, 'isdir', return_value=True)
        self.patch(distroutils.os, 'chmod')
        self.patch(distroutils.GenericDistro, 'gen_password_hash', return_value='hashed')
        self.distro = distroutils.get_my_distro(StubConfig(), 'NAME="Fedora Linux"')

    def patch(self, obj, name, **kwargs):
        patcher = mock.patch.object(obj, name, **kwargs)
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def fake_run(self, cmd, chk_err=True):
        self.commands.append(cmd)
        return 1 if cmd[0] == self.failing_command else 0

    @staticmethod
    def fake_get_line(prefix, path):
        return 'UID_MIN 1000' if prefix == 'UID_MIN' else None

    def create_account(self, password=None, expiration=None, enable_nopasswd=False):
        return self.distro.create_account('testuser', password, expiration, None, enable_nopasswd)

    def existing_user(self, uid):
        self.getpwnam.side_effect = None
        self.getpwnam.return_value = ('testuser', 'x', uid, uid, '', '/home/testuser', '/bin/bash')

    def test_fedora_is_detected(self):
        self.assertIsInstance(self.distro, distroutils.FedoraDistro)

    def test_new_user_is_created_before_joining_wheel(self):
        self.assertIsNone(self.create_account(expiration='2030-01-01T00:00:00.000Z'))
        self.assertEqual([['useradd', '-m', 'testuser', '-e', '2030-01-01T00:00:00'], WHEEL_COMMAND],
                         self.commands)
        self.run_output.assert_not_called()

    def test_password_of_new_user_is_set(self):
        self.assertIsNone(self.create_account(password='SomePassword1!'))
        self.assertEqual([['useradd', '-m', 'testuser'], WHEEL_COMMAND], self.commands)
        self.run_output.assert_called_once_with(['usermod', '-p', 'hashed', 'testuser'], log_cmd=False)

    def test_password_of_existing_user_is_reset(self):
        self.existing_user(1000)
        self.assertIsNone(self.create_account(password='SomePassword1!'))
        self.assertEqual([WHEEL_COMMAND], self.commands)
        self.run_output.assert_called_once_with(['usermod', '-p', 'hashed', 'testuser'], log_cmd=False)

    def test_sudo_access_follows_enable_nopasswd(self):
        self.create_account(password='SomePassword1!')
        self.set_file_contents.assert_called_once_with(
            '/etc/sudoers.d/waagent', 'testuser ALL = (ALL) ALL\n')
        self.set_file_contents.reset_mock()
        self.create_account(password='SomePassword1!', enable_nopasswd=True)
        self.set_file_contents.assert_called_once_with(
            '/etc/sudoers.d/waagent', 'testuser ALL = (ALL) NOPASSWD: ALL\n')

    def test_useradd_failure_is_reported(self):
        self.failing_command = 'useradd'
        self.assertIn('0x07', self.create_account())
        self.assertEqual([['useradd', '-m', 'testuser']], self.commands)

    def test_system_user_is_refused_and_left_unchanged(self):
        self.existing_user(10)
        self.assertIn('0x06', self.create_account(password='SomePassword1!'))
        self.assertEqual([], self.commands)
        self.run_output.assert_not_called()

    def test_wheel_failure_is_reported(self):
        self.failing_command = '/sbin/usermod'
        self.assertIn('wheel', self.create_account())


if __name__ == '__main__':
    unittest.main()
