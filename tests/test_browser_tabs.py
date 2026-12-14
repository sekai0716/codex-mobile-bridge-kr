import base64
import json
import re
import socket
import subprocess
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_bridge

from bridge.clients.codex.app_server import AppServerError, AppServerRequestNotSent
from bridge.clients.codex.browser_tabs import BrowserTabs, browser_call, validate
from bridge.clients.codex.desktop_host import _Follower, _NativeClient
from bridge.clients.codex.desktop_stdio import DesktopStdio
from bridge.clients.codex.ipc import IPCError


CHAT = '11111111-1111-4111-8111-111111111111'
OWNER = 'desktop-runtime:generation'
ROW = {'id': 'browser-use:one', 'title': 'One'}
PIXELS = base64.b64encode(b'\xff\xd8\xffpixels').decode()


class BrowserBindingTests(unittest.TestCase):
    """실제 전송되는 JS를 가짜 탭 두 개로 실행해 탭 번호 재사용을 검사한다."""
    def render(self, before, after, *, browser_after='2', view_id=None, create=False):
        def send(method, params, timeout):
            fixture = json.dumps([before, after, browser_after, view_id, CHAT, PIXELS])
            code = """
            const [before,after,nextBrowser,viewId,thread,pixels] = %s;
            const content=[];
            let count=0, browserId, created=0, marked=0;
            const cua={
              listBrowsers:async()=>{
                browserId=count++ ? nextBrowser : '2';
                return [{type:'iab',id:browserId,metadata:{codexSessionId:thread}}];
              },
              listTabs:async()=> (count===1?before:after).map(([id,providerTabId])=>
                ({browserId,id,providerTabId,title:'Same page'})),
              getTab:async id=>({id:viewId??id,getScreenshot:async()=>id==='7'?pixels:'wrong'}),
              createBrowserTab:async (kind,url,options)=>{
                if(kind!=='iab'||url!==undefined||!options.visible)throw Error('unexpected open');
                created++;
                return {id:'7',markDeliverable:async()=>marked++};
              }
            };
            const nodeRepl={
              emitImage:data=>content.push({type:'image',mimeType:'image/jpeg',data}),
              write:text=>content.push({type:'text',text})
            };
            (async()=>%s)().then(()=>console.log(JSON.stringify({content,marked,created})),error=>{
              if(content.length||marked)throw error;
              console.log(JSON.stringify({content,isError:true}));
            });
            """ % (fixture, params['arguments']['code'])
            output = subprocess.run(['node', '-e', code], capture_output=True, timeout=10, check=True)
            result = json.loads(output.stdout)
            if not result.get('isError'):
                self.assertEqual((result['created'],result['marked']), (int(create),int(create)))
            return {'result': result}
        body = {'op': 'open'} if create else {'op': 'frame', 'tabId': ROW['id']}
        return browser_call(send, CHAT, body, 20)

    def test_only_a_new_user_requested_tab_is_kept_open(self):
        before = [['1', 'browser-use:two']]
        self.assertEqual(self.render(before, [*before, ['7', ROW['id']]], create=True)['opened'], ROW['id'])
        with self.assertRaises(AppServerError):
            self.render(before, [['7', 'browser-use:two']], create=True)

    def test_detached_tab_rebinds_by_provider_id_and_rejects_changed_or_ambiguous_mapping(self):
        wanted, other = ROW['id'], 'browser-use:two'
        tabs = [['1', other], ['7', wanted]]
        self.assertEqual(self.render(tabs, tabs[::-1])['data'], PIXELS)
        for before, after, overrides in [
                (tabs, [['7', other], ['1', wanted]], {}),
                (tabs, tabs, {'browser_after': '3'}),
                (tabs, tabs, {'view_id': '1'}),
                ([['7', wanted], ['7', other]], tabs, {}),
                ([['7', wanted], ['1', wanted]], tabs, {})]:
            with self.subTest(before=before, after=after, overrides=overrides), self.assertRaises(AppServerError):
                self.render(before, after, **overrides)


