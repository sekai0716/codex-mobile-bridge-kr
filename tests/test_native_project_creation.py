"""Native membership is separate from cwd; no fixture starts a model."""
import json
import sqlite3
import tempfile
import time
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from bridge.app.service import Bridge
from bridge.clients.claude.adapter import Claude
from bridge.clients.errors import BridgeUnavailable
from bridge.features.sessions.create import CreationError, CreationUnavailable, create_empty
from bridge.features.sessions.store import StoreUnavailable

ROOT = Path(__file__).resolve().parents[1]


class NativeCodexProjects(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=ROOT/'.tmp')
        self.addCleanup(temporary.cleanup)
        self.cwd = str(Path(temporary.name).resolve())
        self.thread_id = str(uuid.uuid4())
        self.calls = []
        self.pages = [{'data': [], 'nextCursor': None}]
        self.confirmed = 'native-project'

    def request(self, method, params):
        self.calls.append((method, params))
        if method == 'project/list':
            return self.pages.pop(0)
        if method == 'project/create':
            return {'project': {'id': 'native-project'}}
        if method in ('thread/start', 'thread/read'):
            return {'thread': {'id': self.thread_id, 'projectId': self.confirmed}}
        if method == 'thread/name/set':
            return {}
        self.fail('Unexpected runtime operation: ' + method)

    def create(self, project=None, supported=True):
        with patch('bridge.features.sessions.create._native_project_support', return_value=supported), \
             patch('bridge.features.sessions.create._runtime_operation', side_effect=lambda a,b,c,run: run(self.request)):
            return create_empty('fixture', self.cwd, self.cwd, 'A chat', project=project)

    def test_runtime_only_project_does_not_claim_native_sidebar_registration(self):
        with self.assertRaisesRegex(CreationUnavailable, '电脑 App 项目与运行时'):
            self.create({'name': 'Project', 'required': True})
        self.assertEqual(self.calls, [('project/list', {'cursor': None, 'limit': 100})])

    def test_reuses_paginated_native_project_with_canonical_root_without_mutating_it(self):
        alias = Path(self.cwd)/'alias'
        alias.symlink_to(self.cwd, target_is_directory=True)
        self.pages = [{'data': [], 'nextCursor': 'second'},
                      {'data': [{'id': 'native-project', 'name': 'Original', 'roots': [{'path': str(alias)}]}]}]
        self.create({'name': 'Original', 'required': True})
        self.assertEqual(self.calls[1], ('project/list', {'cursor': 'second', 'limit': 100}))
        self.assertNotIn('project/create', [method for method, _ in self.calls])
        self.assertEqual(self.calls[2][1]['projectId'], 'native-project')

    def test_ambiguous_same_directory_projects_never_start_a_thread(self):
        self.pages = [{'data': [{'id': value, 'name': value, 'roots': [{'path': self.cwd}]} for value in ('one', 'two')]}]
        with self.assertRaisesRegex(CreationError, '多个原生项目'):
            self.create({'name': 'Unmatched', 'required': True})
        self.assertEqual([method for method, _ in self.calls], ['project/list'])

    def test_display_name_cannot_disambiguate_two_native_projects_at_one_root(self):
        self.pages = [{'data': [{'id': value, 'name': value, 'roots': [{'path': self.cwd}]} for value in ('one', 'two')]}]
        with self.assertRaises(CreationUnavailable):
            self.create({'name': 'one', 'required': True})
        self.assertEqual([method for method, _ in self.calls], ['project/list'])

    def test_sqlite_project_id_and_root_must_still_match_before_thread_start(self):
        selected = {'id': 'native-project', 'name': 'autobot', 'required': True}
        replacement = {'id': 'replacement', 'name': 'autobot', 'roots': [{'path': self.cwd}]}
        moved = {**selected, 'roots': [{'path': str(Path(self.cwd)/'other')}]}
        for current_projects in ([], [replacement], [moved, replacement]):
            with self.subTest(current_projects=current_projects):
                self.calls.clear()
                self.pages = [{'data': current_projects}]
                with self.assertRaises(CreationError):
                    self.create(selected)
                self.assertEqual([method for method, _ in self.calls], ['project/list'])

    def test_wrong_cwd_in_the_same_project_never_confirms_creation(self):
        request = self.request
        for changed in ('thread/start', 'thread/read'):
            with self.subTest(changed=changed):
                self.calls.clear()
                other = str(Path(self.cwd)/'other')
                self.pages = [{'data': [{'id': 'native-project', 'name': 'Example',
                                        'roots': [{'path': self.cwd}, {'path': other}]}]}]
                def different(method, params):
                    result = request(method, params)
                    if method in ('thread/start', 'thread/read'):
                        result['thread']['cwd'] = other if method == changed else self.cwd
                    return result
                with patch.object(self, 'request', different), self.assertRaises(CreationError):
                    self.create({'id': 'native-project', 'required': True})
                self.assertEqual([m for m, _ in self.calls].count('thread/start'), 1)
                self.assertEqual(self.calls[-1][0], changed)

    def test_unconfirmed_assignment_keeps_uncertain_outcome_without_retry(self):
        self.confirmed = None
        self.pages = [{'data': [{'id': 'native-project', 'name': 'Project', 'roots': [{'path': self.cwd}]}]}]
        with self.assertRaisesRegex(CreationError, '不要重复创建'):
            self.create({'name': 'Project', 'required': True})
        self.assertEqual(sum(method == 'thread/start' for method, _ in self.calls), 1)

    def test_independent_and_old_saved_project_can_keep_existing_runtime_path(self):
        for project in (None, {'name': 'Saved', 'required': False}):
            self.calls.clear()
            self.create(project, supported=False)
            self.assertEqual(self.calls[0], ('thread/start', {'cwd': self.cwd, 'ephemeral': False}))

    def test_old_runtime_rejects_new_directory_before_runtime_start(self):
        from bridge.features.sessions.create import _native_project_support
        with patch('bridge.features.sessions.create.subprocess.run', return_value=Mock(returncode=0)), \
             patch('bridge.features.sessions.create._runtime_operation') as runtime:
            with self.assertRaisesRegex(CreationUnavailable, '原生项目关联'):
                create_empty('old-runtime', self.cwd, self.cwd, 'New', project={'required': True})
            runtime.assert_not_called()
            self.assertFalse(_native_project_support('old-runtime', False))


