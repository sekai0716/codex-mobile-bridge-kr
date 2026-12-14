"""Same-origin HTTP/SSE gateway. Desktop RPC is never exposed directly."""
import base64
import gzip
import hashlib
from io import BytesIO
import hmac
import json
import logging
import sqlite3
import mimetypes
import os
import re
import secrets
import socket
import platform
import threading
import time
from functools import lru_cache
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from bridge.features.workspace.workspace import MAX_TRANSFER, WORKSPACE_UPLOAD_CHUNK, Workspace
from bridge.features.workspace.preferences import transfer_settings
from bridge.features.workspace.browser_share import BrowserShare
from bridge.features.workspace.files import workspace_relative_path, media_type
from bridge.features.notifications.channels import settings as notification_settings, save_settings as save_notification_settings, save_webhook_endpoint, webhook_config, publish, publish_bark, publish_pushplus, publish_webhook, visible_webhook, WebhookDeliveryError, resolved_webhook_provider
from socketserver import TCPServer
from urllib.parse import parse_qs, parse_qsl, urlsplit, quote

from bridge.clients.manager import DesktopSessions, READS, WRITES
from bridge.app.service import SubmissionRejected
from bridge.clients.uploads import DesktopUploads
from bridge.clients.deepseek.legacy_gateway import Harness
from bridge.clients.deepseek.legacy_proxy import proxy as harness_proxy
from bridge.features.auth.pairing import Pairing
from bridge.features.auth.auth import Auth, LoginRejected
from bridge.features.updates.mobile import MobileUpdates
from bridge.clients.codex.ipc import IPCError
from bridge.features.sessions.goal import GoalError
from bridge.clients.codex.catalog import CatalogError, CatalogIdentityChanged
from bridge.features.sessions.store import StoreUnavailable
from bridge.clients.codex.remote import RemoteUnavailable
from bridge.features.sessions.create import ArchiveRejected, CreationError, SideChatReceiptUnknown
from bridge.features.accounts.account import AccountError
from bridge.features.terminals.manager import TerminalSessionMissing
from bridge.api.html_preview import SHELL_PATH, SHELL_FILE, SHELL_CSP
from bridge.api.visualize import SHELL_PATH as VISUALIZE_SHELL_PATH, SHELL_CSP as VISUALIZE_CSP, shell_bytes as visualization_shell_bytes
from bridge.api.mermaid_render import SHELL_PATH as MERMAID_SHELL_PATH, shell_csp as mermaid_shell_csp, shell_bytes as mermaid_shell_bytes, is_public_renderer_script

LOG = logging.getLogger(__name__)
from bridge.features.endpoints.registry import codex_list_hosts
from bridge.api.assets import STATIC, FONT_ROUTE, PDF_CMAP_ROUTE, PDF_FONT_ROUTE, VERSION_KEY, served_asset_bytes


@lru_cache(maxsize=32)
def _prepared_static(data, content_type, use_gzip):
    digest = hashlib.sha256(data).hexdigest()
    compressed = False
    if use_gzip and content_type.startswith(('text/', 'application/manifest+json')) and len(data) >= 1024:
        candidate = gzip.compress(data, compresslevel=5, mtime=0)
        if len(candidate) < len(data):
            data, compressed = candidate, True
    etag = '"sha256-' + hashlib.sha256(data).hexdigest() + '"'
    return digest, data, compressed, etag

from bridge.features.sessions.cli_release import CliConnections
from bridge.app.lifecycle import private_json
from bridge.features.sessions.sync import parse_query as sync_query, wait_for_watch, SyncCursorChanged
from bridge.features.sessions.offline_delivery import DeliveryBlocked, request as delivery_request
from bridge.features.sessions.history_transfer import HistoryTransfer, HistorySources, CHUNK_BYTES as HISTORY_CHUNK_BYTES

THREAD_ROUTE = re.compile(r"^/api/sessions/([0-9a-f-]{36})(?:/(events|send|delivery|stop|history|respond|reconnect|cli-network|queue|queue-send|catalog|settings|permissions|poll|timeline|conversation|process|changes|sync|detail|notifications|uploads|message-action|message-management|rename|pin|archive|delete|organization|compact))?$")
UPLOAD_PREVIEW_ROUTE = re.compile(r"^/api/sessions/([0-9a-f-]{36})/uploads/([0-9a-f-]{36})/preview$")
UPLOAD_THUMB_ROUTE = re.compile(r"^/api/sessions/([0-9a-f-]{36})/uploads/([0-9a-f-]{36})/thumb$")
DESKTOP_IMAGE_ROUTE = re.compile(r"^/api/sessions/([0-9a-f-]{36})/desktop-images/([0-9a-f]{64})$")
GOAL_CANCEL_ROUTE = re.compile(r"^/api/sessions/([0-9a-f-]{36})/goal/cancel$")
GOAL_EDIT_ROUTE = re.compile(r"^/api/sessions/([0-9a-f-]{36})/goal/edit$")
GOAL_STATUS_ROUTE = re.compile(r"^/api/sessions/([0-9a-f-]{36})/goal/status$")
CHAT_RENDER_FIELDS = frozenset(('attempt', 'action', 'event', 'elapsedMs'))
CHAT_RENDER_ATTEMPT = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
CHAT_RENDER_LIMIT = 300


