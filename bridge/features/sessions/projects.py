"""Gateway-owned explicit project selections, isolated by execution host."""
import hashlib
import json
import logging
import os
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

from bridge.app.lifecycle import private_json
from bridge.features.sessions.create import local_project_path, project_directory


def sidebar_roots(home):
    """Codex의 현재 로컬 프로젝트만 읽는다. 키가 없는 구형 앱과 빈 목록을 구분한다."""
    database = home / '.codex-global-state.sqlite'
    if not database.is_file():
        return None
    mapping_key = 'app-server-project-id-by-legacy-project-id-by-host'
    try:
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
            settings = {key: json.loads(value) for key, value in db.execute(
                "SELECT key, value FROM settings WHERE scope='global' AND key IN (?, ?)",
                ('local-projects', mapping_key))}
        if 'local-projects' not in settings:
            return None
        mapping = settings.get(mapping_key, {}).get('local:' + str(home.resolve()), {})
        rows = []
        for project in settings['local-projects'].values():
            if not isinstance(project, dict):
                continue
            identifier = project.get('id')
            paths = project.get('rootPaths') or []
            if not isinstance(paths, list) or not isinstance(identifier, str) or not identifier:
                continue
            native_id = mapping.get(identifier)
            if native_id is not None and not isinstance(native_id, str):
                continue
            for path in paths:
                name = project.get('name')
                rows.append({'id': native_id, 'sidebarId': identifier, 'name': name if isinstance(name, str) else None,
                             'cwd': path, 'rootCount': len(paths)})
        return rows
    except (sqlite3.Error, ValueError, AttributeError, KeyError, TypeError, OSError) as exc:
        raise ValueError('Codex 앱의 프로젝트 목록을 읽지 못했습니다. 잠시 후 다시 시도해 주세요.') from exc


def desktop_choices(home, projects, roots):
    """앱의 프로젝트 ID와 선택한 루트를 함께 보존한다."""
    try:
        sidebar = sidebar_roots(home)
    except ValueError:
        # 손상된 사이드바 때문에 세션 DB에서 확인한 프로젝트까지 숨기지 않는다.
        logging.getLogger(__name__).warning('Cannot read Codex sidebar projects. Using registered roots only.')
        sidebar = []
    registered = {row['id'] for row in roots}
    legacy = sidebar is None
    if legacy:
        sidebar = [{'id': p.get('nativeProjectId'), 'sidebarId': p['key'].partition('|')[2],
                    'cwd': path, 'rootCount': len(p['rootPaths']), 'name': p.get('name')}
                   for p in projects if p['host'] == 'local' and p.get('rootPaths') for path in p['rootPaths']]
    projects = [p for p in projects if p['host'] != 'local' or
                (legacy and 'rootPaths' not in p and p['key'].partition('|')[2] not in registered)]
    by_path = {}
    native_paths = set()
    group_keys = {}
    for row in [*roots, *sidebar]:
        project_id = row['id']
        from_sidebar = 'sidebarId' in row
        identifier = project_id or row.get('sidebarId')
        if not isinstance(identifier, str) or not identifier or identifier == 'independent' or '|' in identifier:
            continue
        cwd = local_project_path(row['cwd'])
        if not cwd:
            continue
        try:
            identity = project_directory(cwd)
        except (OSError, ValueError):
            continue
        path = os.path.normcase(identity['cwd'])
        group_key = 'local|' + row['sidebarId'] if from_sidebar else 'local|' + identifier
        if from_sidebar and (identifier in registered or path in native_paths):
            # 채팅 목록의 옛 그룹 키는 ID와 실제 경로가 모두 맞을 때만 기본 선택에 사용한다.
            current = by_path.get(path)
            if current and current['nativeProjectId'] == identifier:
                group_keys[identifier] = group_key
            continue
        if not from_sidebar:
            native_paths.add(path)
        # 같은 경로를 서로 다른 프로젝트가 가리키면 임의로 하나를 선택하지 않는다.
        name = row['name'] if isinstance(row['name'], str) and row['name'] else Path(identity['cwd']).name or identity['cwd']
        key = 'local|' + identifier
        if row['rootCount'] > 1:
            key += '|root:' + hashlib.sha256(path.encode()).hexdigest()
            name = name + ' · ' + identity['cwd']
        if path in by_path:
            if by_path[path] and by_path[path]['key'] != key:
                by_path[path] = None
            continue
        version = hashlib.sha256(json.dumps([identifier, identity], sort_keys=True).encode()).hexdigest()
        by_path[path] = {'key': key, 'groupKey': group_key, 'host': 'local', 'hostLabel': '이 컴퓨터', 'name': name,
                         'cwd': identity['cwd'], 'directoryIdentity': identity,
                         'nativeProjectId': project_id, 'projectVersion': version,
                         'legacyProject': legacy and from_sidebar and not project_id}
    # 그룹 키는 프로젝트 단위다. 구형 목록에 없는 새 루트도 같은 그룹 안에서 경로로 구분한다.
    for choice in by_path.values():
        if choice:
            choice['groupKey'] = group_keys.get(choice['nativeProjectId'], choice['groupKey'])
            projects.append(choice)
    return projects


class Projects:
    def __init__(self, directory):
        self.path = Path(directory)/'projects.json'
        self.lock = threading.RLock()
        self.rows = json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {}

    def list(self, hosts):
        with self.lock:
            return [dict(row) for row in self.rows.values() if row['host'] in hosts]

    def get(self, key):
        with self.lock:
            return dict(self.rows[key]) if key in self.rows else None

    def save(self, host, label, identity, *, scope=None, **details):
        key = host + '|directory:' + hashlib.sha256(identity['cwd'].encode('utf-8')).hexdigest()
        if scope:
            key = scope + '|' + key
        row = {'key': key, 'host': host, 'hostLabel': label, 'cwd': identity['cwd'],
               'name': identity['cwd'].replace('\\', '/').rstrip('/').rsplit('/', 1)[-1] or identity['cwd'],
               'directoryIdentity': identity, **details}
        with self.lock:
            updated = {**self.rows, key: row}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            private_json(self.path, updated)
            self.rows = updated
        return dict(row)
