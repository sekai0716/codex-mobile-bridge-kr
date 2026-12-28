"""Verified Windows Desktop launch, recovery and connection checks."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import subprocess
import time

from .desktop_runtime import _read, directory
from .ipc import DesktopIPC, IPCError
from .transport import ipc_endpoint


_version_checks = {}


def prompt_id(owner):
    return hashlib.sha256(f"{owner['pid']}:{owner['created']}".encode()).hexdigest()[:24]


def migrate_dispatcher(home):
    """Retire only an authenticated legacy dispatcher registration."""
    if os.name != 'nt':
        return None
    from bridge.platforms.windows.codex_launch import retire_user_dispatcher
    try:
        retire_user_dispatcher(directory(home))
    except (OSError, KeyError, TypeError, ValueError) as exc:
        return str(exc)
    return None


def desktop_cli(application, cli):
    """Only the downloaded Codex cache may substitute for a bundled CLI.

    The Store GUI must still launch its own native CLI. Standalone sessions
    keep their selected CLI. Custom paths never silently change.
    """
    from bridge.platforms.windows.package_runtime import is_codex_gui
    if not is_codex_gui(application):
        return cli
    from bridge.platforms.windows.discovery import cached_runtime_candidates
    bundled = Path(application).parent/'resources/codex.exe'
    if cli and bundled.is_file() and (Path(cli) == bundled or Path(cli) in cached_runtime_candidates(cli)):
        return str(bundled)
    raise ValueError('현재 Windows에 등록된 Codex 앱과 내장 CLI 경로를 확인할 수 없습니다.')


def selected_executable(executable, cli, *, sessions=None):
    """Use the current GUI for a Desktop-owned CLI, preserving custom selections."""
    config = getattr(sessions, 'config', None)
    if isinstance(config, dict):
        row = config.get('discovered', {}).get('codex', {})
        if row.get('pendingInstallation'):
            executable = row['executable']
        elif not executable:
            executable = row.get('executable')
    if not executable and cli:
        from bridge.platforms.windows.discovery import cached_runtime_candidates
        if Path(cli) in cached_runtime_candidates(cli):
            from bridge.platforms.windows.discovery_ext import codex_alias_target
            executable = codex_alias_target()
            if not executable:
                raise ValueError('Codex 실행 별칭을 확인할 수 없습니다.')
    return executable


def current_application(app, cli):
    """Follow a Store update only for the packaged App paired with this CLI."""
    from bridge.platforms.windows.package_runtime import is_codex_gui
    from bridge.platforms.windows.discovery_ext import codex_alias_target, application_execution_alias
    from bridge.clients.desktop_app import DesktopApp
    if not is_codex_gui(app.executable):
        return app
    candidate = codex_alias_target()
    if (not cli or not candidate or not candidate.is_file() or not (candidate.parent/'resources/codex.exe').is_file()
            or Path(desktop_cli(candidate, cli)) != candidate.parent/'resources/codex.exe'):
        raise ValueError('현재 Windows에 등록된 Codex 앱과 내장 CLI 경로를 확인할 수 없습니다.')
    if candidate == app.executable:
        return app
    if app.processes():
        raise ValueError('업데이트 전 Codex가 실행 중입니다. 종료한 뒤 다시 확인하세요.')
    alias = application_execution_alias(candidate)
    if not alias or alias.name.casefold() != 'chatgpt-desktop.exe':
        raise ValueError('Codex의 공식 실행 별칭을 확인할 수 없습니다.')
    return DesktopApp(candidate, app.home)


def check_account_launch(app, home, cli):
    """Do not close the GUI or change credentials with stale relay settings."""
    from .desktop_runtime import launch_environment, launcher_settings, settings
    current = current_application(app, cli)
    if current.executable != app.executable:
        raise ValueError('Codex가 업데이트되었습니다. 앱을 다시 검색한 뒤 전환하세요.')
    if launch_environment(home, app.executable):
        launcher_settings(app.executable)
        if Path(settings(home)['cli']) != Path(desktop_cli(app.executable, cli)):
            raise ValueError('Codex 실행 경로가 변경되었습니다. 연결 초기화 후 전환하세요.')


def recovery_application(previous, home, cli):
    """An interrupted switch cannot use the normal rescan/reinitialize actions."""
    from .desktop_runtime import launcher_settings, settings, validate_runtime
    from bridge.platforms.windows.package_runtime import FAMILY, is_codex_gui
    app = current_application(previous, cli)
    saved = settings(home)
    if (saved and app.executable != previous.executable and is_codex_gui(app.executable)
            and saved.get('sandboxFamily') == FAMILY and Path(saved['application']) == previous.executable
            and Path(saved['cli']) == previous.executable.parent/'resources/codex.exe'):
        launcher_settings(app.executable)
        validate_runtime(desktop_cli(app.executable, cli))
        return app, saved
    check_account_launch(app, home, cli)
    return app, None


@contextmanager
def recover_launch(app, cancelled):
    """Called under the lifecycle lock only after the previous tree exited.

    Leave the pending receipt in place on failure. Even a successful native
    fallback is not a working relay, and must not trigger a second restart.
    """
    from .desktop_runtime import wait_stopped
    from bridge.platforms.windows.package_runtime import APP_ID
    from bridge.platforms.windows.discovery_ext import application_user_model_id
    def already_running():
        child = getattr(app, 'child', None)
        if child is not None and callable(getattr(child, 'poll', None)) and child.poll() is None:
            return True
        return app.processes() or cancelled()

    try:
        yield
    except Exception as original:
        try:
            if cancelled() or already_running():
                raise ValueError('기존 앱이 실행 중이거나 작업이 취소되어 추가 실행하지 않았습니다.')
            if (app.home != (Path.home()/'.codex').resolve()
                    or application_user_model_id(app.executable) != APP_ID):
                raise ValueError('기본 프로필과 공식 앱을 확인할 수 없습니다.')
            wait_stopped(app.home)
            if ready_route(app.home) or already_running():
                raise ValueError('앱 또는 연결 상태가 변경되었습니다.')
            # Explorer uses the registered App identity, not the relay environment.
            explorer = Path(os.environ['SystemRoot'])/'explorer.exe'
            subprocess.Popen([str(explorer), 'shell:AppsFolder\\'+APP_ID],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
            detail = '공식 앱으로 한 번 열기를 요청했습니다. 자동 재시작을 중단합니다.'
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            detail = f'일반 실행 보류. {exc}'
        raise ValueError(f'Codex 중계 시작 실패. {original} {detail}') from original


def server_snapshot(application, identities):
    from bridge.platforms.windows.desktop import bundled_cli_processes
    from bridge.platforms.windows.discovery_ext import application_user_model_id
    from bridge.platforms.windows.package_runtime import APP_ID
    from .desktop_runtime import process_identity
    from .windows_sandbox import observed_mode, server_mode
    if application_user_model_id(application) != APP_ID:
        return None, []
    candidates = bundled_cli_processes(application, identities)
    owners = []
    for pid, args in candidates:
        if server_mode(args) is None:
            continue
        try:
            owner = process_identity(pid)
        except ProcessLookupError:
            continue
        if Path(owner['image']) != application.parent/'resources/codex.exe':
            raise ValueError('Codex 로컬 서버의 실행 파일이 변경되었습니다.')
        owners.append(owner)
    return observed_mode(args for _, args in candidates), owners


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
    from bridge.platforms.windows.codex_launch import get_environment, owned_launcher
    root = directory(home)
    try:
        record = _read(root / 'ordinary-launch.json')
        path = Path(record['dispatcher'])
        if str(path) != get_environment() or not owned_launcher(path, root):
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
        if previous.get('dispatcherStatus') and (previous['dispatcherStatus'] != 'unknown' or previous['retryAfter'] > time.monotonic()):
            return previous
    status = dispatcher_version(home)
    reason = ('Codex 중계기가 버전 출력 없이 종료됐습니다. 작업을 마친 뒤 연결 초기화를 선택하세요.'
              if status == 'restart-required' else '실행 중인 Codex에 연결할 수 없습니다. 작업을 마친 뒤 연결 초기화를 선택하세요.')
    return {'state':'waiting', 'reason':reason, 'instance':generation, 'dispatcherStatus':status,
            'retryAfter':time.monotonic()+60}