class BrowserAdapterTests(unittest.TestCase):
    """공유 어댑터의 실제 요청 분기를 거친다. 공식 앱 서버의 응답만 대체한다."""
    def setUp(self):
        self.calls, self.app = [], []
        self.context = CHAT
        self.router = DesktopStdio(self.write, self.app.append, lambda _: None)
        self.router.ready = True
        self.addCleanup(self.router.close)
        sessions = SimpleNamespace(client=_NativeClient(self.router), router=self.router)
        self.peer = _Follower(Mock(), OWNER, 'token', 'generation', sessions)
        self.addCleanup(self.peer.close)
        self.peer.handle({'method': 'initialize', 'type': 'request',
                          'params': {'controlToken': 'token', 'generation': 'generation'}})
        self.info = {'tabs': [ROW], 'opened': None}
        self.images = []

    def write(self, wire):
        packet = json.loads(wire)
        self.calls.append(packet['method'])
        params = packet['params']
        self.assertEqual(params['threadId'], CHAT)
        if packet['method'] == 'thread/read':
            self.assertFalse(params['includeTurns'])
            result = {'thread': {'id': self.context, 'cwd': '/test', 'modelProvider': 'test',
                                 'status': {'type': 'idle'}}}
        else:
            self.assertEqual(packet['method'], 'mcpServer/tool/call')
            self.assertEqual((params['server'], params['tool']), ('cua_repl', 'js'))
            code = params['arguments']['code']
            tag = re.search(r'tag = "([a-f0-9]{32}:)"', code)[1]
            self.assertIn("b.type === 'iab'", code)
            self.assertIn('codexSessionId !== thread', code)
            result = {'content': [{'type': 'text', 'text': 'private document contents'},
                                  {'type': 'text', 'text': tag + json.dumps(self.info)}, *self.images]}
        self.router.from_native({'id': packet['id'], 'result': result})

    def call(self, body, **overrides):
        return self.peer.handle({'method': 'native-browser', 'sourceClientId': self.peer.client_id,
                                 'targetClientId': OWNER, 'type': 'request',
                                 'params': {'threadId': CHAT, 'body': body}, **overrides})

    def test_only_selected_pixels_and_sanitized_tab_metadata_leave_the_adapter(self):
        self.info['tabs'] = [{**ROW, 'url': 'private', 'other': 'private'}]
        self.assertEqual(self.call({'op': 'list'}), {'tabs': [ROW]})
        self.images = [{'type': 'image', 'data': PIXELS, 'mimeType': 'image/jpeg'}]
        self.assertEqual(self.call({'op': 'frame', 'tabId': ROW['id']}),
                         {'tabs': [ROW], 'tabId': ROW['id'], 'mime': 'image/jpeg', 'data': PIXELS})
        self.assertEqual(self.app, [])
        self.assertFalse(self.router.pending)

    def test_open_requires_native_confirmation(self):
        with self.assertRaises(AppServerError):
            self.call({'op': 'open'})
        self.assertEqual(self.calls, ['thread/read', 'mcpServer/tool/call'])
        self.info['opened'] = ROW['id']
        self.assertEqual(self.call({'op': 'open'}), self.info)

    def test_no_matching_tab_or_invalid_pixels_never_escape(self):
        for mime, data in [('image/jpeg', 'not base64'), ('image/jpeg', 'AA=='), ('image/svg+xml', PIXELS)]:
            self.images = [{'type': 'image', 'data': data, 'mimeType': mime}]
            with self.assertRaises(AppServerError):
                self.call({'op': 'frame', 'tabId': ROW['id']})
        self.images = [{'type': 'image', 'data': PIXELS, 'mimeType': 'image/jpeg'}]
        with self.assertRaises(AppServerError):
            self.call({'op': 'frame', 'tabId': 'another'})
        self.info['tabs'] = [ROW, ROW]
        with self.assertRaises(AppServerError):
            self.call({'op': 'list'})

    def test_untrusted_arguments_and_unrelated_connections_cannot_invoke_tools(self):
        for body in [None, {'op': 'list', 'code': 'ignored'}, {'op': 'open', 'url': 'file:///private'},
                     {'op': 'frame', 'tabId': 'a"\n'}, {'op': 'click'}, {'op': 'start'}, {'op': 'text'}]:
            with self.assertRaises(ValueError):
                self.call(body)
        for fields in [{'sourceClientId': 'another'}, {'hostId': 'remote'}, {'targetClientId': 'old'},
                       {'params': {'threadId': CHAT, 'body': {'op': 'open'}, 'environmentId': 'other'}}]:
            with self.assertRaises(AppServerRequestNotSent):
                self.call({'op': 'open'}, **fields)
        with self.assertRaises(AppServerRequestNotSent):
            self.router.request_packet('mcpServer/tool/call', {'threadId': CHAT})
        with self.assertRaises(ValueError):
            validate('not-a-thread', {'op': 'list'})
        self.assertEqual(self.calls, [])
        self.context = 'another'
        with self.assertRaises(AppServerError):
            self.call({'op': 'open'})
        self.assertEqual(self.calls, ['thread/read'])


