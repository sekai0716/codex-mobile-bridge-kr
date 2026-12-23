"""Windows relay contracts exercised with local files and test doubles only."""
from contextlib import contextmanager, nullcontext
import io
import hashlib
import ctypes
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from bridge.clients.codex import desktop_runtime as runtime
from bridge.clients.codex import desktop_runtime_windows as windows
from bridge.clients.codex import ipc
from bridge.clients.codex.windows_tool_paths import WindowsToolPaths
from bridge.clients.codex.windows_sandbox import KEY, observed_mode


GATEWAY = r'C:\Bridge App\codex-mobile-gateway.exe'
DISPATCHER = r'C:\Codex Home\records\gui\hash\codex-launcher.exe'
NATIVE = r'D:\WindowsApps\Codex\app\resources\codex.exe'
FAMILY = 'OpenAI.Codex_fixture'


@contextmanager
def binary_streams_double():
    # Only replace the CRT. Restoring all of sys.modules would discard lazy
    # imports and leave package attributes pointing at different module objects.
    previous = sys.modules.get('msvcrt')
    sys.modules['msvcrt'] = SimpleNamespace(setmode=Mock())
    try:
        yield
    finally:
        if previous is None:
            del sys.modules['msvcrt']
        else:
            sys.modules['msvcrt'] = previous


