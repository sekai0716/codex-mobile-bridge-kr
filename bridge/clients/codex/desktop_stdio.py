"""One native Desktop stdio connection, with explicitly enabled Bridge calls.

The App remains the sole initializer; native notifications/approvals reach it.
Request IDs are translated. Windows can repair its own CLI path in tool settings.
"""
import json
import logging
import secrets
import threading
from concurrent.futures import Future, TimeoutError

from .app_server import (AppServerUnavailable, AppServerUnknownResult, AppServerRequestNotSent,
                         AppServerMessageTooLarge)


MAX_LINE = 64 * 1024 * 1024
METADATA_METHODS = frozenset(('thread/fork', 'thread/list', 'thread/inject_items', 'thread/name/set',
                              'thread/read', 'thread/turns/list', 'thread/items/list',
                              'thread/backgroundTerminals/list', 'thread/delete',
                              'mcpServerStatus/list'))


class DesktopStdio:
    def __init__(self, write, emit, initialized, *, control_methods=(), prepare_request=None):
        self.write, self.emit, self.initialized = write, emit, initialized
        self.lock = threading.RLock()
        self.pending = {}
        self.prefix, self.sequence = secrets.token_hex(16) + ':', 0
        self.closed = False
        self.ready = False
        self.control_methods = frozenset(control_methods)
        self.prepare_request = prepare_request
        self.server_requests = {}
        self.observer = None

    def _send(self, value):
        if self.prepare_request is not None and 'method' in value:
            value = self.prepare_request(value)
        data = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8') + b'\n'
        if len(data) > MAX_LINE + 1:
            raise AppServerMessageTooLarge('原生请求超过消息大小限制')
        self.write(data)

    def _identifier(self):
        self.sequence += 1
        return self.prefix + str(self.sequence)

    def from_app(self, message):
        with self.lock:
            if self.closed:
                raise AppServerUnavailable('原生桌面连接已关闭')
            if self.control_methods and 'method' not in message and 'id' in message:
                identifier = message['id']
                if identifier not in self.server_requests:
                    return
                self.server_requests.pop(identifier, None)
            value = message
            if 'method' in message and 'id' in message:
                identifier = self._identifier()
                self.pending[identifier] = ('app', message['id'], message.get('method'), message)
                value = {**message, 'id': identifier}
            try:
                self._send(value)
            except Exception:
                if value is not message:
                    self.pending.pop(value['id'], None)
                raise

    def from_native(self, message):
        # Native requests use their own ID namespace. App approval responses go
        # back unchanged and never collide with a translated outbound request.
        if 'method' in message or 'id' not in message:
            with self.lock:
                if 'method' in message and 'id' in message:
                    self.server_requests[message['id']] = message
                if message.get('method') == 'serverRequest/resolved':
                    self.server_requests.pop((message.get('params') or {}).get('requestId'), None)
                if self.observer is not None:
                    try:
                        self.observer.native_event(message)
                    except Exception:
                        # Secondary normalization cannot interrupt the App's IO.
                        logging.getLogger(__name__).warning('Desktop control observer rejected a native event')
            self.emit(message)
            return
        with self.lock:
            pending = self.pending.pop(message['id'], None)
            if pending is None:
                return  # A late Bridge reply must never appear in the App.
            if pending[0] == 'bridge':
                pending[1].set_result(message)
                return
            _, identifier, method, request = pending
            if method == 'initialize' and 'result' in message:
                # Desktop completes its handshake on this response; current
                # versions do not send a separate "initialized" notification.
                self.initialized(message['result'])
                self.ready = True
            if self.observer is not None:
                try:
                    self.observer.app_response(request, message)
                except Exception:
                    logging.getLogger(__name__).warning('Desktop control observer rejected a native response')
        self.emit({**message, 'id': identifier})

    def request_packet(self, method, params, timeout=90):
        if method not in METADATA_METHODS | self.control_methods or not isinstance(params, dict):
            raise AppServerRequestNotSent('此连接仅支持原生聊天元数据操作')
        if method == 'mcpServerStatus/list':
            # 해당 채팅의 기존 MCP 연결을 사용한다. 원본의 기본 상세 수준은 리소스까지 조회한다.
            scope = (params.get('threadId'), params.get('serverName'))
            if (not all(isinstance(value, str) and value.strip() for value in scope)
                    or params.get('environmentId') is not None
                    or params.get('detail') not in (None, 'toolsAndAuthOnly')):
                raise AppServerRequestNotSent('原生元数据操作不受支持')
            params = {**params, 'detail': 'toolsAndAuthOnly'}
        return self._request_packet(method, params, timeout)

    def browser(self, thread_id, body, timeout):
        # 일반 메타데이터 호출에는 MCP 실행 권한을 주지 않는다.
        from .browser_tabs import browser_call
        return browser_call(self._request_packet, thread_id, body, timeout)

    def _request_packet(self, method, params, timeout):
        future = Future()
        with self.lock:
            if self.closed or not self.ready:
                raise AppServerRequestNotSent('原生桌面连接尚未就绪')
            identifier = self._identifier()
            self.pending[identifier] = ('bridge', future)
            try:
                self._send({'id': identifier, 'method': method, 'params': params})
            except AppServerMessageTooLarge as exc:
                self.pending.pop(identifier, None)
                raise AppServerRequestNotSent(str(exc)) from exc
            except Exception:
                self.pending.pop(identifier, None)
                raise
        try:
            response = future.result(timeout=timeout)
        except TimeoutError as exc:
            raise AppServerUnknownResult('原生操作结果尚未确认，不会重复提交') from exc
        finally:
            with self.lock:
                self.pending.pop(identifier, None)
        if 'result' not in response and 'error' not in response:
            raise AppServerUnknownResult('原生操作回执无效，不会重复提交')
        return response

    def respond(self, request_id, result, *, thread_id):
        with self.lock:
            pending = self.server_requests.get(request_id)
            if (not self.ready or self.closed or pending is None or
                    pending.get('params', {}).get('threadId') != thread_id):
                raise AppServerRequestNotSent('原生审批已处理或不属于当前聊天')
            self.server_requests.pop(request_id)
            self._send({'id': request_id, 'result': result})

    def close(self):
        with self.lock:
            self.closed = True
            self.ready = False
            for pending in self.pending.values():
                if pending[0] == 'bridge':
                    pending[1].set_exception(AppServerUnknownResult('原生连接已关闭，操作结果尚未确认'))
            self.pending.clear()
            self.server_requests.clear()
