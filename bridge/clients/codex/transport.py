"""Select a byte-stream transport without changing desktop IPC framing."""
import os
from pathlib import Path

from bridge.platforms.posix.transport import connect_stream as connect_unix_stream
from bridge.platforms.windows.transport import WindowsPipe


WINDOWS_DESKTOP_PIPE = r'\\.\pipe\codex-ipc'


def ipc_endpoint(codex_home):
    if os.name == 'nt':
        return WINDOWS_DESKTOP_PIPE
    return str(Path(codex_home) / 'ipc/ipc.sock')


def connect_stream(path, timeout=5):
    if os.name == 'nt':
        return WindowsPipe.connect(str(path), timeout)
    return connect_unix_stream(path, timeout)


def endpoint_identity(path):
    """Unix routers can replace a pathname while old connections stay alive."""
    if os.name == 'nt':
        return None
    try:
        info = os.stat(path)
        return info.st_dev, info.st_ino
    except OSError:
        return None