class ChatRenderBudget:
    """Bound diagnostic log volume across all listeners of one gateway."""
    def __init__(self):
        self.lock = threading.Lock()
        self.minute = None
        self.count = 0

    def claim(self):
        with self.lock:
            minute = int(time.monotonic() // 60)
            if minute != self.minute:
                self.minute, self.count = minute, 0
            if self.count >= CHAT_RENDER_LIMIT:
                return False
            self.count += 1
            return True


class UploadBody:
    """인증된 첨부 요청을 정해진 길이만 읽고, 중간에 끊기면 확정하지 않는다."""
    def __init__(self, handler, maximum=None):
        sizes = handler.headers.get_all('Content-Length', [])
        if (handler.headers.get('Transfer-Encoding') or len(sizes) != 1 or not sizes[0].isdigit()
                or int(sizes[0]) <= 0 or (maximum is not None and int(sizes[0]) > maximum)):
            raise ValueError('잘못된 첨부 파일 크기')
        self.stream = handler.rfile
        self.remaining = int(sizes[0])

    def read(self, size):
        if not self.remaining:
            return b''
        chunk = self.stream.read(min(size, self.remaining))
        if not chunk:
            raise ValueError('첨부파일 업로드가 중단되었습니다. 다시 시도해 보세요.')
        self.remaining -= len(chunk)
        return chunk


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    # HTTP/2 proxies fan a cold page out into many simultaneous HTTP/1.1 connects.
    request_queue_size = 128

    def __init__(self, address, bridge, config, web_dir, data_dir=None, shared=None, *, transfer_usage=None):
        self.address_family = socket.AF_INET6 if ':' in address[0] else socket.AF_INET
        self.transfer_directory = data_dir if shared is None else shared.transfer_directory
        self.auth_owner = shared is None
        self.mobile_updates_owner = shared is None and data_dir is not None
        self.mobile_updates = MobileUpdates(data_dir) if self.mobile_updates_owner else getattr(shared, 'mobile_updates', None)
        self.local_access = config.get('localAccess', True)
        self.browser_share = shared.browser_share if shared else BrowserShare()
        self.browser_share_owner = shared is None
        self.chat_render_budget = shared.chat_render_budget if shared is not None else ChatRenderBudget()
        if shared is None:
            self.bridge = bridge
            self.notifications = None
            self.network_adaptation = None
            self.harness = Harness(data_dir) if data_dir else None
            self.desktop_sessions = DesktopSessions(data_dir, bridge, gateway_running=True) if data_dir else None
            self.desktop_uploads = DesktopUploads(data_dir) if data_dir else None
            self.history_transfer = HistoryTransfer(data_dir, HistorySources(bridge, self.desktop_sessions, self.desktop_uploads)) if data_dir else None
            self.cli_connections = CliConnections(data_dir, lambda: [self.bridge, self.desktop_sessions], private_json) if data_dir else None
            self.instance_id = secrets.token_hex(16)
            self.auth = Auth(config["auth"], data_dir, transfer_usage=transfer_usage)
            self.origins = set(config["origins"])
            self.pairing = Pairing(self.auth, self.origins)
            self.hosts = {urlsplit(o).netloc for o in self.origins}
            self.secure_hosts = {urlsplit(o).netloc for o in self.origins if o.startswith("https://")}
            self.ui_language_path = Path(data_dir) / 'ui-language.json' if data_dir else None
            self.web_dir = Path(web_dir)
            self.slots = threading.BoundedSemaphore(48)
            self.terminal_sockets = threading.BoundedSemaphore(8)
        else:
            # Listeners serve one gateway: shared sessions, pairing, limits and
            # mutable tunnel origins, with a single notification manager.
            for name in ('bridge', 'cli_connections', 'harness', 'desktop_sessions', 'desktop_uploads', 'history_transfer', 'notifications', 'network_adaptation', 'instance_id', 'auth', 'origins', 'pairing', 'hosts', 'secure_hosts', 'web_dir', 'slots', 'terminal_sockets', 'ui_language_path'):
                setattr(self, name, getattr(shared, name))
        try:
            super().__init__(address, Handler)
        except OSError:
            if shared is None:
                if self.harness:
                    self.harness.close()
                if self.desktop_sessions:
                    self.desktop_sessions.close()
            raise

    def ui_language(self):
        try:
            value = json.loads(self.ui_language_path.read_text(encoding='utf-8')) if self.ui_language_path else {}
            language = value.get('language')
            return language if language in ('en', 'ko', 'zh') else None
        except (OSError, ValueError, AttributeError):
            return None

    def server_close(self):
        try:
            if self.browser_share_owner:
                self.browser_share.close()
            if self.auth_owner:
                self.auth.close()
            if self.mobile_updates_owner and self.cli_connections:
                self.cli_connections.close()
            if self.mobile_updates_owner:
                self.mobile_updates.close()
        finally:
            super().server_close()

    def server_bind(self):
        if self.address_family == socket.AF_INET6:
            # Explicit IPv6 listeners stay IPv6-only on every OS; do not silently
            # expand a configured bind to IPv4-mapped clients.
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        # HTTPServer resolves the listening IP with getfqdn(), which can stall
        # startup on machines without working reverse DNS. Origins are explicit.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            LOG.warning("HTTP transport stage=admission outcome=capacity_rejected")
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        LOG.warning("HTTP connection failed")

    def shutdown_request(self, request):
        # A rejected POST can still have unread body bytes. Closing immediately
        # can reset the connection on Windows before the client receives 401/403.
        # Half-close first, then discard a bounded tail without handling requests.
        try:
            request.shutdown(socket.SHUT_WR)
            deadline = time.monotonic() + .2
            remaining = 65536
            while remaining and time.monotonic() < deadline:
                request.settimeout(max(.001, deadline - time.monotonic()))
                chunk = request.recv(min(8192, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass
        finally:
            super().shutdown_request(request)


class Handler(BaseHTTPRequestHandler):
    def desktop_context(self, provider, query, *, require_enabled=True):
        """Resolve explicit entries once; unknown entries never use defaults."""
        manager = self.server.desktop_sessions
        if manager is None:
            raise ValueError('데스크톱 세션에 액세스할 수 없습니다.')
        # Preserve empty values here: ?entry= is an invalid explicit selection,
        # not permission to operate on the default account.
        values = parse_qs(urlsplit(self.path).query, keep_blank_values=True).get('entry')
        if values is None:
            return manager, self.server.desktop_uploads, 'desktop:' + provider
        if len(values) != 1 or not re.fullmatch(r'(claude|deepseek):[0-9a-f]{32}', values[0]):
            raise ValueError('독립 액세스 ID가 잘못되었습니다.')
        selected = manager.resolve_instance(provider, values[0], require_enabled=require_enabled)
        return selected, selected.uploads, 'desktop:' + values[0]

    protocol_version = "HTTP/1.1"
    server_version = "CodexMobile/0.1"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(20)

    def log_message(self, format, *args):
        # Request bodies, cookies, query strings and conversation IDs are private.
        pass

    def headers_common(self, cache_control="no-store", preview_shell=False, style_nonce=None, mermaid_shell=False, visualize_shell=False):
        if getattr(self, '_transport_trace', None):
            self.send_header('X-Bridge-Request-Id', self._transport_trace['id'])
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "SAMEORIGIN" if preview_shell or mermaid_shell or visualize_shell else "DENY")
        # KaTeX uses style attributes; only our terminal gets nonced dynamic styles.
        host = self.headers.get('Host', '')
        origin = ('https://' if host in self.server.secure_hosts else 'http://') + host
        frame_source = origin + SHELL_PATH + ' ' + origin + MERMAID_SHELL_PATH + ' ' + origin + VISUALIZE_SHELL_PATH if host in self.server.hosts else "'none'"
        style_source = "'self'" + (" 'nonce-" + style_nonce + "'" if style_nonce else "")
        self.send_header("Content-Security-Policy", VISUALIZE_CSP if visualize_shell else SHELL_CSP if preview_shell else mermaid_shell_csp(origin if host in self.server.hosts else "'none'") if mermaid_shell else
                         "default-src 'self'; script-src 'self'; style-src " + style_source + "; style-src-attr 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-src " + frame_source + "; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")

    def session_transfer_allowed(self):
        if not getattr(self, '_session_meter', None) or self.login_session():
            return True
        self._session_meter = None
        self.close_connection = True
        self.output(401, {'error': '请登录', 'code': 'unauthenticated', 'authStatus': self.rejection()})
        return False

    def record_session_bytes(self, count, data=None):
        meter = getattr(self, '_session_meter', None)
        if not meter or not count:
            return
        title = method = host_label = ''
        title_is_default = None
        reused_bytes = 0
        if isinstance(data, dict):
            if urlsplit(self.path).path.endswith('/sync') and type(data.get('reusedBytes')) is int:
                reused_bytes = max(0, data['reusedBytes'])
            for view in (data.get('session'), data.get('meta'), data):
                if not isinstance(view, dict):
                    continue
                if not title and isinstance(view.get('title'), str):
                    title = view['title']
                    if isinstance(view.get('titleIsDefault'), bool):
                        title_is_default = view['titleIsDefault']
                if not host_label:
                    label = view.get('hostLabel') or view.get('host')
                    if isinstance(label, str):
                        host_label = label
                access = view.get('access')
                for source in (view.get('backend'), access.get('source') if isinstance(access, dict) else None,
                               view.get('mode')):
                    if not method and source in ('app', 'desktop', 'cli', 'ide', 'code', 'cowork'):
                        method = 'app' if source == 'desktop' else source
        try:
            self.server.auth.record_transfer(*meter, title, count, method=method, host_label=host_label,
                                             reused_bytes=reused_bytes, title_is_default=title_is_default)
        except (OSError, sqlite3.Error):
            logging.getLogger(__name__).warning('无法写入会话传输统计', exc_info=True)

    def output(self, status, data, content_type="application/json; charset=utf-8", cookie=None, content_disposition=None, preview_shell=False, style_nonce=None, mermaid_shell=False, visualize_shell=False):
        if 200 <= status < 300 and not self.session_transfer_allowed():
            return
        # Keep the browser cookie in step with the renewed server-side deadline,
        # including long-lived pages that do not revisit /api/auth.
        if cookie is None and 200 <= status < 300 and urlsplit(self.path).path.startswith('/api/'):
            token = self.token()
            if token and self.server.auth.get(token):
                cookie = self.cookie(token)
        body = json.dumps(data, ensure_ascii=False).encode() if not isinstance(data, bytes) else data
        accepts_gzip = re.search(r'(?:^|,)\s*gzip\s*(?:;\s*q=([01](?:\.\d+)?))?\s*(?:,|$)',
                                 self.headers.get('Accept-Encoding', ''), re.IGNORECASE)
        compressible = content_type.startswith(('text/', 'application/json', 'image/svg+xml'))
        compressed = False
        if compressible and len(body) >= 1024 and accepts_gzip and float(accepts_gzip[1] or '1') > 0:
            candidate = gzip.compress(body, compresslevel=5, mtime=0)
            if len(candidate) < len(body):
                body, compressed = candidate, True
        self._transport_status = status
        self.send_response(status)
        self.headers_common(preview_shell=preview_shell, style_nonce=style_nonce, mermaid_shell=mermaid_shell, visualize_shell=visualize_shell)
        self.send_header("Content-Type", content_type)
        self.send_header('Vary', 'Accept-Encoding')
        if compressed:
            self.send_header('Content-Encoding', 'gzip')
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        if content_disposition:
            self.send_header("Content-Disposition", content_disposition)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)
        self._transport_written = True
        if 200 <= status < 300:
            self.record_session_bytes(len(body), data)

    def rejection(self):
        token = self.token()
        if not token:
            cookie = SimpleCookie()
            try:
                cookie.load(self.headers.get('Cookie', ''))
                name = self.server.auth.cookie_name
                token = cookie[name].value if name in cookie else ''
            except (ValueError, CookieError):
                pass
        return 'unknownRejected' if token else 'anonymous'

    def static_output(self, path, content_type):
        data = served_asset_bytes(self.server.web_dir, path)
        if path in ('/', '/index.html'):
            nonce = secrets.token_urlsafe(24)
            data = data.replace(b'<head>', ('<head><meta name="bridge-style-nonce" content="' + nonce + '">').encode(), 1)
            return self.output(200, data, content_type, style_nonce=nonce)
        accepts_gzip = re.search(r'(?:^|,)\s*gzip\s*(?:;\s*q=([01](?:\.\d+)?))?\s*(?:,|$)',
                                 self.headers.get('Accept-Encoding', ''), re.IGNORECASE)
        use_gzip = bool(accepts_gzip and float(accepts_gzip[1] or '1') > 0)
        digest, data, compressed, etag = _prepared_static(data, content_type, use_gzip)
        version = parse_qsl(urlsplit(self.path).query, keep_blank_values=True)
        immutable = version == [(VERSION_KEY, digest)]
        cache_control = 'public, max-age=31536000, immutable' if immutable else 'no-cache'
        validators = self.headers.get('If-None-Match', '')
        matches = any(tag.strip() == '*' or tag.strip().removeprefix('W/') == etag
                      for tag in validators.split(','))
        self._transport_status = 304 if matches else 200
        self.send_response(304 if matches else 200)
        self.headers_common(cache_control=cache_control)
        self.send_header('Content-Type', content_type)
        self.send_header('Vary', 'Accept-Encoding')
        self.send_header('ETag', etag)
        if compressed:
            self.send_header('Content-Encoding', 'gzip')
        if not matches:
            self.send_header('Content-Length', str(len(data)))
        if self.close_connection:
            self.send_header('Connection', 'close')
        self.end_headers()
        if not matches:
            self.wfile.write(data)
        self._transport_written = True

    def cookie(self, token, clear=False):
        secure = "; Secure" if self.headers.get("Host") in self.server.secure_hosts else ""
        age = 0 if clear else self.server.auth.cookie_age(token)
        lifetime = f"; Max-Age={age}" if age is not None else ""
        return f"{self.server.auth.cookie_name}={token}; Path=/; HttpOnly; SameSite=Strict{lifetime}{secure}"

    def client(self):
        return self.server.auth.client(self.client_address[0], self.headers, self.headers.get('Host') in self.server.secure_hosts)

    def login_session(self):
        return self.server.auth.get(self.token(), self.client(), self.headers.get('User-Agent', ''))

    def token(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
            name = self.server.auth.cookie_name
            if name in cookie:
                value = cookie[name].value
                discovery = getattr(self.server, 'connection_discovery', None)
                if discovery and value.startswith('cmbroute1_'):
                    host = self.headers.get('Host', '')
                    return discovery.resolve_cookie(value, ('https://' if host in self.server.secure_hosts else 'http://') + host)
                return value
            # Legacy cookies are accepted only while their token belongs to
            # this gateway. A successful response migrates to the new name.
            legacy = cookie[Auth.COOKIE].value if Auth.COOKIE in cookie else ""
            return legacy if legacy and self.server.auth.get(legacy) else ""
        except Exception:
            return ""

    def check_request(self, write=False):
        if len(self.headers.get_all("Host", [])) != 1 or self.headers.get("Host") not in self.server.hosts:
            raise PermissionError("이 액세스 주소는 게이트웨이 구성에서 허용되지 않습니다.")
        host = self.headers.get('Host', '')
        local_host = urlsplit('http://' + host).hostname in ('127.0.0.1', '::1', 'localhost')
        if not self.server.local_access and (local_host or (self.connection.getsockname()[0] in ('127.0.0.1', '::1') and host not in self.server.secure_hosts)):
            raise PermissionError('本机网页访问已关闭')
        origin = self.headers.get("Origin")
        expected_origin = ('https://' if host in self.server.secure_hosts else 'http://') + host
        if len(self.headers.get_all("Origin", [])) > 1 or (origin and origin != expected_origin) or (write and not origin):
            raise PermissionError("교차 사이트 요청은 허용되지 않습니다.")

        # External links may open the public HTML shell. Fetches, embedded pages
        # and API requests must still pass the cross-site restriction.
        homepage_navigation = (not write and self.command == 'GET' and urlsplit(self.path).path in ('/', '/harness', '/harness/', '/mobile-channel')
                               and self.headers.get('Sec-Fetch-Mode') == 'navigate'
                               and self.headers.get('Sec-Fetch-Dest') == 'document')
        renderer_script = is_public_renderer_script(urlsplit(self.path).path, self.command,
                                                    self.headers.get('Sec-Fetch-Dest'))
        if self.headers.get("Sec-Fetch-Site") == "cross-site" and not (homepage_navigation or renderer_script):
            raise PermissionError("교차 사이트 요청은 허용되지 않습니다.")

    def authorized(self, write=False):
        if not self.server.auth.permitted(self.client()['ip']):
            self.close_connection = True
            self.output(403, {'error': '此 IP 已被访问规则禁止', 'authStatus': 'revoked'})
            return None
        session = self.login_session()
        if not session:
            self.close_connection = True
            self.output(401, {"error": "请登录", "code": "unauthenticated", "authStatus": self.rejection()})
            return None
        if write and not hmac.compare_digest(self.headers.get("X-CSRF-Token", ""), session["csrf"]):
            raise PermissionError("로그인 인증이 만료되었습니다. 페이지를 새로고침하세요.")
        return session

    def resolve_desktop_send(self, manager, uploads, provider, sid, body, detail=None):
        if 'attachments' not in body:
            return
        if uploads is None:
            raise IPCError('桌面会话接入不可用')
        if detail is None:
            detail = manager.call(provider, 'detail', sid)
        session = detail.get('session') or {}
        local_cli = provider == 'claude' and session.get('backend') == 'cli'
        images, files = uploads.resolve(provider, sid, body.pop('attachments'), local_claude_cli=local_cli,
                                        native_files=detail.get('capabilities', {}).get('uploadFiles') is True)
        body['resolvedImages'] = images
        if files:
            body['resolvedFiles'] = files

    def read_json(self, *, maximum=512000):
        if self.headers.get("Transfer-Encoding"):
            raise ValueError("청크 요청 본문은 지원되지 않습니다.")
        if self.headers.get_content_type() != "application/json":
            raise ValueError("필요 JSON 묻다")
        sizes = self.headers.get_all("Content-Length", [])
        if len(sizes) != 1 or not sizes[0].isdigit():
            raise ValueError("잘못된 요청 길이")
        size = int(sizes[0])
        if not 0 < size <= maximum:
            raise ValueError("요청이 너무 크거나 비어 있습니다.")
        value = json.loads(self.rfile.read(size))
        if not isinstance(value, dict):
            raise ValueError("요청 콘텐츠는 객체여야 합니다.")
        return value

    def chat_render_diagnostic(self, query):
        if self.command != 'POST':
            self.close_connection = True
            return self.output(405, {'error': 'POST requests only.'})
        if query:
            raise ValueError('Invalid chat render diagnostic.')
        body = self.read_json(maximum=384)
        if not CHAT_RENDER_FIELDS.issubset(body) or set(body) - CHAT_RENDER_FIELDS - {'result'}:
            raise ValueError('Invalid chat render diagnostic.')
        attempt, action, event, elapsed = (body[field] for field in ('attempt', 'action', 'event', 'elapsedMs'))
        result = body.get('result')
        if (not isinstance(attempt, str) or not CHAT_RENDER_ATTEMPT.fullmatch(attempt)
                or action not in ('send', 'queue', 'steer', 'queue-send')
                or event not in ('response', 'queued', 'message', 'activity', 'timeout')
                or type(elapsed) is not int or not 0 <= elapsed <= 300000
                or ((event == 'response' or 'result' in body) and result not in ('accepted', 'queued', 'rejected', 'unknown'))):
            raise ValueError('Invalid chat render diagnostic.')
        if not self.server.chat_render_budget.claim():
            return self.output(429, {'error': 'Chat render diagnostic limit reached.'})
        LOG.info('Chat render attempt=%s action=%s event=%s elapsed_ms=%d result=%s',
                 attempt, action, event, elapsed, result or '-')
        return self.output(202, {'accepted': True})

    def do_GET(self):
        # cloudflared may forward empty chunked GETs. Unread framing must not be
        # parsed as the next request on a pooled proxy connection.
        if ('Transfer-Encoding' in self.headers or
                any(size.strip() != '0' for size in self.headers.get_all('Content-Length', []))):
            self.close_connection = True
        self.handle_method(False)

    def do_POST(self):
        self.handle_method(True)

    def do_HEAD(self):
        self.harness_method()

    def do_PUT(self):
        self.harness_method()

    do_PATCH = do_PUT
    do_DELETE = do_PUT

    def harness_method(self):
        if urlsplit(self.path).path.startswith('/harness/'):
            self.handle_method(self.command not in ('GET', 'HEAD'))
        else:
            self.send_error(405)

    def handle_method(self, write):
        # Correlate transport boundaries without recording identities, URLs,
        # credentials or message contents. Reset for each keep-alive request.
        path = urlsplit(self.path).path
        route = THREAD_ROUTE.fullmatch(path)
        operation = route[2] if route else None
        ray = self.headers.get('CF-Ray', '')
        ray = ray if re.fullmatch(r'[a-fA-F0-9]{16,32}(?:-[A-Z]{3})?', ray) else '-'
        traced = operation in ('send', 'queue-send', 'reconnect', 'message-management') or ray != '-' and path in STATIC
        self._transport_trace = {'id': secrets.token_hex(8), 'ray': ray} if traced else None
        self._session_meter = None
        self._transport_status, self._transport_written = 0, False
        started = time.monotonic()
        if traced:
            LOG.log(logging.INFO if operation else logging.DEBUG, 'HTTP transport id=%s ray=%s route=%s stage=received',
                     self._transport_trace['id'], ray, operation or 'static')
        try:
            return self._handle_method(write)
        finally:
            if traced:
                elapsed = (time.monotonic() - started) * 1000
                level = logging.WARNING if not self._transport_written or self._transport_status >= 400 or elapsed >= 2000 else (
                    logging.INFO if operation else logging.DEBUG)
                LOG.log(level, 'HTTP transport id=%s ray=%s route=%s stage=response status=%d written=%s elapsed_ms=%.1f',
                        self._transport_trace['id'], ray, operation or 'static', self._transport_status, self._transport_written, elapsed)

    def _handle_method(self, write):
        try:
            if urlsplit(self.path).path == '/harness' or urlsplit(self.path).path.startswith('/harness/'):
                return harness_proxy(self)
            if not write and self.path == '/api/health':
                expected = {'127.0.0.1:' + str(self.server.server_port), 'localhost:' + str(self.server.server_port)}
                if (self.client_address[0] != '127.0.0.1' or self.connection.getsockname()[0] != '127.0.0.1'
                        or self.headers.get_all('Host', []) not in [[host] for host in expected]
                        or self.headers.get('Origin') or self.headers.get('Sec-Fetch-Site') == 'cross-site'):
                    raise PermissionError("로컬 상태 확인만 허용됩니다.")
                return self.output(200, {'service': 'codex-mobile-bridge', 'instanceId': self.server.instance_id,
                                         'notifications': self.server.notifications is not None})
            self.check_request(write)
            path = urlsplit(self.path).path
            query = parse_qs(urlsplit(self.path).query)
            if not write and path == '/mobile-channel':
                # The App supplies the transport code only to its verified secondary view.
                return self.output(200, b'<!doctype html><meta charset=utf-8><title>Bridge</title>', 'text/html; charset=utf-8')
            if not write and path in STATIC:
                _, content_type = STATIC[path]
                return self.static_output(path, content_type)
            font = FONT_ROUTE.fullmatch(path)
            if not write and font:
                file = self.server.web_dir / 'vendor/katex/fonts' / font[1]
                if file.is_file():
                    return self.static_output(path, 'font/'+font[2])
            cmap = PDF_CMAP_ROUTE.fullmatch(path)
            if not write and cmap:
                file = self.server.web_dir / 'vendor/pdfjs/cmaps' / cmap[1]
                if file.is_file():
                    return self.static_output(path, 'application/octet-stream')
            pdf_font = PDF_FONT_ROUTE.fullmatch(path)
            if not write and pdf_font:
                file = self.server.web_dir / 'vendor/pdfjs/standard_fonts' / pdf_font[1]
                if file.is_file():
                    return self.static_output(path, 'font/ttf' if file.suffix == '.ttf' else 'application/octet-stream')
            if not write and path == "/api/auth":
                session = self.login_session()
                discovery = getattr(self.server, 'connection_discovery', None)
                return self.output(200, {"uiLanguage": self.server.ui_language(), "authenticated": bool(session), "trustedDevice": bool(session and session.get("trustedDevice")), "csrf": session["csrf"] if session else None,
                                         "loginStatus": self.server.auth.login_status(self.client()["ip"]),
                                         "instanceId": self.server.instance_id, "cookieName": self.server.auth.cookie_name,
                                         **({'draftIdentity': self.server.auth.draft_identity, 'sessionSync': self.server.auth.session_sync} if session else {'authStatus': self.rejection()}),
                                         **({'enabledClients': self.server.desktop_sessions.navigation_clients() if self.server.desktop_sessions else ['codex']} if session else {}),
                                         **({'listCacheIdentity': hashlib.sha256((self.server.instance_id + '\0' + session['csrf']).encode()).hexdigest()} if session else {}),
                                         **({"computer": {"name": socket.gethostname(), "platform": platform.system()}} if session else {}),
                                         "browserSharing": bool(session and platform.system() == 'Linux' and os.environ.get('DISPLAY')
                                                               and os.environ.get('XDG_SESSION_TYPE') != 'wayland'
                                                               and self.server.auth.config.get('mode') != 'none'),
                                         **({'mobileRoutes': discovery.mobile_routes(self.token())} if session and discovery and self.server.auth.mobile_client(self.headers.get('User-Agent', '')) else {}),
                                         **({'connection': discovery.descriptor(self.token())} if session and discovery else {}),
                                         "notifications": self.server.notifications is not None,
                                         "passwordless": self.server.auth.config.get("mode") == "none",
                                         "transport": "poll" if self.headers.get("Host", "").endswith(".trycloudflare.com") else "sse"},
                                   cookie=self.cookie(self.token()) if session else None)
            if not write and path == '/api/connection/prove':
                discovery = getattr(self.server, 'connection_discovery', None)
                if discovery is None or not self.server.auth.permitted(self.client()['ip']):
                    raise PermissionError('Connection discovery unavailable')
                host = self.headers.get('Host', '')
                target = ('https://' if host in self.server.secure_hosts else 'http://') + host
                return self.output(200, discovery.prove(query.get('id', [''])[0], query.get('challenge', [''])[0], target, query.get('device', [None])[0]))
            if not self.server.auth.permitted(self.client()['ip']) and path != '/api/login':
                raise PermissionError("이 IP는 액세스 규칙에 의해 차단되었습니다.")
            if write and path == "/api/login":
                body = self.read_json()
                username, password = body.get("username", ""), body.get("password", "")
                if not isinstance(username, str) or not isinstance(password, str) or len(username) > 200 or len(password) > 1000:
                    raise ValueError("계정 또는 비밀번호 형식이 올바르지 않습니다.")
                token, session = self.server.auth.login(username, password, self.client()['ip'], self.headers.get('User-Agent', ''), self.client(), remember=body.get('remember'))
                self.server.auth.logout(self.token())
                return self.output(200, {"csrf": session["csrf"]}, cookie=self.cookie(token))
            if write and path == '/api/pair':
                body = self.read_json()
                host = self.headers.get('Host', '')
                origin = ('https://' if host in self.server.secure_hosts else 'http://') + host
                if self.headers.get('Origin') != origin:
                    raise PermissionError("요청 출처는 허용되지 않습니다.")
                token, session = self.server.pairing.exchange(body.get('token'), origin, self.client()['ip'], self.headers.get('User-Agent', ''), self.client())
                self.server.auth.logout(self.token())
                return self.output(200, {'csrf': session['csrf']}, cookie=self.cookie(token))
            auth = self.authorized(write)
            if not auth:
                return
            if path == '/api/diagnostics/chat-render':
                return self.chat_render_diagnostic(urlsplit(self.path).query)
            if path.startswith('/api/history-transfer/'):
                return self.history_transfer(path, write, auth)
            if not write and path == '/api/session-transfers':
                return self.output(200, self.server.auth.transfer_summary(self.token()))
            if not write:
                # Count conversation responses at their authenticated route, after compression.
                thread = re.fullmatch(r'/api/sessions/([0-9a-f-]{36})(?:/.*)?', path)
                desktop = re.fullmatch(r'/api/desktop-sessions/(deepseek|claude|zcode|antigravity)/.*', path)
                if thread:
                    self._session_meter = (self.server.auth.key(self.token()), 'codex',
                                           query.get('host', ['local'])[0], thread[1])
                elif desktop and query.get('sessionId'):
                    self._session_meter = (self.server.auth.key(self.token()), query.get('entry', [desktop[1]])[0],
                                           'local', query['sessionId'][0])
            terminal_socket = re.fullmatch(r'/api/sessions/([0-9a-f-]{36})/terminal', path)
            if path == '/api/connection/routes':
                discovery = getattr(self.server, 'connection_discovery', None)
                if not discovery or not self.server.auth.mobile_client(self.headers.get('User-Agent', '')):
                    raise PermissionError('휴대폰 게이트웨이 바인딩이 필요합니다.')
                return self.output(200, discovery.renew(self.token(), self.read_json()) if write else discovery.mobile_routes(self.token()))
            desktop_socket = re.fullmatch(r'/api/desktop-sessions/(deepseek|claude)/terminal', path)
            if not write and self.headers.get('Upgrade', '').lower() == 'websocket' and (terminal_socket or desktop_socket):
                if self.server.auth.config.get('mode') == 'none':
                    raise PermissionError('터미널은 게이트웨이 비밀번호 보호를 활성화해야 합니다.')
                # Browser WebSocket cannot set a custom header. The CSRF secret
                # is sent as a subprotocol, never as a URL or cookie substitute.
                self.check_request(True)
                if desktop_socket:
                    if self.server.desktop_sessions is None:
                        return self.output(503, {'error': '데스크톱 세션에 액세스할 수 없습니다.'})
                    sid = query.get('sessionId', [''])[0]
                    manager, _, _ = self.desktop_context(desktop_socket[1], query)
                    bridge = manager.workspace_bridge(desktop_socket[1], sid)
                    thread = bridge.identifier
                    enabled = lambda: manager.require_enabled(desktop_socket[1]) is None
                else:
                    bridge = self.server.bridge.for_host(query.get('host', ['local'])[0])
                    if self.server.desktop_sessions:
                        self.server.desktop_sessions.require_enabled('codex')
                    thread = terminal_socket[1]
                    enabled = lambda: self.server.desktop_sessions is None or self.server.desktop_sessions.require_enabled('codex') is None
                if len(query.get('id', [])) != 1 or len(query.get('after', [])) != 1:
                    raise ValueError('잘못된 터미널 연결 매개변수')
                identifier = query['id'][0]
                after = int(query['after'][0])
                if not 0 <= after <= 10**12:
                    raise ValueError('잘못된 출력 커서')
                from bridge.api.terminal_ws import serve
                return serve(self, bridge, thread, self.server.auth.key(self.token()), identifier, after, auth['csrf'], enabled)
            if path == SHELL_PATH:
                if write or query:
                    return self.output(405, {'error': '잘못된 요청 방법'})
                return self.output(200, (self.server.web_dir / SHELL_FILE).read_bytes(),
                                   'text/html; charset=utf-8', preview_shell=True)
            if path == VISUALIZE_SHELL_PATH:
                if write or query:
                    return self.output(405, {'error': '잘못된 요청 방법'})
                return self.output(200, visualization_shell_bytes(self.server.web_dir),
                                   'text/html; charset=utf-8', visualize_shell=True)
            if path == MERMAID_SHELL_PATH:
                if write or query:
                    return self.output(405, {'error': '잘못된 요청 방법'})
                return self.output(200, mermaid_shell_bytes(self.server.web_dir),
                                   'text/html; charset=utf-8', mermaid_shell=True)
            mobile_update = re.fullmatch(r'/api/mobile/update(?:/(prepare|status/([a-f0-9]{64})|packages/([a-f0-9]{64})))?', path)
            if mobile_update:
                if self.server.auth.config.get('mode') == 'none':
                    raise PermissionError('비밀번호 보호를 활성화하고 컴퓨터를 사용하여 업데이트를 지원하십시오.')
                updates = self.server.mobile_updates
                if updates is None:
                    return self.output(503, {'error': '이 게이트웨이는 현재 지원 업데이트를 지원하지 않습니다.'})
                operation, identifier, package = mobile_update.groups()
                if write:
                    if operation != 'prepare' or query:
                        return self.output(405, {'error': '잘못된 요청 방법'})
                    return self.output(200, updates.prepare(self.read_json()))
                if operation is None:
                    if set(query) != {'current'} or len(query['current']) != 1:
                        raise ValueError('잘못된 업데이트 요청')
                    return self.output(200, updates.check(query['current'][0]))
                if query:
                    raise ValueError('잘못된 업데이트 요청')
                if identifier:
                    return self.output(200, updates.status(identifier))
                if package:
                    with updates.download(package, **self.download_request()) as (metadata, stream):
                        return self.download_response(metadata, stream, 'application/vnd.android.package-archive')
                return self.output(405, {'error': '잘못된 요청 방법'})
            if path == '/api/clients/claude/reconnect':
                if not write:
                    return self.output(405, {'error': '잘못된 요청 방법'})
                value = self.read_json()
                if value != {}:
                    raise ValueError('잘못된 재연결 요청')
                if self.server.auth.config.get('mode') == 'none':
                    raise PermissionError("클라이언트를 다시 연결하기 전에 비밀번호 보호를 활성화하십시오.")
                manager, _, _ = self.desktop_context('claude', query)
                if manager is None:
                    return self.output(503, {'error': '애플리케이션 관리를 사용할 수 없습니다.'})
                result = manager.reconnect_claude()
                if manager is not self.server.desktop_sessions:
                    result = self.server.desktop_sessions.clients(refresh=True)
                return self.output(200, result)
            if path == '/api/file-transfer':
                return self.output(200, transfer_settings(self.server.transfer_directory, self.read_json() if write else None))
            if path == '/api/network-adaptation':
                if query:
                    raise ValueError('네트워크 변경 자동 복구 요청이 잘못되었습니다.')
                adaptation = self.server.network_adaptation
                if adaptation is None:
                    return self.output(503, {'error': '이 게이트웨이는 현재 네트워크 변경 사항에 대한 자동 복구를 지원하지 않습니다.'})
                if write:
                    if self.server.auth.config.get('mode') == 'none':
                        raise PermissionError('네트워크 복구 설정을 변경하기 전에 비밀번호 보호를 활성화하세요.')
                    value = self.read_json()
                    if not isinstance(value, dict) or set(value) != {'enabled'}:
                        raise ValueError('네트워크 변경 자동 복구 요청이 잘못되었습니다.')
                    return self.output(200, {**adaptation.control({'action': 'set', **value}), 'canEdit': True})
                return self.output(200, {**adaptation.public(), 'canEdit': self.server.auth.config.get('mode') != 'none'})
            if path == '/api/clients':
                manager = self.server.desktop_sessions
                if manager is None:
                    return self.output(503, {'error': '애플리케이션 관리를 사용할 수 없습니다.'})
                if write:
                    value = self.read_json()
                    if value == {'action': 'scan-wsl'}:
                        return self.output(200, manager.scan_wsl())
                    allowed = {'provider', 'enabled', 'quitDesktop', 'initializeDesktop', 'connectionMode', 'forceDesktop', 'forceConfirmed', 'acknowledgeUnavailable'}
                    if isinstance(value, dict) and value.get('provider') == 'codex' and value.get('initializeDesktop') is True:
                        allowed |= {'requestId', 'confirmed', 'tasksConfirmed'}
                        if (not {'requestId', 'confirmed', 'tasksConfirmed'} <= set(value)
                                or value.get('enabled') is not True or value.get('confirmed') is not True
                                or value.get('tasksConfirmed') is not True):
                            raise ValueError('Codex 初始化确认无效')
                        if self.server.auth.config.get('mode') == 'none':
                            raise PermissionError('免密访问不能初始化桌面连接，请在桌面端操作')
                    if not isinstance(value, dict) or not {'provider', 'enabled'} <= set(value) or set(value) - allowed:
                        raise ValueError('应用开关无效')
                    if (value.get('provider') == 'zcode' and value.get('enabled') is True
                            and self.server.auth.config.get('mode') == 'none'):
                        raise PermissionError('연결하기 전에 비밀번호 보호를 활성화하세요. ZCode')
                    return self.output(200, manager.toggle_client(value))
                return self.output(200, manager.clients_status())
            desktop_image = re.fullmatch(r'/api/desktop-sessions/(deepseek|claude|zcode|antigravity)/images/([0-9a-f]{64})', path)
            if desktop_image:
                if write:
                    return self.output(405, {'error': '잘못된 요청 방법'})
                manager = self.server.desktop_sessions
                if manager is None:
                    return self.output(503, {'error': '데스크톱 세션에 액세스할 수 없습니다.'})
                provider, identifier = desktop_image.groups()
                manager, _, _ = self.desktop_context(provider, query)
                artifact, variant = manager.image_preview(provider, query.get('sessionId', [None])[0], identifier)
                return self.attachment_preview(artifact, variant, private=True, download=query.get('download') == ['1'])
            desktop_upload = re.fullmatch(r'/api/desktop-sessions/(deepseek|claude|zcode|antigravity)/uploads(?:/([0-9a-f-]{36})/(thumb|preview))?', path)
            if desktop_upload:
                manager, uploads = self.server.desktop_sessions, self.server.desktop_uploads
                if manager is None or uploads is None:
                    return self.output(503, {'error': '데스크톱 세션에 액세스할 수 없습니다.'})
                provider, identifier, operation = desktop_upload.groups()
                manager, uploads, _ = self.desktop_context(provider, query)
                manager.require_enabled(provider)
                sid = query.get('sessionId', [None])[0]
                scope = uploads.scope(provider, sid)
                # Check the original desktop conversation before accepting files.
                detail = manager.call(provider, 'detail', sid)
                if not detail.get('session'):
                    raise ValueError("잘못된 세션 식별자")
                if not write and operation == 'preview':
                    download = query.get('download') == ['1']
                    artifact, variant = uploads.store.preview(scope, identifier, 'original' if download else query.get('variant', ['thumb'])[0])
                    return self.attachment_preview(artifact, variant, download=download)
                if not write or operation == 'preview':
                    return self.output(405, {'error': '잘못된 요청 방법'})
                data = UploadBody(self, 1024 * 1024 if operation == 'thumb' else None)
                if operation == 'thumb':
                    chunks = []
                    while chunk := data.read(1024 * 1024):
                        chunks.append(chunk)
                    result = uploads.store.set_thumb(scope, identifier, b''.join(chunks), int(query.get('width', ['0'])[0]), int(query.get('height', ['0'])[0]))
                else:
                    result = uploads.store.put(scope, query.get('id', [''])[0], query.get('name', [''])[0], data)
                return self.output(200, result)
            desktop_accounts = re.fullmatch(r'/api/desktop-sessions/(deepseek|claude|zcode|antigravity)/accounts', path)
            if desktop_accounts:
                manager, _, _ = self.desktop_context(desktop_accounts.group(1), query, require_enabled=False)
                if manager is None:
                    return self.output(503, {'error': '데스크톱 세션에 액세스할 수 없습니다.'})
                value = self.read_json() if write else {'action': 'list'}
                operation = value.get('action')
                if operation not in (('details', 'switch') if write else ('list',)):
                    return self.output(403, {'error': "데스크톱 앱에서 계정을 추가, 편집, 제거하세요."})
                if write and operation == 'switch' and (set(value) - {'action', 'id', 'syncLocalCli'} or not isinstance(value.get('id'), str) or value.get('syncLocalCli', False) not in (True, False)):
                    raise ValueError('계정 전환 요청에 지원되지 않는 필드가 포함되어 있습니다.')
                if operation == 'switch' and self.server.auth.config.get('mode') == 'none':
                    raise PermissionError('계정을 전환하기 전에 비밀번호 보호를 활성화하세요')
                return self.output(200, manager.client_accounts(desktop_accounts.group(1), {**value, 'operation': operation}))
            desktop_notifications = re.fullmatch(r'/api/desktop-sessions/(deepseek|claude|zcode|antigravity)/notifications', path)
            if desktop_notifications:
                manager = self.server.desktop_sessions
                if manager is None or self.server.notifications is None:
                    return self.output(503, {'error': '데스크톱 세션에 액세스할 수 없습니다.'})
                provider = desktop_notifications.group(1)
                manager, _, notification_host = self.desktop_context(provider, query)
                manager.require_enabled(provider)
                sid = query.get('sessionId', [''])[0]
                return self.output(200, self.server.notifications.policy(
                    sid, notification_host, self.read_json() if write else None))
            desktop_workspace = re.fullmatch(r'/api/desktop-sessions/(deepseek|claude|zcode|antigravity)/(workspace(?:/[a-z-]+)?|terminal)', path)
            desktop_projects = re.fullmatch(r'/api/desktop-sessions/(deepseek|claude|zcode|antigravity)/projects/(browse|register|trust)', path)
            if desktop_projects:
                if not write:
                    return self.output(405, {'error': '디렉토리 선택기를 통해 찾아보십시오.'})
                manager = self.server.desktop_sessions
                if manager is None:
                    return self.output(503, {'error': '데스크톱 세션에 액세스할 수 없습니다.'})
                provider, action = desktop_projects.groups()
                manager, _, _ = self.desktop_context(provider, query)
                manager.require_enabled(provider)
                body = self.read_json()
                fields = ({'environment', 'path', 'hidden', 'name', 'identity'} if action == 'browse'
                          else {'projectKey', 'confirmed'} if action == 'trust'
                          else {'environment', 'path', 'createDirectory'})
                if not isinstance(body, dict) or set(body) != fields:
                    raise ValueError('잘못된 프로젝트 디렉터리 요청')
                if action == 'browse':
                    return self.output(200, manager.project_directories(provider, **body))
                if action == 'trust':
                    return self.output(200, manager.project_trust(provider, **body))
                return self.output(200, {'project': manager.register_project(provider,
                    body['environment'], body['path'], body['createDirectory'])})
            if path == '/api/cli-connections':
                connections = self.server.cli_connections
                if connections is None:
                    raise ValueError('CLI 연결 관리를 사용할 수 없습니다.')
                return self.output(200, connections.submit(self.read_json()) if write else connections.view())
            if path.startswith('/api/desktop-sessions/') and not desktop_workspace:
                parts = path.strip('/').split('/')
                manager = self.server.desktop_sessions
                if manager is None:
                    return self.output(503, {'error': '桌面会话接入不可用'})
                if len(parts) != 4 or parts[2] not in ('deepseek', 'claude', 'zcode', 'antigravity') or parts[3] not in ({'delivery'} | (WRITES if write else READS | {'sync'})):
                    return self.output(404, {'error': '接口不存在'})
                manager, uploads, _ = self.desktop_context(parts[2], query)
                if parts[3] == 'delivery':
                    sid = query.get('sessionId', [None])[0]
                    if len(query.get('sessionId', [])) != 1 or len(query.get('entry', [])) > 1:
                        raise DeliveryBlocked('离线会话标识无效')
                    body = self.read_json() if write else None
                    rid, account = delivery_request(query, self.server.auth.session_sync['gatewayId'], sid, body)
                    if body is not None:
                        body.pop('sessionId')
                    return self.output(200, manager.offline_delivery(parts[2], sid, rid, account, body,
                        resolve=lambda detail: self.resolve_desktop_send(manager, uploads, parts[2], sid, body, detail)))
                manager.require_enabled(parts[2])
                if not write and parts[3] == 'sync':
                    mode, options = sync_query(query)
                    sid = query.get('sessionId', [None])[0]
                    if mode == 'watch':
                        return self.sync_watch(lambda: manager.history_sync(parts[2], sid, mode, options),
                                               lambda: manager.sync_watch_source(parts[2], sid), options)
                    return self.output(200, manager.history_sync(parts[2], sid, mode, options))
                body = self.read_json() if write else ({'section': query.get('section', ['all'])[0],
                                                         'refresh': query.get('refresh') == ['true']}
                                                        if parts[3] == 'catalog' else
                                                        {'refresh': query.get('refresh') == ['true']} if parts[3] == 'account' else {})
                sid = body.pop('sessionId', None) if write else query.get('sessionId', [None])[0]
                if not write and parts[3] == 'create-models':
                    body = {key: query[key][0] for key in ('environment', 'projectKey', 'path') if key in query}
                    body['refresh'] = query.get('refresh') == ['true']
                if not write and parts[3] == 'detail':
                    if query.get('historyMode') == ['conversation']:
                        body['historyMode'] = 'conversation'
                        for key in ('historyProcess', 'historyDetail', 'historyAfter', 'historyVersion'):
                            if key in query:
                                body[key] = query[key][0]
                        if 'historyOffset' in query:
                            body['historyOffset'] = max(0, int(query['historyOffset'][0]))
                    body['historyLimit'] = max(1, min(100, int(query.get('historyLimit', ['40'])[0])))
                    if query.get('historyBefore'):
                        before = query['historyBefore'][0]
                        if len(before) > 16384:
                            raise ValueError('기록 커서가 너무 깁니다.')
                        body['historyBefore'] = before
                if write and any(key in body for key in ('resolvedImages', 'resolvedFiles', 'resolvedReferences')):
                    raise ValueError("잘못된 첨부파일 형식")
                if write and parts[3] == 'send' and 'attachments' in body:
                    if uploads is None:
                        return self.output(503, {'error': '桌面会话接入不可用'})
                    self.resolve_desktop_send(manager, uploads, parts[2], sid, body)
                feed = self.server.notifications.mobile.checkpoint() if parts[3] == 'list' and self.server.notifications else None
                result = manager.list_with_activity(parts[2]) if parts[3] == 'list' else manager.call(parts[2], parts[3], sid, body)
                if feed is not None:
                    result['notificationRead'] = {key: feed[key] for key in ('streamId', 'cursor')}
                return self.output(200, result)
            if path == '/api/harness' and not write:
                return self.output(200, self.server.harness.status() if self.server.harness else {'running': False, 'state': 'stopped', 'url': '/harness/'})
            if path == '/api/mobile/push':
                manager = self.server.notifications
                if manager is None:
                    return self.output(503, {'error': '모바일 푸시를 일시적으로 사용할 수 없습니다.'})
                if not write:
                    return self.output(200, manager.mobile_push.status())
                if self.server.auth.config.get('mode') == 'none':
                    raise PermissionError('시스템 푸시에 등록하기 전에 비밀번호 보호를 활성화하십시오.')
                origin = self.headers.get('Origin', '')
                if origin not in self.server.origins:
                    raise PermissionError('허용되지 않는 푸시 등록 소스')
                return self.output(200, manager.mobile_push.register(self.read_json(), self.server.auth.key(self.token()), origin))
            if path == '/api/mobile/events/read' and write:
                manager = self.server.notifications
                if manager is None:
                    return self.output(503, {'error': '모바일 알림을 일시적으로 사용할 수 없습니다.'})
                body = self.read_json()
                if set(body) != {'provider', 'streamId', 'through'}:
                    raise ValueError('읽기 매개변수가 유효하지 않다는 알림')
                manager.mobile.acknowledge(body['provider'], body['streamId'], body['through'])
                return self.output(200, manager.mobile_snapshot(manager.mobile.checkpoint()['cursor']))
            if not write and path == '/api/mobile/events':
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                manager = self.server.notifications
                if manager is None:
                    return self.output(503, {'error': '모바일 알림을 일시적으로 사용할 수 없습니다.'})
                value = query.get('after', ['0'])[0]
                if not value.isdigit() or len(value) > 16:
                    raise ValueError('알림 커서 형식이 잘못되었습니다.')
                wait = query.get('wait', ['0'])[0]
                stream = query.get('streamId', [None])[0]
                revision = query.get('revision', [None])[0]
                if (not wait.isascii() or not wait.isdigit() or len(wait) > 2 or int(wait) > 60
                        or (stream is not None and (not 1 <= len(stream) <= 128 or any(ord(c) < 32 for c in stream)))
                        or (revision is not None and not re.fullmatch('[a-f0-9]{32}', revision))):
                    raise ValueError('알림 대기 매개변수가 잘못되었습니다.')
                result = manager.mobile_snapshot(int(value), wait=int(wait), stream=stream, revision=revision)
                if self.authorized():
                    return self.output(200, result)
                return
            if write and path == "/api/logout":
                self.read_json()
                self.server.auth.logout(self.token())
                return self.output(200, {"ok": True}, cookie=self.cookie("", clear=True))
            if path in ('/api/wsl-accounts', '/api/wsl-accounts/environments'):
                manager = getattr(self.server.bridge, 'wsl_accounts', None)
                if manager is None:
                    return self.output(503, {'error': 'WSL 계정 관리를 사용할 수 없습니다.'})
                if write:
                    if path != '/api/wsl-accounts' or query:
                        raise ValueError('WSL 계정 요청 매개변수가 잘못되었습니다.')
                    body = self.read_json()
                    common = {'provider', 'entry', 'action'}
                    fields = {'switch': (common | {'id', 'expectedIdentity'}, set()),
                              'connect': (common, set()),
                              'models': (common | {'id'}, {'refresh'}),
                              'recover-restart': (common | {'expectedIdentity'}, set()),
                              'save-api': (common | {'name', 'baseUrl', 'model'}, {'id', 'apiKey', 'authScheme'}),
                              'import-api': (common | {'sourceId', 'sourceIdentity'}, set()),
                              'import-sources': (common, set()), 'import-current': (common, set()),
                              'delete': (common | {'id'}, set()), 'rename': (common | {'id', 'name'}, set())}
                    schema = fields.get(body.get('action')) if isinstance(body, dict) else None
                    if schema is None or not schema[0] <= set(body) or set(body) - schema[0] - schema[1]:
                        raise ValueError("잘못된 WSL 계정 요청 필드")
                    if body['action'] == 'recover-restart' and body['provider'] != 'codex':
                        raise ValueError("Codex WSL만 공유 서비스 복구를 지원합니다.")
                    if 'refresh' in body and type(body['refresh']) is not bool:
                        raise ValueError('모델 새로고침 매개변수가 잘못되었습니다.')
                    if body['action'] != 'models' and self.server.auth.config.get('mode') == 'none':
                        raise PermissionError("비밀번호 없는 액세스는 WSL 계정을 관리할 수 없습니다.")
                    return self.output(200, manager.change(body, desktop=False))
                fields = {'provider'} if path.endswith('/environments') else {'provider', 'entry'}
                if set(query) != fields or any(len(values) != 1 or not values[0] for values in query.values()):
                    raise ValueError('WSL 계정 쿼리 매개변수가 잘못되었습니다.')
                provider = query['provider'][0]
                if path.endswith('/environments'):
                    return self.output(200, manager.environments(provider))
                result = manager.read(provider, query['entry'][0])
                if self.server.auth.config.get('mode') == 'none':
                    result = {**result, 'capabilities': {**result.get('capabilities', {}),
                        'connect': False, 'save': False, 'import': False, 'capture': False, 'switch': False, 'restore': False,
                        'attemptSwitch': False, 'attemptRestore': False, 'recoverRestart': False}}
                return self.output(200, result)
            if path == '/api/cli-access':
                if query:
                    raise ValueError('CLI 액세스 요청에 지원되지 않는 매개변수가 포함되어 있습니다.')
                manager = self.server.bridge.cli_access
                if manager is None:
                    return self.output(503, {'error': '로컬 머신 CLI 액세스할 수 없음'})
                if write:
                    if self.server.auth.config.get('mode') == 'none':
                        raise PermissionError('비밀번호 없는 액세스는 수정할 수 없습니다. CLI 연결')
                    return self.output(200, manager.change(self.read_json()))
                return self.output(200, manager.public())
            account_bridge = self.server.bridge
            if path == '/api/account' or path.startswith('/api/accounts') or path == '/api/account/reset':
                entry = query.get('entry', ['desktop'])[0]
                if entry.startswith('wsl:'):
                    if not write and path == '/api/accounts':
                        return self.output(200, self.server.bridge.for_host(entry).access_summary())
                    if not write and path == '/api/account':
                        return self.output(200, {'visible': False, 'reason': 'WSL 액세스는 원래 환경에서 관리됩니다.'})
                    raise ValueError('WSL 액세스는 원래 환경에서 관리되며 데스크톱 계정 작업을 수행할 수 없습니다.')
                account_bridge = self.server.bridge if entry == 'desktop' else self.server.bridge.account_target(entry)
            if write and path == '/api/accounts/ssh-retry':
                if account_bridge is not self.server.bridge:
                    raise ValueError('독립 실행형 구성은 기본값을 관리하지 않습니다. SSH 연결')
                body = self.read_json()
                if not isinstance(body, dict) or set(body) != {'host'}:
                    raise ValueError('SSH 재시도 요청에 지원되지 않는 필드가 포함되어 있습니다.')
                self.server.bridge.retry_ssh(body['host'])
                return self.output(202, account_bridge.accounts.public())
            if not write and path == '/api/accounts':
                entry = query.get('entry', ['desktop'])[0]
                if query.get('resetForecast') in (['1'], ['refresh']) and account_bridge.accounts.reset_dynamic_enabled:
                    account_bridge.accounts.reset_forecast.request(refresh=query['resetForecast'] == ['refresh'])
                result = account_bridge.accounts.public()
                result['canSwitch'] = result.get('canSwitch', True) and self.server.auth.config.get('mode') != 'none'
                result['canManageDesktop'] = account_bridge is self.server.bridge and self.server.auth.config.get('mode') != 'none'
                return self.output(200, result)
            if write and path == '/api/accounts/reset-dynamic':
                body = self.read_json()
                if set(body) != {'enabled'}:
                    raise ValueError('동적 설정을 재설정해도 효과가 없습니다.')
                account_bridge.accounts.set_reset_dynamic(body['enabled'])
                return self.output(200, account_bridge.accounts.public())
            if path == '/api/quota-continuation':
                monitor = self.server.bridge.accounts.monitor
                if write:
                    body = self.read_json()
                    return self.output(200, monitor.continuation.configure(body))
                return self.output(200, monitor.continuation.public())
            if write and path == '/api/accounts/reminders':
                body = self.read_json()
                if set(body) != {'preferences'}:
                    raise ValueError('알림 설정이 잘못되었습니다.')
                account_bridge.accounts.monitor.configure(body['preferences'])
                return self.output(200, account_bridge.accounts.public())
            if write and path == '/api/accounts/desktop-update':
                if account_bridge is not self.server.bridge:
                    raise ValueError('독립 실행형 구성은 기본값을 관리하지 않습니다. Codex Desktop')
                if self.server.auth.config.get('mode') == 'none':
                    raise PermissionError("비밀번호 없는 액세스는 데스크탑 업데이트를 제어할 수 없습니다. 컴퓨터를 사용하세요.")
                body = self.read_json()
                if body == {'action':'checkDesktopUpdate'}:
                    account_bridge.accounts.updates.check()
                elif body.get('action') == 'requestDesktopUpdate':
                    account_bridge.accounts.updates.request({k:v for k,v in body.items() if k != 'action'})
                else:
                    raise ValueError('데스크톱 업데이트 요청이 잘못되었습니다.')
                return self.output(202, account_bridge.accounts.public())
            if write and path == '/api/accounts/desktop-runtime':
                if account_bridge is not self.server.bridge:
                    raise ValueError('독립 실행형 구성은 기본값을 관리하지 않습니다. Codex Desktop')
                if self.server.auth.config.get('mode') == 'none':
                    raise PermissionError('비밀번호 없는 액세스는 데스크탑 연결을 초기화할 수 없습니다. 데스크탑 측에서 조작하십시오.')
                body = self.read_json()
                if (not isinstance(body, dict)
                        or set(body) - {'acknowledgeUnavailable'} != {'requestId', 'confirmed', 'tasksConfirmed'}
                        or 'acknowledgeUnavailable' in body and body['acknowledgeUnavailable'] is not True):
                    raise ValueError('초기화 요청에 지원되지 않는 필드가 포함되어 있습니다.')
                return self.output(202, account_bridge.accounts.control({'action': 'initializeDesktopRuntime', **body}))
            if write and path == '/api/accounts/account':
                body = self.read_json()
                return self.output(200, account_bridge.accounts.account(body))
            if write and path == '/api/accounts/details':
                body = self.read_json()
                if set(body) - {'id', 'section', 'refresh'} or not {'id', 'section'} <= set(body):
                    raise ValueError("지원되지 않는 계정 세부정보 요청 필드")
                return self.output(202, account_bridge.accounts.info.request(body))
            if write and path == '/api/accounts/ignore-submission':
                body = self.read_json()
                if set(body) != {'threadId', 'submissionId', 'host'}:
                    raise ValueError('지원되지 않는 필드가 포함된 요청 무시')
                return self.output(200, account_bridge.accounts.ignore_submission(body))
            if write and path == '/api/accounts/switch':
                if self.server.auth.config.get('mode') == 'none':
                    raise PermissionError("인증 없이는 계정 전환이 불가능합니다. 데스크톱 앱을 사용하세요.")
                body = self.read_json()
                if (set(body) - {'id', 'requestId', 'confirmed', 'tasksConfirmed', 'syncLocalCli', 'sharedDaemonConfirmed'}
                        or not {'id', 'requestId', 'confirmed', 'tasksConfirmed'} <= set(body)
                        or 'syncLocalCli' in body and not isinstance(body['syncLocalCli'], bool)
                        or 'sharedDaemonConfirmed' in body and not isinstance(body['sharedDaemonConfirmed'], bool)):
                    raise ValueError('账号切换请求包含不支持的字段')
                return self.output(202, account_bridge.accounts.switch(body))
            if not write and path == '/api/account':
                return self.output(200, account_bridge.account.read(refresh=query.get('cached', [''])[0] != '1'))
            if write and path == '/api/account/reset':
                return self.output(200, account_bridge.account.consume(self.read_json()))
            if not write and path == '/api/sessions/diagnostics':
                if set(query) - {'thread'}:
                    raise ValueError('진단 요청에 지원되지 않는 필드가 포함되어 있습니다.')
                report = self.server.bridge.discovery_diagnostics(query.get('thread', [None])[0])
                return self.output(200, report, content_disposition='attachment; filename="codex-session-diagnostics.json"')
            if not write and path == "/api/sessions":
                wsl_inventory_only = False
                native_enabled = True
                if self.server.desktop_sessions:
                    native_enabled = bool(self.server.desktop_sessions.enabled('codex'))
                    entry = query.get('entry', ['desktop'])[0]
                    if query.get('scope') == ['host'] and entry == 'desktop':
                        entry = query.get('host', ['local'])[0]
                    if entry == 'local' and 'entry' not in query and not native_enabled:
                        entries = getattr(self.server.bridge, 'entries', None)
                        wsl_inventory_only = bool(entries is not None and entries.hosts())
                    if not wsl_inventory_only:
                        self.server.desktop_sessions.require_enabled(
                            entry if entry.startswith(('wsl:', 'codex:')) else 'codex')
                source = query.get('source', ['all'])[0]
                if source not in ('all', 'desktop', 'cli', 'ide', 'wsl'):
                    raise ValueError('지원되지 않는 세션 소스')
                feed = self.server.notifications.mobile.checkpoint() if self.server.notifications else None
                entry = query.get('entry', [None])[0]
                if query.get('scope', [None])[0] == 'host':
                    if entry not in (None, 'desktop'):
                        raise ValueError('Codex 항목과 호스트 범위를 동시에 지정할 수 없습니다.')
                    host = query.get('host', ['local'])[0]
                    host_infos = dict(self.server.bridge.hosts.hosts()) if native_enabled else {}
                    entries = getattr(self.server.bridge, 'entries', None)
                    registered = entries.hosts() if entries is not None and entry != 'desktop' else {}
                    if host.startswith('codex:'):
                        host_infos = {host: registered[host]} if host in registered else {}
                    else:
                        host_infos = codex_list_hosts(host_infos, registered)
                    if host != 'local' and host not in host_infos:
                        raise ValueError('알려지지 않은 Codex 주인')
                    offset = max(0, int(query.get('offset', [0])[0]))
                    host_info = host_infos.get(host, {})
                    options = dict(query=query.get('q', [''])[0][:200], limit=offset + 101,
                                   archived=query.get('archived', ['false'])[0] == 'true',
                                   source=source, include_sources=True,
                                   **({'pin_order': True} if query.get('order') == ['recent'] else {}))
                    if wsl_inventory_only:
                        rows, available, errors = [], [], []
                    elif host.startswith('wsl:'):
                        target = self.server.bridge.for_host(host)
                        options['source'] = 'wsl' if source in ('all', 'wsl') else 'desktop'
                        try:
                            rows, available = target.list(**options)
                            errors = []
                        except (RemoteUnavailable, StoreUnavailable) as exc:
                            rows, available = [], []
                            errors = [{'host': host, 'label': host_info['label'], 'error': str(exc)}]
                    else:
                        target = self.server.bridge.for_host(host)
                        options.update(local_only=True,
                                       host_label=host_info.get('displayName') or host_info.get('alias') or host_info.get('label'))
                        rows, available = target.list(**options)
                        errors = target.host_errors
                    return self.output(200, {'sessions': rows, 'availableSources': available,
                                             'unavailableHosts': errors,
                                             'remoteHosts': list(host_infos) if host == 'local' else [],
                                             'complete': not errors,
                                             'notificationRead': {key: feed[key] for key in ('streamId', 'cursor')} if feed else None})
                entry_options = {'entry': entry} if entry else {}
                rows, available = self.server.bridge.list(
                    query=query.get("q", [""])[0][:200],
                    offset=max(0, int(query.get("offset", [0])[0])),
                    archived=query.get("archived", ["false"])[0] == "true",
                    source=source, include_sources=True, **entry_options)
                return self.output(200, {
                    "sessions": rows, "availableSources": available,
                    "unavailableHosts": self.server.bridge.host_errors,
                    'notificationRead': {key: feed[key] for key in ('streamId', 'cursor')} if feed else None})
            if path == '/api/codex/entries':
                entries = getattr(self.server.bridge, 'entries', None)
                if entries is None:
                    return self.output(200, {'entries': []})
                if not write:
                    return self.output(200, entries.public())
                body = self.read_json()
                if body == {'action': 'scan'}:
                    return self.output(200, entries.scan())
                if set(body) == {'action', 'id'} and body['action'] == 'connect':
                    if self.server.desktop_sessions:
                        self.server.desktop_sessions.require_enabled(body['id'])
                    return self.output(200, entries.get(body['id']).connect())
                if set(body) != {'action', 'id', 'enabled'} or body['action'] != 'configure':
                    raise ValueError('Codex 잘못된 참가 요청')
                return self.output(200, entries.configure(body['id'], body['enabled']))
            if path in ('/api/projects', '/api/projects/browse', '/api/projects/trust', '/api/projects/models'):
                entry = query.get('entry', ['desktop'])[0]
                if self.server.desktop_sessions:
                    self.server.desktop_sessions.require_enabled(entry if entry.startswith(('wsl:', 'codex:')) else 'codex')
                if entry != 'desktop':
                    target = self.server.bridge.entries.get(entry)
                else:
                    target = self.server.bridge
                if path.endswith('/models'):
                    if write: return self.output(405, {'error': '모델 디렉터리는 읽기만 지원합니다.'})
                    options = {key: query[key][0] for key in ('kind', 'host', 'path') if key in query}
                    return self.output(200, target.creation_models(query.get('project', [None])[0],
                        refresh=query.get('refresh') == ['true'], **options))
                if path.endswith('/trust'):
                    if not write: return self.output(405, {'error': '프로젝트를 통해 운영신뢰를 확인해주세요'})
                    body = self.read_json()
                    if (entry != 'desktop' or not isinstance(body, dict)
                            or not {'key', 'confirmed'} <= set(body)
                            or set(body) - {'key', 'confirmed', 'confirmation'}):
                        raise ValueError('디렉터리 신뢰 요청이 잘못되었습니다.')
                    return self.output(200, target.project_trust(**body))
                if path.endswith('/browse'):
                    if not write: return self.output(405, {'error': '디렉토리 선택기를 통해 찾아보십시오.'})
                    body = self.read_json()
                    if not isinstance(body, dict) or set(body) != {'host', 'path', 'hidden', 'name', 'identity'}:
                        raise ValueError('디렉터리 찾아보기 요청이 잘못되었습니다.')
                    return self.output(200, target.project_directories(**body))
                if write:
                    body = self.read_json()
                    if (not isinstance(body, dict) or not {'path', 'createDirectory', 'host'} <= set(body)
                            or set(body) - {'path', 'createDirectory', 'host', 'kind'}):
                        raise ValueError('잘못된 프로젝트 디렉터리 요청')
                    options = {'kind': body['kind']} if 'kind' in body else {}
                    return self.output(200, {'project': target.register_project(body['path'], body['createDirectory'], body['host'], **options)})
                project_host = query.get('host', [None])[0]
                if project_host is not None and entry != 'desktop':
                    raise ValueError('잘못된 프로젝트 환경 요청')
                return self.output(200, {'projects': target.projects(host=project_host) if project_host is not None else target.projects(),
                    'environments': target.project_environments() if hasattr(target, 'project_environments') else [],
                    'createModels': hasattr(target, 'creation_models')})
            if write and path == '/api/activity':
                groups = self.read_json().get('hosts')
                if not isinstance(groups, dict) or len(groups) > 20:
                    raise ValueError("잘못된 채팅 상태 요청")
                rows = []
                for host, identifiers in groups.items():
                    if self.server.desktop_sessions:
                        self.server.desktop_sessions.require_enabled(host if host.startswith(('wsl:', 'codex:')) else 'codex')
                    rows.extend(self.server.bridge.for_host(host).activity(identifiers))
                return self.output(200, {'sessions': rows})
            if write and path == '/api/sessions':
                body = self.read_json()
                from bridge.features.sessions.creation_models import requested
                selected = requested(body)
                model_options = {'model_options': selected} if selected else {}
                entry = query.get('entry', ['desktop'])[0]
                if self.server.desktop_sessions:
                    self.server.desktop_sessions.require_enabled(entry if entry.startswith(('wsl:', 'codex:')) else 'codex')
                if entry != 'desktop':
                    return self.output(200, self.server.bridge.entries.get(entry).create_chat(
                        body.get('project'), body.get('title'), body.get('id'), **model_options))
                fields = (body.get('project'), body.get('title'), body.get('id'))
                result = (self.server.bridge.create_chat(*fields, kind=body['kind'], **model_options) if 'kind' in body
                          else self.server.bridge.create_chat(*fields, **model_options))
                return self.output(200, result)
            if path == '/api/notifications/defaults':
                if self.server.notifications is None:
                    raise ValueError("이 게이트웨이에서는 알림이 활성화되지 않았습니다.")
                return self.output(200, self.server.notifications.defaults(self.read_json() if write else None))
            if path == '/api/notifications/channels/common':
                manager = self.server.notifications
                if manager is None:
                    raise ValueError('当前网关未启用通知服务')
                fields = ('includeTitle', 'includeAnswer', 'clickBase', 'securityEnabled', 'addressEnabled', 'addressName')
                with manager.lock:
                    if write:
                        body = self.read_json()
                        if not isinstance(body, dict) or set(body) - set(fields):
                            raise ValueError('알림 구성 형식이 잘못되었습니다.')
                        config = save_notification_settings(manager.data_dir, body)
                    else:
                        config = notification_settings(manager.data_dir)
                    return self.output(200, {key: config[key] for key in fields})
            if path == '/api/notifications/channels/webhook/endpoints':
                if not write:
                    return self.output(405, {'error': '필요 POST 묻다'})
                manager = self.server.notifications
                if manager is None:
                    raise ValueError("이 게이트웨이에서는 알림이 활성화되지 않았습니다.")
                with manager.lock:
                    config, selected = save_webhook_endpoint(manager.data_dir, self.read_json())
                    return self.output(200, {**visible_webhook(config), 'selectedWebhookId': selected})
            if path == '/api/notifications/channels/webhook/url':
                if not write:
                    return self.output(405, {'error': '필요 POST 묻다'})
                manager = self.server.notifications
                if manager is None:
                    raise ValueError("이 게이트웨이에서는 알림이 활성화되지 않았습니다.")
                body = self.read_json()
                if not isinstance(body, dict) or set(body) - {'webhookId'}:
                    raise ValueError('Webhook 주소 읽기 요청 형식이 잘못되었습니다.')
                with manager.lock:
                    return self.output(200, {'webhookUrl': webhook_config(notification_settings(manager.data_dir), body.get('webhookId', 'legacy')).get('webhookUrl', '')})
            channel_parts = path.removeprefix('/api/notifications/channels/').split('/') if path.startswith('/api/notifications/channels/') else []
            channel = channel_parts[0] if channel_parts and channel_parts[0] in ('ntfy', 'bark', 'pushplus', 'webhook') and channel_parts[1:] in ([], ['test']) else None
            if channel or path in ('/api/notifications/pushplus', '/api/notifications/pushplus/test'):
                manager = self.server.notifications
                if manager is None:
                    raise ValueError("이 게이트웨이에서는 알림이 활성화되지 않았습니다.")
                selected = channel or 'pushplus'
                fields = {'ntfy': ('enabled', 'server', 'topic', 'token', 'clearToken'),
                          'bark': ('barkEnabled', 'barkServer', 'barkKey', 'clearBarkKey'),
                          'pushplus': ('pushplusEnabled', 'pushplusToken', 'clearPushplusToken'),
                          'webhook': ('webhookEnabled', 'webhookUrl', 'webhookHeaders', 'webhookBodyTemplate', 'webhookProvider', 'webhookSignEnabled', 'webhookSignSecret', 'clearWebhookUrl', 'clearWebhookHeaders', 'clearWebhookSignSecret')}[selected]
                secret, marker = {'ntfy': ('token', 'hasToken'), 'bark': ('barkKey', 'hasBarkKey'),
                                  'pushplus': ('pushplusToken', 'hasPushplusToken'), 'webhook': ('webhookUrl', 'hasWebhookUrl')}[selected]
                with manager.lock:
                    config = notification_settings(manager.data_dir)
                    if path.endswith('/test'):
                        if not write:
                            return self.output(405, {'error': '필요 POST 묻다'})
                        test_body = self.read_json()
                        try:
                            sender = {'ntfy': publish, 'bark': publish_bark, 'pushplus': publish_pushplus, 'webhook': publish_webhook}[selected]
                            name = {'ntfy': 'ntfy', 'bark': 'Bark', 'pushplus': 'PushPlus', 'webhook': 'Webhook'}[selected]
                            if selected == 'webhook':
                                config = webhook_config(config, test_body.get('webhookId', 'legacy') if isinstance(test_body, dict) else 'legacy')
                                sender(config, 'Codex 모바일 알림 테스트', f'이 메시지를 받았다는 뜻은 {name} 채널이 연결되었습니다。', event='test')
                            else:
                                sender(config, 'Codex 모바일 알림 테스트', f'이 메시지를 받았다는 뜻은 {name} 채널이 연결되었습니다。')
                        except WebhookDeliveryError as error:
                            raise ValueError(str(error)) from None
                        except Exception:
                            message = "PushPlus 테스트가 실패했습니다. 토큰과 네트워크를 확인하세요." if not channel else f'{name} 테스트에 실패했습니다. 서비스 주소, 인증 및 네트워크를 확인하세요.'
                            raise ValueError(message) from None
                        provider = resolved_webhook_provider(config) if selected == 'webhook' else 'generic'
                        accepted = {'feishu': 'Feishu', 'dingtalk': 'DingTalk', 'discord': 'Discord', 'telegram': 'Telegram'}.get(provider, name)
                        return self.output(200, {'ok': True, 'message': f'{accepted} 테스트 알림이 승인되었습니다.'})
                    if write:
                        body = self.read_json()
                        allowed = set(fields)
                        if not isinstance(body, dict) or set(body) - allowed or any(
                                key in body and not isinstance(body[key], bool) for key in allowed if key.startswith('clear')):
                            raise ValueError('알림 구성 형식이 잘못되었습니다.' if channel else "잘못된 PushPlus 설정")
                        config = save_notification_settings(manager.data_dir, body)
                    visible = visible_webhook(config) if selected == 'webhook' else {key: config[key] for key in fields if key != secret and not key.startswith('clear')}
                    if selected != 'webhook':
                        visible[marker] = bool(config[secret])
                    return self.output(200, visible)
            if desktop_workspace:
                if self.server.desktop_sessions is None:
                    return self.output(503, {'error': '데스크톱 세션에 액세스할 수 없습니다.'})
                provider, operation = desktop_workspace.groups()
                sid = query.get('sessionId', [''])[0]
                manager, _, _ = self.desktop_context(provider, query)
                host_files = query.get('scope') == ['host'] and ((not write and operation in ('workspace', 'workspace/info', 'workspace/preview', 'workspace/download')) or (write and operation == 'workspace/upload'))
                bridge = manager.workspace_bridge(provider, sid, **({'host_files': True, 'path': query.get('path', [''])[0]} if host_files else {}))
                path = '/api/sessions/' + bridge.identifier + '/' + operation
            else:
                bridge = self.server.bridge.for_host(query.get("host", ["local"])[0])
                if path.startswith('/api/sessions') and self.server.desktop_sessions:
                    host = query.get('host', ['local'])[0]
                    self.server.desktop_sessions.require_enabled(host if host.startswith(('wsl:', 'codex:')) else 'codex')
            side = query.get('side', [None])[0]
            browser_match = re.fullmatch(r'/api/sessions/([0-9a-f-]{36})/browser', path)
            if browser_match:
                if not write:
                    return self.output(405, {'error':'Use POST for browser sharing.'})
                if (bridge is not self.server.bridge or query.get('host', ['local']) != ['local'] or side is not None
                        or self.server.auth.config.get('mode') == 'none'):
                    raise PermissionError('Browser sharing requires an authenticated local Codex chat.')
                body = self.read_json()
                client_id = body.pop('clientId', None)
                if not isinstance(client_id, str) or not re.fullmatch(r'[a-zA-Z0-9-]{32,64}', client_id):
                    raise ValueError('Invalid browser tab.')
                owner = (self.server.auth.key(self.token()), browser_match[1], client_id)
                can_control = False
                if body.get('op') != 'end':
                    live = bridge.session(browser_match[1], attach=False, background=True)
                    if live.origin != 'desktop':
                        raise PermissionError('Select a local Codex desktop chat.')
                    with live.condition:
                        state = live.state or {}
                        can_control = (live.connected and (state.get('threadRuntimeStatus') or {}).get('type') == 'idle'
                                       and not live.pending_requests())
                return self.output(200, self.server.browser_share.request(owner, body, can_control=can_control))
            if side is not None and self.server.auth.config.get('mode') == 'none':
                raise PermissionError('사이드 채팅에서는 게이트웨이 비밀번호 보호를 활성화해야 합니다.')
            side_match = re.fullmatch(r"/api/sessions/([0-9a-f-]{36})/side-chat", path)
            if side_match:
                if self.server.auth.config.get('mode') == 'none':
                    raise PermissionError('사이드 채팅에서는 게이트웨이 비밀번호 보호를 활성화해야 합니다.')
                owner = self.server.auth.key(self.token())
                body = self.read_json() if write else {}
                action = body.get('action') if write else 'list' if query.get('view') == ['native'] else 'read'
                fields = {'create': {'action', 'creationId'}, 'create-temporary': {'action', 'creationId'}, 'send': {'action', 'id', 'text', 'submissionId', 'attachments', 'skills', 'mode', 'workMode'},
                          'catalog': {'action', 'id'}, 'skills': {'action', 'id', 'query', 'offset', 'refresh', 'selected'},
                          'linux-permission-options': {'action', 'id'},
                          'permissions': {'action', 'id', 'preset', 'confirmed'}, 'cancel-queued': {'action', 'id', 'submissionId'}, 'settings': {'action', 'id', 'model', 'effort'},
                          'close': {'action', 'id'}, 'stop': {'action', 'id'},
                          'respond': {'action', 'id', 'requestId', 'response'}, 'read': set(), 'list': set()}
                if action not in fields or set(body) - fields[action] or (write and action in ('read', 'list')):
                    raise ValueError("잘못된 보조 채팅 작업")
                return self.output(200, bridge.side_chat(side_match[1], owner, action, body))
            temporary_match = re.match(r'/api/sessions/([0-9a-f-]{36})(?:/|$)', path)
            temporary = (bridge.side_chats.find(temporary_match[1])
                         if temporary_match and hasattr(bridge, 'side_chats') else None)
            if temporary:
                if self.server.auth.config.get('mode') == 'none':
                    raise PermissionError('사이드 채팅에서는 게이트웨이 비밀번호 보호를 활성화해야 합니다.')
                if side is not None:
                    raise ValueError('임시 사이드 채팅 첨부 파일은 현재 채팅 ID를 사용합니다.')
                from bridge.features.sessions.temporary_session import TemporarySession
                route = THREAD_ROUTE.fullmatch(path)
                if ((route and route[2] not in TemporarySession.actions) or
                        (not route and not any(pattern.fullmatch(path) for pattern in
                            (UPLOAD_PREVIEW_ROUTE, UPLOAD_THUMB_ROUTE)) and
                         not re.fullmatch(r'/api/sessions/[0-9a-f-]{36}/files/[a-f0-9]{64}', path))):
                    raise ValueError('임시 사이드 채팅은 이 작업을 지원하지 않습니다. 기본 채팅으로 돌아가세요.')
                bridge = TemporarySession(bridge, temporary)
            agent_match = re.fullmatch(r"/api/sessions/([0-9a-f-]{36})/subagents(?:/(send))?", path)
            if agent_match:
                agent_id = query.get('id', [None])[0]
                if agent_match[2]:
                    if not write: return self.output(405, {'error': '메시지 전송에는 POST가 필요합니다.'})
                    if not agent_id: raise ValueError('하위 에이전트를 선택하세요.')
                    return self.output(200, bridge.send_subagent(agent_match[1], agent_id, self.read_json()))
                if write: return self.output(405, {'error': '하위 에이전트 패널에는 기존 작업만 표시됩니다.'})
                return self.output(200, bridge.subagents(agent_match[1], agent_id,
                                                        **({'live': True} if agent_id and query.get('live') == ['1'] else {})))
            terminal_match = re.fullmatch(r"/api/sessions/([0-9a-f-]{36})/terminal", path)
            if terminal_match:
                if self.server.auth.config.get('mode') == 'none':
                    raise PermissionError('터미널은 게이트웨이 비밀번호 보호를 활성화해야 합니다.')
                owner = self.server.auth.key(self.token())
                if write:
                    body = self.read_json()
                    if set(body) - {'action', 'id', 'command', 'inputId', 'data', 'cols', 'rows', 'text', 'selectionStart'} or body.get('action') not in ('start', 'stop', 'open', 'input', 'resize', 'close', 'complete'):
                        raise ValueError('잘못된 터미널 작동')
                    return self.output(200, bridge.terminal(terminal_match[1], owner, body['action'], body))
                identifier = query.get('id', [''])[0]
                return self.output(200, bridge.terminal(terminal_match[1], owner, ('poll' if query.get('mode') == ['pty'] else 'read') if identifier else 'info',
                                   {'id': identifier, 'after': int(query.get('after', ['0'])[0]), 'waitMs': int(query.get('waitMs', ['0'])[0])}))
            workspace_match = re.fullmatch(r"/api/sessions/([0-9a-f-]{36})/workspace(?:/(info|preview|download|upload|upload-part|git-repositories|git-status|git-diff|git-history|git-commit|git-history-diff|git-branches|git-action))?", path)
            if workspace_match:
                thread_id, operation = workspace_match.groups()
                relative = query.get('path', [''])[0]
                if query.get('scope') not in (None, ['host']):
                    raise ValueError("잘못된 파일 탐색 범위")
                scope = {'scope': 'host'} if query.get('scope') == ['host'] else {}
                if scope and not ((not write and operation in (None, 'info', 'preview', 'download')) or (write and operation == 'upload')):
                    raise PermissionError('宿主机文件浏览仅支持读取')
                if write:
                    if operation == 'git-action':
                        body = self.read_json()
                        if set(body) - {'action', 'version', 'path', 'branch', 'message', 'limit', 'repository', 'hunk'} or not {'action', 'version'} <= set(body):
                            raise ValueError('Git 잘못된 작업 요청')
                        return self.output(200, bridge.workspace(thread_id, operation, body))
                    if operation == 'upload-part':
                        phase = query.get('phase', [''])[0]
                        limit = WORKSPACE_UPLOAD_CHUNK if phase == 'chunk' else 0
                        sizes = self.headers.get_all('Content-Length', ['0'] if phase != 'chunk' else [])
                        if ('Transfer-Encoding' in self.headers or len(sizes) != 1 or not sizes[0].isascii()
                                or not sizes[0].isdigit() or not 0 <= int(sizes[0]) <= limit):
                            self.close_connection = True
                            raise ValueError('Invalid upload chunk.')
                        data = self.rfile.read(int(sizes[0]))
                        if len(data) != int(sizes[0]):
                            self.close_connection = True
                            raise ValueError('업로드가 중단되었습니다. 다시 시도해 주세요.')
                        # Bind the transfer to this authorized route/device; no credential is forwarded to SSH.
                        if not self.authorized(True):
                            return
                        binding = [self.server.auth.cookie_name, self.server.auth.key(self.token()), thread_id,
                                   desktop_workspace[1] if desktop_workspace else 'codex', query.get('sessionId', [''])[0],
                                   query.get('host', ['local'])[0]]
                        owner = hashlib.sha256(json.dumps(binding).encode()).hexdigest()
                        params = {'owner': owner, 'identifier': query.get('id', [''])[0], 'path': relative,
                                  'phase': phase, 'total': int(query.get('total', ['-1'])[0])}
                        if phase == 'chunk':
                            params.update(offset=int(query.get('offset', ['-1'])[0]), encoded=base64.b64encode(data).decode())
                        return self.output(200, bridge.workspace(thread_id, 'upload-part', params))
                    if operation != 'upload': return self.output(405, {'error': '이 파일 작업은 지원되지 않습니다'})
                    sizes = self.headers.get_all('Content-Length', [])
                    if self.headers.get('Transfer-Encoding') or len(sizes) != 1 or not sizes[0].isdigit() or not 0 <= int(sizes[0]) <= MAX_TRANSFER:
                        raise ValueError('각 파일은 다음을 초과할 수 없습니다. 20 MB')
                    content = self.rfile.read(int(sizes[0]))
                    if len(content) != int(sizes[0]): raise ValueError('업로드가 중단되었습니다. 다시 시도해 주세요.')
                    return self.output(200, bridge.workspace(thread_id, 'upload', {**scope, 'path': relative, 'encoded': base64.b64encode(content).decode()}))
                if operation in ('upload', 'upload-part'): return self.output(405, {'error': '업로드 작업을 사용해 주세요'})
                if operation == 'git-action': return self.output(405, {'error': 'Git 운영 요구 사항 POST 묻다'})
                repository = {'repository': query.get('repository', [''])[0]} if 'repository' in query else {}
                if operation == 'git-repositories': return self.output(200, bridge.workspace(thread_id, operation, {}))
                if operation == 'git-history':
                    return self.output(200, bridge.workspace(thread_id, operation, {**repository, 'limit': int(query.get('limit', ['40'])[0]), 'ref': query.get('ref', ['all'])[0]}))
                if operation == 'git-commit':
                    return self.output(200, bridge.workspace(thread_id, operation, {**repository, 'revision': query.get('revision', [''])[0]}))
                if operation == 'git-history-diff':
                    return self.output(200, bridge.workspace(thread_id, operation, {**repository, 'revision': query.get('revision', [''])[0], 'path': relative}))
                if operation == 'git-branches': return self.output(200, bridge.workspace(thread_id, operation, repository))
                if operation == 'git-status':
                    options = dict(repository)
                    for key in ('limit', 'offset'):
                        if key in query:
                            options[key] = int(query[key][0])
                    for source, target in (('section', 'section'), ('untrackedPath', 'untracked_path'), ('version', 'version')):
                        if source in query:
                            options[target] = query[source][0]
                    if 'collapseUntracked' in query:
                        options['collapse_untracked'] = query['collapseUntracked'] == ['true']
                    return self.output(200, bridge.workspace(thread_id, operation, options))
                if operation == 'git-diff':
                    return self.output(200, bridge.workspace(thread_id, operation, {**repository, 'path': relative, 'section': query.get('section', ['unstaged'])[0]}))
                if operation is None:
                    return self.output(200, bridge.workspace(thread_id, 'list', {**scope, 'path': relative, 'hidden': query.get('hidden') == ['true'],
                        'search': query.get('search', [''])[0], 'offset': int(query.get('offset', ['0'])[0]), 'sort': query.get('sort', ['name-asc'])[0]}))
                if operation == 'download':
                    policy = transfer_settings(self.server.transfer_directory)
                    if query.get('info') == ['1']:
                        return self.output(200, {**bridge.workspace(thread_id, 'info', {**scope, 'path': relative}), **policy, 'locatable': True})
                    preview = query.get('preview') == ['1']
                    if 'preview' in query and (not preview or 'explicit' in query or 'archive' in query):
                        raise ValueError('잘못된 미리보기 다운로드 매개변수')
                    explicit = query.get('explicit') == ['1']
                    params = {**scope, 'path': relative, 'limit': min(MAX_TRANSFER, policy['clickDownloadMiB'] * 1024 * 1024) if preview else None if explicit else policy['clickDownloadMiB'] * 1024 * 1024, **self.download_request()}
                    action = 'archive-stream' if explicit and query.get('archive') == ['1'] else 'download-stream'
                    with bridge.workspace(thread_id, action, params) as (metadata, stream):
                        mime = media_type(metadata['name']) if preview else None
                        return self.download_response(metadata, stream, mime or 'application/octet-stream',
                                                      'inline' if mime else 'attachment')
                result = bridge.workspace(thread_id, operation, {**scope, 'path': relative})
                return self.output(200, result)
            visualization_match = re.fullmatch(r"/api/sessions/([0-9a-f-]{36})/visualizations/([a-f0-9]{64})", path)
            if not write and visualization_match:
                return self.output(200, bridge.visualization(*visualization_match.groups()))
            file_match = re.fullmatch(r"/api/sessions/([0-9a-f-]{36})/files/([a-f0-9]{64})", path)
            if not write and file_match:
                return self.download(bridge, *file_match.groups(), info=query.get('info') == ['1'], preview=query.get('preview') == ['1'])
            preview_match = UPLOAD_PREVIEW_ROUTE.fullmatch(path)
            if not write and preview_match:
                return self.upload_preview(bridge, *preview_match.groups(), variant=query.get('variant', ['thumb'])[0], side=side, download=query.get('download') == ['1'])
            desktop_image_match = DESKTOP_IMAGE_ROUTE.fullmatch(path)
            if not write and desktop_image_match:
                return self.desktop_image_preview(bridge, *desktop_image_match.groups(), download=query.get('download') == ['1'])
            thumb_match = UPLOAD_THUMB_ROUTE.fullmatch(path)
            if write and thumb_match:
                sizes = self.headers.get_all('Content-Length', [])
                if self.headers.get('Transfer-Encoding') or len(sizes) != 1 or not sizes[0].isdigit() or not 0 < int(sizes[0]) <= 1024 * 1024:
                    raise ValueError('썸네일은 다음과 같아야 합니다. 1 바이트 1 MB')
                data = self.rfile.read(int(sizes[0]))
                if len(data) != int(sizes[0]):
                    raise ValueError('썸네일 업로드가 중단되었습니다. 다시 시도해 주세요.')
                try:
                    width, height = int(query.get('width', ['0'])[0]), int(query.get('height', ['0'])[0])
                except ValueError:
                    raise ValueError('썸네일 크기가 잘못되었습니다.') from None
                return self.output(200, bridge.side_attachment(thumb_match[1], side, 'set_thumb', thumb_match[2], data, width, height) if side is not None else bridge.upload_thumb(thumb_match[1], thumb_match[2], data, width, height))
            goal_match = GOAL_CANCEL_ROUTE.fullmatch(path)
            if write and goal_match:
                body = self.read_json()
                return self.output(200, bridge.cancel_goal(goal_match[1], body.get("id", ""), expected=body.get("expected")))
            goal_edit_match = GOAL_EDIT_ROUTE.fullmatch(path)
            if write and goal_edit_match:
                body = self.read_json()
                return self.output(200, bridge.edit_goal(goal_edit_match[1], body.get('objective'),
                                                        body.get('id', ''), expected=body.get('expected')))
            goal_status_match = GOAL_STATUS_ROUTE.fullmatch(path)
            if write and goal_status_match:
                body = self.read_json()
                return self.output(200, bridge.set_goal_status(goal_status_match[1], body.get("status"),
                                                              body.get("id", ""), body.get("uiLocale"), expected=body.get("expected")))
            lookup = re.fullmatch(r'/api/sessions/([0-9a-f-]{36})/(history-search|original-queue)', path)
            if lookup:
                target_id, lookup_action = lookup.groups()
                if lookup_action == 'history-search' and write and hasattr(bridge, 'thread_history_search'):
                    return self.output(200, bridge.thread_history_search(target_id, self.read_json()))
                if lookup_action == 'original-queue' and not write and hasattr(bridge, 'original_queue'):
                    return self.output(200, bridge.original_queue(target_id, query.get('account', [''])[0]))
                return self.output(405, {'error':'This session does not support the requested operation.'})
            match = THREAD_ROUTE.fullmatch(path)
            if not match:
                return self.output(404, {"error": "페이지가 존재하지 않습니다"})
            thread_id, action = match.groups()
            if action == 'delivery':
                if side is not None or len(query.get('host', [])) != 1 or not hasattr(bridge, 'offline_delivery'):
                    raise DeliveryBlocked('此接入暂不支持离线投递')
                body = self.read_json() if write else None
                rid, account = delivery_request(query, self.server.auth.session_sync['gatewayId'], thread_id, body)
                return self.output(200, bridge.offline_delivery(thread_id, rid, account, body))
            if action == 'cli-network':
                if not hasattr(bridge, 'cli_network'):
                    raise ValueError('로컬 컴퓨터만 지원 Codex CLI')
                return self.output(200, bridge.cli_network(thread_id, self.read_json() if write else None))
            if action == 'delete':
                if not hasattr(bridge, 'deletion'):
                    raise ValueError('이 액세스는 영구 삭제를 지원하지 않습니다. 원래 클라이언트에서 작업하십시오.')
                if not write:
                    return self.output(200, bridge.deletion(thread_id))
                body = self.read_json()
                if (set(body) - {'retry'} != {'id', 'scope', 'confirmed'} or body['confirmed'] is not True
                        or not isinstance(body['id'], str)):
                    raise ValueError('영구 삭제 및 영향을 받는 채팅 범위를 확인하세요.')
                return self.output(200, bridge.deletion(thread_id, body['id'], body['scope'],
                    **({'retry': body['retry']} if 'retry' in body else {})))
            if action == 'organization':
                if not hasattr(bridge, 'organization'):
                    raise ValueError("이 클라이언트에서는 네이티브 프로젝트 및 섹션을 사용할 수 없습니다.")
                return self.output(200, bridge.organization(thread_id, self.read_json() if write else None))
            if write and action == 'uploads':
                data = UploadBody(self)
                return self.output(200, bridge.side_attachment(thread_id, side, 'put', query.get('id', [''])[0], query.get('name', [''])[0], data) if side is not None else bridge.upload(thread_id, query.get('id', [''])[0], query.get('name', [''])[0], data))
            if action == 'notifications':
                if getattr(bridge, 'capabilities', {}).get('notifications') is False:
                    if write:
                        raise ValueError('이 세션에서는 아직 백그라운드 알림을 사용할 수 없습니다.')
                    return self.output(200, {'available': False, 'watching': False, 'notifyOnCompletion': False})
                if self.server.notifications is None:
                    return self.output(200, {'available': False, 'watching': False, 'notifyOnCompletion': False})
                body = self.read_json() if write else {}
                return self.output(200, self.server.notifications.policy(thread_id, bridge.host, body if write else None))
            if action == 'message-management':
                if not hasattr(bridge, 'message_management'):
                    return self.output(400, {'error': '이 액세스는 현재 메시지 관리를 지원하지 않습니다.'})
                return self.output(200, bridge.manage_messages(thread_id, self.read_json()) if write else bridge.message_management(thread_id, query.get('id', [])))
            if not write:
                if action == 'permissions':
                    return self.output(200, bridge.linux_permission_options(thread_id))
                if action == 'sync':
                    mode, options = sync_query(query)
                    if 'scan' in options:
                        raise ValueError('此会话不使用原生续页令牌')
                    if mode == 'watch':
                        return self.sync_watch(lambda: bridge.timeline_read(thread_id, 'sync', sync_mode=mode, **options),
                                               lambda: bridge.sync_watch_source(thread_id), options)
                    return self.output(200, bridge.timeline_read(thread_id, 'sync', sync_mode=mode, **options))
                if action in ('timeline', 'conversation'):
                    return self.output(200, bridge.timeline_read(thread_id, limit=int(query.get('limit', ['20'])[0]), before=query.get('before', [None])[0],
                                                               **({'projection': 'conversation'} if action == 'conversation' else {})))
                if action == 'process':
                    return self.output(200, bridge.timeline_read(thread_id, 'process', cursor=query.get('cursor', [''])[0],
                                                               after=query.get('after', [None])[0], limit=int(query.get('limit', ['20'])[0])))
                if action == 'detail':
                    return self.output(200, bridge.timeline_read(thread_id, 'detail', cursor=query.get('key', [''])[0],
                                                               offset=int(query.get('offset', ['0'])[0]), version=query.get('version', [None])[0],
                                                               **({'file_index': int(query['file'][0])} if 'file' in query else {}),
                                                               **({'projection': 'conversation'} if query.get('projection') == ['conversation'] else {})))
                if action == 'changes':
                    return self.changes(bridge, thread_id, int(query.get('after', ['-1'])[0]),
                                        query.get('epoch', [''])[0], query.get('start', [''])[0],
                                        query.get('paged', [''])[0] == '1', query.get('through', [None])[0],
                                        immediate=query.get('immediate') == ['1'],
                                        projection='conversation' if query.get('projection') == ['conversation'] else None)
                if action is None:
                    return self.output(200, bridge.view(thread_id, background=True))
                if action == "catalog":
                    kind = query.get("kind", [None])[0]
                    try:
                        offset = max(0, int(query.get("offset", ["0"])[0]))
                        limit = min(500, max(1, int(query.get("limit", ["200"])[0])))
                    except ValueError:
                        raise ValueError("Skill 잘못된 페이지 매기기 매개변수") from None
                    requested_ids = [value for value in query.get("id", []) if value]
                    if len(requested_ids) > 8:
                        raise ValueError("가장 관련성이 높은 8 선택된 Skill")
                    ids = list(dict.fromkeys(requested_ids))
                    return self.output(200, bridge.catalog(
                        thread_id, refresh=query.get("refresh") == ["true"], kind=kind,
                        query=query.get("q", [""])[0][:200], offset=offset, limit=limit, ids=ids))
                if action == "poll":
                    return self.poll(bridge, thread_id, int(query.get("after", ["-1"])[0]))
                if action == "events":
                    return self.stream(bridge, thread_id)
                return self.output(404, {"error": "인터페이스가 존재하지 않습니다"})
            body = self.read_json()
            if action in ('send', 'queue-send'):
                attempt = body.pop('diagnosticAttempt', None)
                if isinstance(attempt, str) and CHAT_RENDER_ATTEMPT.fullmatch(attempt):
                    LOG.info('Chat render transport id=%s attempt=%s route=%s',
                             self._transport_trace['id'], attempt, action)
            if action == "message-action":
                result = bridge.message_action(thread_id, body)
            elif action == "send":
                result = bridge.send(thread_id, body.get("text"), body.get("id", ""), body.get("mode", "send"),
                                     body.get("skills", []), work_mode=body.get("workMode"),
                                     attachments=body.get('attachments'), references=body.get('references'), ui_locale=body.get("uiLocale"))
            elif action == "archive":
                if set(body) not in ({'archived', 'id'}, {'archived', 'id', 'disconnect'}):
                    raise ValueError('잘못된 채팅 보관 설정')
                result = bridge.archive(thread_id, body['archived'], body['id'], **({'disconnect': body['disconnect']} if 'disconnect' in body else {}))
            elif action == "pin":
                if set(body) not in ({'pinned'}, {'pinned', 'clientId', 'revision'}):
                    raise ValueError('채팅 상단 설정이 잘못되었습니다.')
                result = bridge.pin(thread_id, body['pinned'], **({'client_id': body['clientId'], 'revision': body['revision']} if 'clientId' in body else {}))
            elif action == "rename":
                result = bridge.rename(thread_id, body.get("title"))
            elif action == "permissions":
                if set(body) - {'preset', 'confirmed', 'expectedRuntime'}:
                    raise ValueError('잘못된 권한 설정')
                result = bridge.permissions(thread_id, body.get('preset'), body.get('confirmed', False),
                                            expected_runtime=body.get('expectedRuntime'))
            elif action == "settings":
                if 'fastMode' in body and not isinstance(body['fastMode'], bool):
                    raise ValueError("잘못된 빠른 모드 설정")
                result = bridge.settings(thread_id, body.get("model"), body.get("effort"), **({'fast_mode': body['fastMode']} if 'fastMode' in body else {}))
            elif action == "compact":
                if set(body) != {'id'} or not isinstance(body.get('id'), str):
                    raise ValueError('잘못된 컨텍스트 압축 요청')
                result = bridge.compact(thread_id, body['id'])
            elif action == "stop":
                result = bridge.interrupt(thread_id)
            elif action == "history":
                result = bridge.full_history(thread_id)
            elif action == "respond":
                response = body.get("response")
                if not isinstance(response, dict):
                    raise ValueError("요청 응답 형식이 잘못되었습니다.")
                result = bridge.respond(thread_id, body.get("requestId"), response)
            elif action == "reconnect":
                if 'rebuild' in body and (body.get('rebuild') is not True or body.get('activate') is not True or set(body) != {'activate', 'rebuild'}):
                    raise ValueError('잘못된 재연결 요청')
                if body.get('activate') is True:
                    if hasattr(bridge, 'reconnect_session'):
                        session = bridge.reconnect_session(thread_id, rebuild=bool(body.get('rebuild')))
                    else:
                        # WSL entries own their CLI runtime, not a Desktop IPC follower.
                        session = bridge.rebuild_connection(thread_id) if body.get('rebuild') else bridge.activate(thread_id)
                    result = {'ok': True, 'connected': session.connected}
                elif body.get('progressive'):
                    bridge.session(thread_id, background=True, force=True)
                    result = {'ok': True}
                else:
                    result = bridge.view(thread_id, background=True, force=True)
            elif action == 'queue-send':
                if set(body) != {'id', 'version', 'expectedAccount'} or not hasattr(bridge, 'send_queued_now'):
                    raise ValueError('이 연결에서는 대기 메시지를 지금 보낼 수 없습니다.')
                result = bridge.send_queued_now(thread_id, body['id'], body['version'], body['expectedAccount'])
            elif action == "queue":
                result = bridge.cancel_queued(thread_id, body.get("id", ""))
            else:
                return self.output(404, {"error": "인터페이스가 존재하지 않습니다"})
            self.output(200, result)
        except LoginRejected as exc:
            self.close_connection = True
            self.output(403, {"error": str(exc), "loginStatus": exc.status})
        except PermissionError as exc:
            self.close_connection = True
            self.output(403, {"error": str(exc)})
        except TerminalSessionMissing as exc:
            self.close_connection = True
            self.output(404, {"error": str(exc.args[0]), "code": "terminal_missing"})
        except KeyError:
            self.close_connection = True
            self.output(404, {"error": "找不到这个会话"})
        except DeliveryBlocked as exc:
            self.close_connection = True
            self.output(409, {"error": str(exc), "code": exc.code})
        except SubmissionRejected as exc:
            self.close_connection = True
            self.output(400, {"error": str(exc), "code": "send_not_submitted"})
        except (CatalogIdentityChanged, SideChatReceiptUnknown) as exc:
            self.close_connection = True
            self.output(409, {"error": str(exc), "code": exc.code})
        except SyncCursorChanged as exc:
            self.close_connection = True
            self.output(409, {"error": str(exc), "code": exc.code})
        except ValueError as exc:
            self.close_connection = True
            self.output(400, {"error": str(exc)})
        except ArchiveRejected as exc:
            self.close_connection = True
            self.output(409, {'error': str(exc), 'code': 'archive_rejected', 'reason': exc.reason})
        except (IPCError, GoalError, CatalogError, RemoteUnavailable, CreationError, StoreUnavailable, AccountError) as exc:
            self.close_connection = True
            self.output(409, {"error": str(exc), "code": "desktop_unavailable"})
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, socket.timeout):
            self.close_connection = True
        except Exception:
            LOG.exception("Gateway operation failed")
            self.close_connection = True
            self.output(500, {"error": "게이트웨이 작업이 실패했습니다. 로컬 로그를 확인하세요."})

    def history_transfer(self, path, write, auth):
        service = self.server.history_transfer
        if service is None:
            return self.output(404, {'error': '此网关未提供本地数据传输'})
        action = path.removeprefix('/api/history-transfer/')
        owner = auth.get('transferOwner') or self.server.auth.key(self.token())
        operation = (action, write)
        fields = {('catalog', False): {'cursor'}, ('manifest', False): {'id', 'cursor'},
                  ('manifest', True): set(), ('chunk', False): {'id', 'item', 'index'},
                  ('content', False): {'id', 'item', 'offset', 'length'}}
        if operation not in fields:
            return self.output(404, {'error': '接口不存在'})
        query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        required = fields[operation] - {'cursor'}
        if set(query) - fields[operation] or required - query.keys() or any(len(v) != 1 for v in query.values()):
            raise ValueError('传输参数无效')
        values = {key: val[0] for key, val in query.items()}
        for key, pattern in (('id', '[0-9a-f]{32}'), ('item', '[0-9a-f]{64}')):
            if key in values and not re.fullmatch(pattern, values[key]):
                raise ValueError('传输标识无效')
        for key in ('cursor', 'index', 'offset', 'length'):
            if key in values:
                if key == 'cursor' and action == 'manifest':
                    if not re.fullmatch(r'[ra][0-9]{1,15}', values[key]):
                        raise ValueError('传输分段无效')
                    continue
                if not re.fullmatch(r'[0-9]{1,15}', values[key]):
                    raise ValueError('传输分段无效')
                values[key] = int(values[key])
        if write:
            return self.output(202, service.start(owner, self.read_json()))
        if action == 'catalog':
            return self.output(200, service.catalog(values.get('cursor', 0)))
        transfer = values['id']
        if action == 'manifest':
            return self.output(200, service.manifest(owner, transfer, values.get('cursor', '')))
        item = values['item']
        if action == 'chunk':
            return self.output(200, service.chunk(owner, transfer, item, values['index']))
        offset, length = values['offset'], values['length']
        if not 0 < length <= HISTORY_CHUNK_BYTES:
            raise ValueError('传输分段无效')
        descriptor, checksum, body = service.content(owner, transfer, item, offset, length)
        session = descriptor['session']
        provider = 'codex' if session['client'] == 'codex' else session['entry']
        self._session_meter = (self.server.auth.key(self.token()), provider, session['host'], session['sessionId'])
        metadata = {'status': 206, 'length': len(body), 'etag': '"sha256-' + descriptor['version'] + '"',
                    'name': descriptor['name'], 'contentRange': f"bytes {offset}-{offset + len(body) - 1}/{descriptor['bytes']}",
                    'chunkSha256': checksum}
        return self.download_response(metadata, BytesIO(body))

    def download(self, bridge, thread_id, artifact_id, info=False, preview=False):
        artifact = bridge.artifact(thread_id, artifact_id)
        path = artifact['path']
        policy = transfer_settings(self.server.transfer_directory)
        workspace = Workspace(path.anchor)
        relative = path.relative_to(path.anchor).as_posix()
        if info:
            result = workspace.info(relative)
            cwd = bridge.store.get(thread_id).get('cwd')
            result['projectPath'] = workspace_relative_path(path, cwd)
            result['path'] = result['absolutePath'].replace(os.sep, '/')
            result['locatable'] = True
            return self.output(200, {**result, **policy})
        # Walk the authorized absolute path without following replaced parent
        # symlinks. Inline images retain their independent preview size bound.
        with Workspace(path.anchor).download(path.relative_to(path.anchor).as_posix(),
                limit=50 * 1024 * 1024 if artifact['image'] else policy['clickDownloadMiB'] * 1024 * 1024, **self.download_request()) as (metadata, stream):
            mime = mimetypes.guess_type(artifact['name'])[0] if artifact['image'] else media_type(artifact['name']) if preview else None
            return self.download_response(metadata, stream, mime or 'application/octet-stream',
                                          'inline' if artifact['image'] or mime else 'attachment')

    def download_request(self):
        # Duplicate Range fields are an unsupported multi-range request.
        return {'range_header': ','.join(self.headers.get_all('Range', [])),
                'if_range': ','.join(self.headers.get_all('If-Range', []))}

    def download_response(self, metadata, stream, mime='application/octet-stream', disposition='attachment'):
        if not self.session_transfer_allowed():
            return
        self.send_response(metadata['status'])
        self.headers_common()
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(metadata['length']))
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('ETag', metadata['etag'])
        if metadata.get('contentRange'):
            self.send_header('Content-Range', metadata['contentRange'])
        if metadata.get('chunkSha256'):
            self.send_header('X-Chunk-SHA256', metadata['chunkSha256'])
        self.send_header('Content-Disposition', disposition + "; filename*=UTF-8''" + quote(metadata['name'], safe=''))
        token = self.token()
        if token and self.server.auth.get(token): self.send_header('Set-Cookie', self.cookie(token))
        self.end_headers()
        remaining = metadata['length']
        try:
            while remaining:
                chunk = stream.read(min(65536, remaining))
                if not chunk: raise OSError('Download snapshot ended early')
                self.wfile.write(chunk)
                remaining -= len(chunk)
        except OSError:
            # Never append a JSON error to an already-started binary response.
            self.close_connection = True
        finally:
            self.record_session_bytes(metadata['length'] - remaining)

    def upload_preview(self, bridge, thread_id, upload_id, variant='thumb', side=None, download=False):
        if download:
            variant = 'original'
        artifact, served_variant = bridge.side_attachment(thread_id, side, 'preview', upload_id, variant) if side is not None else bridge.upload_preview(thread_id, upload_id, variant)
        return self.attachment_preview(artifact, served_variant, private=side is not None or getattr(bridge, 'temporary', False), download=download)

    def attachment_preview(self, artifact, served_variant, private=False, download=False):
        data = artifact['previewBytes'] if 'previewBytes' in artifact else Path(artifact["previewPath"]).read_bytes()
        if not self.session_transfer_allowed():
            return
        etag = '"' + artifact["previewSha256"] + '"'
        cache_control = 'private, no-store' if private or download or served_variant == 'fallback-original' else 'private, max-age=31536000, immutable'
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.headers_common(cache_control)
            self.send_header("ETag", etag)
            self.send_header("X-Preview-Variant", served_variant)
            self.end_headers()
            return
        self.send_response(200)
        self.headers_common(cache_control)
        self.send_header("Content-Type", artifact["previewMime"])
        self.send_header("Content-Length", str(len(data)))
        self.send_header("ETag", etag)
        self.send_header("X-Preview-Variant", served_variant)
        self.send_header("Content-Disposition", ("attachment" if download else "inline") + "; filename*=UTF-8''" + quote(artifact["name"], safe=""))
        self.end_headers()
        self.wfile.write(data)
        self.record_session_bytes(len(data))

    def desktop_image_preview(self, bridge, thread_id, image_id, download=False):
        artifact, served_variant = bridge.desktop_image_preview(thread_id, image_id)
        if download:
            return self.attachment_preview(artifact, served_variant, download=True)
        data = artifact['previewBytes'] if 'previewBytes' in artifact else Path(artifact["previewPath"]).read_bytes()
        if not self.session_transfer_allowed():
            return
        etag = '"' + artifact["previewSha256"] + '"'
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.headers_common("private, max-age=31536000, immutable")
            self.send_header("ETag", etag)
            self.send_header("X-Preview-Variant", served_variant)
            self.end_headers()
            return
        self.send_response(200)
        self.headers_common("private, max-age=31536000, immutable")
        self.send_header("Content-Type", artifact["previewMime"])
        self.send_header("Content-Length", str(len(data)))
        self.send_header("ETag", etag)
        self.send_header("X-Preview-Variant", served_variant)
        self.send_header("Content-Disposition", "inline; filename*=UTF-8''" + quote(artifact["name"], safe=""))
        self.end_headers()
        self.wfile.write(data)
        self.record_session_bytes(len(data))

    def sync_watch(self, read, source, options):
        wait_ms = options.pop('waitMs', 0)
        if not options.get('ifVersion'):
            wait_ms = 0
        result = wait_for_watch(read, wait_ms, source() if wait_ms else None)
        # A revoked credential must not read a result from an in-flight wait.
        if self.authorized():
            return self.output(200, result)

    def poll(self, bridge, thread_id, after):
        session = bridge.session(thread_id, background=True)
        with session.condition:
            session.viewers += 1
        try:
            with session.condition:
                session.condition.wait_for(lambda: session.sequence != after or bridge.closed.is_set(), timeout=12)
                changed = session.sequence != after
            if not self.authorized():
                return
            self.output(200, {"state": bridge.view(thread_id, attach=False, background=True) if changed else None})
        finally:
            with session.condition:
                session.viewers -= 1
                session.touched = time.monotonic()

    def changes(self, bridge, thread_id, after, epoch, start, paged=False, through=None, projection=None, *, immediate=False):
        session = bridge.session(thread_id, background=True)
        with session.condition:
            session.viewers += 1
        try:
            # 앱 복귀 확인은 변경이 없어도 현재 상태가 필요하다. 기존 커서와 권한 검사는 동일하다.
            if not immediate:
                with session.condition:
                    session.condition.wait_for(lambda: session.sequence != after or epoch != session.timeline.epoch or bridge.closed.is_set(), timeout=12)
            if self.authorized():
                self.output(200, bridge.timeline_read(thread_id, 'changes', after=after, epoch=epoch, start=start,
                                                            **({'projection': projection} if projection else {}),
                                                            **({'paged': True, 'through': through} if paged else {})))
        finally:
            with session.condition:
                session.viewers -= 1
                session.touched = time.monotonic()

    def stream(self, bridge, thread_id):
        session = bridge.session(thread_id, background=True)
        with session.condition:
            session.viewers += 1
        self.send_response(200)
        self.headers_common()
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        sequence = -1
        try:
            while not bridge.closed.is_set():
                if not self.login_session():
                    self.wfile.write(b'event: logout\ndata: {}\n\n')
                    self.wfile.flush()
                    break
                with session.condition:
                    session.condition.wait_for(lambda: session.sequence != sequence or bridge.closed.is_set(), timeout=12)
                    updated = session.sequence != sequence
                    sequence = session.sequence
                if not self.login_session():
                    self.wfile.write(b'event: logout\ndata: {}\n\n')
                    self.wfile.flush()
                    break
                if updated:
                    view = bridge.view(thread_id, attach=False, background=True)
                    payload = json.dumps(view, ensure_ascii=False, separators=(",", ":"))
                    frame = f"id: {sequence}\nevent: state\ndata: {payload}\n\n".encode()
                else:
                    frame = b": heartbeat\n\n"
                self.wfile.write(frame)
                self.wfile.flush()
                self.record_session_bytes(len(frame))
                bridge.closed.wait(0.2)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, socket.timeout):
            pass
        finally:
            with session.condition:
                session.viewers -= 1
                session.touched = time.monotonic()