class BrowserHTTPTests(unittest.TestCase):
    """로그인, HTTP, 별도 공유 소켓, 어댑터 응답 필터를 한 경로로 검사한다."""
    setUpClass = classmethod(test_bridge.HttpTests.setUpClass.__func__)
    setUp = test_bridge.HttpTests.setUp
    tearDown = test_bridge.HttpTests.tearDown
    request = test_bridge.HttpTests.request
    login = test_bridge.HttpTests.login
    path = '/api/sessions/' + CHAT + '/browser?host=local'

    def test_reject_missing_auth_csrf_wrong_host_side_and_code(self):
        headers = self.login()
        body = {'op': 'list'}
        self.assertEqual(self.request('POST', self.path, body)[0], 401)
        self.assertEqual(self.request('GET', self.path, headers=headers)[0], 405)
        self.assertEqual(self.request('POST', self.path, body, {'Cookie': headers['Cookie']})[0], 403)
        for query in ('&side=another', '&host=remote'):
            self.assertEqual(self.request('POST', self.path+query, body, headers)[0], 403)
        self.assertEqual(self.request('POST', self.path, {**body, 'code': 'user code'}, headers)[0], 400)
        self.server.auth.config['mode'] = 'none'
        self.assertEqual(self.request('POST', self.path, body, headers)[0], 403)

    def test_authenticated_list_frame_and_open_over_private_ipc(self):
        headers = self.login()
        bridge = self.server.bridge
        bridge.host, bridge.ipc, bridge.codex_home = 'local', Mock(hosted=True), '/fixture'
        bridge.session = Mock(return_value=SimpleNamespace(owner=OWNER, origin='desktop', connected=True,
                              runtime='desktop', condition=threading.Condition()))
        self.assertTrue(self.request('GET', '/api/auth', headers=headers)[2]['browserTabs'])
        endpoint = {'path': '/fixture/browser.sock', 'generation': 'generation', 'controlToken': 'token'}
        for op in ('list', 'open', 'frame'):
            with self.subTest(op=op):
                left, right = socket.socketpair()
                self.addCleanup(left.close)
                self.addCleanup(right.close)
                server = BrowserAdapterTests()
                server.setUp()
                self.addCleanup(server.doCleanups)
                follower = _Follower(right, OWNER, 'token', 'generation', server.peer.sessions)
                self.addCleanup(follower.close)
                threading.Thread(target=follower.read, daemon=True).start()
                body = {'op': op}
                if op == 'open':
                    server.info['opened'] = ROW['id']
                if op == 'frame':
                    body['tabId'] = ROW['id']
                    server.images = [{'type': 'image', 'mimeType': 'image/jpeg', 'data': PIXELS}]
                with (patch('bridge.clients.codex.ipc.connect_stream', return_value=left),
                      patch('bridge.clients.codex.desktop_runtime.hosted_endpoint', return_value=endpoint)):
                    status, _, data = self.request('POST', self.path, body, headers)
                self.assertEqual((status, data.get('tabs')), (200, [ROW]), data)
                self.assertEqual(server.calls, ['thread/read', 'mcpServer/tool/call'])
                self.assertEqual(data.get('data'), PIXELS if op == 'frame' else None)
                self.assertEqual(data.get('opened'), ROW['id'] if op == 'open' else None)


class BrowserGatewayTests(unittest.TestCase):
    def setUp(self):
        self.tabs, self.bridge = BrowserTabs(), Mock(host='local')
        self.live = self.bridge.session.return_value = SimpleNamespace(
            owner=OWNER, origin='desktop', connected=True, runtime='desktop', condition=threading.Condition())
        stub = patch('bridge.clients.codex.browser_tabs.DesktopIPC')
        self.channel = stub.start().return_value
        self.addCleanup(stub.stop)
        self.channel.request.return_value = {'handledByClientId': OWNER, 'result': {'tabs': [ROW]}}

    def test_separate_verified_connection_and_lost_open(self):
        self.assertEqual(self.tabs.request(self.bridge, CHAT, {'op': 'list'}), {'tabs': [ROW]})
        self.assertTrue(self.channel.connect.call_args.kwargs['shared_only'])
        self.channel.close.assert_called_once()
        self.channel.request.reset_mock()
        self.channel.request.side_effect = IPCError('lost')
        with self.assertRaises(IPCError):
            self.tabs.request(self.bridge, CHAT, {'op': 'open'})
        self.channel.request.assert_called_once()
        self.assertFalse(self.tabs.pending)

    def test_chat_owner_is_checked_before_and_after_read(self):
        self.live.origin = 'cli'
        with self.assertRaises(PermissionError):
            self.tabs.request(self.bridge, CHAT, {'op': 'list'})
        self.live.origin = 'desktop'
        self.channel.is_shared_owner.return_value = False
        with self.assertRaises(IPCError):
            self.tabs.request(self.bridge, CHAT, {'op': 'list'})
        self.channel.request.assert_not_called()
        self.channel.is_shared_owner.return_value = True
        def switch(*args, **kwargs):
            self.live.owner = 'new'
            return {'handledByClientId': OWNER, 'result': {'tabs': [ROW]}}
        self.channel.request.side_effect = switch
        with self.assertRaises(IPCError):
            self.tabs.request(self.bridge, CHAT, {'op': 'list'})