class WindowsRelayTests(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        # macOS temporary directories can be reached through /var -> /private/var.
        # Test the managed file under a real directory, keeping the link guard intact.
        self.root = Path(area.name).resolve()
        self.config = dict(launcher=GATEWAY, cli=NATIVE, home=str(self.root), sandboxFamily=FAMILY,
                           version=1, application=r'D:\WindowsApps\Codex\app\ChatGPT.exe')
        self.paths = WindowsToolPaths(self.config, {'image': DISPATCHER})
        self.parent = {'CODEX_CLI_PATH': GATEWAY, 'CODEX_APP_RUNTIME_CLI_PATH': DISPATCHER,
                       'CMB_CODEX_DESKTOP_CONFIGURATION': 'settings.json', 'PATH': 'original',
                       'CMB_CODEX_DESKTOP_SANDBOX': '1', 'OTHER_SETTING': 'keep'}

    def test_native_main_and_auxiliary_environment_are_private_copies(self):
        for main in (True, False):
            with self.subTest(main=main):
                env = self.paths.environment(self.parent, FAMILY, main=main)
                self.assertEqual(env['CODEX_APP_RUNTIME_CLI_PATH'], NATIVE)
                self.assertEqual(env['CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY'], FAMILY)
                self.assertNotIn('CMB_CODEX_DESKTOP_CONFIGURATION', env)
                self.assertNotIn('CMB_CODEX_DESKTOP_SANDBOX', env)
                self.assertEqual(env['OTHER_SETTING'], 'keep')
                if main:
                    self.assertNotIn('CODEX_CLI_PATH', env)
                    self.assertEqual(env['PATH'], r'D:\WindowsApps\Codex\app\resources;original')
                else:
                    self.assertEqual(env['CODEX_CLI_PATH'], NATIVE)
                    self.assertEqual(env['PATH'], 'original')
        self.assertEqual(self.parent['CODEX_CLI_PATH'], GATEWAY)
        custom = r'D:\Private\codex-mobile-gateway.exe'
        env = self.paths.environment({'CODEX_CLI_PATH': custom, 'CODEX_APP_RUNTIME_CLI_PATH': custom}, None)
        self.assertEqual(env, {'CODEX_CLI_PATH': custom, 'CODEX_APP_RUNTIME_CLI_PATH': custom})

    def test_primary_and_auxiliary_options_and_native_mode_precedence(self):
        args = ['-c', KEY+'=true', 'app-server', '--mcp-launch-cwd', 'node', 'plug in', r'C:\one two',
                '--plugin-mcp-launch-cwd', '-c', KEY+'=false', r'D:\three four', '--analytics-default-enabled']
        for transport in ([], ['--stdio'], ['--listen', 'stdio://'], ['--listen=stdio://']):
            self.assertIsNotNone(runtime.server_arguments(args+transport, 'socket'))
            self.assertTrue(observed_mode([args+transport, ['app-server']]))
        for flags in (['-c',KEY+'=false'], ['--config',KEY+'=false'], ['-c='+KEY+'=false'], ['--config='+KEY+'=false']):
            self.assertFalse(observed_mode([args+flags]))
        self.assertIsNone(observed_mode([args, args+['-c='+KEY+'=false']]))
        self.assertIsNone(observed_mode([]))
        self.assertIsNone(observed_mode([['app-server', '-c', KEY+'=invalid']]))
        self.assertTrue(observed_mode([['app-server', '-c', KEY+'=true', '-c', KEY+'=invalid']]))
        self.assertFalse(observed_mode([['app-server']]))
        for argv in (['exec-server','app-server'], ['--version'], ['app-server','--help'],
                     ['app-server','--listen'], ['app-server','-c'], ['app-server','--config'],
                     ['app-server','-c='], ['--config=','app-server'],
                     ['app-server','--listen=ws://local'], ['app-server','--print-startup-config'],
                     ['app-server','--mcp-launch-cwd','one','two'], ['--config','app-server']):
            with self.subTest(argv=argv):
                self.assertIsNone(runtime.server_arguments(argv, 'socket'))

    def test_main_requires_request_id_and_desktop_name(self):
        request = {'method':'initialize', 'params':{'clientInfo':{'name':'Codex Desktop'}}}
        for value in (request, {**request,'id':None}, {**request,'id':True},
                      {**request,'id':1,'params':None}, {**request,'id':1,'params':{'clientInfo':None}}):
            self.assertFalse(windows._desktop_initialize(value))
        self.assertTrue(windows._desktop_initialize({**request,'id':0}))
        self.assertTrue(windows._desktop_initialize({**request,'id':'request-1'}))

    def test_real_run_passes_native_environment_to_both_desktop_transports(self):
        config = {**self.config,'launcher':str(Path(sys.executable).resolve())}
        configuration = runtime.directory(self.root)/'settings.json'
        parent = {**self.parent, 'CODEX_HOME':str(self.root), 'CODEX_CLI_PATH':config['launcher']}
        packet = b'{"id":1,"method":"initialize","params":{"clientInfo":{"name":"Codex Desktop"}}}\n'
        for host, target in ((None, 'bridge.clients.codex.desktop_runtime_windows._serve'),
                             ({'pid':42}, 'bridge.clients.codex.desktop_host.serve')):
            with self.subTest(host=host), patch.dict(os.environ, parent, clear=True), \
                 binary_streams_double(), \
                 patch.object(windows.os, 'O_BINARY', 0, create=True), \
                 patch.object(windows.sys, 'stdin', Mock(buffer=io.BytesIO(packet))), \
                 patch.object(windows.sys, 'stdout', Mock()), patch.object(windows,'_read',return_value=config), \
                 patch.object(windows,'process_identity',return_value={'pid':41}), \
                 patch.object(runtime,'desktop_owner',return_value=({'pid':41},host)), \
                 patch.object(windows,'exclusive_lock',return_value=nullcontext()), patch(target,return_value=19) as serve:
                self.assertEqual(windows.run(configuration,['app-server']),19)
                args = serve.call_args.args
                env = args[5] if host else args[4]
                self.assertNotIn('CODEX_CLI_PATH',env)
                self.assertNotIn('CMB_CODEX_DESKTOP_CONFIGURATION',env)
                self.assertEqual(env['CODEX_APP_RUNTIME_CLI_PATH'],NATIVE)
                self.assertEqual(env['CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY'],FAMILY)
                self.assertTrue(callable(serve.call_args.kwargs['prepare_request']))

    def test_consumed_auxiliary_input_stays_binary_and_in_order(self):
        done = threading.Event()
        received = bytearray()
        class Sink:
            def __enter__(self): return self
            def __exit__(self, *args): done.set()
            def write(self, data): received.extend(data); return len(data)
            def flush(self): pass
        child=SimpleNamespace(stdin=Sink(), wait=lambda: 37 if done.wait(3) else 92)
        with patch.object(windows.subprocess,'CREATE_NO_WINDOW',0,create=True), \
             patch.object(windows.subprocess,'Popen',return_value=child) as spawn:
            first, tail = b'{"id":2}\r\n', b'\x00\xffunterminated'
            self.assertEqual(windows._forward_auxiliary(NATIVE,['app-server'],{},first,io.BytesIO(tail)),37)
            self.assertEqual(bytes(received),first+tail)
            self.assertIs(spawn.call_args.kwargs['stdout'],sys.stdout)
            self.assertIs(spawn.call_args.kwargs['stderr'],sys.stderr)

    def test_repairs_only_owned_tool_config_in_each_supported_request(self):
        custom = r'Q:\custom\codex.exe'
        for method in ('thread/start','thread/resume','thread/fork'):
            request={'method':method,'params':{'config':{'mcp_servers.node_repl':{'env':{'CODEX_CLI_PATH':GATEWAY.lower()}},
                     'mcp_servers':{'artifact_session':{'env':{'CODEX_CLI_PATH':DISPATCHER,'KEEP':'yes'}},
                                    'other':{'env':{'CODEX_CLI_PATH':GATEWAY}}},
                     'mcp_servers.cua_repl.env.CODEX_CLI_PATH':custom}}}
            conf=self.paths.request(request)['params']['config']
            self.assertEqual(conf['mcp_servers.node_repl']['env']['CODEX_CLI_PATH'],NATIVE)
            self.assertEqual(conf['mcp_servers']['artifact_session']['env'],{'CODEX_CLI_PATH':NATIVE,'KEEP':'yes'})
            self.assertEqual(conf['mcp_servers']['other']['env']['CODEX_CLI_PATH'],GATEWAY)
            self.assertEqual(conf['mcp_servers.cua_repl.env.CODEX_CLI_PATH'],custom)
            self.assertEqual(request['params']['config']['mcp_servers.node_repl']['env']['CODEX_CLI_PATH'],GATEWAY.lower())
        edits=[{'keyPath':'mcp_servers.cua_repl.env','value':{'CODEX_CLI_PATH':GATEWAY},'mergeStrategy':'upsert'},
               {'keyPath':'mcp_servers.node_repl.env.CODEX_CLI_PATH','value':DISPATCHER},
               {'keyPath':'unrelated','value':GATEWAY}]
        req={'method':'config/batchWrite','params':{'edits':edits}}
        rows=self.paths.request(req)['params']['edits']
        self.assertEqual(rows[0],{**edits[0],'value':{'CODEX_CLI_PATH':NATIVE}})
        self.assertEqual(rows[1]['value'],NATIVE)
        self.assertIs(rows[2],edits[2])

    def test_manifest_is_atomic_and_skips_locked_linked_or_custom_values(self):
        path=self.root/'plugins/cache/openai-bundled/unified-computer-use/2.4.6/.mcp.json'
        path.parent.mkdir(parents=True)
        def manifest(cli): return {'mcpServers':{'cua_repl':{'env':{'CODEX_CLI_PATH':cli,'keep':'x'}}},'other':GATEWAY}
        data=json.dumps(manifest(GATEWAY)).encode()
        path.write_bytes(data)
        self.paths.repair_manifest()
        self.assertEqual(path.read_bytes(),data)
        self.paths.managed_manifest = True
        with patch('os.replace',side_effect=PermissionError('locked')) as replace:
            self.paths.repair_manifest()
            replace.assert_called_once()
        self.assertEqual(path.read_bytes(),data)
        self.assertEqual(list(path.parent.iterdir()),[path])
        self.paths.repair_manifest()
        self.assertEqual(json.loads(path.read_bytes()),manifest(NATIVE))
        with patch('os.replace') as replace:
            self.paths.repair_manifest()
            replace.assert_not_called()
        other=self.root/'other'
        other.write_bytes(data)
        path.unlink()
        os.link(other,path)
        self.paths.repair_manifest()
        self.assertEqual(path.read_bytes(),data)
        self.assertEqual(other.read_bytes(),data)

    def test_failed_shared_route_allows_only_an_independent_handshake(self):
        client=ipc.DesktopIPC(r'\\.\pipe\codex-ipc',codex_home=self.root)
        with patch.object(ipc.sys,'platform','win32'), \
             patch.object(runtime,'hosted_endpoint',return_value={'path':'relay','generation':'g','controlToken':'private'}), \
             patch.object(client,'_connect_endpoint',side_effect=[ipc.IPCError('relay unavailable'),None]) as connect:
            client.connect()
            self.assertEqual([call.args[0] is None for call in connect.call_args_list],[False,True])
        with patch.object(ipc.sys,'platform','win32'), \
             patch.object(runtime,'hosted_endpoint',side_effect=ValueError('stale')), \
             patch.object(client,'_connect_endpoint') as connect:
            client.connect()
            self.assertIsNone(connect.call_args.args[0])
            with self.assertRaises(ipc.IPCError): client.connect(shared_only=True)
            self.assertEqual(connect.call_count,1)
            custom = ipc.DesktopIPC(r'\\.\pipe\custom', codex_home=self.root)
            with patch.object(custom, '_connect_endpoint') as custom_connect:
                with self.assertRaises(ipc.IPCError): custom.connect()
                custom_connect.assert_not_called()

    def test_repeated_open_only_activates_the_existing_verified_window(self):
        from bridge.clients import lifecycle
        current={'running':True,'mainPids':[41],'unknown':False}
        descriptor={'id':'codex','executable':self.config['application']}
        with patch.object(lifecycle.sys,'platform','win32'), patch.object(lifecycle,'inspect_client',return_value=current), \
             patch('bridge.platforms.windows.desktop.activate_existing') as focus, patch.object(lifecycle,'_app') as spawn:
            for _ in range(2):
                self.assertEqual(lifecycle.launch_client(descriptor, allow_unprepared_codex=True),{'running':True,'launched':False})
            spawn.assert_not_called()
            self.assertEqual(focus.call_count,2)
            focus.assert_called_with(descriptor['executable'],41)

    def test_version_failure_and_consent_are_bound_to_binary_and_process_generation(self):
        from bridge.clients.codex import windows_recovery as recovery
        raw=b'fixture launcher'
        digest=hashlib.sha256(raw).hexdigest()
        root=runtime.directory(self.root)
        launcher=root/'gui'/digest/'codex-launcher.exe'
        launcher.parent.mkdir(parents=True)
        launcher.write_bytes(raw)
        owner={'pid':12,'created':100}
        with patch('bridge.platforms.windows.codex_launch.get_environment',return_value=None), \
             patch.object(recovery,'_read',return_value={'dispatcher':str(launcher)}), \
             patch.object(recovery.subprocess,'run') as retired:
            self.assertEqual(recovery.dispatcher_version(self.root),'unknown')
            retired.assert_not_called()
        with patch.dict(recovery._version_checks,clear=True), \
             patch('bridge.platforms.windows.codex_launch.get_environment',return_value=str(launcher)), \
             patch.object(recovery,'_read',return_value={'dispatcher':str(launcher)}), \
             patch.object(recovery.subprocess,'CREATE_NO_WINDOW',0,create=True), \
             patch.object(recovery.subprocess,'run') as run:
            run.side_effect=PermissionError('busy')
            with patch.object(recovery.time,'monotonic',return_value=10):
                notice=recovery.restart_notice(self.root,owner,{})
                self.assertEqual(notice['dispatcherStatus'],'unknown')
            with patch.object(recovery.time,'monotonic',return_value=50):
                self.assertIs(recovery.restart_notice(self.root,owner,notice),notice)
                run.assert_called_once()
            run.side_effect=None
            run.return_value=SimpleNamespace(returncode=1,stdout=b'',stderr=b'')
            with patch.object(recovery.time,'monotonic',return_value=71):
                notice=recovery.restart_notice(self.root,owner,notice)
                self.assertEqual(notice['dispatcherStatus'],'restart-required')
                self.assertIs(recovery.restart_notice(self.root,owner,notice),notice)
                later=recovery.restart_notice(self.root,{'pid':12,'created':101},notice)
                self.assertNotEqual(later['instance'],notice['instance'])
                self.assertEqual(run.call_count,2)

    def test_direct_and_shared_children_finish_before_replacement(self):
        from bridge.clients.codex.windows_recovery import wait_servers
        owner={'pid':12,'created':100}
        with patch.object(runtime,'runtime_alive',side_effect=[True,False]) as alive, \
             patch('bridge.clients.codex.windows_recovery.time.sleep') as pause:
            wait_servers([owner])
            self.assertEqual(alive.call_count,2)
            pause.assert_called_once()
        with patch.object(runtime,'runtime_alive',return_value=True):
            with self.assertRaisesRegex(ValueError,'로컬 서버'):
                wait_servers([owner],timeout=0)

    def test_registered_launch_sets_policy_on_verified_alias_and_releases_handles(self):
        from bridge.platforms.windows import package_runtime as pkg
        application=self.root/'Store App/app/ChatGPT.exe'
        alias=self.root/'Microsoft/WindowsApps/chatgpt-desktop.exe'
        kernel=Mock()
        def init(buffer, count, flags, size):
            size._obj.value=128
            return bool(buffer is not None)
        def update(buffer, flags, key, policy, size, old, returned):
            self.assertEqual((key,policy._obj.value,size),(0x00020012,2,ctypes.sizeof(pkg.w.DWORD)))
            return True
        def create(exe, args, proc_acl, thread_acl, inherit, flags, block, cwd, startup, result):
            self.assertEqual(exe,str(alias))
            self.assertEqual(args.value,pkg.subprocess.list2cmdline([str(application)]))
            self.assertFalse(inherit)
            self.assertEqual(flags & (0x00080000|0x400),0x00080000|0x400)
            self.assertIn('CODEX_HOME=original',''.join(block))
            self.assertEqual(startup._obj.startup.cb,ctypes.sizeof(pkg._StartupEx))
            result._obj.pid=42
            result._obj.thread=1
            result._obj.process=2
            return True
        kernel.InitializeProcThreadAttributeList.side_effect=init
        kernel.UpdateProcThreadAttribute.side_effect=update
        kernel.CreateProcessW.side_effect=create
        with patch.object(ctypes,'WinDLL',return_value=kernel,create=True), \
             patch.object(pkg.subprocess,'CREATE_NEW_PROCESS_GROUP',512,create=True), \
             patch('bridge.platforms.windows.discovery_ext.application_user_model_id',return_value=pkg.APP_ID), \
             patch.object(pkg,'verify_packages') as verify:
            result=pkg.start_registered_gui(alias,application,self.root,{'CODEX_HOME':'original'})
            self.assertEqual(result.pid,42)
            verify.assert_called_once_with(application,42)
            kernel.DeleteProcThreadAttributeList.assert_called_once()
            self.assertEqual(kernel.CloseHandle.call_count,2)
            with self.assertRaisesRegex(ValueError,'alias'):
                pkg.start_registered_gui(self.root/'other.exe',application,self.root,{})
            self.assertEqual(kernel.CreateProcessW.call_count,1)

    def test_registered_identity_must_match_all_three_processes(self):
        from bridge.platforms.windows import package_runtime as pkg
        folder=self.root/'OpenAI.Codex_1.2.3.4_x64__2p2nqsd0c76g0'
        folder.mkdir()
        (folder/'AppxManifest.xml').touch()
        app=folder/'app/ChatGPT.exe'
        with patch.object(pkg,'package_name',side_effect=[folder.name]*3) as read:
            self.assertEqual(pkg.verify_packages(app,10,20,30),folder.name)
            self.assertEqual([call.args[0] for call in read.call_args_list],[10,20,30])
        with patch.object(pkg,'package_name',side_effect=[folder.name,'unrelated']):
            with self.assertRaisesRegex(ValueError,'identity'):
                pkg.verify_packages(app,10,20,30)

    def test_registered_server_uses_bundled_cli_and_preserves_an_explicit_native_setting(self):
        from bridge.platforms.windows import package_runtime as pkg
        app=self.root/'Registered App/ChatGPT.exe'
        cli=app.parent/'resources/codex.exe'
        cli.parent.mkdir(parents=True)
        cli.touch()
        config={**self.config,'application':str(app),'cli':str(cli),
                'launcher':str(Path(sys.executable).resolve()),'sandboxFamily':pkg.FAMILY}
        env={**self.parent,'CODEX_HOME':str(self.root),'CODEX_CLI_PATH':config['launcher']}
        path=runtime.directory(self.root)/'settings.json'
        first=b'{"id":1,"method":"initialize","params":{"clientInfo":{"name":"Codex Desktop"}}}\n'
        with patch.dict(os.environ,env,clear=True), binary_streams_double(), \
             patch.object(windows.os,'O_BINARY',0,create=True), patch.object(windows.sys,'stdout',Mock()), \
             patch.object(windows,'_read',return_value=config), patch.object(windows,'process_identity',return_value={'pid':7}), \
             patch.object(runtime,'desktop_owner',return_value=({'pid':7},None)), \
             patch('bridge.platforms.windows.discovery_ext.application_user_model_id',return_value=pkg.APP_ID), \
             patch.object(pkg,'verify_packages') as verify, patch.object(windows,'exclusive_lock',return_value=nullcontext()), \
             patch.object(windows,'_serve',return_value=0) as serve:
            for args, registered in ((['app-server','-c','mxc.example=true'],True),(['app-server','-c',KEY+'=false'],False)):
                with patch.object(windows.sys,'stdin',Mock(buffer=io.BytesIO(first))):
                    self.assertEqual(windows.run(path,args),0)
                native_args, native_env = serve.call_args.args[2], serve.call_args.args[4]
                self.assertEqual(native_args,args+(['-c',KEY+'=true'] if registered else []))
                self.assertEqual(native_env.get('CODEX_WINDOWS_REGISTERED_CORE'),'1' if registered else None)
                self.assertEqual(native_env['CODEX_APP_RUNTIME_CLI_PATH'],str(cli))
            self.assertEqual([call.args for call in verify.call_args_list], [(str(app),7,os.getpid()), (str(app),7)])
            with patch.object(windows.sys,'stdin',Mock(buffer=io.BytesIO(first))), \
                 patch.object(runtime,'desktop_owner',side_effect=ValueError('different parent')), \
                 patch.object(windows,'_forward_auxiliary',return_value=5) as auxiliary:
                self.assertEqual(windows.run(path,['app-server']),5)
                self.assertEqual(auxiliary.call_args.args[3],first)
