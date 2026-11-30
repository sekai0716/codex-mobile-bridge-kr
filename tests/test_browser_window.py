import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from bridge.platforms.linux import browser_window


class BadWindow(Exception):
    pass


class BrowserWindowTests(unittest.TestCase):
    def setUp(self):
        self.browser = browser_window.BrowserWindow.__new__(browser_window.BrowserWindow)
        self.browser.atom = lambda name: name
        self.browser.display = Mock()
        self.browser.root = Mock()
        self.browser.X = SimpleNamespace(IsViewable=2, StructureNotifyMask=131072)
        self.browser.window = Mock(id=13)
        self.browser.identity = (14, '15', 'Test page')

    def test_waits_for_window_and_ignores_window_closed_during_scan(self):
        self.browser.root.get_full_property.side_effect = (None, SimpleNamespace(value=[12, 13]))
        other = Mock(id=12)
        self.browser.display.create_resource_object.side_effect = (other, self.browser.window)
        with (patch.dict('sys.modules', {'Xlib.error': SimpleNamespace(BadWindow=BadWindow)}),
              patch.object(browser_window, 'time') as clock,
              patch.object(browser_window, 'window_identity', side_effect=(BadWindow, self.browser.identity))):
            clock.monotonic.side_effect = (0, 0, .5)
            self.assertEqual(self.browser.wait_for_windows(3), [(self.browser.window, self.browser.identity)])
        clock.sleep.assert_called_once_with(.5)

    def test_no_window_before_deadline_stops_before_consent_prompt(self):
        self.browser.root.get_full_property.return_value = None
        with (patch.dict('sys.modules', {'Xlib.error': SimpleNamespace(BadWindow=BadWindow)}),
              patch.object(browser_window, 'time') as clock,
              patch.object(browser_window.subprocess, 'run') as run):
            clock.monotonic.side_effect = (0, 79.75, 79.75, 80)
            with self.assertRaisesRegex(ValueError, 'Move the Codex browser tab'):
                self.browser.pick_window('fixture-thread')
        clock.sleep.assert_called_once_with(.25)
        run.assert_not_called()

    def test_window_discovery_and_prompt_share_one_deadline(self):
        self.browser.wait_for_windows = Mock(return_value=[(self.browser.window, self.browser.identity)])
        with (patch.object(browser_window, 'time') as clock,
              patch.object(browser_window.subprocess, 'run', side_effect=subprocess.TimeoutExpired('zenity', 10)) as run):
            clock.monotonic.side_effect = (10, 80)
            with self.assertRaisesRegex(ValueError, 'did not confirm browser sharing in time'):
                self.browser.pick_window('fixture-thread')
        self.browser.wait_for_windows.assert_called_once_with(90)
        self.assertEqual(run.call_args.kwargs['timeout'], 10)

    def test_already_maximized_window_waits_until_foreground(self):
        self.browser.window.get_full_property.return_value = SimpleNamespace(
            value=['_NET_WM_STATE_MAXIMIZED_VERT', '_NET_WM_STATE_MAXIMIZED_HORZ'])
        self.browser.root.get_full_property.side_effect = (SimpleNamespace(value=[99]), SimpleNamespace(value=[13]))
        self.browser.window.get_attributes.return_value = SimpleNamespace(map_state=2)
        with (patch.object(browser_window, 'window_identity', return_value=self.browser.identity),
              patch.object(browser_window.subprocess, 'run') as run,
              patch.object(browser_window, 'time') as clock):
            self.browser.activate_window()
        clock.sleep.assert_called_once_with(.1)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[0], ['/usr/bin/wmctrl', '-ia', '13'])

    def test_replaced_window_is_never_activated(self):
        with (patch.object(browser_window, 'window_identity', return_value=(25, '26', 'Test page')),
              patch.object(browser_window.subprocess, 'run') as run):
            with self.assertRaisesRegex(ValueError, 'changed or lost focus'):
                self.browser.activate_window()
        run.assert_not_called()
