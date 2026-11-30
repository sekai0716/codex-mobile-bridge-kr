"""Read-only connection and dispatcher checks for the Windows restart decision."""
import hashlib
from pathlib import Path
import subprocess
import time

from .desktop_runtime import _read, directory
from .ipc import DesktopIPC, IPCError
from .transport import ipc_endpoint


_version_checks = {}


def wait_servers(owners, *, timeout=35):
    from .desktop_runtime import runtime_alive
    deadline = time.monotonic() + timeout
    while any(runtime_alive(owner) for owner in owners):
        if time.monotonic() >= deadline:
            raise ValueError('이전 Codex 데스크톱의 로컬 서버가 아직 종료되지 않았습니다.')
        time.sleep(.2)


def ready_route(home):
    probe = DesktopIPC(ipc_endpoint(home), codex_home=home)
    try:
        probe.connect(deadline=time.monotonic() + 8)
        return 'shared' if probe.hosted else 'direct'
    except (IPCError, OSError, ValueError, KeyError, TypeError):
        return None
    finally:
        probe.close()


def dispatcher_version(home):
    from bridge.platforms.windows.codex_launch import owned_launcher
    root = directory(home)
    try:
        record = _read(root / 'ordinary-launch.json')
        path = Path(record['dispatcher'])
        if not owned_launcher(path, root):
            return 'unknown'
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != path.parent.name:
            return 'unknown'
        cached = _version_checks.get(digest)
        if cached and time.monotonic() < cached[0]:
            return cached[1]
        status = 'unknown'
        try:
            result = subprocess.run([str(path), '--version'], stdin=subprocess.DEVNULL, capture_output=True,
                                    timeout=6, creationflags=subprocess.CREATE_NO_WINDOW)
            if result.returncode == 1 and not (result.stdout or result.stderr):
                status = 'restart-required'
            elif result.returncode == 0 and result.stdout.strip():
                status = 'ready'
        except (OSError, subprocess.TimeoutExpired):
            pass
        _version_checks[digest] = (time.monotonic()+60 if status == 'unknown' else float('inf'), status)
        return status
    except (OSError, ValueError, KeyError, TypeError):
        return 'unknown'


def restart_notice(home, owner, previous):
    generation = {'pid': owner['pid'], 'created': owner['created']}
    if previous.get('instance') == generation:
        if previous.get('dispatcherStatus') != 'unknown' or previous['retryAfter'] > time.monotonic():
            return previous
    status = dispatcher_version(home)
    reason = ('Codex 중계기가 버전 출력 없이 종료됐습니다. 작업을 마친 뒤 연결 초기화를 선택하세요.'
              if status == 'restart-required' else '실행 중인 Codex에 연결할 수 없습니다. 작업을 마친 뒤 연결 초기화를 선택하세요.')
    return {'state':'waiting', 'reason':reason, 'instance':generation, 'dispatcherStatus':status,
            'retryAfter':time.monotonic()+60}
