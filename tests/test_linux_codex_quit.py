"""Codex force-quit target selection with a stubbed native signal boundary."""

from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


@unittest.skipUnless(sys.platform == 'linux', 'Linux Codex desktop process identity')
class LinuxCodexForceQuitTests(unittest.TestCase):
    def setUp(self):
        from bridge.clients import linux_codex_quit

        self.force_stop_codex = linux_codex_quit.force_stop_codex
        stack = ExitStack()
        self.addCleanup(stack.close)
        profile = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.executable = profile / 'Codex'
        self.executable.touch()
        self.descriptor = {'id': 'codex', 'installed': True, 'dataDirectory': str(profile),
                           'executable': str(self.executable)}
        self.main, self.zygote, self.renderer = 701, 702, 703
        targets = [self.main, self.zygote, self.renderer]
        self.state = {'pids': targets, 'mainPids': [self.main], 'runtimePids': [],
                      'unknown': False, 'running': True}
        self.commands = {
            self.main: str(self.executable),
            self.zygote: f'{self.executable} --type=zygote --user-data-dir={profile}',
            self.renderer: f'{self.executable} --type=renderer --user-data-dir={profile}',
        }
        self.owner = {'pid': self.main, 'parent': 1, 'uid': os.geteuid(), 'ruid': os.getuid(),
                      'image': str(self.executable), 'bootId': 'fixture-boot', 'startTicks': 90,
                      'zombie': False}
        # 내장된 프로필에서 주 프로세스의 자손만 같은 앱에 속한다.
        self.identities = {
            pid: {'pid': pid, 'parent': parent, 'uid': self.owner['uid'], 'ruid': self.owner['ruid'],
                  'image': self.owner['image'], 'birth': ('fixture-boot', 90+offset, 15, 300),
                  'zombie': False}
            for offset, (pid, parent) in enumerate(zip(targets, [1, self.main, self.zygote]))
        }
        self.inspect = stack.enter_context(patch.object(linux_codex_quit, 'inspect_client', return_value=self.state))
        self.endpoint = stack.enter_context(patch.object(linux_codex_quit, 'hosted_endpoint',
                                                         return_value={'record': {'app': self.owner}, 'generation': 'fixture'}))
        stack.enter_context(patch.object(linux_codex_quit, 'commands', return_value=self.commands))
        self.native = stack.enter_context(patch.object(linux_codex_quit, 'CodexNative')).return_value
        self.native.identity.side_effect = lambda pid: self.identities[pid].copy()
        self.signal = stack.enter_context(patch.object(linux_codex_quit, 'force_stop'))

    def test_profiles_on_verified_electron_children_reach_pidfd_binder(self):
        self.force_stop_codex(self.descriptor, state=self.state)
        self.signal.assert_called_once()
        callbacks = self.signal.call_args
        self.assertEqual(Path(callbacks.args[0]), self.executable)
        self.assertEqual(callbacks.args[1], self.commands)
        self.assertEqual(callbacks.kwargs['expected_identities'], self.identities)
        self.assertIs(callbacks.kwargs['native'], self.native)
        self.assertEqual(callbacks.kwargs['first_pid'], self.main)
        verify_owner = callbacks.kwargs['verify_owner']
        verify_owner()
        self.endpoint.return_value = {'record': {'app': self.owner}, 'generation': 'new-generation'}
        with self.assertRaises(ValueError):
            verify_owner()

    def test_mismatched_owner_or_target_inventory_never_reaches_binder(self):
        for changes in ({'pid': 799}, {'startTicks': 91}, {'image': '/other/Codex'}):
            with self.subTest(changes=changes):
                self.endpoint.return_value = {'record': {'app': {**self.owner, **changes}}, 'generation': 'fixture'}
                with self.assertRaises(ValueError):
                    self.force_stop_codex(self.descriptor, state=self.state)
        self.endpoint.return_value = {'record': {'app': self.owner}, 'generation': 'fixture'}
        self.inspect.return_value = {**self.state, 'pids': [*self.state['pids'], 799]}
        with self.assertRaises(ValueError):
            self.force_stop_codex(self.descriptor, state=self.state)
        self.signal.assert_not_called()

    def test_orphan_or_mixed_executable_generation_never_reaches_binder(self):
        identity = self.identities[self.renderer].copy()
        for changes in ({'parent': 1}, {'birth': ('fixture-boot', 92, 15, 301)}):
            with self.subTest(changes=changes):
                self.identities[self.renderer] = {**identity, **changes}
                with self.assertRaises(ValueError):
                    self.force_stop_codex(self.descriptor, state=self.state)
        self.signal.assert_not_called()

    def test_unverified_profile_switches_never_reach_binder(self):
        for pid, flags in ((self.main, ' --user-data-dir=/other/profile'),
                           (self.renderer, ' --profile=/other/profile'),
                           (self.renderer, ' --eval=foreign-script')):
            with self.subTest(pid=pid, flags=flags):
                original = self.commands[pid]
                self.commands[pid] = original + flags
                try:
                    with self.assertRaises(ValueError):
                        self.force_stop_codex(self.descriptor, state=self.state)
                finally:
                    self.commands[pid] = original
        self.signal.assert_not_called()

    def test_special_case_needs_a_verified_shared_owner(self):
        self.endpoint.return_value = None
        with self.assertRaises(ValueError):
            self.force_stop_codex(self.descriptor, state=self.state)
        self.signal.assert_not_called()


