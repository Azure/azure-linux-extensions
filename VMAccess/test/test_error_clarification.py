import ast
import inspect
import json
import unittest
from unittest import mock

from Utils import distroutils, extensionutils, handlerutil2, logger


with mock.patch.object(extensionutils, 'get_file_contents', return_value=None), \
        mock.patch.object(logger, 'Logger', return_value=logger.TestLogger()), \
        mock.patch.object(logger, 'global_shared_context_logger'), \
        mock.patch.object(distroutils, 'get_my_distro'), \
        mock.patch('os.path.isfile', return_value=False):
    from VMAccess import vmaccess


class TestErrorClarification(unittest.TestCase):
    def setUp(self):
        self.patch(logger, 'global_shared_context_logger', new=logger.TestLogger())
        self.hutil = handlerutil2.HandlerUtility('VMAccess', 'VMAccessForLinux', '1.5')
        self.hutil._context = handlerutil2.HandlerContext('VMAccessForLinux')
        self.hutil._context._status_file = 'test.status'
        self.settings = {}
        self.public_settings = {}
        self.patch(self.hutil, 'log')
        self.patch(self.hutil, 'error')
        self.patch(self.hutil, 'do_parse_context')
        self.patch(self.hutil, 'exit_if_enabled')
        self.patch(self.hutil, 'get_protected_settings', side_effect=lambda: self.settings)
        self.patch(self.hutil, 'get_public_settings', side_effect=lambda: self.public_settings)
        self.patch(handlerutil2, 'HandlerUtility', return_value=self.hutil)
        self.distro = self.patch(vmaccess, 'MyDistro')
        self.distro.create_account.return_value = None
        self.patch(vmaccess, '_backup_and_update_sshd_config')
        self.patch(vmaccess, '_get_other_sudoers', return_value=None)
        self.patch(vmaccess, '_save_other_sudoers')
        self.patch(vmaccess, '_open_ssh_port')
        self.patch(vmaccess, '_reset_sshd_config')
        self.patch(extensionutils, 'get_file_contents', return_value=None)
        self.patch(extensionutils, 'set_file_contents')
        self.patch(extensionutils, 'append_file_contents')
        self.patch(extensionutils, 'replace_file_with_contents_atomic')
        self.patch(extensionutils, 'change_owner')
        self.patch(extensionutils, 'add_extension_event')
        self.run = self.patch(extensionutils, 'run', return_value=0)
        self.run_output = self.patch(extensionutils, 'run_command_get_output', return_value=(0, 'key'))
        self.convert = self.patch(extensionutils, 'run_command_and_write_stdout_to_file', return_value=0)
        self.patch(vmaccess.os, 'remove')
        self.rename = self.patch(handlerutil2.os, 'rename')
        self.open = mock.mock_open()
        self.patch_target('builtins.open', self.open)

    def patch(self, obj, name, **kwargs):
        patcher = mock.patch.object(obj, name, **kwargs)
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def patch_target(self, target, replacement):
        patcher = mock.patch(target, replacement)
        patcher.start()
        self.addCleanup(patcher.stop)

    def enable_status(self, exit_code, operation='Enable', message=None):
        with self.assertRaises(SystemExit) as raised:
            vmaccess.enable()
        self.assertEqual(exit_code, raised.exception.code)
        self.open().write.assert_called_once()
        report = json.loads(self.open().write.call_args[0][0])
        self.assertEqual(1, len(report))
        status = report[0]['status']
        self.assertEqual(operation, status['operation'])
        self.assertEqual('error' if exit_code else 'success', status['status'])
        self.assertEqual('0', status['code'])
        if message is not None:
            self.assertEqual(message, status['formattedMessage']['message'])
        self.rename.assert_called_once_with('test.status.tmp', 'test.status')
        return status

    def assert_error(self, code, message, operation='Enable'):
        status = self.enable_status(1, operation, message)
        self.assertEqual(1, len(status['substatus']))
        clarification = status['substatus'][0]
        self.assertIn('status', clarification, 'Linux guest agent requires substatus/status')
        self.assertEqual('error', clarification['status'])
        self.assertEqual('ErrorClarification', clarification['name'])
        self.assertEqual(code, clarification['code'])
        self.assertIsInstance(clarification['code'], int)

    def test_conflicting_ssh_operations(self):
        self.settings = {'remove_user': 'user', 'reset_ssh': True}
        self.assert_error(1, 'Enable failed: Cannot reset sshd_config and remove a user in one operation.')
        vmaccess._backup_and_update_sshd_config.assert_not_called()
        self.distro.delete_account.assert_not_called()

    def test_user_removal_failure(self):
        self.settings = {'remove_user': 'user'}
        self.distro.delete_account.side_effect = RuntimeError('delete failed')
        self.assert_error(2, 'Enable failed: Failed to remove user delete failed')
        self.distro.delete_account.assert_called_once_with('user')

    def test_missing_credentials(self):
        self.settings = {'username': 'user'}
        self.assert_error(3, 'Enable failed: No password or ssh_key is specified.')
        self.distro.create_account.assert_not_called()

    def test_empty_password_without_provisioning_key_still_fails(self):
        self.settings = {'username': 'user', 'password': ''}
        self.assert_error(3, 'Enable failed: No password or ssh_key is specified.')
        self.distro.create_account.assert_not_called()

    def test_account_creation_failure(self):
        self.settings = {'username': 'user', 'password': 'password'}
        self.distro.create_account.return_value = 'account error'
        self.assert_error(4, 'Enable failed: Failed to create the account or set the password with account error')
        self.distro.create_account.assert_called_once_with('user', 'password', None, None, False)

    def test_ssh2_conversion_failure(self):
        self.settings = {'username': 'user', 'ssh_key': vmaccess.BeginSSHTag + '\ninvalid'}
        self.run_output.return_value = (1, 'invalid key')
        self.assert_error(5, 'Enable failed: Failed to convert SSH2 key to OpenSSH key.')
        self.run_output.assert_called_once_with(['ssh-keygen', '-i', '-f', 'temp.pub'])

    def test_certificate_conversion_failure(self):
        self.settings = {'username': 'user', 'ssh_key': 'invalid certificate'}
        self.patch(vmaccess.ovf_utils.OvfEnv, 'prepare_dir', return_value='authorized_keys')
        self.convert.return_value = 1
        self.assert_error(6, 'Enable failed: Failed to generate public key file.')
        self.distro.ssh_deploy_public_key.assert_not_called()

    def test_conflicting_disk_operations(self):
        self.public_settings = {'check_disk': True, 'repair_disk': True}
        self.assert_error(7, 'Enable failed.')
        self.run.assert_not_called()

    def test_disk_check_failure_return_code(self):
        self.public_settings = {'check_disk': True}
        self.run.return_value = 1
        self.assert_error(-2, 'Check failed.', 'Check')
        self.run.assert_called_once_with(['fsck', '-As', '-y'])

    def test_disk_check_exception(self):
        self.public_settings = {'check_disk': True}
        self.run.side_effect = OSError('fsck unavailable')
        self.assert_error(-2, 'Check failed.', 'Check')

    def test_disk_repair_failure_existing_branch(self):
        self.public_settings = {'repair_disk': True, 'disk_name': 'data'}
        self.assert_error(-3, 'Repair failed.', 'Repair')
        self.run.assert_called_once_with(['umount', '-f', '/data'])

    def test_disk_repair_exception(self):
        self.public_settings = {'repair_disk': True, 'disk_name': 'data'}
        self.run.side_effect = OSError('umount unavailable')
        self.assert_error(-3, 'Repair failed.', 'Repair')

    def test_unclassified_enable_failure(self):
        vmaccess._backup_and_update_sshd_config.side_effect = OSError('guest error')
        self.assert_error(0, 'Enable failed: guest error')

    def test_unexpected_account_exception_is_system_error(self):
        self.settings = {'username': 'user', 'password': 'password'}
        self.distro.create_account.side_effect = OSError('guest error')
        self.assert_error(0, 'Enable failed: guest error')

    def test_success_without_username_still_succeeds(self):
        status = self.enable_status(0, message='Enable succeeded.')
        self.assertNotIn('substatus', status)
        self.distro.create_account.assert_not_called()

    def test_password_reset_still_succeeds(self):
        self.settings = {'username': 'user', 'password': 'password'}
        status = self.enable_status(0, message='Enable succeeded.')
        self.assertNotIn('substatus', status)
        self.distro.create_account.assert_called_once_with('user', 'password', None, None, False)
        vmaccess._backup_and_update_sshd_config.assert_has_calls([
            mock.call(self.hutil, 'ChallengeResponseAuthentication', 'no'),
            mock.call(self.hutil, 'PasswordAuthentication', 'yes')
        ])

    def test_supported_key_formats_still_succeed(self):
        self.patch(vmaccess.ovf_utils.OvfEnv, 'prepare_dir', return_value='authorized_keys')
        self.run_output.return_value = (0, 'ssh-rsa converted-key')
        for key in ('ssh-rsa key', 'ssh-ed25519 key',
                    vmaccess.BeginSSHTag + '\nkey', 'certificate'):
            with self.subTest(key=key):
                self.open.reset_mock()
                self.rename.reset_mock()
                self.settings = {'username': 'user', 'ssh_key': key}
                status = self.enable_status(0)
                self.assertNotIn('substatus', status)

    def test_ssh_reset_and_restore_still_succeed(self):
        for operation in ('reset_ssh', 'restore_backup_ssh'):
            with self.subTest(operation=operation):
                self.open.reset_mock()
                self.rename.reset_mock()
                self.settings = {operation: True}
                status = self.enable_status(0)
                self.assertNotIn('substatus', status)

    def test_empty_password_with_provisioning_key_still_succeeds(self):
        self.settings = {'username': 'user', 'password': ''}
        ovf = self.patch(vmaccess.ovf_utils.OvfEnv, 'parse')
        ovf.return_value.SshPublicKeys = ['provisioning key']
        extensionutils.get_file_contents.return_value = '<ovf/>'
        status = self.enable_status(0)
        self.assertNotIn('substatus', status)
        self.distro.create_account.assert_called_once_with('user', None, None, None, False)

    def test_user_removal_still_succeeds(self):
        self.settings = {'remove_user': 'user'}
        status = self.enable_status(0)
        self.assertNotIn('substatus', status)
        self.distro.delete_account.assert_called_once_with('user')

    def test_disk_check_still_succeeds(self):
        self.public_settings = {'check_disk': True}
        status = self.enable_status(0)
        self.assertNotIn('substatus', status)

    def test_disk_repair_nonzero_fsck_still_succeeds(self):
        # Preserve the existing repair behavior, including ignored fsck failures.
        self.public_settings = {'repair_disk': True, 'disk_name': 'data'}
        self.run.side_effect = [1, 1]
        status = self.enable_status(0)
        self.assertNotIn('substatus', status)
        self.assertEqual(2, self.run.call_count)

    def test_disk_repair_mount_output_still_succeeds(self):
        self.public_settings = {'repair_disk': True, 'disk_name': 'data'}
        self.run.side_effect = [1, 0]
        self.run_output.return_value = (0, 'mounted disks')
        status = self.enable_status(0)
        self.assertNotIn('substatus', status)
        self.run_output.assert_called_once_with(['mount'])

    def test_each_code_is_unique_and_has_one_reporting_site(self):
        codes = {name: value for name, value in vars(vmaccess.ErrorClarificationCode).items()
                 if not name.startswith('_')}
        self.assertEqual(len(codes), len(set(codes.values())))
        tree = ast.parse(inspect.getsource(vmaccess))
        sites = [node.attr for node in ast.walk(tree)
                 if isinstance(node, ast.Attribute)
                 and isinstance(node.value, ast.Name)
                 and node.value.id == 'ErrorClarificationCode']
        self.assertCountEqual(list(codes), sites)

    def test_legacy_error_report_has_no_substatus(self):
        self.hutil.do_status_report('Enable', 'error', '0', 'original error')
        status = json.loads(self.open().write.call_args[0][0])[0]['status']
        self.assertEqual({
            'name': 'VMAccessForLinux',
            'operation': 'Enable',
            'status': 'error',
            'code': '0',
            'formattedMessage': {'lang': 'en-US', 'message': 'original error'}
        }, status)

    def test_other_lifecycle_operations_have_no_clarification(self):
        for operation in (vmaccess.install, vmaccess.disable, vmaccess.uninstall, vmaccess.update):
            with self.subTest(operation=operation.__name__):
                self.open.reset_mock()
                with self.assertRaises(SystemExit) as raised:
                    operation()
                self.assertEqual(0, raised.exception.code)
                status = json.loads(self.open().write.call_args[0][0])[0]['status']
                self.assertEqual('success', status['status'])
                self.assertNotIn('substatus', status)

    def test_clarification_is_omitted_for_nonerror_statuses(self):
        for state in ('success', 'transitioning', 'warning'):
            with self.subTest(state=state):
                self.hutil.do_status_report('Enable', state, '0', 'message',
                                            error_clarification_code=3)
                status = json.loads(self.open().write.call_args[0][0])[0]['status']
                self.assertNotIn('substatus', status)

    def test_legacy_do_exit_keeps_status_report_signature(self):
        report = self.patch(self.hutil, 'do_status_report')
        with self.assertRaises(SystemExit) as raised:
            self.hutil.do_exit(1, 'Enable', 'error', '0', 'original error')
        self.assertEqual(1, raised.exception.code)
        report.assert_called_once_with('Enable', 'error', '0', 'original error')

    def test_status_write_failure_preserves_exit_code(self):
        self.open.side_effect = IOError('cannot write status')
        with self.assertRaises(SystemExit) as raised:
            self.hutil.do_exit(1, 'Enable', 'error', '0', 'original error',
                               error_clarification_code=3)
        self.assertEqual(1, raised.exception.code)
        self.hutil.log.assert_any_call("Can't update status: cannot write status")


if __name__ == '__main__':
    unittest.main()
