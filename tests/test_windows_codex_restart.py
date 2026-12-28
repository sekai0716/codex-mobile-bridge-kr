import ctypes
import os
import unittest
from pathlib import Path
from unittest.mock import Mock, patch, call

from bridge.platforms.windows import codex_restart as restart


class WindowsRestartTests(unittest.TestCase):
    def setUp(self):
        self.exe = Path('OpenAI.Codex_1_x64__2p2nqsd0c76g0/app/ChatGPT.exe').resolve()
        self.owner = dict(pid=41, created=1234567890123, session=1, image=os.path.normcase(str(self.exe)))
        self.native = Mock(session=1, protected_paths=set(), protected_pids=set())
        self.native.open.side_effect = ['original', 'main']
        self.native.identity.return_value = self.owner
        self.native.alive.return_value = True
        self.audit, self.report = Mock(), Mock()
        self.mock('_Native', return_value=self.native)
        self.observe = self.mock('_observe')
        self.mock('require_gui_identity')
        self.dialog = self.mock('_check_dialog')
        self.exited = self.mock('_exited', side_effect=[False, True])
        self.rm = Mock()
        self.mock_library = patch.object(ctypes, 'WinDLL', return_value=self.rm, create=True)
        self.mock_library.start()
        self.addCleanup(self.mock_library.stop)
        self.rm.RmStartSession.return_value = self.rm.RmRegisterResources.return_value = 0
        self.rm.RmShutdown.return_value = 351

        def inventory(handle, needed, count, app, reasons):
            app._obj.process = self.rm.RmRegisterResources.call_args.args[4]._obj
            app._obj.session = 1
            return 0

        self.rm.RmGetList.side_effect = inventory

    def mock(self, name, **kwargs):
        item = patch.object(restart, name, **kwargs)
        self.addCleanup(item.stop)
        return item.start()

    def close(self):
        restart.close_for_restart(self.exe, self.owner, self.audit, self.report)

    def test_graceful_exit_does_not_open_a_termination_handle(self):
        self.exited.side_effect = [True]
        self.rm.RmShutdown.return_value = 0
        self.close()
        self.rm.RmShutdown.assert_called_once()
        self.assertEqual(self.rm.RmShutdown.call_args.args[1:], (0, None))
        self.native.open.assert_called_once_with(41, terminate=False)
        self.native.terminate.assert_not_called()
        self.rm.RmEndSession.assert_called_once()

    def test_only_reviewed_main_handle_is_terminated_after_two_checks(self):
        self.close()
        self.assertEqual(self.audit.call_count, 2)
        self.assertEqual(self.dialog.call_count, 2)
        self.assertEqual(self.native.open.call_args_list, [call(41, terminate=False), call(41, terminate=True)])
        self.native.terminate.assert_called_once_with('main')
        self.assertEqual(self.native.close.call_args_list, [call('main'), call('original')])
        self.report.assert_called_with(shutdownMethod='terminateMain')
        self.observe.assert_called_once()

    def test_ambiguous_inventory_never_shutdown_or_force(self):
        self.rm.RmGetList.side_effect = None
        self.rm.RmGetList.return_value = 234
        with self.assertRaises(ValueError):
            self.close()
        self.rm.RmEndSession.assert_called_once()
        self.rm.RmShutdown.assert_not_called()
        self.native.terminate.assert_not_called()

    def test_different_session_is_never_selected(self):
        self.native.session = 2
        with self.assertRaises(ValueError):
            self.close()
        self.rm.RmStartSession.assert_not_called()
        self.native.terminate.assert_not_called()

    def test_reused_pid_on_fresh_handle_is_rejected(self):
        self.native.identity.side_effect = [self.owner]*3 + [dict(self.owner, created=1)]
        with self.assertRaises(ValueError):
            self.close()
        self.native.terminate.assert_not_called()

    def test_dialog_before_force_preserves_process(self):
        self.dialog.side_effect = [None, ValueError('save')]
        with self.assertRaisesRegex(ValueError, 'save'):
            self.close()
        self.native.terminate.assert_not_called()

    def test_new_task_cancels_escalation(self):
        self.audit.side_effect = [None, ValueError('busy')]
        with self.assertRaisesRegex(ValueError, 'busy'):
            self.close()
        self.native.terminate.assert_not_called()