class NativeProjectSelection(unittest.TestCase):
    def test_gateway_and_native_canonical_root_are_one_choice_with_existing_project_fallback(self):
        temporary = tempfile.TemporaryDirectory(dir=ROOT/'.tmp')
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        alias = root/'alias'
        alias.symlink_to(root, target_is_directory=True)
        bridge = Bridge(root, root/'data')
        self.addCleanup(bridge.close)
        bridge.hosts.projects = lambda: [{'key': 'local|native', 'host': 'local',
            'name': 'Original native project', 'cwd': str(alias)}]
        bridge.hosts.hosts = lambda: {}
        bridge.store.list = lambda **kwargs: []
        registered = bridge.register_project(str(root))
        choices = bridge.projects()
        self.assertEqual(len(choices), 1)
        self.assertTrue(choices[0]['nativeProject'])
        bridge.ipc.connect = Mock()
        with patch('bridge.app.service.create_empty', return_value=str(uuid.uuid4())) as create, \
             patch('bridge.app.service.open_in_desktop'):
            bridge.create_chat(registered['key'], 'Selected chat', str(uuid.uuid4()))
        self.assertFalse(create.call_args.kwargs['project']['required'])


class NativeSidebarRegistration(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=ROOT/'.tmp')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.bridge = Bridge(self.root, self.root/'data')
        self.addCleanup(self.bridge.close)
        self.native = []
        self.bridge.hosts.projects = lambda: list(self.native)
        self.bridge.hosts.hosts = lambda: {}
        self.bridge.store.list = lambda **kwargs: []
        self.bridge.ipc.connect = Mock()
        self.project = self.bridge.register_project(str(self.root))
        self.rid = str(uuid.uuid4())
        self.tid = str(uuid.uuid4())

    def register_native(self, cwd):
        self.native.append({'key': 'local|native-ui', 'host': 'local', 'name': 'Native UI', 'cwd': cwd})

    def register_sqlite_project(self, project_id, *roots):
        """Simulate desktop registration in the native database with no legacy sidebar row."""
        with closing(sqlite3.connect(self.root/'state_5.sqlite')) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY, name TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS project_roots(project_id TEXT, position INTEGER, path TEXT)')
            db.execute('INSERT INTO projects VALUES (?, ?)', (project_id, 'autobot'))
            db.executemany('INSERT INTO project_roots VALUES (?, ?, ?)',
                           [(project_id, index, str(root)) for index, root in enumerate(roots)])

    def test_single_root_sqlite_only_project_is_selectable_and_opens_once_without_registering(self):
        root = self.root / 'autobot'
        root.mkdir()
        project_id = str(uuid.uuid4())
        self.register_sqlite_project(project_id, root)
        choices = [p for p in self.bridge.projects(host='local') if p['cwd'] == str(root)]
        self.assertEqual(len(choices), 1)
        project, = choices
        self.assertTrue(project['nativeProject'])
        self.assertEqual(project['key'], 'local|' + project_id)
        self.assertEqual(self.bridge.project_host(project['key']), 'local')
        self.assertEqual(self.bridge.project_trust(project['key']), {'required': False})
        with patch('bridge.app.service.open_project_in_desktop') as register, \
                patch('bridge.app.service.create_empty', return_value=self.tid) as create, \
                patch('bridge.app.service.open_in_desktop'):
            for _ in range(2):
                self.bridge.create_chat(project['key'], 'Chat', self.rid)
            register.assert_not_called()
            create.assert_called_once()
            self.assertEqual(create.call_args.kwargs['project']['id'], project_id)
        self.register_native(str(root))
        self.assertEqual(len([p for p in self.bridge.projects() if p['cwd'] == str(root)]), 1)

    def test_reassigned_legacy_project_key_never_opens_a_different_database_project(self):
        original, moved = self.root/'autobot', self.root/'moved'
        original.mkdir()
        moved.mkdir()
        self.register_native(str(original))
        self.register_sqlite_project('native-ui', moved)
        self.register_sqlite_project('replacement', original)
        choices = {p['key']: p['cwd'] for p in self.bridge.projects(host='local')}
        self.assertEqual(choices['local|native-ui'], str(moved))
        self.assertEqual(choices['local|replacement'], str(original))
        with patch('bridge.app.service.create_empty', return_value=self.tid) as create, \
                patch('bridge.app.service.open_in_desktop'):
            self.bridge.create_chat('local|native-ui', 'Chat', self.rid)
            self.assertEqual(create.call_args.kwargs['project']['id'], 'native-ui')

    def test_app_sqlite_projects_refresh_without_restarting_or_using_old_json(self):
        from bridge.clients.codex.remote import AppHosts
        self.bridge.hosts = AppHosts(self.root)
        path = self.root / 'fresh'
        path.mkdir()
        row = {'name': 'New project', 'id': 'sidebar-id', 'rootPaths': [str(path)]}
        legacy = {'id': 'old', 'name': 'Removed', 'rootPaths': [str(path)]}
        (self.root/'.codex-global-state.json').write_text(json.dumps({'local-projects': {'old': legacy}}))
        with closing(sqlite3.connect(self.root/'.codex-global-state.sqlite')) as db:
            db.execute('CREATE TABLE settings(scope TEXT, key TEXT, value TEXT, PRIMARY KEY(scope,key)) WITHOUT ROWID')
            db.execute("INSERT INTO settings VALUES ('global','local-projects','{}')")
            db.execute("INSERT INTO settings VALUES ('other','local-projects',?)", (json.dumps({'old': legacy}),))
            db.commit()
            self.assertEqual([p['key'] for p in self.bridge.projects()], [self.project['key']])
            db.execute("UPDATE settings SET value=? WHERE scope='global'", (json.dumps({'sidebar-id': row}),))
            db.execute("INSERT INTO settings VALUES ('global','app-server-project-id-by-legacy-project-id-by-host',?)",
                       (json.dumps({'local:' + str(self.root): {'sidebar-id': 'registered'}}),))
            db.commit()
            choice, = [p for p in self.bridge.projects() if p['cwd'] == str(path)]
            self.assertEqual(choice['name'], 'New project')
            with patch('bridge.app.service.create_empty', return_value=self.tid) as create, \
                    patch('bridge.app.service.open_in_desktop'), patch('bridge.app.service.open_project_in_desktop') as launch:
                self.bridge.create_chat(choice['key'], '', self.rid)
                self.assertEqual(create.call_args.kwargs['project']['id'], 'registered')
                launch.assert_not_called()
            self.register_sqlite_project('registered', path)
            self.assertEqual(len([p for p in self.bridge.projects() if p['cwd'] == str(path)]), 1)

    def test_json_sidebar_selects_each_root_by_path_and_preserves_legacy_creation(self):
        from bridge.clients.codex.remote import AppHosts
        self.bridge.hosts = AppHosts(self.root)
        paths = [self.root/'first', self.root/'second']
        for directory in paths:
            directory.mkdir()
        sidebar = self.root/'.codex-global-state.json'
        project = {'id': 'ui', 'name': 'Legacy', 'rootPaths': list(map(str, paths))}
        sidebar.write_text(json.dumps({'local-projects': {'ui': project}}))
        choices = [p for p in self.bridge.projects() if p['cwd'] in project['rootPaths']]
        self.assertEqual(len(choices), 2)
        first = choices[0]
        project['rootPaths'].reverse()
        sidebar.write_text(json.dumps({'local-projects': {'ui': project}}))
        with patch('bridge.app.service.create_empty', return_value=self.tid) as create, \
             patch('bridge.app.service.open_in_desktop'):
            self.bridge.create_chat(first['key'], '', self.rid, project_version=first['projectVersion'])
            self.assertEqual(create.call_args.args[2], first['cwd'])
            self.assertFalse(create.call_args.kwargs['project']['required'])

    def test_project_root_replaced_during_runtime_listing_blocks_thread_start(self):
        path = self.root/'target'
        path.mkdir()
        self.register_sqlite_project('mapped', path)
        selected = next(p for p in self.bridge.projects() if p['cwd'] == str(path))
        def request(method, params):
            self.assertEqual(method, 'project/list', 'A replaced directory must not reach thread/start')
            path.rename(self.root/'moved')
            path.mkdir()
            return {'data': [{'id': 'mapped', 'roots': [{'path': str(path)}]}]}
        with patch('bridge.features.sessions.create._native_project_support', return_value=True), \
             patch('bridge.features.sessions.create._runtime_operation', side_effect=lambda exe, home, cwd, fn: fn(request)):
            with self.assertRaises(CreationUnavailable):
                self.bridge.create_chat(selected['key'], '', self.rid)

    def test_json_mapping_never_redirects_a_moved_id_to_a_replacement_project(self):
        from bridge.clients.codex.remote import AppHosts
        self.bridge.hosts = AppHosts(self.root)
        source, moved = self.root/'source', self.root/'moved'
        source.mkdir()
        moved.mkdir()
        project = {'id': 'ui', 'name': 'Legacy', 'rootPaths': [str(source)]}
        (self.root/'.codex-global-state.json').write_text(json.dumps({
            'local-projects': {'ui': project},
            'app-server-project-id-by-legacy-project-id-by-host': {'local:' + str(self.root): {'ui': 'mapped'}}}))
        old = next(p for p in self.bridge.projects() if p['cwd'] == str(source))
        self.assertEqual(old['groupKey'], 'local|ui')
        self.register_sqlite_project('mapped', moved)
        self.register_sqlite_project('replacement', source)
        with patch('bridge.app.service.create_empty') as create, self.assertRaises(ValueError):
            self.bridge.create_chat(old['key'], '', self.rid, project_version=old.get('projectVersion'))
        create.assert_not_called()

    def test_json_extended_windows_local_drive_is_selectable_without_probing_unc_paths(self):
        from bridge.features.sessions.projects import desktop_choices
        import ntpath
        from types import SimpleNamespace
        drive = r'D:\work\PROJECT'
        saved = [{'host': 'local', 'key': 'local|old', 'name': 'Windows',
                  'rootPaths': [r'\\?\D:\work\PROJECT', r'\\server\share', r'\\?\UNC\server\share', r'\\.\device']}]
        windows = SimpleNamespace(name='nt', path=ntpath)
        with patch('bridge.features.sessions.projects.os', windows), \
             patch('bridge.features.sessions.create.os', windows), \
             patch('bridge.features.sessions.projects.project_directory', return_value={'cwd': drive}) as lookup:
            choices = desktop_choices(self.root, saved, [])
        self.assertEqual([p['cwd'] for p in choices], [drive])
        lookup.assert_called_once_with(drive)

    def test_group_key_tracks_mapped_project_only_at_the_original_root(self):
        from bridge.clients.codex.remote import AppHosts
        self.bridge.hosts = AppHosts(self.root)
        project = {'id': 'ui', 'name': 'Existing', 'rootPaths': [str(self.root)]}
        (self.root/'.codex-global-state.json').write_text(json.dumps({
            'local-projects': {'ui': project},
            'app-server-project-id-by-legacy-project-id-by-host': {'local:' + str(self.root): {'ui': 'registered'}}}))
        self.register_sqlite_project('registered', self.root)
        selected, = self.bridge.projects()
        self.assertEqual(selected['groupKey'], 'local|ui')
        self.assertEqual(selected['nativeProjectId'], 'registered')

    def test_migrated_group_matches_both_native_roots_when_json_only_lists_one(self):
        from bridge.clients.codex.remote import AppHosts
        self.bridge.hosts = AppHosts(self.root)
        paths = [self.root/'one', self.root/'two']
        for path in paths:
            path.mkdir()
        project = {'id': 'ui', 'name': 'Existing', 'rootPaths': [str(paths[0])]}
        (self.root/'.codex-global-state.json').write_text(json.dumps({
            'local-projects': {'ui': project},
            'app-server-project-id-by-legacy-project-id-by-host': {'local:' + str(self.root): {'ui': 'registered'}}}))
        self.register_sqlite_project('registered', *paths)
        choices = [p for p in self.bridge.projects() if p.get('groupKey') == 'local|ui']
        self.assertCountEqual([p['cwd'] for p in choices], list(map(str, paths)))

    def test_sqlite_sidebar_id_cannot_duplicate_an_unrelated_native_selection_key(self):
        source, moved = self.root/'source', self.root/'moved'
        source.mkdir()
        moved.mkdir()
        self.register_sqlite_project('same', source)
        project = {'id': 'same', 'name': 'Sidebar', 'rootPaths': [str(moved)]}
        with closing(sqlite3.connect(self.root/'.codex-global-state.sqlite')) as db, db:
            db.execute('CREATE TABLE settings(scope TEXT, key TEXT, value TEXT)')
            db.execute("INSERT INTO settings VALUES ('global','local-projects',?)", (json.dumps({'same':project}),))
        choices = [p for p in self.bridge.projects() if p['key'] == 'local|same']
        self.assertEqual([p['cwd'] for p in choices], [str(source)])

    def test_current_app_project_supersedes_stale_directory_without_trusting_old_selection(self):
        old = self.project['key']
        self.bridge.directory_projects.rows[old]['directoryIdentity']['device'] += 1
        self.register_sqlite_project('fresh-project', self.root)
        selected, = self.bridge.projects(host='local')
        self.assertEqual(selected['key'], 'local|fresh-project')
        self.assertEqual(self.bridge.project_trust(selected['key']), {'required': False})
        with patch('bridge.app.service.create_empty', return_value=self.tid) as create, \
                patch('bridge.app.service.open_in_desktop'):
            with self.assertRaises(ValueError):
                self.bridge.create_chat(old, '', str(uuid.uuid4()))
            create.assert_not_called()
            for _ in range(2):
                self.bridge.create_chat(selected['key'], '', self.rid)
            create.assert_called_once()
            self.assertEqual(create.call_args.kwargs['project']['id'], 'fresh-project')

    def test_open_dialog_never_silently_follows_a_moved_project_or_replaced_directory(self):
        original, moved = self.root/'original', self.root/'moved'
        original.mkdir()
        moved.mkdir()
        self.register_sqlite_project('same', original)
        def selection():
            return next(p for p in self.bridge.projects() if p['key'] == 'local|same')
        old = selection()
        with closing(sqlite3.connect(self.root/'state_5.sqlite')) as db, db:
            db.execute('UPDATE project_roots SET path=?', (str(moved),))
        latest = selection()
        moved.rename(self.root/'previous')
        moved.mkdir()
        with patch('bridge.app.service.create_empty') as create:
            for project in (old, latest):
                with self.assertRaisesRegex(ValueError, '项目目录已变化'):
                    self.bridge.create_chat(project['key'], '', self.rid, project_version=project['projectVersion'])
            self.bridge.ipc.connect.assert_not_called()
            create.assert_not_called()

    def test_multi_root_project_binds_each_selection_to_its_directory(self):
        paths = [self.root/'one'/'src', self.root/'two'/'src']
        for path in paths:
            path.mkdir(parents=True)
        self.register_sqlite_project('multi', *paths)
        choices = [p for p in self.bridge.projects() if p.get('nativeProjectId') == 'multi']
        self.assertCountEqual([p['cwd'] for p in choices], list(map(str, paths)))
        self.assertEqual(len({p['key'] for p in choices}), 2)
        self.assertEqual(len({p['name'] for p in choices}), 2)
        with patch('bridge.app.service.create_empty', return_value=self.tid) as create, \
                patch('bridge.app.service.open_in_desktop'):
            self.bridge.create_chat(choices[1]['key'], '', self.rid)
            self.assertEqual(create.call_args.args[2], choices[1]['cwd'])
            self.assertEqual(create.call_args.kwargs['project']['id'], 'multi')
            with closing(sqlite3.connect(self.root/'state_5.sqlite')) as db, db:
                db.execute('DELETE FROM project_roots WHERE path=?', (choices[0]['cwd'],))
            with self.assertRaises(ValueError):
                self.bridge.create_chat(choices[0]['key'], '', str(uuid.uuid4()))
            create.assert_called_once()

    def test_sqlite_list_does_not_guess_ambiguous_multi_root_or_missing_folders(self):
        a, b = self.root / 'one', self.root / 'two'
        a.mkdir()
        b.mkdir()
        self.register_sqlite_project('multi', a, b)
        self.register_sqlite_project('same-one', a)
        self.register_sqlite_project('same-two', a)
        self.register_sqlite_project('missing', self.root / 'gone')
        choices = self.bridge.projects()
        self.assertCountEqual([p['cwd'] for p in choices], [str(self.root), str(b)])
        self.assertNotIn('local|multi', [p['key'] for p in choices])
        self.assertEqual(next(p for p in choices if p['cwd'] == str(b))['nativeProjectId'], 'multi')

    def test_sidebar_and_directory_choices_both_require_the_confirmed_database_project(self):
        self.register_native(str(self.root))
        project_id = str(uuid.uuid4())
        self.register_sqlite_project(project_id, self.root)

        def request(method, params):
            self.assertEqual(method, 'project/list', 'Unexpected thread start in a different project')
            return {'data': [{'id': 'replacement', 'name': 'autobot', 'roots': [{'path': str(self.root)}]}]}

        for sidebar_only in (False, True):
            with self.subTest(sidebar_only=sidebar_only):
                key = self.native[0]['key'] if sidebar_only else self.project['key']
                projects = self.bridge.directory_projects.list
                with patch.object(self.bridge.directory_projects, 'list',
                                  side_effect=lambda hosts: [] if sidebar_only else projects(hosts)), \
                     patch('bridge.features.sessions.create._native_project_support', return_value=True), \
                     patch('bridge.features.sessions.create._runtime_operation',
                           side_effect=lambda exe, home, cwd, fn: fn(request)), \
                     patch('bridge.app.service.open_project_in_desktop') as register:
                    with self.assertRaises(CreationUnavailable):
                        self.bridge.create_chat(key, 'A chat', str(uuid.uuid4()))
                    register.assert_not_called()

    def test_same_request_can_resume_after_project_read_fails_before_thread_start(self):
        project_id = str(uuid.uuid4())
        self.register_sqlite_project(project_id, self.root)
        methods = []

        def request(method, params):
            methods.append(method)
            if methods == ['project/list']:
                raise CreationError('fixture project read timed out')
            if method == 'project/list':
                return {'data': [{'id': project_id, 'name': 'autobot', 'roots': [{'path': str(self.root)}]}]}
            if method == 'thread/start':
                self.assertEqual(params['projectId'], project_id)
            return {'thread': {'id': self.tid, 'projectId': project_id}}

        with patch('bridge.features.sessions.create._native_project_support', return_value=True), \
             patch('bridge.features.sessions.create._runtime_operation', side_effect=lambda exe, home, cwd, fn: fn(request)), \
             patch('bridge.app.service.open_in_desktop'):
            with self.assertRaises(CreationUnavailable):
                self.bridge.create_chat(self.project['key'], 'A chat', self.rid)
            self.assertEqual(methods, ['project/list'])
            for _ in range(2):
                self.assertEqual(self.bridge.create_chat(self.project['key'], 'A chat', self.rid)['id'], self.tid)
        self.assertEqual(methods, ['project/list', 'project/list', 'thread/start', 'thread/name/set', 'thread/read'])

    def test_unreadable_project_database_cannot_fall_back_to_stale_sidebar(self):
        self.register_native(str(self.root))
        project_id = str(uuid.uuid4())
        self.register_sqlite_project(project_id, self.root)
        with patch('bridge.app.service.create_empty', return_value=self.tid) as create, \
             patch('bridge.app.service.open_in_desktop'), \
             patch('bridge.app.service.open_project_in_desktop') as register:
            with patch.object(self.bridge.store, 'native_projects_at', side_effect=StoreUnavailable('fixture locked database')):
                with self.assertRaises(CreationUnavailable):
                    self.bridge.create_chat(self.project['key'], 'Chat', self.rid)
            create.assert_not_called()
            response = self.bridge.create_chat(self.project['key'], 'Chat', self.rid)
            self.assertEqual(response['id'], self.tid)
            self.assertEqual(create.call_args.kwargs['project']['id'], project_id)
            register.assert_not_called()

    def test_lost_thread_result_cannot_replay_a_write_on_the_same_request(self):
        self.register_native(str(self.root))
        for failed_method in ('thread/start', 'thread/read'):
            with self.subTest(failed_method=failed_method):
                request_id = str(uuid.uuid4())
                calls = []

                def request(method, params):
                    calls.append(method)
                    if method == failed_method:
                        raise CreationError('fixture lost response')
                    return {'thread': {'id': self.tid}}

                with patch('bridge.features.sessions.create._native_project_support', return_value=False), \
                     patch('bridge.features.sessions.create._runtime_operation', side_effect=lambda exe, home, cwd, fn: fn(request)), \
                     patch('bridge.app.service.open_project_in_desktop') as register:
                    with self.assertRaisesRegex(CreationError, 'fixture lost response'):
                        self.bridge.create_chat(self.project['key'], 'Chat', request_id)
                    with self.assertRaisesRegex(CreationError, '上次创建结果尚不确定'):
                        self.bridge.create_chat(self.project['key'], 'Chat', request_id)
                    self.assertEqual(calls.count('thread/start'), 1)
                    register.assert_not_called()

    def test_new_sidebar_registration_uses_matching_sqlite_project_before_thread_creation(self):
        alias = self.root/'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        project_id = str(uuid.uuid4())
        def register(cwd):
            self.assertEqual(cwd, str(self.root))
            self.register_sqlite_project(project_id, self.root/'other', alias, self.root)

        clock = Mock(wraps=time)
        clock.monotonic.side_effect = [0, 1, 13]
        with patch('bridge.app.service.time', clock), \
             patch('bridge.app.service.open_project_in_desktop', side_effect=register) as launch, \
             patch('bridge.app.service.create_empty', return_value=self.tid) as create, \
             patch('bridge.app.service.open_in_desktop'):
            self.bridge.create_chat(self.project['key'], 'Chat', self.rid)
            launch.assert_called_once_with(str(self.root))
            create.assert_called_once()
            self.assertEqual(create.call_args.kwargs['project'], {'name': 'autobot', 'id': project_id, 'required': True})
            self.assertEqual(self.bridge.creations[self.rid]['id'], self.tid)

    def test_pending_sqlite_registration_resumes_without_relaunch_or_duplicate_thread(self):
        clock = Mock(wraps=time)
        clock.monotonic.side_effect = [0, 13]
        with patch('bridge.app.service.open_project_in_desktop') as launch, \
             patch('bridge.app.service.create_empty', return_value=self.tid) as create, \
             patch('bridge.app.service.open_in_desktop'):
            with patch('bridge.app.service.time', clock), self.assertRaises(CreationError):
                self.bridge.create_chat(self.project['key'], 'Chat', self.rid)
            self.assertEqual(self.bridge.creations[self.rid]['phase'], 'registering-project')
            create.assert_not_called()
            project_id = str(uuid.uuid4())
            self.register_sqlite_project(project_id, self.root)
            for _ in range(2):
                self.bridge.create_chat(self.project['key'], 'Chat', self.rid)
            launch.assert_called_once_with(str(self.root))
            create.assert_called_once()
            self.assertEqual(create.call_args.kwargs['project'], {'name': 'autobot', 'id': project_id, 'required': True})
            self.assertEqual(self.bridge.creations[self.rid]['id'], self.tid)

    def test_ambiguous_sqlite_project_blocks_creation_until_same_request_can_resolve_it(self):
        project_id, duplicate_id = str(uuid.uuid4()), str(uuid.uuid4())
        self.register_sqlite_project(project_id, self.root)
        self.register_sqlite_project(duplicate_id, self.root)
        with patch('bridge.app.service.open_project_in_desktop') as launch, \
             patch('bridge.app.service.create_empty', return_value=self.tid) as create, \
             patch('bridge.app.service.open_in_desktop'):
            with self.assertRaises(CreationUnavailable):
                self.bridge.create_chat(self.project['key'], 'Chat', self.rid)
            create.assert_not_called()
            with closing(sqlite3.connect(self.root/'state_5.sqlite')) as db, db:
                db.execute('DELETE FROM project_roots WHERE project_id = ?', (duplicate_id,))
                db.execute('DELETE FROM projects WHERE id = ?', (duplicate_id,))
            self.bridge.create_chat(self.project['key'], 'Chat', self.rid)
            launch.assert_not_called()
            create.assert_called_once()
            self.assertEqual(create.call_args.kwargs['project']['id'], project_id)

    def test_pending_request_cannot_create_chat_in_replaced_directory(self):
        cwd = self.root/'project'
        cwd.mkdir()
        project = self.bridge.register_project(str(cwd))
        clock = Mock(wraps=time)
        clock.monotonic.side_effect = [0, 13]
        with patch('bridge.app.service.open_project_in_desktop') as launch, \
             patch('bridge.app.service.create_empty') as create:
            with patch('bridge.app.service.time', clock), self.assertRaises(CreationError):
                self.bridge.create_chat(project['key'], 'Chat', self.rid)
            self.assertEqual(self.bridge.creations[self.rid]['phase'], 'registering-project')
            cwd.rename(self.root/'original')
            cwd.mkdir()
            replacement = self.bridge.register_project(str(cwd))
            self.assertEqual(replacement['key'], project['key'])
            self.register_sqlite_project(str(uuid.uuid4()), cwd)
            with self.assertRaises(CreationUnavailable):
                self.bridge.create_chat(project['key'], 'Chat', self.rid)
            launch.assert_called_once_with(str(cwd))
            create.assert_not_called()

    def test_unstarted_project_retries_recheck_permitted_efforts_but_created_id_is_reused(self):
        selected = {'model': 'chosen', 'effort': 'persistent', 'modelCatalogIdentity': 'scope'}
        row = {'id': 'chosen', 'efforts': ['high', 'persistent']}
        catalog = {'models': [row], 'cache': {'identity': 'scope'}}
        def create_chat():
            return self.bridge.create_chat(self.project['key'], 'Chat', self.rid, model_options=selected)
        clock = Mock(wraps=time)
        clock.monotonic.side_effect = [0, 13]
        with patch.object(self.bridge.catalog_reader, 'get_kind', return_value=catalog) as read, \
             patch('bridge.app.service.open_project_in_desktop') as launch, \
             patch('bridge.app.service.open_in_desktop'), patch.object(self.bridge, '_complete_creation_settings'), \
             patch('bridge.app.service.create_empty', side_effect=[CreationUnavailable('offline'), self.tid]) as create:
            with patch('bridge.app.service.time', clock), self.assertRaises(CreationError):
                create_chat()
            self.register_sqlite_project(str(uuid.uuid4()), self.root)
            for phase, attempts in [('registering-project', 0), ('project-ready', 1)]:
                self.assertEqual(self.bridge.creations[self.rid]['phase'], phase)
                row['efforts'] = ['high']
                with self.assertRaises(ValueError):
                    create_chat()
                self.assertTrue(read.call_args.kwargs['refresh'])
                self.assertEqual(create.call_count, attempts)
                row['efforts'].append('persistent')
                if phase == 'registering-project':
                    with self.assertRaisesRegex(CreationUnavailable, 'offline'):
                        create_chat()
            self.assertEqual(create_chat()['id'], self.tid)
            read.reset_mock()
            row['efforts'] = ['high']
            self.assertEqual(create_chat()['id'], self.tid)
            read.assert_not_called()
            launch.assert_called_once()
            self.assertEqual(create.call_count, 2)

    def test_retry_rejects_replacement_for_previously_confirmed_sqlite_project(self):
        project_id = str(uuid.uuid4())
        self.register_sqlite_project(project_id, self.root)
        with patch('bridge.app.service.open_project_in_desktop') as launch, \
             patch('bridge.app.service.create_empty', side_effect=CreationUnavailable('runtime unavailable')) as create:
            with self.assertRaisesRegex(CreationUnavailable, 'runtime unavailable'):
                self.bridge.create_chat(self.project['key'], 'Chat', self.rid)
            recorded = json.loads(self.bridge.creations_path.read_text(encoding='utf-8'))[self.rid]
            self.assertEqual((recorded['phase'], recorded['nativeProjectId']), ('project-ready', project_id))
            create.assert_called_once()
            create.reset_mock()
            with closing(sqlite3.connect(self.root/'state_5.sqlite')) as db, db:
                db.execute('DELETE FROM project_roots WHERE project_id = ?', (project_id,))
                db.execute('DELETE FROM projects WHERE id = ?', (project_id,))
            self.register_sqlite_project(str(uuid.uuid4()), self.root)
            with self.assertRaises(CreationUnavailable):
                self.bridge.create_chat(self.project['key'], 'Chat', self.rid)
            self.assertEqual(self.bridge.creations[self.rid]['nativeProjectId'], project_id)
            launch.assert_not_called()
            create.assert_not_called()

    def test_explicit_create_confirms_sidebar_registration_before_thread_creation(self):
        with patch('bridge.app.service.open_project_in_desktop', side_effect=self.register_native) as launch, \
             patch('bridge.app.service.open_in_desktop'), \
             patch('bridge.app.service.create_empty', return_value=self.tid) as create:
            self.bridge.projects()
            launch.assert_not_called()
            self.bridge.create_chat(self.project['key'], 'Chat', self.rid)
            launch.assert_called_once_with(str(self.root))
            self.assertEqual(create.call_args.kwargs['project'], {'name': 'Native UI', 'required': False})
            self.assertEqual(self.bridge.creations[self.rid]['id'], self.tid)

    def test_late_native_registration_and_unknown_thread_never_replay_either_write(self):
        monotonic = time.monotonic
        clock = Mock(wraps=time)
        clock.monotonic.side_effect = [0, 13]
        with patch('bridge.app.service.open_project_in_desktop') as launch, \
             patch('bridge.app.service.time', clock), \
             patch('bridge.app.service.create_empty') as create:
            with self.assertRaisesRegex(CreationError, r'채팅이 생성되지 않았습니다\.'):
                self.bridge.create_chat(self.project['key'], 'Chat', self.rid)
            launch.assert_called_once()
            create.assert_not_called()
            self.assertIs(time.monotonic, monotonic)
            self.assertEqual(clock.monotonic.call_count, 2)
        self.assertEqual(self.bridge.creations[self.rid]['phase'], 'registering-project')
        self.register_native(str(self.root))
        self.assertTrue(self.bridge.projects()[0]['nativeProject'])
        with patch('bridge.app.service.open_project_in_desktop') as relaunch, \
             patch('bridge.app.service.create_empty', side_effect=CreationError('read timed out after thread/start')) as create:
            with self.assertRaisesRegex(CreationError, 'read timed out'):
                self.bridge.create_chat(self.project['key'], 'Chat', self.rid)
            self.assertEqual(self.bridge.creations[self.rid]['phase'], 'creating-thread')
            with self.assertRaisesRegex(CreationError, '上次创建结果尚不确定'):
                self.bridge.create_chat(self.project['key'], 'Chat', self.rid)
            create.assert_called_once()
            relaunch.assert_not_called()

    def test_unconfirmed_registration_never_launches_twice_or_creates_thread(self):
        with patch('bridge.app.service.open_project_in_desktop', side_effect=OSError('unknown launch')) as launch, \
             patch('bridge.app.service.create_empty') as create:
            for _ in range(2):
                with self.assertRaisesRegex(CreationError, '尚未创建聊天'):
                    self.bridge.create_chat(self.project['key'], 'Chat', self.rid)
            launch.assert_called_once()
            create.assert_not_called()

    def test_native_project_url_has_only_path_and_uses_existing_platform_launcher(self):
        from urllib.parse import parse_qs, urlsplit
        from bridge.features.sessions.create import open_project_in_desktop
        cwd = '/fixture/quoted " directory $()'
        with patch('bridge.features.sessions.create.sys.platform', 'darwin'), \
             patch('bridge.features.sessions.create.subprocess.run') as launch:
            open_project_in_desktop(cwd)
        args = launch.call_args.args[0]
        self.assertEqual(args[0], 'open')
        url = urlsplit(args[1])
        self.assertEqual((url.scheme, url.netloc, url.path), ('codex', 'threads', '/new'))
        self.assertEqual(parse_qs(url.query), {'path': [cwd]})
        self.assertNotIn('prompt', url.query)
        self.assertNotIn('message', url.query)



