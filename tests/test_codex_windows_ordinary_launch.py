"""Ordinary Windows launch contracts; native Explorer acceptance is separate."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from bridge.clients.codex import desktop_runtime as runtime
from bridge.clients.codex import desktop_runtime_windows as windows
from bridge.platforms.windows import codex_launch
from bridge.platforms.windows.package_runtime import APP_ID, FAMILY

ROOT = Path(__file__).resolve().parents[1]


class WindowsOrdinaryLaunchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=ROOT/'.tmp')
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.root = self.home/'bridge-desktop-runtime/records'
        self.root.mkdir(parents=True)
        self.application = self.home/'App/ChatGPT.exe'
        self.application.parent.mkdir()
        self.application.write_bytes(b'app')
        self.cli = self.application.parent/'resources/codex.exe'
        self.cli.parent.mkdir();self.cli.write_bytes(b'native')
        raw = b'immutable helper'
        self.helper = self.root/'gui'/hashlib.sha256(raw).hexdigest()/'codex-launcher.exe'
        self.helper.parent.mkdir(parents=True);self.helper.write_bytes(raw)
        self.config = {'version':1, 'home':str(self.home), 'application':os.path.normcase(str(self.application)),
                       'cli':str(self.cli), 'launcher':str(Path(windows.sys.executable).resolve()),
                       'sandboxFamily':'OpenAI.Codex_fixture'}
        self.record = {**self.config, 'dispatcher':str(self.helper), 'cliRelative':'resources/codex.exe',
                       'applicationUserModelId':'OpenAI.Codex_fixture!App'}
        self.dispatcher = {'pid':4, 'parent':2, 'image':str(self.helper), 'created':4}
        self.parent = {'pid':2, 'parent':1, 'image':os.path.normcase(str(self.application)), 'created':2}

    def test_production_never_registers_a_windows_user_cli(self):
        with patch.object(runtime.sys, 'platform', 'win32'), patch.object(codex_launch, 'install') as install:
            self.assertFalse(runtime.enable_ordinary_launch(self.home, self.application))
            install.assert_not_called()

    def test_retire_only_matching_legacy_dispatcher_and_recheck_before_delete(self):
        import sys
        registry = Mock(KEY_QUERY_VALUE=1, KEY_SET_VALUE=2, REG_SZ=1)
        from unittest.mock import MagicMock
        registry.OpenKey.return_value = MagicMock()
        with patch.dict(sys.modules, winreg=registry), patch.object(codex_launch,'_notify_environment') as notify, \
             patch.object(codex_launch.local_service,'read_record',return_value=self.record), \
             patch.object(codex_launch,'get_environment') as read:
            read.return_value = str(self.cli)
            self.assertFalse(codex_launch.retire_user_dispatcher(self.root))
            read.return_value = str(self.helper)
            registry.QueryValueEx.return_value = (str(self.cli),1)
            self.assertFalse(codex_launch.retire_user_dispatcher(self.root))
            registry.QueryValueEx.return_value = (str(self.helper),1)
            self.assertTrue(codex_launch.retire_user_dispatcher(self.root))
            self.helper.write_bytes(b'changed')
            self.assertFalse(codex_launch.retire_user_dispatcher(self.root))
            registry.DeleteValue.assert_called_once()
            notify.assert_called_once()

    def test_recovery_uses_registered_gui_only_after_confirmed_exit(self):
        from bridge.clients.codex import windows_recovery as recovery
        app = SimpleNamespace(home=(self.home/'.codex').resolve(),executable=self.application,processes=Mock(return_value=[]))
        with patch.object(Path,'home',return_value=self.home), \
             patch.dict(os.environ,{'SystemRoot':str(self.home)}), \
             patch('bridge.platforms.windows.discovery_ext.application_user_model_id',return_value=APP_ID), \
             patch.object(runtime,'wait_stopped') as wait, patch.object(recovery,'ready_route',return_value=None), \
             patch.object(recovery.subprocess,'CREATE_NO_WINDOW',0,create=True), \
             patch.object(recovery.subprocess,'Popen') as start:
            with self.assertRaisesRegex(ValueError,'handshake'):
                with recovery.recover_launch(app,lambda:False):
                    raise ValueError('handshake')
            wait.assert_called_once_with(app.home)
            self.assertEqual(start.call_args.args[0][-1],'shell:AppsFolder\\'+APP_ID)
            app.processes.return_value=[101]
            with self.assertRaisesRegex(ValueError,'handshake'):
                with recovery.recover_launch(app,lambda:False):
                    raise ValueError('handshake')
            start.assert_called_once()
            app.processes.side_effect = [[],[102]]
            with self.assertRaisesRegex(ValueError,'handshake'):
                with recovery.recover_launch(app,lambda:False):
                    raise ValueError('handshake')
            start.assert_called_once()

    def test_store_update_rebinds_verified_gui_and_cli_together(self):
        from bridge.clients.codex.windows_recovery import current_application
        old = SimpleNamespace(home=self.home,executable=self.home/'OpenAI.Codex_old_x64__2p2nqsd0c76g0/app/ChatGPT.exe',
                              processes=Mock(return_value=[]))
        with patch('bridge.platforms.windows.discovery_ext.codex_alias_target',return_value=self.application), \
             patch('bridge.platforms.windows.discovery_ext.application_execution_alias',
                   return_value=self.home/'chatgpt-desktop.exe') as alias:
            self.assertEqual(current_application(old,self.cli).executable,self.application)
            old.executable.parent.mkdir(parents=True)
            old.executable.write_bytes(b'old')
            self.assertEqual(current_application(old,self.cli).executable,self.application)
            old.processes.return_value = [301]
            with self.assertRaises(ValueError):
                current_application(old,self.cli)
            old.processes.return_value = []
            stale = old.executable.parent/'resources/codex.exe'
            stale.parent.mkdir()
            stale.write_bytes(b'old')
            with self.assertRaises(ValueError):
                current_application(old,stale)
            alias.return_value = None
            with self.assertRaises(ValueError):
                current_application(old,self.cli)

    def test_interrupted_account_rollback_can_rebind_only_the_previous_bundled_pair(self):
        from bridge.clients.codex.windows_recovery import recovery_application
        old = self.home/'OpenAI.Codex_123_x64__2p2nqsd0c76g0/app/ChatGPT.exe'
        new = self.home/'OpenAI.Codex_456_x64__2p2nqsd0c76g0/app/ChatGPT.exe'
        previous = SimpleNamespace(executable=old,home=self.home)
        current = SimpleNamespace(executable=new,home=self.home)
        cli = new.parent/'resources/codex.exe'
        cli.parent.mkdir(parents=True)
        cli.write_bytes(b'fixture')
        saved = {**self.config,'application':str(old),'sandboxFamily':FAMILY,'cli':str(old.parent/'resources/codex.exe')}
        with patch('bridge.clients.codex.windows_recovery.current_application',return_value=current), \
             patch.object(runtime,'settings',return_value=saved), patch.object(runtime,'launcher_settings'), \
             patch.object(runtime,'validate_runtime') as validate:
            self.assertEqual(recovery_application(previous,self.home,cli),(current,saved))
            validate.assert_called_once_with(str(cli))
            saved['cli'] = str(self.cli)
            with patch.object(runtime,'launch_environment',side_effect=ValueError('stale')):
                with self.assertRaisesRegex(ValueError,'stale'):
                    recovery_application(previous,self.home,cli)

    def test_downloaded_cli_never_becomes_the_packaged_desktop_runtime(self):
        from bridge.clients.codex.windows_recovery import desktop_cli
        app = self.home/'OpenAI.Codex_123_x64__2p2nqsd0c76g0/app/ChatGPT.exe'
        bundled = app.parent/'resources/codex.exe'
        cache = self.home/'OpenAI/Codex/bin/v1/codex.exe'
        for path in (bundled, cache):
            path.parent.mkdir(parents=True)
            path.write_bytes(b'cli')
        with patch.dict(os.environ, {'LOCALAPPDATA':str(self.home)}):
            self.assertEqual(desktop_cli(app,cache),str(bundled))
            with self.assertRaises(ValueError):
                desktop_cli(app,self.cli)

    def test_same_package_skydive_is_not_a_desktop_quit_target(self):
        from bridge.platforms.windows.package_runtime import require_gui_identity
        app = self.home/'OpenAI.Codex_123_x64__2p2nqsd0c76g0/app/ChatGPT.exe'
        with patch('bridge.platforms.windows.package_runtime.process_app_id',side_effect=[APP_ID,FAMILY+'!Skydive']):
            require_gui_identity(app,17)
            with self.assertRaises(ValueError):
                require_gui_identity(app,19)

    def test_official_app_and_skydive_share_executable_but_not_launch_identity(self):
        from bridge.platforms.windows import discovery_ext as discovery
        (self.cli.parent/'app.asar').write_bytes(b'fixture')
        inventory = {'packages':[{'Name':'OpenAI.Codex','InstallLocation':str(self.home),'PackageFamilyName':FAMILY}]}
        manifest = self.home/'AppxManifest.xml'
        entry = '<Application Id="{}" Executable="App/ChatGPT.exe"><VisualElements/></Application>'
        with patch.object(discovery,'windows_installations',return_value=inventory):
            for ids in (('Skydive','App'),('App','Skydive'),('Skydive',)):
                manifest.write_text('<Package><Applications>'+''.join(entry.format(i) for i in ids)
                                    +'</Applications></Package>', encoding='utf-8')
                self.assertEqual(discovery.application_user_model_id(self.application), APP_ID if 'App' in ids else '')
                candidates = list(discovery.registered_candidates('codex',inventory))
                self.assertNotIn(FAMILY+'!Skydive', [row.get('applicationUserModelId') for row in candidates])

    def test_bundled_cli_stamp_changes_when_package_registration_moves(self):
        from bridge.platforms.windows import discovery
        old = self.home/'OpenAI.Codex_1.2.3.4_x64__2p2nqsd0c76g0/app/resources/codex.exe'
        with patch.object(discovery,'package_registration_fingerprint',
                          side_effect=[{FAMILY:['first']},{FAMILY:['second']},OSError('unavailable')]):
            before = discovery.codex_runtime_stamp(old)
            after = discovery.codex_runtime_stamp(old,before)
            self.assertNotEqual(before,after)
            self.assertEqual(discovery.codex_runtime_stamp(old,after),after)

    def test_install_keeps_third_party_override_and_never_writes_configuration(self):
        with patch.object(codex_launch.local_service, 'directory', side_effect=lambda path,**kw:Path(path)), \
             patch.object(codex_launch, 'get_environment', return_value='/other/tool.exe'), \
             patch.object(codex_launch.local_service, 'write_record') as write, \
             patch.object(codex_launch, 'set_environment') as environment:
            with self.assertRaisesRegex(ValueError, '保留原配置'):
                codex_launch.install(self.root, self.config, self.helper, ['gateway.exe'])
            write.assert_not_called();environment.assert_not_called()

    def test_selected_installation_follows_registered_identity_without_a_version_path(self):
        with patch.object(codex_launch, 'application_user_model_id', return_value=self.record['applicationUserModelId']):
            self.assertTrue(codex_launch.selected_application(self.home/'Future/ChatGPT.exe', self.record))
        with patch.object(codex_launch, 'application_user_model_id', return_value='Other!App'):
            self.assertFalse(codex_launch.selected_application(self.home/'Other/ChatGPT.exe', self.record))
        with patch.object(codex_launch, 'application_user_model_id', return_value=''):
            self.assertTrue(codex_launch.selected_application(self.application, self.record))

    def invoke(self, *, environment=None, config=None, record=None):
        selected = config or self.config
        configuration = self.root/'settings.json'
        def read(path):
            return record or self.record if Path(path).name == 'ordinary-launch.json' else selected
        patches = [patch.object(windows, 'directory', return_value=self.root),
                   patch.object(windows, '_read', side_effect=read),
                   patch.object(windows, 'process_identity', side_effect=lambda pid:
                       self.dispatcher if pid in (os.getppid(),4) else self.parent),
                   patch.dict(os.environ, {'USERPROFILE':str(self.home),'CODEX_HOME':str(self.home),
                       **(environment or {})}, clear=True)]
        for item in patches:item.start();self.addCleanup(item.stop)
        return str(configuration)

    def test_other_profile_passes_through_without_consuming_stdin_or_starting_a_bridge(self):
        path = self.invoke(environment={'CODEX_HOME':str(self.home/'other')})
        with patch.object(windows.subprocess, 'CREATE_NO_WINDOW', 0, create=True), \
             patch.object(windows.subprocess, 'call', return_value=17) as call, \
             patch.object(windows, 'run') as share:
            self.assertEqual(windows.ordinary_run(path, ['app-server','--new-feature']),17)
            self.assertEqual(call.call_args.args[0],[str(self.cli),'app-server','--new-feature'])
            share.assert_not_called()

    def test_packaged_dispatcher_forwards_auxiliary_callers_to_registered_cli(self):
        self.parent = {**self.parent, 'image': str(self.home/'cua_node/bin/node.exe')}
        record = {**self.record, 'applicationUserModelId': APP_ID}
        inherited = {'CODEX_CLI_PATH': str(self.helper), 'CODEX_APP_RUNTIME_CLI_PATH': str(self.helper),
                     'CMB_CODEX_DESKTOP_CONFIGURATION': 'desktop-only'}
        path = self.invoke(record=record, environment=inherited)
        alias = self.home/'WindowsApps/chatgpt-desktop.exe'
        with patch.object(codex_launch, 'application_user_model_id',
                          side_effect=lambda exe: APP_ID if Path(exe) == self.application else ''), \
             patch.object(codex_launch, 'application_execution_alias', return_value=alias), \
             patch.object(windows.subprocess, 'CREATE_NO_WINDOW', 0, create=True), \
             patch.object(windows.subprocess, 'call', return_value=27) as forward, \
             patch.object(windows, 'run') as share:
            for args in (['app-server', '--listen', 'stdio://'], ['sandbox', '--help'], ['exec-server'], ['--help'], ['--version']):
                with self.subTest(args=args):
                    self.assertEqual(windows.ordinary_run(path, args), 27)
                    self.assertEqual(forward.call_args.args[0], [str(self.cli), *args])
                    opts = forward.call_args.kwargs
                    self.assertIs(opts['stdin'], windows.sys.stdin)
                    self.assertIs(opts['stdout'], windows.sys.stdout)
                    self.assertIs(opts['stderr'], windows.sys.stderr)
                    self.assertEqual(opts['env']['CODEX_CLI_PATH'], str(self.cli))
                    self.assertEqual(opts['env']['CODEX_APP_RUNTIME_CLI_PATH'], str(self.cli))
                    self.assertEqual(opts['env']['CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY'], FAMILY)
                    self.assertNotIn('CMB_CODEX_DESKTOP_CONFIGURATION', opts['env'])
            share.assert_not_called()

    def test_auxiliary_lookup_rejects_changed_registration_or_native_path(self):
        other = self.home/'unrelated.exe'
        other.write_bytes(b'other')
        for identity, alias, expected in ((APP_ID, None, self.cli), ('Other!App', self.home/'chatgpt-desktop.exe', self.cli),
                                          (APP_ID, self.home/'chatgpt-desktop.exe', other)):
            with self.subTest(identity=identity, alias=alias, expected=expected), \
                 patch.object(codex_launch, 'application_user_model_id', return_value=identity), \
                 patch.object(codex_launch, 'application_execution_alias', return_value=alias):
                with self.assertRaisesRegex(ValueError, '공식 CLI'):
                    codex_launch.registered_cli(self.application, expected)

    def test_selected_app_uses_the_verified_dispatcher_chain(self):
        path = self.invoke()
        with patch.object(runtime, 'desktop_owner', return_value=(self.parent,None)), \
             patch.object(windows, 'run', return_value=0) as share:
            self.assertEqual(windows.ordinary_run(path,['app-server']),0)
            share.assert_called_once_with(path,['app-server'],dispatcher=self.dispatcher)

    def test_changed_dispatcher_binary_cannot_create_native_writer(self):
        self.helper.write_bytes(b'replaced')
        path = self.invoke()
        with patch.object(windows, 'run') as share:
            with self.assertRaisesRegex(ValueError,'身份已变化'):
                windows.ordinary_run(path,['app-server'])
            share.assert_not_called()

    def test_downloaded_runtime_follows_the_same_native_cache_policy_without_a_hash_pin(self):
        local=self.home/'Local'
        old=local/'OpenAI/Codex/bin/previous/codex.exe';old.parent.mkdir(parents=True);old.write_bytes(b'old')
        new=local/'OpenAI/Codex/bin/additive-update/codex.exe';new.parent.mkdir(parents=True);new.write_bytes(b'new')
        os.utime(old,(100,100));os.utime(new,(200,200))
        config={**self.config,'cli':str(old)}
        record={**self.record,'cli':str(old),'cliRelative':None}
        path=self.invoke(config=config,record=record,environment={'LOCALAPPDATA':str(local)})
        from contextlib import nullcontext
        with patch.object(runtime,'desktop_owner',return_value=(self.parent,None)), \
             patch.object(runtime,'initialization_lock',return_value=nullcontext()), \
             patch.object(windows,'_write') as write,patch.object(windows,'run',return_value=0):
            windows.ordinary_run(path,['app-server'])
            self.assertEqual(json.loads(write.call_args.args[1])['cli'],str(new))
        from bridge.platforms.windows.discovery import cached_runtime_candidates
        self.assertEqual(cached_runtime_candidates(self.cli,env={'LOCALAPPDATA':str(local)}),[])

    def test_new_package_path_rebinds_same_identity_but_not_an_existing_writer(self):
        old = {**self.config,'application':str(self.home/'Old/ChatGPT.exe'),
               'cli':str(self.home/'Old/resources/codex.exe')}
        path = self.invoke(config=old)
        from contextlib import nullcontext
        with patch.object(codex_launch,'selected_application',return_value=True), \
             patch.object(runtime,'desktop_owner',return_value=(self.parent,None)), \
             patch.object(runtime,'initialization_lock',return_value=nullcontext()), \
             patch.object(windows,'_write') as write,patch.object(windows,'run',return_value=0):
            self.assertEqual(windows.ordinary_run(path,['app-server']),0)
            value=json.loads(write.call_args.args[1])
            self.assertEqual(value['application'],os.path.normcase(str(self.application)))
            self.assertEqual(value['cli'],str(self.cli))
            self.assertEqual(value['home'],self.config['home'])
            self.assertEqual(value['sandboxFamily'],self.config['sandboxFamily'])
            (self.root/'active.json').write_text('{}')
            with patch.object(windows,'require_inactive',side_effect=ValueError('writer alive')):
                write.reset_mock()
                with self.assertRaisesRegex(ValueError,'writer alive'):
                    windows.ordinary_run(path,['app-server'])
                write.assert_not_called()

    def test_record_verifies_all_dispatcher_generations_and_parent_edges(self):
        app={'pid':1,'parent':99,'image':'app'}
        dispatcher={'pid':2,'parent':1,'image':'launcher'}
        adapter={'pid':3,'parent':2,'image':'gateway'}
        native={'pid':4,'parent':3,'image':'native'}
        rows={r['pid']:r for r in (app,dispatcher,adapter,native)}
        record={'app':app,'dispatcher':dispatcher,'adapter':adapter,'runtime':native}
        with patch.object(runtime.sys,'platform','win32'), \
             patch.object(runtime,'process_identity',side_effect=lambda pid:dict(rows[pid])):
            runtime.verify_record(record)
            with self.assertRaisesRegex(ValueError,'ancestry'):
                runtime.verify_record({**record,'dispatcher':{**dispatcher,'parent':99}})
            rows[2]={**dispatcher,'created':'reused'}
            with self.assertRaisesRegex(ValueError,'generation'):
                runtime.verify_record(record)


if __name__ == '__main__':
    unittest.main()
