#!/usr/bin/env python3
"""Discover backend tests; --source-only excludes native compilation/interpreting."""
import argparse
from pathlib import Path
import os
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]


def prevent_desktop_navigation(event, args):
    """A fixture ID must never reach the test runner's registered Codex app."""
    if event == 'subprocess.Popen':
        program, argv = args[:2]
        if not program or os.path.basename(os.fsdecode(program)) not in ('xdg-open', 'open'):
            return
        targets = argv if isinstance(argv, (tuple, list)) else [argv]
    elif event == 'os.startfile':
        targets = args[:1]
    else:
        return
    if any(os.fsdecode(target).startswith('codex://') for target in targets):
        raise AssertionError('Mock the desktop URL handler before opening a test chat')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-only', action='store_true', help='Skip Swift and Windows native execution fixtures')
    parser.add_argument('-p', '--pattern', default='test_*.py', help='unittest filename pattern')
    args = parser.parse_args()
    sys.addaudithook(prevent_desktop_navigation)
    os.chdir(ROOT)
    sys.path[:0] = [str(ROOT/'tests'), str(ROOT)]
    if args.source_only:
        import test_claude_native_helper
        import test_codex_native_quit
        import test_windows_force_exit_native
        import test_windows_preview_launcher
        import test_zcode_pipe_host
        import test_zcode_starter_bundle
        for cls in (test_claude_native_helper.NativeConsoleSelectors,
                    test_claude_native_helper.DesktopSessionGuards,
                    test_claude_native_helper.WindowsNativeWindowSelectors,
                    test_codex_native_quit.CodexNativeQuit,
                    test_windows_force_exit_native.WindowsForceExitNativeTests,
                    test_windows_preview_launcher.PreviewLauncherTest,
                    test_zcode_pipe_host.HolderLifetime,
                    test_zcode_starter_bundle.ZCodeStarterBundle):
            cls.__unittest_skip__ = True
            cls.__unittest_skip_why__ = 'Source-only run excludes native compilation and execution'
    suite = unittest.defaultTestLoader.discover(str(ROOT/'tests'), pattern=args.pattern)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == '__main__':
    sys.exit(main())
