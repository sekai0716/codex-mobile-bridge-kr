"""Observe the native Windows server's sandbox selection without changing user config."""
from pathlib import Path

from .desktop_runtime import server_arguments


KEY = 'features.windows_sandbox_service'


def server_mode(arguments):
    if server_arguments(arguments, Path('unused.sock')) is None:
        return None
    value, analytics, explicit = False, False, False
    index = 0
    while index < len(arguments):
        item = arguments[index]
        index += 1
        if item in ('--mcp-launch-cwd', '--plugin-mcp-launch-cwd'):
            index += 3
            continue
        if item == '--analytics-default-enabled':
            analytics = True
        if item in ('-c', '--config'):
            if index >= len(arguments):
                return None
            setting = arguments[index]
            index += 1
        elif item.startswith(('-c=', '--config=')):
            setting = item.partition('=')[2]
        else:
            continue
        key, sep, raw = setting.partition('=')
        if sep and key.strip() == KEY:
            parsed = {'true': True, 'false': False}.get(raw.strip())
            if parsed is not None or not explicit:
                value = parsed
            explicit = True
    return analytics, value, explicit


def observed_mode(candidates):
    modes = [mode for args in candidates if (mode := server_mode(args)) is not None]
    if not modes:
        return None
    preferred = any(analytics for analytics, _, _ in modes)
    values = {value for analytics, value, _ in modes if analytics == preferred}
    return values.pop() if len(values) == 1 else None
