"""공유 연결이 확인한 Linux Codex 창과 그 Electron 프로세스를 강제 종료한다."""
import os
import re
from pathlib import Path

from bridge.clients.codex.desktop_runtime import hosted_endpoint
from bridge.clients.lifecycle import force_stop_client, inspect_client
from bridge.platforms.linux.desktop import commands
from bridge.platforms.linux.force_exit import CodexNative
from bridge.platforms.posix.force_exit import CHANGED, force_stop


def _is_electron_descendant(pid, main, identities):
    seen = set()
    while pid != main:
        if pid not in identities or pid in seen:
            return False
        seen.add(pid)
        pid = identities[pid]['parent']
    return True


def force_stop_codex(descriptor, *, state):
    """별도 프로필을 제외하고, 공유 소유자가 확인된 경우에만 자식 옵션을 허용한다."""
    if descriptor.get('nativeProfile') or descriptor.get('excludeProfiles') or not state['running']:
        return force_stop_client(descriptor, state=state)

    try:
        endpoint = hosted_endpoint(descriptor['dataDirectory'])
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError('原生桌面接入记录尚未就绪或归属已变化') from exc
    if endpoint is None:
        # 공유 연결을 사용하지 않는 기존 설치는 일반 종료 검증을 그대로 사용한다.
        return force_stop_client(descriptor, state=state)

    executable = Path(descriptor['executable']).resolve()
    owner = endpoint['record']['app']
    main = owner['pid']
    current = inspect_client(descriptor)
    inventory = set(current['pids'])
    if (state['mainPids'] != [main] or current['mainPids'] != [main] or current['unknown']
            or inventory != set(state['pids']) or main not in inventory or owner['image'] != str(executable)):
        raise ValueError(CHANGED)

    argv = commands(current['pids'])
    if set(argv) != inventory:
        raise ValueError(CHANGED)
    native = CodexNative()
    try:
        identities = {pid: native.identity(pid) for pid in argv}
    except OSError as exc:
        raise ValueError(CHANGED) from exc
    main_identity = identities[main]
    if main_identity['birth'][:2] != (owner['bootId'], owner['startTicks']):
        raise ValueError(CHANGED)

    prefix = str(executable)
    for pid, command in argv.items():
        identity = identities[pid]
        if (identity['uid'] != os.geteuid() or identity['ruid'] != os.getuid() or identity['image'] != prefix
                or identity['birth'][2:] != main_identity['birth'][2:]
                or (command != prefix and not command.startswith(prefix + ' '))):
            raise ValueError(CHANGED)
        arguments = command[len(prefix):]
        if re.search(r'(?:^|\s)(?:--(?:eval|print|run|profile|expose-internals)|-[ep])(?:[=\s]|$)', arguments):
            raise ValueError(CHANGED)
        if pid == main:
            if re.search(r'(?:^|\s)--user-data-dir(?:[=\s]|$)', arguments):
                raise ValueError(CHANGED)
        elif (not re.search(r'(?:^|\s)--type(?:=|\s+)(?:zygote|renderer|gpu-process|utility)(?:\s|$)', arguments)
              or not _is_electron_descendant(pid, main, identities)):
            # 별도 CLI나 셸에서 띄운 앱은 같은 실행 파일이어도 자식 집합에서 제외한다.
            raise ValueError(CHANGED)

    def verify_owner():
        # pidfd를 확보하는 동안 공유 연결이 다른 앱으로 넘어갔는지 다시 확인한다.
        selected = hosted_endpoint(descriptor['dataDirectory'])
        if selected is None or selected['generation'] != endpoint['generation'] or selected['record']['app'] != owner:
            raise ValueError(CHANGED)

    force_stop(executable, argv, native=native, expected_identities=identities, first_pid=main, verify_owner=verify_owner)