@unittest.skipUnless(sys.platform == 'linux' and hasattr(os, 'pidfd_open')
                     and hasattr(signal, 'pidfd_send_signal') and shutil.which('cat'),
                     'Linux pidfd and local executable fixture')
class LinuxCodexIdentityTests(unittest.TestCase):
    def test_force_signal_reaches_only_the_bound_fixture_after_package_replacement(self):
        from bridge.platforms.linux.desktop import commands
        from bridge.platforms.linux.force_exit import CodexNative
        from bridge.platforms.posix.force_exit import force_stop

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            executable, replacement = directory / 'Codex', directory / 'replacement'
            command = shutil.which('cat')
            shutil.copy2(command, executable)
            shutil.copy2(command, replacement)
            # 테스트 전용 실행 파일의 경로와 새 PID를 사용한다. 실패 시 stdin을 닫아 정리한다.
            with subprocess.Popen([str(executable)], stdin=subprocess.PIPE,
                                  stdout=subprocess.DEVNULL) as process:
                native = CodexNative()
                before = native.identity(process.pid)
                replacement.replace(executable)
                self.assertTrue(os.readlink(f'/proc/{process.pid}/exe').endswith(' (deleted)'))
                self.assertNotEqual(before['birth'][2:], (executable.stat().st_dev, executable.stat().st_ino))
                after = native.identity(process.pid)
                self.assertEqual(after, before)
                self.assertEqual(after['image'], str(executable))
                force_stop(executable, commands([process.pid]), native=native,
                           expected_identities={process.pid: before}, first_pid=process.pid)
                self.assertEqual(process.wait(timeout=3), -signal.SIGKILL)


@unittest.skipUnless(sys.platform == 'linux', 'Linux Codex pidfd binder')
class LinuxCodexBinderTests(unittest.TestCase):
    def setUp(self):
        self.executable = '/fixture/Codex'
        self.main, self.renderer = 701, 702
        self.commands = {self.main: self.executable, self.renderer: self.executable + ' --type=renderer'}
        self.expected = {
            pid: {'pid': pid, 'parent': parent, 'uid': os.getuid(), 'ruid': os.getuid(),
                  'image': self.executable, 'birth': ('fixture-boot', pid, 15, 300), 'zombie': False}
            for pid, parent in ((self.main, 1), (self.renderer, self.main))
        }
        self.live = {pid: identity.copy() for pid, identity in self.expected.items()}
        self.native = Mock()
        self.native.ancestor.return_value = {'parent': 1, 'image': '/fixture/Bridge'}
        self.native.identity.side_effect = self.read_identity
        self.native.open.side_effect = lambda identity: identity['pid']
        launcher = patch('bridge.platforms.posix.force_exit.desktop')
        desktop = launcher.start().return_value
        self.addCleanup(launcher.stop)
        desktop.processes.side_effect = lambda predicate: list(reversed(self.live))
        desktop.commands.side_effect = lambda pids: {pid: self.commands[pid] for pid in pids}

    def read_identity(self, pid):
        if pid not in self.live:
            raise ProcessLookupError
        return self.live[pid].copy()

    def force(self):
        from bridge.platforms.posix.force_exit import force_stop

        force_stop(self.executable, self.commands, native=self.native,
                   expected_identities=self.expected, first_pid=self.main)

    def test_captured_owner_changes_before_binding_block_every_signal(self):
        self.live[self.main]['birth'] = ('fixture-boot', 2000, 15, 300)
        with self.assertRaises(ValueError):
            self.force()
        self.native.terminate.assert_not_called()

    def test_renderer_exit_between_inventory_and_signal_preserves_remaining_targets(self):
        sibling = 703
        self.commands[sibling] = self.commands[self.renderer]
        self.expected[sibling] = dict(self.expected[self.renderer], pid=sibling, birth=('fixture-boot', sibling, 15, 300))
        # 모형의 역순 인벤토리에서 먼저 종료할 자식을 renderer로 둔다.
        self.live = {sibling: self.expected[sibling].copy(), **self.live}
        calls_after_main = 0

        def identity(pid):
            nonlocal calls_after_main
            if pid == self.renderer and self.main not in self.live:
                calls_after_main += 1
                if calls_after_main == 2:
                    self.live.pop(pid)
            return self.read_identity(pid)

        self.native.identity.side_effect = identity
        self.native.terminate.side_effect = self.live.pop
        self.force()
        self.assertEqual([call.args[0] for call in self.native.terminate.call_args_list], [self.main, sibling])
        self.assertEqual(self.live, {})
        self.assertEqual(self.native.close.call_count, 3)

    def test_bound_renderer_can_reparent_after_the_confirmed_main_exits(self):
        def terminate(pid):
            del self.live[pid]
            if pid == self.main:
                self.live[self.renderer]['parent'] = 1

        self.native.terminate.side_effect = terminate
        self.force()
        self.assertEqual([call.args[0] for call in self.native.terminate.call_args_list], [self.main, self.renderer])
        self.assertEqual(self.live, {})
        self.assertEqual(self.native.close.call_count, 2)