class ClaudeProjectTrust(unittest.IsolatedAsyncioTestCase):
    async def test_native_trust_rejection_is_actionable_and_preserves_scope(self):
        temporary = tempfile.TemporaryDirectory(dir=ROOT/'.tmp')
        self.addCleanup(temporary.cleanup)
        adapter = Claude(Path(temporary.name))
        adapter.desktop = Mock(capabilities={'code': ['start']})
        adapter.desktop.call = AsyncMock(side_effect=BridgeUnavailable(
            "Error invoking remote method '$eipc_message$_5c55def3-2e9e-44fa-af10-a18b58800855_$_claude.web_$_LocalSessions_$_start': WorkspaceTrustError: Workspace requires trust approval before starting a session. [ccdErrorCategory:trust_required]"))
        with patch.object(adapter, 'status', return_value={'connected': True}):
            result = await adapter.dispatch('create', None, {'title': 'My chat', 'firstMessage': 'My draft',
                'directoryProject': {'surface': 'code', 'cwd': temporary.name}})
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['code'], 'workspace-trust-required')
        self.assertEqual(result['workspace'], temporary.name)
        self.assertIn('Claude Desktop', result['message'])
        adapter.desktop.call.assert_awaited_once_with('code', 'start', {
            'title': 'My chat', 'message': 'My draft', 'cwd': temporary.name, 'useWorktree': False})

    async def test_unverified_trust_markers_remain_uncertain(self):
        temporary = tempfile.TemporaryDirectory(dir=ROOT/'.tmp')
        self.addCleanup(temporary.cleanup)
        adapter = Claude(Path(temporary.name))
        adapter.desktop = Mock()
        for text in ('WorkspaceTrustError: trust_required', 'trust_required',
                     'Workspace requires trust approval before starting a session. Then timed out',
                     'Workspace requires trust approval before starting a session. [ccdErrorCategory:timeout]',
                     'Workspace requires trust approval before starting a session. [ccdErrorCategory:trust_required] Then timed out'):
            adapter.desktop.call = AsyncMock(side_effect=BridgeUnavailable(text))
            with self.subTest(error=text), self.assertRaises(BridgeUnavailable):
                await adapter._start_desktop_project({'surface': 'code', 'cwd': temporary.name}, {'message': 'draft'})

    async def test_disconnect_is_still_uncertain_and_not_a_trust_retry(self):
        temporary = tempfile.TemporaryDirectory(dir=ROOT/'.tmp')
        self.addCleanup(temporary.cleanup)
        adapter = Claude(Path(temporary.name))
        adapter.desktop = Mock()
        adapter.desktop.call = AsyncMock(side_effect=BridgeUnavailable('Claude Desktop 响应超时'))
        with self.assertRaisesRegex(BridgeUnavailable, '响应超时'):
            await adapter._start_desktop_project({'surface': 'code', 'cwd': temporary.name}, {'message': 'draft'})
        adapter.desktop.call.assert_awaited_once()


if __name__ == '__main__':
    unittest.main()
